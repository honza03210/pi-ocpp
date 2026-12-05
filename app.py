"""OCPP 1.6J central system with a small web UI, made to run on a Raspberry Pi.

One process runs both:
  * the OCPP WebSocket server your charger connects to   ws://<pi>:9000/<charger-id>
  * the web UI + JSON API you control it from            http://<pi>:8080/

All settings come from environment variables (see deploy/ocpp-server.env.example).
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import hmac
import json
import logging
import os
import secrets
import signal
import math
import socket
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http import HTTPStatus
from pathlib import Path
from urllib.parse import unquote, urlsplit, urlunsplit

import aiohttp
from aiohttp import web
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

from chargepoint import Charger, CommandError, clock_trusted, spawn, utcnow
from store import AsyncStore, Store
import notify as notify_mod
import tariff as tariff_mod
from notify import Notifier, NotifySettings
from tariff import Tariff

log = logging.getLogger("ocpp-server")
STATIC = Path(__file__).parent / "static"
MAX_CHARGERS = 10        # without ALLOWED_CHARGERS: most charger ids we keep track of
TAKEOVER_PING_S = 5.0    # how long a connected charger gets to prove it's still there
# Overnight-safety suggestions the owner may set aside ("Not now"), kept on the server
# so every device shows the same. Problems that defeat the failsafe can't be dismissed.
DISMISSIBLE = {"auth", "health", "rfid"}
DISMISSED_KEY = "safety_dismissed"
EX_CONFIG = 78           # exit code for a bad setting (systemd won't restart-loop on it)
MIN_SAVED_PASSWORD = 12  # a saved UI password shorter than this is replaced
# Sent with every web response. Other sites may not show the UI in a frame: the
# browser remembers the login, so a hidden frame could trick you into clicking.
SECURITY_HEADERS = {
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


def _env_set(name: str, env) -> set[str]:
    return {v.strip() for v in env.get(name, "").split(",") if v.strip()}


@dataclass
class Config:
    ocpp_host: str = "0.0.0.0"
    ocpp_port: int = 9000
    ocpp_extra_ports: list[int] = field(default_factory=list)  # more plain ws:// ports, e.g. 80
    ocpp_tls_ports: list[int] = field(default_factory=list)    # wss:// ports, e.g. 443 (empty = none)
    tls_cert: str = "/etc/ocpp-server/tls/cert.pem"
    tls_key: str = "/etc/ocpp-server/tls/key.pem"
    web_host: str = "0.0.0.0"
    web_port: int = 8080
    ui_user: str = "admin"
    ui_password: str = ""
    charger_password: str = ""          # optional OCPP Basic auth (security profile 1)
    db_path: str = "ocpp.db"
    allowed_chargers: set[str] = field(default_factory=set)  # empty = any charger id
    allowed_tags: set[str] = field(default_factory=set)      # empty = accept every RFID tag
    remote_id_tag: str = "webui"
    min_amps: float = 6.0
    max_amps: float = 16.0
    heartbeat_interval: int = 60
    response_timeout: int = 30
    profile_kind: str = "Relative"
    limit_method: str = "auto"          # auto | profile | rate (see Charger.limit_method)
    reapply_limit: bool = True
    limit_lease_minutes: int = 60       # 0 = limits never expire (not fail-safe)
    require_clock_sync: bool = True     # hold limits back until NTP has set the clock
    healthcheck_url: str = ""           # e.g. https://hc-ping.com/<uuid>
    healthcheck_interval: int = 60
    healthcheck_grace: int = 300        # charger may be offline this long before we report failure
    morning_hour: int = 7               # "by HH:00" in the UI's overnight estimate
    notify_lang: str = "cs"             # language of the phone notifications (cs or en)
    battery_kwh: float = 0.0            # the car's usable battery, for the estimate (0 = unknown)

    @classmethod
    def from_env(cls, env=None) -> "Config":
        """Read and check the settings. Raises ConfigError listing every bad one.
        An empty value (e.g. `MIN_AMPS=`) means the default."""
        env = os.environ if env is None else env
        errors: list[str] = []

        def text(name, default):
            value = env.get(name, "").strip()
            return value or default

        def number(name, default, kind=int, low=None, high=None):
            raw = text(name, None)
            if raw is None:
                return default
            try:
                value = kind(raw)
            except ValueError:
                errors.append(f"{name}={raw!r} is not a {'whole ' if kind is int else ''}number")
                return default
            if not math.isfinite(value) or (low is not None and value < low) \
                    or (high is not None and value > high):
                errors.append(f"{name}={raw!r} must be between {low:g} and {high:g}"
                              if high is not None else f"{name}={raw!r} must be at least {low:g}")
                return default
            return value

        def flag(name, default):
            raw = text(name, None)
            if raw is None:
                return default
            if raw.lower() in ("1", "true", "yes", "on"):
                return True
            if raw.lower() in ("0", "false", "no", "off"):
                return False
            errors.append(f"{name}={raw!r} must be 1 or 0")
            return default

        def ports(name):
            out = []
            for part in env.get(name, "").split(","):
                part = part.strip()
                if not part:
                    continue
                if not part.isdigit() or not 1 <= int(part) <= 65535:
                    errors.append(f"{name}: {part!r} is not a port number (1-65535)")
                    continue
                out.append(int(part))
            return out

        kind = text("PROFILE_KIND", "Relative").capitalize()
        if kind not in ("Relative", "Absolute"):
            errors.append(f"PROFILE_KIND={env.get('PROFILE_KIND')!r} must be Relative or Absolute")
            kind = "Relative"
        method = text("LIMIT_METHOD", "auto").lower()
        if method not in ("auto", "profile", "rate"):
            errors.append(f"LIMIT_METHOD={env.get('LIMIT_METHOD')!r} must be auto, profile or rate")
            method = "auto"
        state_dir = env.get("STATE_DIRECTORY", "").split(":")[0]   # set by systemd's StateDirectory=
        cfg = cls(
            ocpp_host=text("OCPP_HOST", "0.0.0.0"),
            ocpp_port=number("OCPP_PORT", 9000, low=1, high=65535),
            ocpp_extra_ports=ports("OCPP_EXTRA_PORTS"),
            ocpp_tls_ports=ports("OCPP_TLS_PORTS"),
            tls_cert=text("TLS_CERT", "/etc/ocpp-server/tls/cert.pem"),
            tls_key=text("TLS_KEY", "/etc/ocpp-server/tls/key.pem"),
            web_host=text("WEB_HOST", "0.0.0.0"),
            web_port=number("WEB_PORT", 8080, low=1, high=65535),
            ui_user=text("UI_USER", "admin"),
            ui_password=env.get("UI_PASSWORD", ""),
            charger_password=env.get("OCPP_CHARGER_PASSWORD", ""),
            db_path=text("DB_PATH", os.path.join(state_dir, "ocpp.db") if state_dir else "ocpp.db"),
            allowed_chargers=_env_set("ALLOWED_CHARGERS", env),
            allowed_tags=_env_set("ALLOWED_TAGS", env),
            remote_id_tag=text("REMOTE_ID_TAG", "webui"),
            min_amps=number("MIN_AMPS", 6.0, float, low=1, high=80),
            max_amps=number("MAX_AMPS", 16.0, float, low=1, high=80),
            heartbeat_interval=number("HEARTBEAT_INTERVAL", 60, low=10, high=86400),
            response_timeout=number("RESPONSE_TIMEOUT", 30, low=1, high=300),
            profile_kind=kind,
            limit_method=method,
            reapply_limit=flag("REAPPLY_LIMIT", True),
            limit_lease_minutes=number("LIMIT_LEASE_MINUTES", 60, low=0, high=7 * 24 * 60),
            require_clock_sync=flag("REQUIRE_CLOCK_SYNC", True),
            healthcheck_url=text("HEALTHCHECK_URL", ""),
            healthcheck_interval=number("HEALTHCHECK_INTERVAL", 60, low=10, high=3600),
            healthcheck_grace=number("HEALTHCHECK_GRACE", 300, low=0, high=86400),
            morning_hour=number("MORNING_HOUR", 7, low=0, high=23),
            notify_lang=text("NOTIFY_LANG", "cs").lower(),
            battery_kwh=number("BATTERY_KWH", 0.0, float, low=0, high=300),
        )
        if cfg.notify_lang not in ("cs", "en"):
            errors.append(f"NOTIFY_LANG={env.get('NOTIFY_LANG')!r} must be cs or en")
        if cfg.min_amps > cfg.max_amps:
            errors.append(f"MIN_AMPS ({cfg.min_amps:g}) is above MAX_AMPS ({cfg.max_amps:g})")
        if cfg.healthcheck_url and urlsplit(cfg.healthcheck_url).scheme not in ("http", "https"):
            errors.append(f"HEALTHCHECK_URL={cfg.healthcheck_url!r} must start with http:// or https://")
        level = text("LOG_LEVEL", "INFO").upper()
        if not isinstance(logging.getLevelName(level), int):
            errors.append(f"LOG_LEVEL={env.get('LOG_LEVEL')!r} must be DEBUG, INFO, WARNING or ERROR")
        if errors:
            raise ConfigError(errors)
        return cfg


class ConfigError(ValueError):
    def __init__(self, errors: list[str]):
        super().__init__("; ".join(errors))
        self.errors = errors


def ensure_ui_password(db_path: str) -> tuple[str, Path, bool]:
    """UI_PASSWORD not set: use the one saved next to the database, or make one and
    save it there (readable only by this user). Returns (password, file, created).
    The password itself never goes into the log, which systemd keeps."""
    path = Path(db_path).resolve().parent / "ui_password"
    try:
        saved = path.read_text().strip()
    except FileNotFoundError:
        saved = ""
    if len(saved) >= MIN_SAVED_PASSWORD:
        return saved, path, False
    # Missing, empty or cut short (e.g. the disk was full): never use it, an empty
    # password would let anyone in. Write a new one to a temporary file and rename
    # it into place, so the file is either complete or not there at all.
    password = secrets.token_urlsafe(12)
    tmp = path.with_name(path.name + ".tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(password + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    return password, path, True


def sd_notify(message: str) -> None:
    """Tell systemd we're alive (Type=notify + WatchdogSec). No-op elsewhere."""
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr or not hasattr(socket, "AF_UNIX"):
        return
    if addr.startswith("@"):
        addr = "\0" + addr[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.connect(addr)
            s.sendall(message.encode())
    except OSError as e:
        log.warning("sd_notify failed: %s", e)


def parse_basic(header: str | None) -> tuple[str, str] | None:
    if not header or not header.lower().startswith("basic "):
        return None
    try:
        user, _, pw = base64.b64decode(header[6:].strip()).decode("utf-8").partition(":")
    except (binascii.Error, UnicodeDecodeError):
        return None
    return user, pw


def same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


def charger_id_from_path(path: str) -> str:
    return unquote(path.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1])


def fail_url(url: str) -> str:
    """healthchecks.io-style failure URL: /fail appended to the path, query kept."""
    parts = urlsplit(url)
    return urlunsplit(parts._replace(path=parts.path.rstrip("/") + "/fail"))


def _host(address) -> str | None:
    return address[0] if isinstance(address, (tuple, list)) and address else None


class CentralSystem:
    def __init__(self, cfg: Config, store: AsyncStore):
        self.cfg = cfg
        self.store = store
        self.chargers: dict[str, Charger] = {}
        self.health: dict = {"configured": bool(cfg.healthcheck_url)}   # updated by health_loop
        self._started = time.monotonic()
        # One connection at a time sets itself up per charger id: otherwise two
        # simultaneous connections can both register, and the one registered first
        # is overwritten without being closed (an orphan with its own lease loop).
        self._setup_locks: dict[str, asyncio.Lock] = {}
        self.tariff = Tariff()          # cheap hours and prices, from the database (get_tariff)
        self._tariff_loaded = False
        self.notifier = Notifier(cfg.notify_lang)   # settings from the database (load_notify)
        self._faults: dict[tuple[str, int], str] = {}     # (charger, connector) -> fault already reported

    async def load_notify(self) -> None:
        try:
            self.notifier.settings = NotifySettings.load(await self.store.get_setting(notify_mod.KEY))
        except sqlite3.Error as e:
            log.error("could not read the notification settings: %s", e)

    async def set_notify(self, n: NotifySettings) -> None:
        await self.store.set_setting(notify_mod.KEY, n.dumps())
        self.notifier.settings = n

    @property
    def healthcheck_url(self) -> str:
        """HEALTHCHECK_URL wins; otherwise the one entered in the web page."""
        return self.cfg.healthcheck_url or self.notifier.settings.healthcheck_url

    def fault(self, cid: str, connector_id: int, status: str, error_code: str | None, info) -> None:
        """A StatusNotification: report a fault once, until the connector is fine again."""
        key = (cid, connector_id)
        bad = status == "Faulted" or (error_code not in (None, "", "NoError"))
        if not bad:
            self._faults.pop(key, None)
            return
        what = f"{error_code or 'Faulted'}" + (f" ({info})" if info else "")
        if self._faults.get(key) == what:
            return
        self._faults[key] = what
        spawn(self.notifier.event("fault", cid=cid, status=status, error=what))

    async def _watch_offline(self, cp: Charger) -> None:
        """Report a charger that stays away; when it comes back, handle_charger says so."""
        await asyncio.sleep(notify_mod.OFFLINE_AFTER_S)
        if self.chargers.get(cp.id) is cp and not cp.online:
            cp.offline_reported = True
            await self.notifier.event("offline", cid=cp.id, time=notify_mod.clock(cp.offline_at))

    async def get_tariff(self) -> Tariff:
        """The saved tariff, read once. An unreadable database means no tariff."""
        if not self._tariff_loaded:
            try:
                self.tariff = Tariff.load(await self.store.get_setting(tariff_mod.KEY))
                self._tariff_loaded = True
            except sqlite3.Error as e:
                log.error("could not read the tariff: %s", e)
        return self.tariff

    async def set_tariff(self, t: Tariff) -> None:
        """Save a new tariff and follow it at once on every connected charger."""
        await self.store.set_setting(tariff_mod.KEY, t.dumps())
        self.tariff, self._tariff_loaded = t, True
        for cp in self.chargers.values():
            cp.tariff = t
            if cp.online:
                try:
                    await cp.apply_tariff()
                except Exception as e:   # the lease loop tries again
                    log.warning("%s: could not follow the new tariff yet: %s", cp.id, e)

    async def health_loop(self) -> None:
        """Ping an uptime monitor (e.g. healthchecks.io) so your phone gets an alert
        when the Pi dies: the monitor notices the pings stopped. If the Pi is fine
        but something else is wrong (see health_problem), report a failure instead."""
        timeout = aiohttp.ClientTimeout(total=20)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            while True:
                url = self.healthcheck_url     # may be entered in the web page at any time
                if not url:
                    self.health = {"configured": False}
                    await asyncio.sleep(self.cfg.healthcheck_interval)
                    continue
                problem = self.health_problem()
                target = url if problem is None else fail_url(url)
                try:
                    async with session.get(target) as r:
                        ok = r.status < 400
                    self.health = {"configured": True, "last_ping": utcnow(), "ok": ok,
                                   "reported": problem or "ok"}
                except Exception as e:  # network down etc.; try again next round
                    self.health = {"configured": True, "last_ping": utcnow(), "ok": False,
                                   "error": str(e) or type(e).__name__}
                await asyncio.sleep(self.cfg.healthcheck_interval)

    def health_problem(self) -> str | None:
        """What to report to the uptime monitor: None = all fine.

        Every charger we expect (ALLOWED_CHARGERS, plus any that connected since
        the server started) must be online, or offline for less than the grace time."""
        now = time.monotonic()
        grace = self.cfg.healthcheck_grace
        expected = self.cfg.allowed_chargers | set(self.chargers)
        if not expected:
            return "no charger has connected" if now - self._started >= grace else None
        offline = []
        for cid in sorted(expected):
            c = self.chargers.get(cid)
            if c is not None and c.online:
                continue
            since = c.offline_since if c is not None and c.offline_since is not None else self._started
            if now - since >= grace:
                offline.append(cid)
        if offline:
            return "charger offline: " + ", ".join(offline)
        lapsed = [c.id for c in self.chargers.values() if c.online and c.limit_lapsed]
        if lapsed:
            return "limit expired on " + ", ".join(lapsed) + " (renewal failing)"
        return None

    # Called by websockets before the handshake completes.
    def process_request(self, connection, request):
        if not self.cfg.charger_password:
            return None
        cid = charger_id_from_path(request.path)
        creds = parse_basic(request.headers.get("Authorization"))
        if creds is None or not same(creds[1], self.cfg.charger_password):
            log.warning("rejected charger %r from %s: bad or missing password",
                        cid, connection.remote_address)
            return connection.respond(HTTPStatus.UNAUTHORIZED, "Unauthorized\n")
        # OCPP security profile 1: the username is the charge point's identity.
        # Otherwise one charger's password would let it connect as any other.
        if creds[0] != cid:
            log.warning("rejected charger %r from %s: logged in as %r, not as its own id",
                        cid, connection.remote_address, creds[0])
            return connection.respond(HTTPStatus.UNAUTHORIZED, "Unauthorized\n")
        return None

    @staticmethod
    def select_subprotocol(connection, subprotocols):
        # Lenient: accept chargers that forget to offer "ocpp1.6".
        return "ocpp1.6" if "ocpp1.6" in subprotocols else None

    async def _still_alive(self, cp: Charger) -> bool:
        try:
            pong = await cp._connection.ping()
            await asyncio.wait_for(pong, TAKEOVER_PING_S)
            return True
        except Exception:
            return False

    async def _register(self, cid: str, connection) -> tuple[Charger | None, Charger | None]:
        """Set up a new connection for `cid` and make it the registered one.
        Returns (None, None) if it was refused. Caller holds the id's setup lock."""
        addr = connection.remote_address
        old = self.chargers.get(cid)
        if old is not None and old.online and _host(old._connection.remote_address) != _host(addr):
            # Someone else claims to be a charger that is connected. A charger
            # replacing its own dead socket would come from the same address, or
            # its old socket wouldn't answer a ping any more.
            if await self._still_alive(old):
                log.warning("rejected a second connection as %r from %s: the charger is "
                            "connected and responding from %s", cid, addr, old._connection.remote_address)
                old._log("--", f"refused a second connection as this charger from {addr}")
                await connection.close(1008, "charger id already connected")
                return None, None
            log.warning("%s: now connecting from %s; the old connection from %s is dead",
                        cid, addr, old._connection.remote_address)

        cp = Charger(cid, connection, self.cfg, self.store)
        cp.tariff = await self.get_tariff()
        cp.notifier = self.notifier
        cp.on_fault = self.fault
        await cp.load()
        if old is not None:
            # Charger reconnected: carry over what we knew, drop the stale socket.
            cp.info, cp.meter, cp.connectors = old.info, old.meter, old.connectors
            cp.num_connectors, cp.safety = old.num_connectors, old.safety
            cp.identified = old.identified
            cp.pending_availability = old.pending_availability
            # The profile on the charger is the one the old connection sent.
            cp.limit_a, cp.limit_expires, cp.lease_error = old.limit_a, old.limit_expires, old.lease_error
            cp.events.extend(old.events)
            if old.online:
                old.online = False
                spawn(old._connection.close())
        self.chargers[cid] = cp
        return cp, old

    async def handle_charger(self, connection):
        cid = charger_id_from_path(connection.request.path)
        addr = connection.remote_address
        if not cid:
            await connection.close(1008, "missing charger id in URL")
            return
        if self.cfg.allowed_chargers and cid not in self.cfg.allowed_chargers:
            log.warning("rejected unknown charger %r from %s", cid, addr)
            await connection.close(1008, "unknown charger")
            return
        if not self.cfg.allowed_chargers and cid not in self.chargers \
                and len(self.chargers) >= MAX_CHARGERS:
            log.warning("rejected charger %r from %s: already tracking %d chargers "
                        "(set ALLOWED_CHARGERS)", cid, addr, MAX_CHARGERS)
            await connection.close(1008, "too many chargers")
            return
        if connection.subprotocol != "ocpp1.6":
            log.warning("%s did not negotiate ocpp1.6; continuing anyway", cid)

        async with self._setup_locks.setdefault(cid, asyncio.Lock()):
            cp, old = await self._register(cid, connection)
        if cp is None:
            return
        log.info("charger %s connected from %s", cid, addr)
        if old is not None and old.offline_reported:
            away = (datetime.now(timezone.utc) - old.offline_at).total_seconds()
            spawn(self.notifier.event("online", cid=cid, dur=notify_mod.duration(away)))
        spawn(cp.on_connected())
        try:
            await cp.start()
        except ConnectionClosed:
            pass
        finally:
            cp.online = False
            cp.offline_since = time.monotonic()
            cp.offline_at = datetime.now(timezone.utc)
            log.info("charger %s disconnected", cid)
            if cp.identified:
                spawn(self._watch_offline(cp))
            if not cp.identified and self.chargers.get(cid) is cp:
                # Never sent a BootNotification or StatusNotification (every charger
                # does, and we ask for one on connect): a port scan or some other
                # device. Forget it, so it takes no charger slot and no health check.
                del self.chargers[cid]


# Served without the login: the home-screen icons and the app manifest.
PUBLIC_FILES = {
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
    "/icon-192.png": ("icon-192.png", "image/png"),
    "/icon-512.png": ("icon-512.png", "image/png"),
    "/icon-maskable.png": ("icon-maskable.png", "image/png"),
    "/apple-touch-icon.png": ("apple-touch-icon.png", "image/png"),
}


def build_web_app(cs: CentralSystem) -> web.Application:
    cfg = cs.cfg

    @web.middleware
    async def security_headers(request, handler):
        try:
            response = await handler(request)
        except web.HTTPException as e:   # 404 and the like
            e.headers.update(SECURITY_HEADERS)
            raise
        response.headers.update(SECURITY_HEADERS)
        return response

    @web.middleware
    async def auth(request, handler):
        # The icons and the app manifest carry nothing private, and a phone fetches
        # them without the login when the page is added to the home screen.
        if request.method == "GET" and request.path in PUBLIC_FILES:
            return await handler(request)
        creds = parse_basic(request.headers.get("Authorization"))
        ok = creds is not None and same(creds[0], cfg.ui_user) & same(creds[1], cfg.ui_password)
        if not ok:
            return web.Response(status=401, text="Login required\n",
                                headers={"WWW-Authenticate": 'Basic realm="Charger control"'})
        # Cross-site forms can't send JSON without a CORS preflight, which we never allow.
        if request.method == "POST" and request.content_type != "application/json":
            return web.json_response({"ok": False, "error": "POST must be application/json"}, status=415)
        return await handler(request)

    async def index(request):
        return web.FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})

    async def public_file(request):
        name, kind = PUBLIC_FILES[request.path]
        return web.FileResponse(STATIC / name, headers={"Content-Type": kind, "Cache-Control": "max-age=86400"})

    async def dismissed() -> list[str]:
        try:
            raw = await cs.store.get_setting(DISMISSED_KEY)
            return sorted(set(json.loads(raw)) & DISMISSIBLE) if raw else []
        except (sqlite3.Error, ValueError, TypeError):
            return []

    def server_ip(request) -> str | None:
        """The Pi's IPv4 address for the page to show: the one the browser reached,
        else the one with the default route (no packet is sent)."""
        sockname = request.transport.get_extra_info("sockname") if request.transport else None
        ip = sockname[0] if sockname else ""
        ip = ip.removeprefix("::ffff:")
        if ip and ":" not in ip and not ip.startswith("127."):
            return ip
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.connect(("10.255.255.255", 1))
                ip = sock.getsockname()[0]
            return None if ip.startswith(("0.", "127.")) else ip
        except OSError:
            return None

    async def state(request):
        try:
            sessions = await cs.store.recent_sessions(20)
        except sqlite3.Error as e:   # the live view still works without the history
            log.error("could not read the session history: %s", e)
            sessions = []
        return web.json_response({
            "chargers": [c.to_dict() for c in sorted(cs.chargers.values(), key=lambda c: c.id)],
            "sessions": sessions,
            "limits": {"min_amps": cfg.min_amps, "max_amps": cfg.max_amps},
            "display": {"morning_hour": cfg.morning_hour, "battery_kwh": cfg.battery_kwh or None},
            "failsafe": {"lease_minutes": cfg.limit_lease_minutes, "health": cs.health,
                         "charger_auth": bool(cfg.charger_password),
                         "dismissed": await dismissed(),
                         "clock_synced": clock_trusted() if cfg.require_clock_sync else None},
            "tariff": tariff_state(await cs.get_tariff()),
            "notify": {**cs.notifier.settings.to_dict(), "env_healthcheck": bool(cfg.healthcheck_url),
                       "last_error": cs.notifier.last_error},
            "server_time": utcnow(),
            "server": {"ip": server_ip(request), "ocpp_port": cfg.ocpp_port,
                       "tls_ports": cfg.ocpp_tls_ports},
        })

    def tariff_state(t: Tariff) -> dict:
        iso = lambda d: d.isoformat(timespec="seconds")
        now = t.now()
        return {**t.to_dict(),
                "now": {"cheap": now["cheap"], "until": iso(now["until"])} if now else None,
                # the cheap hours ahead, for the night estimate
                "cheap": [[iso(a), iso(b)] for a, b in t.cheap_spans(datetime.now(timezone.utc), 36)]}

    async def save_tariff(request):
        try:
            t = Tariff.from_dict(await request.json())
        except ValueError as e:
            return web.json_response({"ok": False, "error": f"bad request: {e}"}, status=400)
        try:
            await cs.set_tariff(t)
        except sqlite3.Error as e:
            return web.json_response({"ok": False, "error": f"could not save: {e}"}, status=500)
        return web.json_response({"ok": True, "result": tariff_state(t)})

    async def save_notify(request):
        try:
            n = NotifySettings.from_dict(await request.json())
        except ValueError as e:
            return web.json_response({"ok": False, "error": f"bad request: {e}"}, status=400)
        try:
            await cs.set_notify(n)
        except sqlite3.Error as e:
            return web.json_response({"ok": False, "error": f"could not save: {e}"}, status=500)
        return web.json_response({"ok": True, "result": n.to_dict()})

    async def test_notify(request):
        try:
            body = await request.json()
            url = notify_mod._url(body.get("url"), "url", required=True)
            notify_mod.split_topic(url)
        except (ValueError, AttributeError) as e:
            return web.json_response({"ok": False, "error": f"bad request: {e}"}, status=400)
        try:
            await cs.notifier.test(url)
        except Exception as e:
            return web.json_response({"ok": False, "error": f"not sent: {e or type(e).__name__}"}, status=502)
        return web.json_response({"ok": True, "result": "sent"})

    async def dismiss(request):
        try:
            body = await request.json()
            item, value = body["id"], body["dismissed"]
            if item not in DISMISSIBLE or not isinstance(value, bool):
                raise ValueError
        except (ValueError, KeyError, TypeError):
            return web.json_response({"ok": False, "error": "bad request: id must be one of "
                                      + ", ".join(sorted(DISMISSIBLE)) + " and dismissed true or false"},
                                     status=400)
        items = set(await dismissed())
        items = items | {item} if value else items - {item}
        try:
            await cs.store.set_setting(DISMISSED_KEY, json.dumps(sorted(items)))
        except sqlite3.Error as e:
            return web.json_response({"ok": False, "error": f"could not save: {e}"}, status=500)
        return web.json_response({"ok": True, "result": sorted(items)})

    async def charger_log(request):
        cp = cs.chargers.get(request.match_info["cid"])
        if cp is None:
            return web.json_response({"ok": False, "error": "unknown charger"}, status=404)
        return web.json_response({"ok": True, "result": list(cp.events)})

    def command(fn):
        async def handler(request):
            cp = cs.chargers.get(request.match_info["cid"])
            if cp is None:
                return web.json_response({"ok": False, "error": "unknown charger"}, status=404)
            body = {}
            if request.method == "POST" and request.can_read_body:
                try:
                    body = await request.json()
                except ValueError:
                    return web.json_response({"ok": False, "error": "invalid JSON"}, status=400)
                if not isinstance(body, dict):
                    return web.json_response({"ok": False, "error": "expected a JSON object"}, status=400)
            try:
                result = await fn(cp, body)
            except CommandError as e:
                return web.json_response({"ok": False, "error": str(e)}, status=502)
            except (ValueError, TypeError, KeyError) as e:
                return web.json_response({"ok": False, "error": f"bad request: {e}"}, status=400)
            return web.json_response({"ok": True, "result": result})
        return handler

    # API values are checked for type: bool("false") is True, int("1") hides a typo.
    def flag(body, name, default=None) -> bool:
        value = body.get(name, default) if default is not None else body[name]
        if not isinstance(value, bool):
            raise ValueError(f"{name} must be true or false")
        return value

    def connector(body, default=1, lowest=1) -> int | None:
        value = body.get("connector_id", default)
        if value is None and default is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int) or value < lowest:
            raise ValueError(f"connector_id must be a whole number from {lowest}")
        return value

    def number(body, name) -> float:
        value = body[name]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{name} must be a number")
        return value

    def text(body, name) -> str:
        value = body[name]
        if not isinstance(value, str):
            raise ValueError(f"{name} must be a string")
        return value

    app = web.Application(middlewares=[security_headers, auth])
    r = app.router
    r.add_get("/", index)
    for path in PUBLIC_FILES:
        r.add_get(path, public_file)
    r.add_get("/api/state", state)
    r.add_post("/api/safety/dismiss", dismiss)
    r.add_post("/api/tariff", save_tariff)
    r.add_post("/api/notify", save_notify)
    r.add_post("/api/notify/test", test_notify)
    r.add_get("/api/chargers/{cid}/log", charger_log)
    r.add_post("/api/chargers/{cid}/start", command(lambda cp, b: cp.remote_start(connector(b))))
    r.add_post("/api/chargers/{cid}/stop", command(lambda cp, b: cp.remote_stop(connector(b))))
    def optional_text(body, name) -> str | None:
        return None if body.get(name) is None else text(body, name)

    r.add_post("/api/chargers/{cid}/limit",
               command(lambda cp, b: cp.set_limit(number(b, "amps"), optional_text(b, "until"))))   # by hand: no reason
    r.add_post("/api/chargers/{cid}/clear-limit", command(lambda cp, b: cp.clear_limit()))
    r.add_post("/api/chargers/{cid}/availability",
               command(lambda cp, b: cp.set_availability(flag(b, "operative"))))
    r.add_post("/api/chargers/{cid}/reset", command(lambda cp, b: cp.reset(flag(b, "hard", False))))
    r.add_post("/api/chargers/{cid}/trigger",
               command(lambda cp, b: cp.trigger(text(b, "message"), connector(b, default=None, lowest=0))))
    r.add_post("/api/chargers/{cid}/safety-check", command(lambda cp, b: cp.check_safety()))
    r.add_get("/api/chargers/{cid}/config", command(lambda cp, b: cp.get_configuration()))
    r.add_post("/api/chargers/{cid}/config",
               command(lambda cp, b: cp.change_configuration(text(b, "key"), text(b, "value"))))
    return app


def tls_context(cfg: Config):
    """A TLS context for wss://, or None (with the reason logged) if the
    certificate can't be loaded. Chargers are small devices: the cipher list is
    kept wide (security level 1) so older TLS stacks can still connect."""
    import ssl
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    try:
        ctx.set_ciphers("DEFAULT:@SECLEVEL=1")
        ctx.load_cert_chain(cfg.tls_cert, cfg.tls_key)
    except (OSError, ssl.SSLError) as e:
        log.error("wss:// is off: could not load the certificate %s / key %s: %s",
                  cfg.tls_cert, cfg.tls_key, e)
        return None
    return ctx


async def start_ocpp(cs: "CentralSystem", cfg: Config) -> list:
    """The OCPP listeners: ws:// on OCPP_PORT and OCPP_EXTRA_PORTS, wss:// on
    OCPP_TLS_PORTS. A listener that can't start (port taken, no permission for a
    port below 1024) is logged and skipped, except the main one."""
    # Pings, but no closing for a missing pong: some chargers (the evpartner
    # e-Vision) never answer WebSocket pings, and the library's default would drop
    # them 40 s after every connect. The pings still keep the Wi-Fi link busy.
    kw = dict(select_subprotocol=cs.select_subprotocol, process_request=cs.process_request,
              ping_interval=20, ping_timeout=None)
    servers = [await serve(cs.handle_charger, cfg.ocpp_host, cfg.ocpp_port, **kw)]
    log.info("OCPP endpoint: ws://<this-host>:%d/<charger-id>", cfg.ocpp_port)
    extra = [(port, None) for port in cfg.ocpp_extra_ports if port != cfg.ocpp_port]
    ctx = tls_context(cfg) if cfg.ocpp_tls_ports else None
    if ctx is not None:
        extra += [(port, ctx) for port in cfg.ocpp_tls_ports]
    for port, ssl_ctx in extra:
        scheme = "wss" if ssl_ctx else "ws"
        try:
            servers.append(await serve(cs.handle_charger, cfg.ocpp_host, port, ssl=ssl_ctx, **kw))
        except OSError as e:
            log.error("could not listen for %s:// on port %d: %s", scheme, port, e)
            continue
        log.info("OCPP endpoint: %s://<this-host>:%d/<charger-id>", scheme, port)
    return servers


async def main() -> None:
    logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        cfg = Config.from_env()
    except ConfigError as e:
        for err in e.errors:
            log.critical("bad setting: %s", err)
        log.critical("fix /etc/ocpp-server.env (or the environment) and restart")
        sys.exit(EX_CONFIG)
    logging.getLogger().setLevel(os.environ.get("LOG_LEVEL", "INFO").strip().upper() or "INFO")
    if not cfg.ui_password:
        cfg.ui_password, pw_file, created = ensure_ui_password(cfg.db_path)
        log.warning("UI_PASSWORD not set; %s the web UI password in %s (user %s)",
                    "generated and saved" if created else "using", pw_file, cfg.ui_user)
        if sys.stderr.isatty():   # a terminal, not the journal: fine to show it
            print(f"Web UI login: {cfg.ui_user} / {cfg.ui_password}", file=sys.stderr)
    store = AsyncStore(Store(cfg.db_path))
    cs = CentralSystem(cfg, store)
    if not cfg.charger_password:
        log.warning("OCPP_CHARGER_PASSWORD not set: any device on the network can connect as a charger")

    ocpp_servers = await start_ocpp(cs, cfg)
    runner = web.AppRunner(build_web_app(cs), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, cfg.web_host, cfg.web_port).start()
    log.info("Web UI:        http://<this-host>:%d/", cfg.web_port)
    if cfg.limit_lease_minutes > 0:
        log.info("Failsafe: limits expire on the charger %d min after this server stops renewing them",
                 cfg.limit_lease_minutes)
    else:
        log.warning("LIMIT_LEASE_MINUTES=0: a limit or pause stays on the charger if the Pi dies")

    await cs.load_notify()
    spawn(cs.health_loop())
    sd_notify("READY=1")

    async def watchdog_loop():
        # systemd restarts us if these stop (e.g. the event loop hangs).
        while True:
            sd_notify("WATCHDOG=1")
            await asyncio.sleep(10)
    if os.environ.get("WATCHDOG_USEC"):
        spawn(watchdog_loop())

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, AttributeError):  # Windows
            pass
    try:
        await stop.wait()
    finally:
        for server in ocpp_servers:
            server.close()
        for server in ocpp_servers:
            await server.wait_closed()
        await runner.cleanup()
        store.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
