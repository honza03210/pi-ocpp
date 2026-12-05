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
import logging
import os
import secrets
import signal
import socket
import time
from dataclasses import dataclass, field
from http import HTTPStatus
from pathlib import Path
from urllib.parse import unquote

import aiohttp
from aiohttp import web
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

from chargepoint import Charger, CommandError, clock_synced, spawn, utcnow
from store import Store

log = logging.getLogger("ocpp-server")
STATIC = Path(__file__).parent / "static"


def _env_set(name: str) -> set[str]:
    return {v.strip() for v in os.environ.get(name, "").split(",") if v.strip()}


@dataclass
class Config:
    ocpp_host: str = "0.0.0.0"
    ocpp_port: int = 9000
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
    reapply_limit: bool = True
    limit_lease_minutes: int = 60       # 0 = limits never expire (not fail-safe)
    require_clock_sync: bool = True     # hold limits back until NTP has set the clock
    healthcheck_url: str = ""           # e.g. https://hc-ping.com/<uuid>
    healthcheck_interval: int = 60
    healthcheck_grace: int = 300        # charger may be offline this long before we report failure

    @classmethod
    def from_env(cls) -> "Config":
        e = os.environ.get
        return cls(
            ocpp_host=e("OCPP_HOST", "0.0.0.0"),
            ocpp_port=int(e("OCPP_PORT", "9000")),
            web_host=e("WEB_HOST", "0.0.0.0"),
            web_port=int(e("WEB_PORT", "8080")),
            ui_user=e("UI_USER", "admin"),
            ui_password=e("UI_PASSWORD", ""),
            charger_password=e("OCPP_CHARGER_PASSWORD", ""),
            db_path=e("DB_PATH", "ocpp.db"),
            allowed_chargers=_env_set("ALLOWED_CHARGERS"),
            allowed_tags=_env_set("ALLOWED_TAGS"),
            remote_id_tag=e("REMOTE_ID_TAG", "webui"),
            min_amps=float(e("MIN_AMPS", "6")),
            max_amps=float(e("MAX_AMPS", "16")),
            heartbeat_interval=int(e("HEARTBEAT_INTERVAL", "60")),
            response_timeout=int(e("RESPONSE_TIMEOUT", "30")),
            profile_kind=e("PROFILE_KIND", "Relative"),
            reapply_limit=e("REAPPLY_LIMIT", "1") != "0",
            limit_lease_minutes=int(e("LIMIT_LEASE_MINUTES", "60")),
            require_clock_sync=e("REQUIRE_CLOCK_SYNC", "1") != "0",
            healthcheck_url=e("HEALTHCHECK_URL", "").strip(),
            healthcheck_interval=int(e("HEALTHCHECK_INTERVAL", "60")),
            healthcheck_grace=int(e("HEALTHCHECK_GRACE", "300")),
        )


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


class CentralSystem:
    def __init__(self, cfg: Config, store: Store):
        self.cfg = cfg
        self.store = store
        self.chargers: dict[str, Charger] = {}
        self.health: dict = {"configured": bool(cfg.healthcheck_url)}
        self._charger_seen = time.monotonic()

    async def health_loop(self) -> None:
        """Ping an uptime monitor (e.g. healthchecks.io) so your phone gets an alert
        when the Pi dies: the monitor notices the pings stopped. If the Pi is fine
        but no charger has been connected for a while, report a failure instead."""
        url = self.cfg.healthcheck_url
        if not url:
            return
        timeout = aiohttp.ClientTimeout(total=20)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            while True:
                problem = self.health_problem()
                target = url if problem is None else url.rstrip("/") + "/fail"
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
        """What to report to the uptime monitor: None = all fine."""
        online = [c for c in self.chargers.values() if c.online]
        if online:
            self._charger_seen = time.monotonic()
        elif time.monotonic() - self._charger_seen >= self.cfg.healthcheck_grace:
            return "charger offline"
        lapsed = [c.id for c in online if c.limit_lapsed]
        if lapsed:
            return "limit expired on " + ", ".join(lapsed) + " (renewal failing)"
        return None

    # Called by websockets before the handshake completes.
    def process_request(self, connection, request):
        if not self.cfg.charger_password:
            return None
        creds = parse_basic(request.headers.get("Authorization"))
        if creds is None or not same(creds[1], self.cfg.charger_password):
            log.warning("rejected charger %r from %s: bad or missing password",
                        charger_id_from_path(request.path), connection.remote_address)
            return connection.respond(HTTPStatus.UNAUTHORIZED, "Unauthorized\n")
        return None

    @staticmethod
    def select_subprotocol(connection, subprotocols):
        # Lenient: accept chargers that forget to offer "ocpp1.6".
        return "ocpp1.6" if "ocpp1.6" in subprotocols else None

    async def handle_charger(self, connection):
        cid = charger_id_from_path(connection.request.path)
        if not cid:
            await connection.close(1008, "missing charger id in URL")
            return
        if self.cfg.allowed_chargers and cid not in self.cfg.allowed_chargers:
            log.warning("rejected unknown charger %r from %s", cid, connection.remote_address)
            await connection.close(1008, "unknown charger")
            return
        if connection.subprotocol != "ocpp1.6":
            log.warning("%s did not negotiate ocpp1.6; continuing anyway", cid)

        old = self.chargers.get(cid)
        cp = Charger(cid, connection, self.cfg, self.store)
        if old is not None:
            # Charger reconnected: carry over what we knew, drop the stale socket.
            cp.info, cp.meter, cp.connectors = old.info, old.meter, old.connectors
            # The profile on the charger is the one the old connection sent.
            cp.limit_a, cp.limit_expires, cp.lease_error = old.limit_a, old.limit_expires, old.lease_error
            cp.events.extend(old.events)
            if old.online:
                old.online = False
                spawn(old._connection.close())
        self.chargers[cid] = cp
        log.info("charger %s connected from %s", cid, connection.remote_address)
        spawn(cp.on_connected())
        try:
            await cp.start()
        except ConnectionClosed:
            pass
        finally:
            cp.online = False
            log.info("charger %s disconnected", cid)


def build_web_app(cs: CentralSystem) -> web.Application:
    cfg = cs.cfg

    @web.middleware
    async def auth(request, handler):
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

    async def state(request):
        return web.json_response({
            "chargers": [c.to_dict() for c in sorted(cs.chargers.values(), key=lambda c: c.id)],
            "sessions": cs.store.recent_sessions(20),
            "limits": {"min_amps": cfg.min_amps, "max_amps": cfg.max_amps},
            "failsafe": {"lease_minutes": cfg.limit_lease_minutes, "health": cs.health,
                         "clock_synced": clock_synced() if cfg.require_clock_sync else None},
            "server_time": utcnow(),
        })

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

    def conn(body) -> int:
        return int(body.get("connector_id", 1))

    app = web.Application(middlewares=[auth])
    r = app.router
    r.add_get("/", index)
    r.add_get("/api/state", state)
    r.add_get("/api/chargers/{cid}/log", charger_log)
    r.add_post("/api/chargers/{cid}/start", command(lambda cp, b: cp.remote_start(conn(b))))
    r.add_post("/api/chargers/{cid}/stop", command(lambda cp, b: cp.remote_stop(conn(b))))
    r.add_post("/api/chargers/{cid}/limit", command(lambda cp, b: cp.set_limit(b["amps"])))
    r.add_post("/api/chargers/{cid}/clear-limit", command(lambda cp, b: cp.clear_limit()))
    r.add_post("/api/chargers/{cid}/availability",
               command(lambda cp, b: cp.set_availability(bool(b["operative"]))))
    r.add_post("/api/chargers/{cid}/reset", command(lambda cp, b: cp.reset(bool(b.get("hard", False)))))
    r.add_post("/api/chargers/{cid}/trigger",
               command(lambda cp, b: cp.trigger(str(b["message"]), b.get("connector_id"))))
    r.add_post("/api/chargers/{cid}/safety-check", command(lambda cp, b: cp.check_safety()))
    r.add_get("/api/chargers/{cid}/config", command(lambda cp, b: cp.get_configuration()))
    r.add_post("/api/chargers/{cid}/config",
               command(lambda cp, b: cp.change_configuration(str(b["key"]), str(b["value"]))))
    return app


async def main() -> None:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = Config.from_env()
    if not cfg.ui_password:
        cfg.ui_password = secrets.token_urlsafe(9)
        log.warning("UI_PASSWORD not set; generated one for this run: user=%s password=%s",
                    cfg.ui_user, cfg.ui_password)
    cs = CentralSystem(cfg, Store(cfg.db_path))

    ocpp_server = await serve(cs.handle_charger, cfg.ocpp_host, cfg.ocpp_port,
                              select_subprotocol=cs.select_subprotocol,
                              process_request=cs.process_request)
    runner = web.AppRunner(build_web_app(cs), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, cfg.web_host, cfg.web_port).start()
    log.info("OCPP endpoint: ws://<this-host>:%d/<charger-id>", cfg.ocpp_port)
    log.info("Web UI:        http://<this-host>:%d/", cfg.web_port)
    if cfg.limit_lease_minutes > 0:
        log.info("Failsafe: limits expire on the charger %d min after this server stops renewing them",
                 cfg.limit_lease_minutes)
    else:
        log.warning("LIMIT_LEASE_MINUTES=0: a limit or pause stays on the charger if the Pi dies")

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
        ocpp_server.close()
        await ocpp_server.wait_closed()
        await runner.cleanup()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
