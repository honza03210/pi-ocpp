"""OCPP 1.6J central system with a small web UI, made to run on a Raspberry Pi.

One process runs both:
  * the OCPP WebSocket server your charger connects to   ws://<pi>:9000/<charger-id>
  * the web UI + JSON API you control it from            http://<pi>:8080/

All settings come from environment variables (see deploy/ocpp-server.env.example).
"""
from __future__ import annotations

import asyncio
import dataclasses
import base64
import binascii
import gzip
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import signal
import math
import socket
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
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
import widget as widget_mod
import csv
import io
from accounts import Logins, check_name, check_password, hash_password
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
DISPLAY_KEY = "display"     # settings entered in the web page: battery, morning hour, car name
UPTIME_CACHE_S = 60.0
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
    charger_heartbeat: int = 30         # set in the charger's HeartbeatInterval key (0 = leave it)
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
            charger_heartbeat=number("CHARGER_HEARTBEAT", 30, low=0, high=3600),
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


# POSTs not written to the activity log: tests that change nothing.
UNLOGGED = {"/api/notify/test"}


class LoginGuard:
    """Locks out an address after too many wrong passwords, so the login can't be guessed
    by trying passwords forever (e.g. through a Cloudflare tunnel). Only different wrong
    passwords count: the page polls every 3 s, and a tab with an old saved password sends
    the same wrong one again and again. That isn't guessing, and mustn't lock it out."""
    TRIES = 10              # different wrong passwords allowed per address...
    WINDOW_S = 15 * 60      # ...within this time
    LOCK_S = 15 * 60        # then the address is locked out this long
    MAX_ADDRESSES = 10_000  # memory bound: oldest forgotten first

    def __init__(self):
        self.fails: dict[str, dict[str, float]] = {}   # address -> {attempt digest: when}
        self.locked: dict[str, float] = {}

    def locked_for(self, ip: str, now: float | None = None) -> float:
        """Seconds left of a lockout, 0 if none."""
        now = time.monotonic() if now is None else now
        until = self.locked.get(ip, 0.0)
        if until <= now:
            self.locked.pop(ip, None)
            return 0.0
        return until - now

    def failed(self, ip: str, attempt: str = "", now: float | None = None) -> bool:
        """Count a wrong password (attempt: a digest of the name and password); True if
        this one locks the address out."""
        now = time.monotonic() if now is None else now
        tries = {a: t for a, t in self.fails.pop(ip, {}).items() if now - t < self.WINDOW_S}
        tries.setdefault(attempt or f"#{len(tries)}", now)   # the same one again isn't another try
        if len(tries) >= self.TRIES:
            self.locked[ip] = now + self.LOCK_S
            return True
        self.fails[ip] = tries                        # re-inserted: most recent last
        while len(self.fails) > self.MAX_ADDRESSES:
            self.fails.pop(next(iter(self.fails)))
        while len(self.locked) > self.MAX_ADDRESSES:
            self.locked.pop(next(iter(self.locked)))
        return False

    def succeeded(self, ip: str) -> None:
        self.fails.pop(ip, None)


LOOPBACK = {"127.0.0.1", "::1", "::ffff:127.0.0.1"}


def client_ip(request) -> str:
    """The visitor's address. Behind a Cloudflare tunnel every request comes from
    cloudflared on this machine; then the visitor's address is in CF-Connecting-IP.
    That header is believed only from this machine: anyone else could make it up."""
    peer = request.remote or ""
    if peer in LOOPBACK:
        forwarded = request.headers.get("CF-Connecting-IP", "").strip()
        if forwarded and len(forwarded) <= 45:
            return forwarded
    return peer
HOST_NAME = re.compile(r"^(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9.-]{1,253})$")   # a Host header's name, for a redirect


def parse_iso(ts) -> datetime | None:
    try:
        return datetime.fromisoformat(ts) if ts else None
    except ValueError:
        return None


def session_stats(rows: list[dict], now: datetime) -> dict:
    """Energy, cost and sessions per month (the last 24) and per day (the last 31),
    in the Pi's local time, by when each session started."""
    months: dict[str, dict] = {}
    days: dict[str, dict] = {}
    today = now.astimezone().date()
    first_day = today - timedelta(days=30)
    for r in rows:
        start = parse_iso(r["start_ts"])
        if start is None or r["energy_wh"] is None:
            continue
        local = start.astimezone()
        for key, table in ((local.strftime("%Y-%m"), months),
                           (local.date().isoformat() if local.date() >= first_day else None, days)):
            if key is None:
                continue
            m = table.setdefault(key, {"sessions": 0, "wh": 0.0, "wh_low": 0.0, "wh_high": 0.0, "cost": 0.0,
                                       "currency": None, "priced": 0})
            m["sessions"] += 1
            m["wh"] += r["energy_wh"]
            m["wh_low"] += r["energy_low_wh"] or 0
            m["wh_high"] += r["energy_high_wh"] or 0
            if r["cost"] is not None:
                m["cost"] += r["cost"]
                m["priced"] += 1
                m["currency"] = m["currency"] or r["currency"]
    month_list = [{"month": k, **v} for k, v in sorted(months.items())][-24:]
    day_list = [{"day": (first_day + timedelta(days=i)).isoformat(),
                 **days.get((first_day + timedelta(days=i)).isoformat(), {"sessions": 0, "wh": 0.0})}
                for i in range(31)]
    return {"months": month_list, "days": day_list}


def uptime_summary(events: list[tuple[str, str]], since: datetime, now: datetime) -> dict | None:
    """Share of time online and the number of drops between since and now, from
    (ts, "up"/"down") events; the first one may be from before `since`."""
    if not events:
        return None
    online, last_t, up, drops = 0.0, None, False, 0
    for ts, event in events:
        t = max(datetime.fromisoformat(ts), since)
        if up and last_t is not None:
            online += (t - last_t).total_seconds()
        if event == "down" and up and t > since:
            drops += 1
        up, last_t = event == "up", t
    if up and last_t is not None:
        online += (now - last_t).total_seconds()
    first = max(datetime.fromisoformat(events[0][0]), since)
    span = (now - first).total_seconds()
    return {"online_pct": round(100 * online / span, 1) if span > 0 else 100.0, "drops": drops,
            "since": first.isoformat(timespec="seconds")}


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
        self.logins = Logins()
        self.display: dict | None = None        # see get_display
        self._uptime: dict[str, tuple[float, dict]] = {}   # charger id -> (computed at, summary)

    # -- settings entered in the web page ------------------------------------------
    async def get_display(self) -> dict:
        """Battery size, morning hour and car name: what was saved in the web page,
        else BATTERY_KWH / MORNING_HOUR from the environment."""
        if self.display is None:
            saved = {}
            try:
                raw = await self.store.get_setting(DISPLAY_KEY)
                saved = json.loads(raw) if raw else {}
            except (sqlite3.Error, ValueError, TypeError) as e:
                log.error("could not read the display settings: %s", e)
            if not isinstance(saved, dict):
                saved = {}
            self.display = {"battery_kwh": saved.get("battery_kwh", self.cfg.battery_kwh or None),
                            "morning_hour": saved.get("morning_hour", self.cfg.morning_hour),
                            "car_name": saved.get("car_name") or ""}
        return self.display

    @staticmethod
    def check_display(body) -> dict:
        if not isinstance(body, dict):
            raise ValueError("expected a JSON object")
        cap, hour, name = body.get("battery_kwh"), body.get("morning_hour"), body.get("car_name") or ""
        if cap is not None and (isinstance(cap, bool) or not isinstance(cap, (int, float)) or not 1 <= cap <= 300):
            raise ValueError("battery_kwh must be 1-300, or empty")
        if isinstance(hour, bool) or not isinstance(hour, int) or not 0 <= hour <= 23:
            raise ValueError("morning_hour must be a whole hour, 0-23")
        if not isinstance(name, str) or len(name) > 40:
            raise ValueError("car_name must be text of at most 40 characters")
        return {"battery_kwh": float(cap) if cap is not None else None, "morning_hour": hour, "car_name": name.strip()}

    async def set_display(self, d: dict) -> None:
        await self.store.set_setting(DISPLAY_KEY, json.dumps(d))
        self.display = d

    # -- who did what, and the charger's connection history -------------------------
    async def record(self, user: str | None, charger_id: str | None, action: str, detail: str | None = None) -> None:
        try:
            await self.store.add_activity(utcnow(), user, charger_id, action, detail)
        except sqlite3.Error as e:
            log.error("could not record activity: %s", e)

    async def connection_event(self, cid: str, event: str) -> None:
        try:
            await self.store.add_connection(cid, utcnow(), event)
        except sqlite3.Error as e:
            log.error("could not record a connection event: %s", e)
        self._uptime.pop(cid, None)

    async def uptime(self, cid: str, hours: float = 24) -> dict | None:
        """{"online_pct", "drops", "hours"} over the last `hours`: from the
        connection history; None when there's none yet."""
        hit = self._uptime.get(cid)
        if hours == 24 and hit and time.monotonic() - hit[0] < UPTIME_CACHE_S:
            return hit[1]
        now = datetime.now(timezone.utc)
        since = now - timedelta(hours=hours)
        try:
            events = await self.store.connections(cid, since.isoformat(timespec="seconds"))
        except sqlite3.Error as e:
            log.error("could not read the connection history: %s", e)
            return None
        summary = uptime_summary(events, since, now)
        if hours == 24:
            self._uptime[cid] = (time.monotonic(), summary)
        return summary

    async def upkeep_loop(self) -> None:
        """Once a day: drop old samples, connection events and activity."""
        while True:
            try:
                await self.store.prune(datetime.now(timezone.utc))
            except sqlite3.Error as e:
                log.error("could not prune old history: %s", e)
            await asyncio.sleep(24 * 3600)

    def car_plugged(self) -> bool | None:
        """Is a car plugged in? None when no charger can tell (offline, faulted)."""
        known = False
        for cp in self.chargers.values():
            if not cp.online:
                continue
            if cp.transactions:
                return True
            for cid in cp.connector_ids():
                status = cp.connectors.get(cid, {}).get("status")
                if status in ("Preparing", "Charging", "SuspendedEV", "SuspendedEVSE", "Finishing"):
                    return True
                if status == "Available":
                    known = True
        return False if known else None

    def plug_text(self) -> dict:
        """The values for the "plug the car in" message."""
        lang = self.notifier.lang
        names = [cp.id for cp in self.chargers.values() if cp.online]
        low = ""
        period = self.tariff.now() if self._tariff_loaded else None
        if period:
            key = "plug_low_now" if period["cheap"] else "plug_low"
            low = notify_mod.TEXT[lang][key].format(time=notify_mod.clock(period["until"]))
        return {"cid": f" {names[0]}" if len(self.chargers) > 1 and names else "", "low": low}

    async def reminder_loop(self) -> None:
        """Remind to plug the car in at the times set in Notifications (Pi's local time)."""
        sent: set[datetime] = set()
        while True:
            try:
                await self.remind(datetime.now(), sent)
            except Exception as e:      # never let a reminder stop the loop
                log.warning("plug-in reminder: %s", e)
            await asyncio.sleep(20)

    async def remind(self, now: datetime, sent: set) -> bool:
        """Send a reminder that's due now (local naive time). True if one was sent."""
        r = self.notifier.settings.reminder
        if not self.notifier.wants("plug"):
            return False
        due = None
        for evening in (now.date() - timedelta(days=1), now.date()):
            for at in r.times(evening):
                if at <= now < at + timedelta(seconds=notify_mod.REMINDER_LATE_S) and at not in sent:
                    due = (evening, at)
        if due is None:
            return False
        evening, at = due
        sent.add(at)
        for old in [x for x in sent if x < now - timedelta(days=2)]:
            sent.discard(old)
        if r.snoozed(evening) or self.car_plugged() is not False:
            return False
        await self.get_tariff()
        await self.notifier.event("plug", **self.plug_text())
        return True

    async def snooze_reminders(self, days: int) -> NotifySettings:
        """No reminders for `days` evenings, starting tonight (0: remind again)."""
        n = self.notifier.settings
        until = (datetime.now().date() + timedelta(days=days)).isoformat() if days else ""
        new = dataclasses.replace(n, reminder=dataclasses.replace(n.reminder, snooze_until=until))
        await self.set_notify(new)
        return new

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

    async def forget_charger(self, cid: str) -> None:
        """Remove an offline charger: off the page and the health check, its settings
        deleted. If it connects again it starts fresh."""
        self.chargers.pop(cid, None)
        for key in [k for k in self._faults if k[0] == cid]:
            del self._faults[key]
        await self.store.forget_charger(cid, datetime.now(timezone.utc).isoformat())
        log.info("charger %s removed", cid)

    async def _watch_offline(self, cp: Charger) -> None:
        """Report a charger that stays away; when it comes back, handle_charger says so."""
        left = (cp.offline_at + timedelta(seconds=notify_mod.OFFLINE_AFTER_S) - datetime.now(timezone.utc)).total_seconds()
        await asyncio.sleep(max(0.0, left))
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
        # A browser at http://charge.local/ (port 80, also an OCPP port) or any other
        # OCPP port: not a WebSocket, so send it to the web page on the same host name.
        if "websocket" not in request.headers.get("Upgrade", "").lower():
            host = request.headers.get("Host", "")
            name = host.split("]")[0] + "]" if host.startswith("[") else host.rsplit(":", 1)[0]
            if not HOST_NAME.match(name):
                return connection.respond(HTTPStatus.BAD_REQUEST, "Bad Request\n")
            url = f"http://{name}:{self.cfg.web_port}/"
            response = connection.respond(HTTPStatus.FOUND, f"The web page is at {url}\n")
            response.headers["Location"] = url
            return response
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
            cp._user_stopped, cp._stale_tx, cp._plugged = old._user_stopped, old._stale_tx, old._plugged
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
        spawn(self.connection_event(cid, "up"))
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
            # Gone since it was last heard from: a dead link is noticed only after a silence.
            cp.offline_at = min(parse_iso(cp.last_seen) or datetime.now(timezone.utc), datetime.now(timezone.utc))
            log.info("charger %s disconnected", cid)
            spawn(self.connection_event(cid, "down"))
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
    # the iOS widget script, to open on the phone and copy into Scriptable
    "/widget/scriptable.js": ("widget-scriptable.js", "text/plain; charset=utf-8"),
}


# After a login the browser gets a signed cookie, so the page (and a home-screen app,
# which forgets the login when it closes) doesn't ask again. It names the account and
# carries a fingerprint of its password: a changed password or a removed account ends it.
LOGIN_COOKIE = "charger_login"
LOGIN_COOKIE_DAYS = 400         # the most browsers keep a cookie
LOGIN_COOKIE_RENEW_DAYS = 30    # older than this: sent again with a fresh date
COOKIE_SECRET_KEY = "login_cookie_secret"


class LoginCookies:
    def __init__(self, cs: CentralSystem):
        self.cs = cs
        self._secret: bytes | None = None

    async def secret(self) -> bytes:
        if self._secret is None:
            saved = await self.cs.store.get_setting(COOKIE_SECRET_KEY)
            if not saved:
                saved = secrets.token_hex(32)
                await self.cs.store.set_setting(COOKIE_SECRET_KEY, saved)
            self._secret = bytes.fromhex(saved)
        return self._secret

    async def fingerprint(self, name: str) -> str | None:
        """Changes with the account's password; None if there's no such account."""
        cfg = self.cs.cfg
        if name == cfg.ui_user:
            material = cfg.ui_password.encode()
        else:
            row = await self.cs.store.get_user(name)
            if row is None:
                return None
            material = bytes(row["hash"])
        return hmac.new(await self.secret(), b"fp\0" + material, hashlib.sha256).hexdigest()[:16]

    async def _mac(self, name: str, issued: int, fp: str) -> str:
        return hmac.new(await self.secret(), f"{name}\0{issued}\0{fp}".encode(), hashlib.sha256).hexdigest()

    async def make(self, name: str) -> str | None:
        fp = await self.fingerprint(name)
        if fp is None:
            return None
        issued = int(time.time())
        return f"{base64.urlsafe_b64encode(name.encode()).decode()}.{issued}.{fp}.{await self._mac(name, issued, fp)}"

    async def check(self, value: str | None) -> tuple[str, int] | None:
        """(account, issued) for a valid cookie, else None."""
        try:
            b64, issued, fp, mac = (value or "").split(".")
            name, issued = base64.urlsafe_b64decode(b64.encode()).decode(), int(issued)
        except (ValueError, UnicodeDecodeError):
            return None
        if not hmac.compare_digest(mac, await self._mac(name, issued, fp)):
            return None
        if not 0 <= time.time() - issued < LOGIN_COOKIE_DAYS * 86400:
            return None
        if not hmac.compare_digest(fp, await self.fingerprint(name) or ""):
            return None                     # password changed or account removed
        return name, issued


def build_web_app(cs: CentralSystem) -> web.Application:
    cfg = cs.cfg
    cookies = LoginCookies(cs)

    @web.middleware
    async def security_headers(request, handler):
        try:
            response = await handler(request)
        except web.HTTPException as e:   # 404 and the like
            e.headers.update(SECURITY_HEADERS)
            raise
        response.headers.update(SECURITY_HEADERS)
        return response

    guard = LoginGuard()

    @web.middleware
    async def auth(request, handler):
        # The icons and the app manifest carry nothing private, and a phone fetches
        # them without the login when the page is added to the home screen.
        if request.method == "GET" and (request.path in PUBLIC_FILES or request.path in ("/api/widget", "/api/widget/android")):
            return await handler(request)
        ip = client_ip(request)
        wait = guard.locked_for(ip)
        if wait:
            minutes = max(1, round(wait / 60))
            return web.Response(status=429, headers={"Retry-After": str(int(wait) + 1)},
                                text=f"Too many wrong passwords. Try again in {minutes} min.\n"
                                     f"Příliš mnoho špatných hesel. Zkuste to znovu za {minutes} min.\n")
        creds = parse_basic(request.headers.get("Authorization"))
        remembered = None
        if LOGIN_COOKIE in request.cookies:
            try:
                remembered = await cookies.check(request.cookies[LOGIN_COOKIE])
            except sqlite3.Error as e:
                log.error("could not check the login cookie: %s", e)
        if creds is not None:                           # a password sent wins over the cookie
            user = await login(creds)
            if remembered and remembered[0] != user:
                remembered = None
        else:
            user = remembered[0] if remembered else None
        if user is None:
            if creds is not None:                       # no login at all is the browser asking first
                # Only a digest is kept, never the password tried.
                attempt = hashlib.sha256(f"{creds[0]}\0{creds[1]}".encode()).hexdigest()[:16]
                if guard.failed(ip, attempt):
                    log.warning("locked out %s for %d min after %d wrong passwords (last as %r)",
                                ip, LoginGuard.LOCK_S // 60, LoginGuard.TRIES, creds[0][:40])
                    await cs.record(None, None, "login-locked", json.dumps({"ip": ip, "user": creds[0][:40]}))
                await asyncio.sleep(0.5)                # slows guessing; an honest typo doesn't notice
            return web.Response(status=401, text="Login required\n",
                                headers={"WWW-Authenticate": 'Basic realm="Charger control"'})
        guard.succeeded(ip)
        # Cross-site forms can't send JSON without a CORS preflight, which we never allow.
        if request.method == "POST" and request.content_type != "application/json":
            return web.json_response({"ok": False, "error": "POST must be application/json"}, status=415)
        request["user"] = user
        response = await handler(request)
        if remembered is None or time.time() - remembered[1] > LOGIN_COOKIE_RENEW_DAYS * 86400:
            try:
                value = await cookies.make(user)
            except sqlite3.Error as e:
                log.error("could not make a login cookie: %s", e)
                value = None
            if value and not response.prepared:
                response.set_cookie(LOGIN_COOKIE, value, max_age=LOGIN_COOKIE_DAYS * 86400, path="/",
                                    httponly=True, samesite="Lax", secure=request.secure or None)
        if request.method == "POST" and response.status < 400 and request.path not in UNLOGGED \
                and not request.path.endswith("/config/probe"):         # read-only: not a change
            await log_activity(request, user)
        return response

    async def login(creds) -> str | None:
        """The account name, or None. The one from the environment, or one made in the page."""
        if creds is None:
            return None
        name, password = creds
        if same(name, cfg.ui_user) & same(password, cfg.ui_password):
            return cfg.ui_user
        if not name or name == cfg.ui_user:
            return None
        if cs.logins.cached(name, password):
            return name
        try:
            row = await cs.store.get_user(name)
        except sqlite3.Error as e:
            log.error("could not read the accounts: %s", e)
            return None
        if not cs.logins.matches(row, password):
            return None
        cs.logins.remember(name, password)
        return name

    async def log_activity(request, user: str) -> None:
        """Who changed what: the API path and what was sent (no passwords)."""
        try:
            body = await request.json()      # read by the handler already: aiohttp keeps it
        except ValueError:
            body = {}
        if isinstance(body, dict):
            body = {k: ("…" if "password" in k else v) for k, v in body.items()}
        detail = json.dumps(body, ensure_ascii=False)[:300] if body else None
        cid = request.match_info.get("cid")
        action = request.path.removeprefix("/api/")
        if cid:
            action = action.removeprefix(f"chargers/{cid}/")
        await cs.record(user, cid, action, detail)

    page_gz: dict = {}                    # mtime -> gzipped page: about 200 kB becomes about 45 kB over Wi-Fi

    async def index(request):
        path = STATIC / "index.html"
        if "gzip" not in request.headers.get("Accept-Encoding", ""):
            return web.FileResponse(path, headers={"Cache-Control": "no-cache"})
        mtime = path.stat().st_mtime
        if mtime not in page_gz:
            page_gz.clear()
            page_gz[mtime] = gzip.compress(path.read_bytes(), 6)
        body = page_gz[mtime]
        etag = f'"{hashlib.sha1(body).hexdigest()[:16]}"'
        if request.headers.get("If-None-Match") == etag:
            return web.Response(status=304, headers={"ETag": etag})
        return web.Response(body=body, content_type="text/html", charset="utf-8",
                            headers={"Content-Encoding": "gzip", "Cache-Control": "no-cache", "ETag": etag, "Vary": "Accept-Encoding"})

    async def widget(request):
        """For phone home-screen widgets, without the login: the charger's state and live
        values only (see widget.py). ?lang=cs|en, ?charger=<id> with more than one."""
        chargers = sorted(cs.chargers.values(), key=lambda c: c.id)
        want = request.query.get("charger")
        c = next((x for x in chargers if x.id == want), None) if want else (chargers[0] if chargers else None)
        headers = {"Cache-Control": "no-store", "Access-Control-Allow-Origin": "*"}
        lang = request.query.get("lang", cfg.notify_lang)
        if c is None and request.path.endswith("/android") and not want:
            # Just after the Pi starts, before the charger is back: a layout, not an error.
            text = "Nabíječka se připojuje…" if lang == "cs" else "The charger is connecting…"
            return web.json_response({"update_interval_sec": 15, "rows": [{"cols": [
                {"text": text, "weight": "12", "color": widget_mod.MUTED_HEX, "icon": "schedule"}]}]}, headers=headers)
        if c is None:
            return web.json_response({"ok": False, "error": "no such charger" if want else "no charger yet"},
                                     status=404, headers=headers)
        lang = lang if lang in ("cs", "en") else "cs"
        w = widget_mod.widget_state(c.to_dict(), await cs.get_display(), lang)
        if request.path.endswith("/android"):
            # The page's address as the phone sees it (behind the tunnel: https, its host name).
            proto = "https" if "https" in request.headers.get("CF-Visitor", "") else \
                request.headers.get("X-Forwarded-Proto", request.scheme)
            host = request.headers.get("Host", "")
            page = f"{proto}://{host}/" if HOST_NAME.match(host.rsplit(":", 1)[0] if not host.startswith("[") else host.split("]")[0] + "]") else "/"
            return web.json_response(widget_mod.data_widget(w, page, lang), headers=headers)
        return web.json_response(w, headers=headers)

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
        if request.query.get("watch") == "1":       # the page is on screen: live readings
            for c in cs.chargers.values():
                c.watch()
        try:
            sessions = await cs.store.recent_sessions(20)
        except sqlite3.Error as e:   # the live view still works without the history
            log.error("could not read the session history: %s", e)
            sessions = []
        return web.json_response({
            "chargers": [c.to_dict() for c in sorted(cs.chargers.values(), key=lambda c: c.id)],
            "sessions": sessions,
            "limits": {"min_amps": cfg.min_amps, "max_amps": cfg.max_amps},
            "display": await cs.get_display(),
            "me": request.get("user"),
            "me_main": request.get("user") == cfg.ui_user,       # who set up the Pi: the security tips are theirs
            "uptime": {c: await cs.uptime(c) for c in sorted(cs.chargers)},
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

    async def snooze_notify(request):
        try:
            days = (await request.json()).get("days")
            if isinstance(days, bool) or days not in range(0, 31):
                raise ValueError
        except (ValueError, AttributeError):
            return web.json_response({"ok": False, "error": "bad request: days must be 0-30"}, status=400)
        try:
            n = await cs.snooze_reminders(days)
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
                # The charger said no: not a gateway error, which a tunnel in front (Cloudflare)
                # may replace with its own page, hiding what the charger answered.
                refused = str(e).startswith("charger answered ")
                return web.json_response({"ok": False, "error": str(e)}, status=409 if refused else 502)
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

    def ok(result=None):
        return web.json_response({"ok": True, "result": result})

    def bad(message, status=400):
        return web.json_response({"ok": False, "error": message}, status=status)

    async def body_of(request) -> dict:
        try:
            body = await request.json()
        except ValueError:
            raise ValueError("invalid JSON")
        if not isinstance(body, dict):
            raise ValueError("expected a JSON object")
        return body

    # -- settings shown in the page ----------------------------------------------
    async def save_display(request):
        try:
            d = cs.check_display(await body_of(request))
        except ValueError as e:
            return bad(f"bad request: {e}")
        try:
            await cs.set_display(d)
        except sqlite3.Error as e:
            return bad(f"could not save: {e}", 500)
        return ok(d)

    # -- accounts ----------------------------------------------------------------------
    async def accounts(request):
        try:
            users = await cs.store.users()
        except sqlite3.Error as e:
            return bad(f"could not read the accounts: {e}", 500)
        return ok({"me": request["user"], "main": cfg.ui_user, "accounts": users})

    async def save_account(request):
        """Make an account, or give one a new password."""
        try:
            body = await body_of(request)
            name, password = check_name(body.get("name")), check_password(body.get("password"))
        except ValueError as e:
            return bad(f"bad request: {e}")
        if name == cfg.ui_user:
            return bad("bad request: that is the main account; change its password in /etc/ocpp-server.env")
        salt, digest, rounds = hash_password(password)
        try:
            await cs.store.set_user(name, salt, digest, rounds, utcnow())
        except sqlite3.Error as e:
            return bad(f"could not save: {e}", 500)
        cs.logins.forget(name)
        return ok(name)

    async def delete_charger(request):
        if request["user"] != cfg.ui_user:
            return bad("only the main account can remove a charger", 403)
        cid = request.match_info["cid"]
        cp = cs.chargers.get(cid)
        if cp is None:
            return bad("unknown charger", 404)
        if cp.online:
            return bad("the charger is connected and would come back at once: remove it while it's offline", 409)
        try:
            await cs.forget_charger(cid)
        except sqlite3.Error as e:
            return bad(f"could not save: {e}", 500)
        return ok(cid)

    async def delete_account(request):
        try:
            name = check_name((await body_of(request)).get("name"))
        except ValueError as e:
            return bad(f"bad request: {e}")
        try:
            found = await cs.store.delete_user(name)
        except sqlite3.Error as e:
            return bad(f"could not save: {e}", 500)
        cs.logins.forget(name)
        return ok(name) if found else bad("no such account", 404)

    # -- history: a session's samples, statistics, export, activity, backup -------
    async def session_detail(request):
        try:
            tx_id = int(request.match_info["tx"])
            row = await cs.store.get_session(tx_id)
            samples = await cs.store.samples(tx_id) if row else []
        except ValueError:
            return bad("bad request: not a session number")
        except sqlite3.Error as e:
            return bad(f"could not read: {e}", 500)
        if row is None:
            return bad("no such session", 404)
        energy = row["meter_stop"] - row["meter_start"] if row["meter_stop"] is not None else None
        row["energy_wh"] = energy if energy is not None and energy >= 0 else None
        return ok({"session": row, "samples": samples})

    async def stats(request):
        try:
            rows = await cs.store.all_sessions()
        except sqlite3.Error as e:
            return bad(f"could not read: {e}", 500)
        return ok(session_stats(rows, datetime.now(timezone.utc)))

    async def sessions_csv(request):
        try:
            rows = await cs.store.all_sessions()
        except sqlite3.Error as e:
            return bad(f"could not read: {e}", 500)
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow(["session", "charger", "connector", "tag", "start (local)", "end (local)", "minutes",
                    "energy kWh", "low rate kWh", "high rate kWh", "cost", "currency", "result"])
        local = lambda ts: datetime.fromisoformat(ts).astimezone().strftime("%Y-%m-%d %H:%M") if ts else ""
        for r in rows:
            start, stop = parse_iso(r["start_ts"]), parse_iso(r["stop_ts"])
            minutes = round((stop - start).total_seconds() / 60) if start and stop else ""
            kwh = lambda wh: f"{wh / 1000:.3f}" if wh is not None else ""
            w.writerow([r["id"], r["charger_id"], r["connector_id"], r["id_tag"] or "", local(r["start_ts"]),
                        local(r["stop_ts"]), minutes, kwh(r["energy_wh"]), kwh(r["energy_low_wh"]),
                        kwh(r["energy_high_wh"]), "" if r["cost"] is None else f"{r['cost']:.2f}",
                        r["currency"] or "", r["stop_reason"] or ""])
        name = datetime.now().strftime("charging-%Y-%m-%d.csv")
        return web.Response(body=("\ufeff" + out.getvalue()).encode(), content_type="text/csv", charset="utf-8",
                            headers={"Content-Disposition": f'attachment; filename="{name}"'})

    async def activity(request):
        try:
            return ok(await cs.store.activity(200))
        except sqlite3.Error as e:
            return bad(f"could not read: {e}", 500)

    async def connections(request):
        cid = request.match_info["cid"]
        now = datetime.now(timezone.utc)
        since = now - timedelta(days=7)
        try:
            events = await cs.store.connections(cid, since.isoformat(timespec="seconds"))
        except sqlite3.Error as e:
            return bad(f"could not read: {e}", 500)
        return ok({"events": events, "day": await cs.uptime(cid, 24), "week": uptime_summary(events, since, now)})

    async def backup(request):
        try:
            data = await cs.store.backup()
        except sqlite3.Error as e:
            return bad(f"could not copy the database: {e}", 500)
        await cs.record(request["user"], None, "backup", None)
        name = datetime.now().strftime("charger-backup-%Y-%m-%d.db")
        return web.Response(body=data, content_type="application/vnd.sqlite3",
                            headers={"Content-Disposition": f'attachment; filename="{name}"'})

    app = web.Application(middlewares=[security_headers, auth])
    r = app.router
    r.add_get("/", index)
    for path in PUBLIC_FILES:
        r.add_get(path, public_file)
    r.add_get("/api/state", state)
    r.add_get("/api/widget", widget)
    r.add_get("/api/widget/android", widget)     # the layout for Data Widget (Android)
    r.add_post("/api/safety/dismiss", dismiss)
    r.add_post("/api/display", save_display)
    r.add_get("/api/accounts", accounts)
    r.add_post("/api/accounts", save_account)
    r.add_post("/api/accounts/delete", delete_account)
    r.add_get("/api/sessions/{tx}", session_detail)
    r.add_get("/api/stats", stats)
    r.add_get("/api/sessions.csv", sessions_csv)
    r.add_get("/api/activity", activity)
    r.add_get("/api/backup", backup)
    r.add_get("/api/chargers/{cid}/connections", connections)
    r.add_post("/api/chargers/{cid}/delete", delete_charger)
    r.add_post("/api/tariff", save_tariff)
    r.add_post("/api/notify", save_notify)
    r.add_post("/api/notify/test", test_notify)
    r.add_post("/api/notify/snooze", snooze_notify)
    r.add_get("/api/chargers/{cid}/log", charger_log)
    r.add_post("/api/chargers/{cid}/start", command(lambda cp, b: cp.remote_start(connector(b))))
    r.add_post("/api/chargers/{cid}/stop", command(lambda cp, b: cp.remote_stop(connector(b))))
    def optional_text(body, name) -> str | None:
        return None if body.get(name) is None else text(body, name)

    r.add_post("/api/chargers/{cid}/limit",
               command(lambda cp, b: cp.set_limit(number(b, "amps"), optional_text(b, "until"))))   # by hand: no reason
    r.add_post("/api/chargers/{cid}/clear-limit", command(lambda cp, b: cp.clear_limit()))
    r.add_post("/api/chargers/{cid}/goal",
               command(lambda cp, b: cp.set_goal(number(b, "add_wh"), optional_text(b, "by"), b.get("meta"))))
    r.add_post("/api/chargers/{cid}/goal/clear", command(lambda cp, b: cp.clear_goal()))
    r.add_post("/api/chargers/{cid}/availability",
               command(lambda cp, b: cp.set_availability(flag(b, "operative"))))
    r.add_post("/api/chargers/{cid}/reset", command(lambda cp, b: cp.reset(flag(b, "hard", False))))
    r.add_post("/api/chargers/{cid}/trigger",
               command(lambda cp, b: cp.trigger(text(b, "message"), connector(b, default=None, lowest=0))))
    r.add_post("/api/chargers/{cid}/safety-check", command(lambda cp, b: cp.check_safety()))
    r.add_get("/api/chargers/{cid}/config", command(lambda cp, b: cp.get_configuration()))
    r.add_post("/api/chargers/{cid}/config/probe", command(lambda cp, b: cp.probe_configuration(b["keys"])))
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
    spawn(cs.upkeep_loop())
    spawn(cs.reminder_loop())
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
