"""One connected charger: OCPP 1.6J message handlers, live state and commands."""
from __future__ import annotations

import asyncio
import ctypes
import ctypes.util
import json
import logging
import os
import random
import re
import sqlite3
import sys
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ocpp.exceptions import OCPPError, TypeConstraintViolationError
from ocpp.routing import on
from ocpp.v16 import ChargePoint as _ChargePoint
from ocpp.v16 import call, call_result

import notify as notify_mod
from tariff import Tariff

log = logging.getLogger("ocpp-server")

PROFILE_ID = 1  # id of the one charging profile this server manages
# Names a charger might take for a command (see probe_configuration).
PROBE_UNSAFE = ("reset", "reboot", "restart", "unlock", "clear", "update", "remote", "change", "stop", "start",
                "trigger", "factory", "delete", "format", "upgrade")
TRIGGERABLE = {"BootNotification", "Heartbeat", "MeterValues", "StatusNotification",
               "DiagnosticsStatusNotification", "FirmwareStatusNotification"}

# Connector states in which no energy flows: live power/current readings are reset.
NO_POWER = {"Available", "Preparing", "SuspendedEV", "SuspendedEVSE", "Finishing",
            "Unavailable", "Faulted"}
# Meter samples older than this are history (e.g. replayed after an outage), not live values.
LIVE_MAX_AGE = timedelta(minutes=10)
# A car that is plugged in but has no session: a "rate" pause stopped it, and resuming starts it again.
PLUGGED_IDLE = {"Preparing", "Finishing", "SuspendedEV", "SuspendedEVSE"}
RATE_STOP_EVERY_S = 30.0  # while paused, stop a session that starts at most this often per connector
SPLIT_SAVE_S = 300.0     # how often a running session's cheap/expensive energy is saved
SAMPLE_EVERY_S = 60.0    # a session's power and energy go into the history at most this often
SAMPLES_SHOWN = 240      # the most points of the running session sent to the page
DEFAULT_W_PER_A = 230.0  # one phase, when the charger hasn't been seen charging yet
GOAL_FORCE = 0.95        # charge at the high rate when the low-rate hours can deliver less than this
GOAL_RELEASE = 0.80      # ... and stop doing that once they can deliver this much more than needed
# A sample dated further ahead than this can't be right: its timestamp is ignored.
FUTURE_TOLERANCE = timedelta(minutes=5)

# A charger clock further off than this makes lease expiry times unreliable.
CLOCK_SKEW_LIMIT_S = 120
# A session that started this long before the connection opened was started while
# the charger couldn't reach us (it's being reported late).
OFFLINE_START_MARGIN = timedelta(seconds=60)

TRUE = {"true", "1", "yes", "on", "enabled"}
FALSE = {"false", "0", "no", "off", "disabled"}
BOOL_PAIRS = [("true", "false"), ("1", "0"), ("yes", "no"), ("on", "off"), ("enabled", "disabled")]
# Words in a configuration key's name that mean its value is a number or text,
# not a switch: AutoStartDelay=0 is a delay, not "autostart off".
NOT_A_SWITCH = ("delay", "time", "timeout", "interval", "count", "duration", "max", "min",
                "second", "minute", "tag", "level", "limit", "percent", "current", "power")
# Vendor config keys that tell whether the charger starts charging on plug-in by
# itself (no RFID card, no server). (substring of the lower-cased key, the value
# that means "starts by itself"). Not standard OCPP, so this is a best guess.
AUTOSTART_KEYS = [
    ("freevend", True), ("free_vend", True), ("freecharg", True), ("autostart", True),
    ("plugandcharge", True), ("plug_and_charge", True),
    ("authorizationrequired", False), ("authorisationrequired", False),
    ("authrequired", False), ("requireauth", False),
]

_background: set[asyncio.Task] = set()


def _task_done(task: asyncio.Task) -> None:
    _background.discard(task)
    if not task.cancelled() and task.exception() is not None:
        log.error("background task %s failed", task.get_coro(), exc_info=task.exception())


def spawn(coro) -> None:
    """Run a coroutine in the background (keeps a reference so it isn't GC'd,
    and logs it if it dies with an exception)."""
    task = asyncio.create_task(coro)
    _background.add(task)
    task.add_done_callback(_task_done)


_libc = None


def clock_synced() -> bool | None:
    """Whether the system clock is NTP-synchronized, from the kernel (adjtimex),
    which timesyncd, chrony and ntpd all keep up to date. None = can't tell
    (not Linux). A Raspberry Pi has no clock battery: after a power cut it runs on
    a stale time until NTP catches up, and a limit's validTo is an absolute time."""
    global _libc
    if not sys.platform.startswith("linux"):
        return None
    try:
        if _libc is None:
            _libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6", use_errno=True)
        buf = ctypes.create_string_buffer(1024)  # struct timex with modes = 0: read only
        state = _libc.adjtimex(buf)
    except (OSError, AttributeError):
        return None
    if state < 0:
        return None
    return state != 5  # TIME_ERROR: clock not synchronized


# The kernel also reports "not synchronized" when NTP has merely been out of
# reach for ~9 hours (an internet outage), while the clock is still within
# seconds. Only a clock that hasn't synced since boot is untrustworthy (a Pi
# without clock battery after a power cut), so one sync per boot is enough.
TIMESYNCD_MARKER = Path("/run/systemd/timesync/synchronized")  # timesyncd: synced since boot
_synced_this_boot = False


def _boot_id() -> str | None:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip() or None
    except OSError:
        return None


def _marker_file() -> Path | None:
    """Where we note "synced this boot", so a restarted server still knows.
    systemd's RuntimeDirectory= (under /run, emptied at every boot)."""
    directory = os.environ.get("RUNTIME_DIRECTORY", "").split(":")[0]
    return Path(directory) / "clock-synced" if directory else None


def synced_earlier_this_boot() -> bool:
    if TIMESYNCD_MARKER.exists():
        return True
    marker, boot = _marker_file(), _boot_id()
    try:
        return bool(marker and boot and marker.read_text().strip() == boot)
    except OSError:
        return False


def _remember_synced() -> None:
    marker, boot = _marker_file(), _boot_id()
    if marker and boot:
        try:
            marker.write_text(boot + "\n")
        except OSError as e:
            log.warning("could not write %s: %s", marker, e)


def clock_trusted() -> bool:
    """Whether the Pi's clock can be used for limit expiry times: it has been
    NTP-synchronized at least once since boot (or we can't tell: not Linux)."""
    global _synced_this_boot
    state = clock_synced()
    if state is None:
        return True
    if state:
        if not _synced_this_boot:
            _synced_this_boot = True
            _remember_synced()
        return True
    return _synced_this_boot or synced_earlier_this_boot()


class CommandError(Exception):
    """A command could not be carried out (rejected, timed out, offline, ...)."""


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def pick(d, *keys, default=None):
    """Read a key the ocpp library may hand us in snake_case or camelCase."""
    if isinstance(d, dict):
        for k in keys:
            if k in d:
                return d[k]
    return default


def lease_renew_interval(lease_minutes: int) -> float:
    """Seconds between renewals: a quarter of the lease, so three renewals in a row
    can fail before the charger drops the limit (1 min lease -> every 15 s)."""
    return lease_minutes * 60 / 4


def parse_ts(value) -> datetime | None:
    """An OCPP timestamp as an aware datetime, or None if missing or unreadable."""
    if not isinstance(value, str) or not value:
        return None
    try:
        ts = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def utc_iso(value) -> str | None:
    """A charger's timestamp, with "+00:00" added if it has no zone (the e-Vision sends
    "2026-12-06T10:22:40.830"): OCPP times are UTC, but a browser reads a time without a
    zone as local time, an hour or two off in Czechia. None if unreadable."""
    if parse_ts(value) is None:
        return None
    return value if value.endswith("Z") or re.search(r"[+-]\d\d:?\d\d$", value) else value + "+00:00"


# A value missing after a key, as in the e-Vision's StopTransaction: "transactionId":,
MISSING_VALUE = re.compile(r'("[A-Za-z_]\w*"\s*:\s*)(?=[,}\]])')


def bool_value(current: str, want: bool) -> str:
    """The value meaning `want`, written the way the key already writes it
    (1/0, yes/no, Enabled/Disabled, ...)."""
    cur = str(current or "").strip()
    for t, f in BOOL_PAIRS:
        if cur.lower() in (t, f):
            out = t if want else f
            if cur.isupper() and len(cur) > 1:
                return out.upper()
            return out.capitalize() if cur[:1].isupper() else out
    return "true" if want else "false"


def _clean_wpa(value) -> int | None:
    """A plausible watts-per-amp figure (one to three phases, 100–250 V), or None."""
    try:
        w = round(float(value))
    except (TypeError, ValueError):
        return None
    return w if 150 <= w <= 800 else None


def _clean_amps(amps) -> float | int:
    a = float(amps)
    return int(a) if a.is_integer() else round(a, 1)


class Charger(_ChargePoint):
    # Delays, as class attributes so the tests can shorten them.
    CONNECT_SETTLE_S = 3.0   # after the socket opens, before we start asking things
    CLOCK_SET_EVERY_S = 3600.0  # at most this often, ask the charger to take our time
    BOOT_SETTLE_S = 2.0      # after a BootNotification, before re-applying the limit
    BOOT_WAIT_S = 15.0       # after connecting, how long to wait for a BootNotification before asking things
    TRIGGER_SETTLE_S = 2.0   # after asking for a StatusNotification, before the next request
    SAFETY_RETRY_S = 5.0     # a safety check that got no answer is tried once more after this
    SILENCE_S = 60.0         # nothing heard for this long: ask for a heartbeat
    PROBE_WAIT_S = 15.0      # no answer to that either: the link is dead, drop it
    LIVENESS_TICK_S = 5.0
    LEASE_TICK_S = 30.0      # how often the lease loop checks whether a renewal is due

    def __init__(self, charger_id: str, connection, cfg, store):
        super().__init__(charger_id, connection, response_timeout=cfg.response_timeout)
        self.cfg = cfg
        self.store = store
        self.online = True
        self.connected_at = utcnow()
        self.last_seen = self.connected_at
        self._heard = time.monotonic()            # last message from the charger (any kind)
        self.info: dict = {}
        self.connectors: dict[int, dict] = {}     # connector id -> status (0 = whole charger)
        self.meter: dict[int, dict] = {}          # connector id -> latest readings
        self.transactions: dict[int, dict] = {}   # connector id -> running session
        self.events: deque = deque(maxlen=200)    # raw OCPP traffic, for the log view
        self.watched_until = 0.0                  # monotonic: a page shows this charger until then
        self._hush_until = 0.0                    # live readings asked for: kept out of the log
        self._hushed: set = set()                 # their message ids
        self.limit_a: float | int | None = None   # loaded from the database by load()
        self.limit_expires: str | None = None     # when the charger drops the limit on its own
        self.lease_error: str | None = None       # why the last renewal failed (None = it worked)
        self.resume_a: float | int | None = None  # the last limit above 0: what Resume goes back to
        self.watts_per_amp: int | None = None     # learned from the meter: turns a limit into kW
        self.pause_until: str | None = None       # a pause ends by itself at this time (ISO, UTC)
        self.pause_reason: str | None = None      # "tariff": the server paused for the expensive hours
        self.tariff = Tariff()                    # set by the CentralSystem: the same for every charger
        self._tariff_handled: str | None = None   # start of the expensive period already acted on
        self.pending_availability: str | None = None  # "Inoperative"/"Operative" the charger scheduled
        self._limit_lock = asyncio.Lock()         # one limit change at a time (see renew_limit)
        self._limit_sent: float | None = None     # monotonic time of the last accepted profile
        self._boot_pending = False                # a boot arrived; _after_boot decides about the limit
        self._booted = asyncio.Event()            # a BootNotification arrived on this connection
        self._config_read = False                 # GetConfiguration answered on this connection
        self._profile_targets: tuple[int, ...] = (0,)  # connector ids the charger accepted profiles on
        self.num_connectors: int | None = None    # from the NumberOfConnectors configuration key
        self.safety: dict | None = None           # result of check_safety()
        self.messages = 0                         # messages received on this connection
        self.identified = False                   # sent a BootNotification or StatusNotification
        self._connected_dt = datetime.now(timezone.utc)
        self._skews: deque = deque(maxlen=20)     # charger timestamp minus our time, seconds
        self._untrusted_time_sent = False         # we gave it the time before our clock synced
        self._boot_requested_until: float | None = None  # a BootNotification we asked for
        self._last_clock_set: float | None = None
        self.free_vend_tags: set[str] = set()     # idTags the charger uses for free vend
        self.offline_since: float | None = None   # monotonic time the connection ended
        self.rate_key: str | None = None          # a writable ChargeRate-like configuration key
        self.samples: dict[int, list] = {}        # transaction id -> [(ts, power_w, energy_wh)] of running sessions
        self.goal: dict | None = None             # see set_goal
        self._goal_forced = False                 # charging at the high rate because the goal needs it
        self.last_goal: dict | None = None        # the last goal set: most nights are the same
        self.notifier = None                      # notify.Notifier, set by the CentralSystem
        self.on_fault = None                      # CentralSystem.fault: reports a fault once
        self.offline_at: datetime | None = None   # when the connection ended
        self.offline_reported = False             # the "offline" notification went out
        self._method: str | None = None           # "profile" or "rate", decided once per connection
        self._rate_stops: dict[int, float] = {}   # connector id -> monotonic time of our last stop
        self.idle_since: dict[int, str] = {}      # connector id -> since when the car takes no power
        self._user_stopped: set[int] = set()      # connectors where someone stopped the session (until unplugged)
        self._stale_tx: dict[int, int] = {}       # connector id -> a session the charger may still hold (see _open_session)
        self._plugged: dict[int, dict] = {}       # connector id -> keep-open state for this plug-in (see _keep_open)

    async def load(self) -> None:
        """Read the saved limit and the open sessions from the database. If the
        database can't be read, start without them (no limit: fail-open)."""
        try:
            saved = await self.store.get_setting(self._limit_key)
            resume = await self.store.get_setting(self._resume_key)
            until = await self.store.get_setting(self._pause_until_key)
            wpa = await self.store.get_setting(self._wpa_key)
            reason = await self.store.get_setting(self._pause_reason_key)
            self._tariff_handled = await self.store.get_setting(self._tariff_handled_key)
            goal = await self.store.get_setting(self._goal_key)
            last_goal = await self.store.get_setting(f"goal_last:{self.id}")
            rows = await self.store.open_sessions(self.id)
            samples = {row["id"]: await self.store.samples(row["id"]) for row in rows}
        except sqlite3.Error as e:
            log.error("%s: could not read the database, starting without a saved limit: %s", self.id, e)
            return
        self.limit_a = _clean_amps(saved) if saved is not None else None
        self.resume_a = _clean_amps(resume) if resume is not None else None
        self.pause_until = until if self.limit_a == 0 else None
        self.pause_reason = reason if self.limit_a == 0 else None
        self.watts_per_amp = _clean_wpa(wpa)
        try:
            self.goal = json.loads(goal) if goal else None
        except ValueError:
            self.goal = None
        try:
            self.last_goal = json.loads(last_goal) if last_goal else None
        except ValueError:
            self.last_goal = None
        self.samples = {tx: [tuple(x) for x in rows_] for tx, rows_ in samples.items()}
        for row in rows:
            low, high = row.get("energy_low_wh") or 0, row.get("energy_high_wh") or 0
            self.transactions[row["connector_id"]] = {
                "transaction_id": row["id"], "id_tag": row["id_tag"],
                "start": row["start_ts"], "meter_start": row["meter_start"],
                "wh_low": low, "wh_high": high, "last_wh": row["meter_start"] + low + high}

    @property
    def _limit_key(self) -> str:
        return f"limit_a:{self.id}"

    @property
    def _wpa_key(self) -> str:
        return f"watts_per_amp:{self.id}"

    @property
    def _resume_key(self) -> str:
        return f"resume_a:{self.id}"

    @property
    def _pause_until_key(self) -> str:
        return f"pause_until:{self.id}"

    @property
    def _pause_reason_key(self) -> str:
        return f"pause_reason:{self.id}"

    @property
    def _goal_key(self) -> str:
        return f"goal:{self.id}"

    @property
    def _tariff_handled_key(self) -> str:
        return f"tariff_handled:{self.id}"

    # -- traffic log --------------------------------------------------------
    def _notify(self, kind: str, **values) -> None:
        if self.notifier is not None:
            spawn(self.notifier.event(kind, cid=self.id, **values))

    async def _check_charging(self, why: str) -> None:
        """A pause just ended: a car waiting at the charger should now draw power.
        If it still doesn't after a while, say so (a car that's full, SuspendedEV,
        is fine)."""
        await asyncio.sleep(notify_mod.NO_CHARGE_AFTER_S)
        if not self.online or self.limit_a == 0:
            return
        waiting = [self.connectors.get(cid, {}).get("status") for cid in self.connector_ids()]
        stuck = [st for st in waiting if st in ("Preparing", "Finishing", "SuspendedEVSE")]
        if stuck and "Charging" not in waiting:
            lang = self.notifier.lang if self.notifier else "en"
            self._notify("no_charge", why=notify_mod.TEXT[lang][why], status=stuck[0],
                         mins=round(notify_mod.NO_CHARGE_AFTER_S / 60))

    def _log(self, direction: str, text) -> None:
        text = text.decode(errors="replace") if isinstance(text, bytes) else str(text)
        if self._hushed_message(text):
            return
        if len(text) > 800:
            text = text[:800] + "…"
        self.events.append({"ts": utcnow(), "dir": direction, "msg": text})

    async def route_message(self, raw_msg):
        self.last_seen = utcnow()
        self._heard = time.monotonic()
        self.messages += 1
        self._log("rx", raw_msg)
        await super().route_message(self._repair(raw_msg))

    def _repair(self, raw_msg):
        """The e-Vision (fw SW:A1B_2.9) sends "transactionId":, with nothing after the colon
        in its StopTransaction: not JSON, so the stop was lost and the session stayed open.
        A message that doesn't parse gets null for such a missing value; if it parses then,
        it's handled (StopTransaction finds the session without its id)."""
        text = raw_msg.decode(errors="replace") if isinstance(raw_msg, bytes) else raw_msg
        try:
            json.loads(text)
            return raw_msg
        except (TypeError, ValueError):
            pass
        fixed = MISSING_VALUE.sub(r"\1null", text)
        try:
            json.loads(fixed)
        except ValueError:
            return raw_msg              # really broken: the library answers with an error
        log.warning("%s: repaired a message with a missing value: %s", self.id, text[:160])
        return fixed

    async def _send(self, message):
        self._log("tx", message)
        await super()._send(message)

    # -- messages from the charger -----------------------------------------
    @on("BootNotification")
    async def on_boot_notification(self, charge_point_vendor, charge_point_model, **kw):
        self._booted.set()
        self.info = {
            "vendor": charge_point_vendor,
            "model": charge_point_model,
            "serial": kw.get("charge_point_serial_number") or kw.get("charge_box_serial_number"),
            "firmware": kw.get("firmware_version"),
        }
        self.identified = True
        if not clock_trusted():
            # The charger sets its clock from our answer. We'll correct it once ours syncs.
            self._untrusted_time_sent = True
        self._skews.clear()   # its clock is about to be set from our answer
        requested = self._boot_requested_until is not None and time.monotonic() < self._boot_requested_until
        self._boot_requested_until = None
        if requested:
            # We asked for this one (to set its clock): it didn't reboot.
            log.info("%s: sent the BootNotification we asked for; its clock is set", self.id)
        else:
            log.info("%s booted: %s %s (fw %s)", self.id, charge_point_vendor,
                     charge_point_model, self.info["firmware"])
            self._boot_pending = True   # until _after_boot has run, the lease loop keeps its hands off
            spawn(self._after_boot())
        return call_result.BootNotification(
            current_time=utcnow(), interval=self.cfg.heartbeat_interval, status="Accepted")

    async def _after_boot(self):
        """A fresh boot may have wiped charging profiles: put our limit back
        (REAPPLY_LIMIT=1), or drop it for good (REAPPLY_LIMIT=0)."""
        await asyncio.sleep(self.BOOT_SETTLE_S)
        try:
            await self._handle_boot_limit()
        finally:
            self._boot_pending = False

    async def _handle_boot_limit(self):
        if self.limit_a is None:
            return
        if self.cfg.reapply_limit:
            if await self.renew_limit():
                log.info("%s: re-applied %s A limit after boot", self.id, self.limit_a)
            return
        log.info("%s: charger rebooted and REAPPLY_LIMIT=0: removing the %s A limit",
                 self.id, self.limit_a)
        try:
            await self.clear_limit()
        except CommandError as e:
            # The charger may still hold the profile; with a lease it expires on its own.
            log.warning("%s: could not clear the limit after boot (%s); forgetting it anyway", self.id, e)
            async with self._limit_lock:
                await self._forget_limit()

    async def on_connected(self):
        """Called right after the WebSocket opens: fresh status, safety check, then
        the lease loop. One request at a time: the evpartner e-Vision drops a request
        that arrives while it waits for the answer to one of its own messages."""
        spawn(self.liveness_loop())          # from the start: the checks below can hang on a dead link
        spawn(self.live_loop())
        try:
            await self._wait_for_boot()
            try:
                await self.trigger("StatusNotification")
                await asyncio.sleep(self.TRIGGER_SETTLE_S)   # let it send that status first
            except CommandError as e:
                log.info("%s: StatusNotification trigger not accepted: %s", self.id, e)
            except Exception:
                log.exception("%s: StatusNotification trigger failed", self.id)
            for attempt in (1, 2):
                try:
                    result = await self.check_safety()
                except Exception:
                    log.exception("%s: safety check failed", self.id)
                    break
                if not result["error"] or attempt == 2 or not self.online:
                    break
                log.info("%s: safety check got no answer (%s); trying once more", self.id, result["error"])
                await asyncio.sleep(self.SAFETY_RETRY_S)
            await self.tune_heartbeat()
        finally:
            # The lease loop must run whatever happened above: if it doesn't, a
            # limit or pause expires on the charger while the Pi is perfectly fine.
            spawn(self.lease_loop())

    async def tune_heartbeat(self) -> None:
        """A short HeartbeatInterval, so a charger that's gone is noticed in about a
        minute (the e-Vision ships with 300 s and ignores the BootNotification interval)."""
        want = self.cfg.charger_heartbeat
        if not want or not self.online:
            return
        try:
            res = await self._request(call.GetConfiguration(key=["HeartbeatInterval"]))
            key = next((k for k in res.configuration_key or [] if pick(k, "key") == "HeartbeatInterval"), None)
            if key is None or pick(key, "readonly"):
                return
            if str(pick(key, "value")).strip() != str(want):
                await self.change_configuration("HeartbeatInterval", str(want))
                log.info("%s: HeartbeatInterval set to %d s (was %s)", self.id, want, pick(key, "value"))
        except Exception as e:      # only slower offline detection; the probe still works
            log.info("%s: could not set HeartbeatInterval: %s", self.id, e)

    # -- live readings while someone watches ------------------------------------------
    LIVE_EVERY_S = 5.0      # how often to ask for a reading while a page is open
    WATCH_S = 12.0          # a page polls every 3 s; this long after its last poll, nobody watches
    LIVE_BACKOFF_S = 60.0   # after the charger refuses or doesn't answer

    def watch(self) -> None:
        """A page on screen shows this charger: ask for readings more often for a while."""
        self.watched_until = time.monotonic() + self.WATCH_S

    def _hushed_message(self, text: str) -> bool:
        """The requests for live readings and their answers stay out of the message log:
        every 5 s they'd push everything else out of it within minutes."""
        if time.monotonic() > self._hush_until:
            self._hushed.clear()
            return False
        try:
            msg = json.loads(text)
            uid = msg[1]
        except (ValueError, TypeError, IndexError, KeyError):
            return False
        if uid in self._hushed:
            return True
        if msg[0] == 2 and (msg[2] == "MeterValues" or
                            (msg[2] == "TriggerMessage" and msg[3].get("requestedMessage") == "MeterValues")):
            self._hushed.add(uid)
            return True
        return False

    def _charging_connector(self) -> int | None:
        return next((cid for cid in self.transactions
                     if self.connectors.get(cid, {}).get("status") == "Charging"), None)

    async def live_loop(self) -> None:
        """While a page is open and the car charges, ask the charger for a reading every
        LIVE_EVERY_S (TriggerMessage MeterValues, read-only): the e-Vision sends its own only
        about every 30 s. Nobody watching, nothing extra is sent."""
        while self.online:
            await asyncio.sleep(self.LIVE_EVERY_S)
            cid = self._charging_connector()
            if not self.online or cid is None or time.monotonic() > self.watched_until:
                continue
            updated = parse_ts(self.meter.get(cid, {}).get("updated"))
            if updated is not None and (datetime.now(timezone.utc) - updated).total_seconds() < self.LIVE_EVERY_S - 1:
                continue                                 # a reading just came by itself
            self._hush_until = time.monotonic() + 4
            try:
                await asyncio.wait_for(self.trigger("MeterValues", cid), 10)
            except Exception as e:
                log.info("%s: no live reading (%s); asking again in %.0f s", self.id, e, self.LIVE_BACKOFF_S)
                await asyncio.sleep(self.LIVE_BACKOFF_S)

    async def liveness_loop(self) -> None:
        """Notice a charger that's gone without closing the connection (power or Wi-Fi
        lost): the e-Vision doesn't answer WebSocket pings, and Linux would take about
        15 minutes to give up on the link. After SILENCE_S without a message, ask for a
        heartbeat; nothing within PROBE_WAIT_S means the link is dead."""
        while self.online:
            await asyncio.sleep(self.LIVENESS_TICK_S)
            quiet = time.monotonic() - self._heard
            if not self.online or quiet < self.SILENCE_S:
                continue
            before = self._heard
            try:
                await asyncio.wait_for(self.trigger("Heartbeat"), self.PROBE_WAIT_S)
            except Exception:
                pass
            if self._heard != before or not self.online:
                continue                        # it answered (or sent something else)
            log.warning("%s: nothing heard for %.0f s, not even after asking: dropping the connection",
                        self.id, time.monotonic() - before)
            transport = getattr(self._connection, "transport", None)
            if transport is not None:
                transport.abort()
            else:
                await self._connection.close()
            return

    async def _wait_for_boot(self) -> None:
        """Before the first request: some chargers (the evpartner e-Vision) silently
        drop requests that arrive before their BootNotification. Most send one right
        after connecting; one that only reconnects may not, so not forever."""
        try:
            await asyncio.wait_for(self._booted.wait(), self.BOOT_WAIT_S)
        except asyncio.TimeoutError:
            pass
        await asyncio.sleep(self.CONNECT_SETTLE_S)

    def lease_renew_seconds(self) -> float:
        return lease_renew_interval(self.cfg.limit_lease_minutes)

    async def lease_loop(self):
        """Keep renewing the current limit while we're connected.

        Every limit is sent with a validTo a few minutes/hours ahead (the lease).
        If this server or the Pi dies, nobody renews it, the profile expires on
        the charger and it goes back to full power: the car still gets charged.
        A failed renewal is retried every LEASE_TICK_S, and nothing short of the
        connection going away ends this loop. Started by on_connected, after the
        connect-time checks.
        """
        while self.online:
            try:
                await self.end_pause_if_due()
            except Exception:
                log.exception("%s: ending a timed pause failed; retrying", self.id)
            try:
                await self.apply_goal()
            except CommandError as e:
                log.warning("%s: could not follow the charging goal (retrying): %s", self.id, e)
            except Exception:
                log.exception("%s: following the charging goal failed; retrying", self.id)
            try:
                await self.apply_tariff()
            except CommandError as e:
                log.warning("%s: could not follow the tariff (retrying): %s", self.id, e)
            except Exception:
                log.exception("%s: following the tariff failed; retrying", self.id)
            if self.cfg.limit_lease_minutes <= 0:
                await asyncio.sleep(self.LEASE_TICK_S)   # only timed pauses to look after
                continue
            try:
                await self.set_charger_clock_if_needed()
            except Exception:
                log.exception("%s: setting the charger's clock failed", self.id)
            try:
                due = self._limit_sent is None or (self._method != "rate" and
                    time.monotonic() - self._limit_sent >= self.lease_renew_seconds())
                if self.limit_a is not None and due and not self._boot_pending:
                    await self.renew_limit()
            except Exception:
                log.exception("%s: limit renewal crashed; retrying", self.id)
            # Check at least twice per renewal interval, so a short lease is renewed in time.
            await asyncio.sleep(min(self.LEASE_TICK_S, self.lease_renew_seconds() / 2))

    async def end_pause_if_due(self) -> bool:
        """A pause with an end time: once it's reached, go back to the limit from
        before the pause (or to no limit if there wasn't one)."""
        until = parse_ts(self.pause_until)
        if self.limit_a != 0 or until is None or datetime.now(timezone.utc) < until:
            return False
        period = self.tariff.now() if self.tariff.auto else None
        if period and not period["cheap"]:
            # Charging only in the cheap hours: a pause that ends in the expensive
            # ones waits for the next cheap window instead.
            log.info("%s: the pause until %s is over, but it's the expensive rate; waiting until %s",
                     self.id, self.pause_until, period["until"].isoformat(timespec="seconds"))
            await self._tariff_pause(period)
            return True
        log.info("%s: the pause until %s is over; resuming", self.id, self.pause_until)
        self._log("--", f"pause until {self.pause_until} is over")
        why = "why_tariff" if self.pause_reason == "tariff" else "why_pause"
        if self.resume_a:
            await self.set_limit(self.resume_a)
        else:
            await self.clear_limit()
        spawn(self._check_charging(why))
        return True

    async def apply_tariff(self) -> str | None:
        """Charging only in the cheap hours: when an expensive period begins, pause
        until the next cheap one. Acts once per expensive period, so a "charge now"
        (any limit set by hand) lasts until the next one. With the setting off, a
        pause the tariff made ends. The pause is an ordinary timed pause: if the Pi
        dies, the lease ends it and the charger goes back to full power."""
        if not self.tariff.auto:
            if self.limit_a == 0 and self.pause_reason == "tariff":
                log.info("%s: charging only in cheap hours is off; ending the tariff pause", self.id)
                return await self._end_tariff_pause()
            return None
        period = self.tariff.now()
        if period is None:
            return None
        if period["cheap"]:
            if self.limit_a == 0 and self.pause_reason == "tariff":
                return await self._end_tariff_pause()      # the windows changed under the pause
            return None
        since = period["since"].isoformat(timespec="seconds")
        if self._tariff_handled == since:
            return None
        result = None
        if self.limit_a != 0 and self._goal_needs_high():
            self._goal_forced = True        # the goal can't wait for the low rate
        elif self.limit_a != 0:              # a pause of your own is left alone
            log.info("%s: expensive rate until %s; pausing", self.id, period["until"].isoformat(timespec="seconds"))
            self._log("--", "expensive rate: pausing until the cheap rate")
            result = await self._tariff_pause(period)
        self._tariff_handled = since
        await self._persist(self.store.set_setting(self._tariff_handled_key, since))
        return result

    async def _tariff_pause(self, period: dict) -> str:
        return await self.set_limit(0, until=period["until"].isoformat(timespec="seconds"), reason="tariff")

    async def _end_tariff_pause(self) -> str:
        result = await self.set_limit(self.resume_a) if self.resume_a else await self.clear_limit()
        spawn(self._check_charging("why_tariff"))
        return result

    async def renew_limit(self) -> bool:
        """Send the current limit again (lease renewal, re-apply after boot).

        Reads the limit only once it holds the lock, so it can never put back a
        limit that the user changed or removed while this was waiting."""
        async with self._limit_lock:
            amps = self.limit_a
            if amps is None:
                return False
            try:
                await self._apply_limit(amps)
            except CommandError as e:
                if str(e) != self.lease_error:
                    log.warning("%s: could not renew the %s A limit: %s", self.id, amps, e)
                self.lease_error = str(e)
                return False
            log.debug("%s: renewed %s A limit until %s", self.id, amps, self.limit_expires)
            return True

    # -- the charger's clock ---------------------------------------------------
    def _observe_time(self, value) -> None:
        """Note how far a timestamp from the charger is from our time. Only for
        messages sent right away (StatusNotification): transaction messages and
        meter values may have been queued while offline and arrive late."""
        ts = parse_ts(value)
        if ts is not None:
            self._skews.append((ts - datetime.now(timezone.utc)).total_seconds())

    @property
    def clock_skew(self) -> float | None:
        """How far the charger's clock is ahead (+) or behind (-), in seconds.
        The largest recent offset: a message delayed in transit only looks
        further behind, never ahead."""
        return max(self._skews) if self._skews else None

    async def set_charger_clock_if_needed(self) -> bool:
        """Lease expiry times are absolute, so the charger's clock must agree with
        ours. Ask it to send a BootNotification (without rebooting): our answer
        carries the time, which every charger takes. At most once an hour."""
        if not clock_trusted():
            return False
        skew = self.clock_skew
        if self._untrusted_time_sent:
            reason = "it was given the time before the Pi's clock was synchronized"
        elif skew is not None and abs(skew) > CLOCK_SKEW_LIMIT_S:
            reason = f"its clock is {abs(skew) / 60:.0f} min {'ahead' if skew > 0 else 'behind'}"
        else:
            return False
        now = time.monotonic()
        if self._last_clock_set is not None and now - self._last_clock_set < self.CLOCK_SET_EVERY_S:
            return False
        self._last_clock_set = now
        log.warning("%s: setting the charger's clock: %s", self.id, reason)
        self._boot_requested_until = now + 60
        try:
            await self.trigger("BootNotification")
        except CommandError as e:
            self._boot_requested_until = None
            log.warning("%s: charger didn't accept the request to set its clock: %s", self.id, e)
            return False
        self._untrusted_time_sent = False
        return True

    @property
    def limit_lapsed(self) -> bool:
        """A limit is set but its lease has run out on the charger (renewals failing)."""
        if self.limit_a is None or not self.limit_expires:
            return False
        return datetime.fromisoformat(self.limit_expires) <= datetime.now(timezone.utc)

    def limit_state(self) -> str | None:
        if self.limit_a is None:
            return None
        if self.limit_lapsed:
            return "lapsed"      # charger is back at full power
        if self.uses_rate:       # no expiry: either sent this connection or not yet
            return "pending" if self._limit_sent is None else "active"
        if self.cfg.limit_lease_minutes > 0 and not self.limit_expires:
            return "pending"     # saved, but not (yet) accepted by the charger
        return "active"

    async def check_safety(self) -> dict:
        """Read the charger's configuration and judge whether it will charge without us."""
        result = {"checked": utcnow(), "error": None, "autostart": "unknown",
                  "autostart_key": None, "offline_rfid": None, "fixes": []}
        try:
            keys = {k["key"]: k for k in (await self.get_configuration())["keys"] if k["key"]}
        except CommandError as e:
            result["error"] = str(e)
            self.safety = result
            return result

        autostart_fix = None
        for key, k in sorted(keys.items()):
            name = key.lower().replace("-", "")
            val = str(k["value"] or "").strip().lower()
            if val not in TRUE | FALSE or any(word in name for word in NOT_A_SWITCH):
                continue
            good = next((g for needle, g in AUTOSTART_KEYS if needle in name), None)
            if good is None:
                continue
            if (val in TRUE) == good:
                result.update(autostart="yes", autostart_key=f"{key} = {k['value']}")
                autostart_fix = None
                break
            if result["autostart"] == "unknown":
                result.update(autostart="no", autostart_key=f"{key} = {k['value']}")
                if not k["readonly"]:
                    autostart_fix = {"key": key, "value": bool_value(k["value"], good),
                                     "label": "Start charging on plug-in"}
        if autostart_fix:
            result["fixes"].append(autostart_fix)

        def on(name):
            k = keys.get(name)
            return k is not None and str(k["value"] or "").strip().lower() in TRUE

        offline_unknown = keys.get("AllowOfflineTxForUnknownId")
        if offline_unknown is not None or "LocalAuthorizeOffline" in keys:
            # Which cards work while the Pi is down. This server never sends the
            # charger a card list, so only "any card" or its cache of recent cards.
            if on("AllowOfflineTxForUnknownId"):
                result["offline_rfid"] = "any"
            elif on("LocalAuthorizeOffline") and on("AuthorizationCacheEnabled"):
                result["offline_rfid"] = "cached"
            else:
                result["offline_rfid"] = "none"
            # Only worth loosening card checks if the charger doesn't start by itself anyway.
            if (result["autostart"] != "yes" and offline_unknown is not None
                    and not offline_unknown["readonly"] and result["offline_rfid"] != "any"):
                result["fixes"].append({"key": "AllowOfflineTxForUnknownId",
                                        "value": bool_value(offline_unknown["value"], True),
                                        "label": "Accept any RFID card while offline"})
        self.safety = result
        if result["autostart"] != "yes":
            log.warning("%s: could not confirm the charger starts charging by itself (%s)",
                        self.id, result["autostart_key"] or "no autostart/free-vend key found")
        return result

    @on("Heartbeat")
    async def on_heartbeat(self, **kw):
        return call_result.Heartbeat(current_time=utcnow())

    @on("StatusNotification")
    async def on_status_notification(self, connector_id, error_code, status, **kw):
        self.identified = True
        self._observe_time(kw.get("timestamp"))
        self.connectors[connector_id] = {
            "status": status,
            "error_code": error_code,
            "info": kw.get("info") or kw.get("vendor_error_code"),
            "updated": utcnow(),
        }
        if self.on_fault is not None:
            self.on_fault(self.id, connector_id, status, error_code, kw.get("info") or kw.get("vendor_error_code"))
        if self.pending_availability is not None and \
                self.disabled == (self.pending_availability == "Inoperative"):
            self.pending_availability = None      # the scheduled change happened
        self._track_idle(connector_id)
        if status in NO_POWER and connector_id in self.meter:
            self.meter[connector_id]["power_w"] = 0
            self.meter[connector_id].pop("current_a", None)
        if status == "Available" and connector_id > 0 and self.goal is not None and self.goal.get("plugged"):
            spawn(self.clear_goal("ended: the car was unplugged"))
        if status == "Preparing" and connector_id > 0 and connector_id not in self.transactions:
            spawn(self._start_on_plug(connector_id))
        if status == "Finishing" and connector_id in self.transactions:
            spawn(self._stop_not_received(connector_id, self.transactions[connector_id]["transaction_id"]))
        if status == "Finishing" and connector_id > 0:
            self._schedule_keep_open(connector_id)
        if status == "Available" and connector_id > 0:     # unplugged: the next plug-in starts afresh
            self._user_stopped.discard(connector_id)
            self._stale_tx.pop(connector_id, None)
            st = self._plug_state(connector_id)
            st["empty"], st["gen"] = 0, st["gen"] + 1
        if status in ("Available", "Unavailable") and connector_id in self.transactions:
            # No transaction can be running on an idle connector: its StopTransaction
            # got lost (or is still queued on the charger; if it arrives later it
            # fills in the real end of the session).
            tx = self.transactions.pop(connector_id)
            log.warning("%s: connector %s is %s but session %s was still open; closing it",
                        self.id, connector_id, status, tx["transaction_id"])
            try:
                await self.store.close_session(self.id, tx["transaction_id"],
                                               utc_iso(kw.get("timestamp")) or utcnow(), "NoStopReceived")
            except sqlite3.Error as e:
                log.error("%s: could not record that session %s ended: %s", self.id, tx["transaction_id"], e)
        return call_result.StatusNotification()

    def _tag_status(self, id_tag: str, started: str | None = None) -> str:
        tags = self.cfg.allowed_tags
        if not tags or id_tag in tags or id_tag == self.cfg.remote_id_tag or id_tag in self.free_vend_tags:
            return "Accepted"
        if started is not None and self._started_offline(started):
            # Fail-open: it started while the charger couldn't reach us. Rejecting
            # it now would only make the charger stop a car that is already charging.
            log.info("%s: accepting tag %r: its session started while the charger was offline",
                     self.id, id_tag)
            return "Accepted"
        return "Invalid"

    def _started_offline(self, started: str) -> bool:
        ts = parse_ts(started)
        if ts is None:
            return False
        # Read the charger's timestamp on our clock. Only a clock that runs ahead
        # is corrected for: one that runs behind makes a start look earlier,
        # which errs on the side of accepting it.
        ahead = max(self.clock_skew or 0.0, 0.0)
        return ts - timedelta(seconds=ahead) < self._connected_dt - OFFLINE_START_MARGIN

    @on("Authorize")
    async def on_authorize(self, id_tag, **kw):
        return call_result.Authorize(id_tag_info={"status": self._tag_status(id_tag)})

    @on("StartTransaction")
    async def on_start_transaction(self, connector_id, id_tag, meter_start, timestamp, **kw):
        timestamp = utc_iso(timestamp) or utcnow()
        try:
            tx_id, repeat = await self.store.start_session(self.id, connector_id, id_tag, timestamp, meter_start)
        except sqlite3.Error as e:
            # Answer anyway: an error reply makes the charger retry this message
            # forever. The session just won't be in the history.
            tx_id, repeat = random.randint(1_000_000_000, 2_000_000_000), False
            log.error("%s: could not record a new session (%s); using id %s, not saved", self.id, e, tx_id)
        self.transactions[connector_id] = {
            "transaction_id": tx_id, "id_tag": id_tag, "start": timestamp, "meter_start": meter_start,
            "wh_low": 0, "wh_high": 0, "last_wh": meter_start}
        self._user_stopped.discard(connector_id)
        if time.monotonic() - self._plug_state(connector_id).get("opening", -1e9) < 60:
            self.transactions[connector_id]["keep_open"] = True
        if repeat:
            log.info("%s: repeated StartTransaction for session %s; same id again", self.id, tx_id)
        else:
            log.info("%s: session %s started on connector %s (tag %s)", self.id, tx_id, connector_id, id_tag)
        if self.limit_a == 0 and self.uses_rate:
            spawn(self._stop_while_paused(connector_id))   # after this answer has gone out
        return call_result.StartTransaction(
            transaction_id=tx_id, id_tag_info={"status": self._tag_status(id_tag, timestamp)})

    # Checked here, not by the schema: the e-Vision leaves the transactionId out (see _repair).
    @on("StopTransaction", skip_schema_validation=True)
    async def on_stop_transaction(self, meter_stop=None, timestamp=None, transaction_id=None, **kw):
        if isinstance(meter_stop, bool) or not isinstance(meter_stop, (int, float)) or parse_ts(timestamp) is None:
            raise TypeConstraintViolationError(description="StopTransaction needs meterStop and timestamp")
        timestamp = utc_iso(timestamp)
        if isinstance(transaction_id, bool) or not isinstance(transaction_id, int):
            # No id: the one session that's open is the one that stopped.
            if len(self.transactions) != 1:
                log.warning("%s: StopTransaction without a session id, and %d sessions open: ignored",
                            self.id, len(self.transactions))
                return call_result.StopTransaction()
            transaction_id = next(iter(self.transactions.values()))["transaction_id"]
            log.info("%s: StopTransaction without a session id: taken as session %s", self.id, transaction_id)
        return await self._session_stopped(transaction_id, meter_stop, timestamp, **kw)

    async def _session_stopped(self, transaction_id, meter_stop, timestamp, **kw):
        reason = kw.get("reason") or "Local"
        conn, tx = next(((c, t) for c, t in self.transactions.items() if t["transaction_id"] == transaction_id),
                        (None, None))
        await self._finish_split(transaction_id, meter_stop, parse_ts(timestamp))
        if self.goal is not None and self.goal.get("tx") == transaction_id and tx is not None:
            try:
                delivered = float(meter_stop) - float(tx["meter_start"]) - self.goal.get("offset_wh", 0.0)
            except (TypeError, ValueError):
                delivered = 0.0
            self.goal["done_wh"] = self.goal.get("done_wh", 0.0) + max(0.0, delivered)
            self.goal["tx"], self.goal["offset_wh"] = None, 0.0
            await self._save_goal()
        self.samples.pop(transaction_id, None)
        paused_by_us = time.monotonic() - self._rate_stops.get(conn, -1e9) < 120
        if tx is not None and not paused_by_us:      # a pause stopping it is not "finished"
            self._notify_finished(tx, meter_stop, timestamp)
            if reason in self.USER_STOP_REASONS:
                self._user_stopped.add(conn)
        if tx is None:                               # a late StopTransaction, for one we ended here
            for c, stale in list(self._stale_tx.items()):
                if stale == transaction_id:          # the charger has let go of it now
                    del self._stale_tx[c]
        forget = False
        if tx is not None and tx.get("keep_open"):
            try:
                wh = float(meter_stop) - float(tx["meter_start"])
            except (TypeError, ValueError):
                wh = 0.0
            st = self._plug_state(conn)
            st["empty"] = st["empty"] + 1 if wh < self.KEEP_OPEN_EMPTY_WH else 0
            forget = wh < 50                         # nothing drawn: not worth a line in the history
        if self.tariff.auto and self._tariff_handled is not None:
            # "Charge now" was for this session: the next car waits for the cheap rate again.
            self._tariff_handled = None
            await self._persist(self.store.delete_setting(self._tariff_handled_key))
        try:
            found = await self.store.stop_session(self.id, transaction_id, timestamp, meter_stop, reason)
        except sqlite3.Error as e:
            log.error("%s: could not record the end of session %s: %s", self.id, transaction_id, e)
            found = True
        if not found:
            log.warning("%s: StopTransaction for session %s, which this charger doesn't have",
                        self.id, transaction_id)
        elif forget:
            log.info("%s: session %s, opened to keep power available, stayed empty; not kept in the history",
                     self.id, transaction_id)
            try:
                await self.store.delete_session(self.id, transaction_id)
            except sqlite3.Error as e:
                log.warning("%s: could not remove empty session %s: %s", self.id, transaction_id, e)
        for cid, tx in list(self.transactions.items()):
            if tx["transaction_id"] == transaction_id:
                del self.transactions[cid]
                self.idle_since.pop(cid, None)
                self.meter.setdefault(cid, {})["power_w"] = 0
        log.info("%s: session %s stopped (%s)", self.id, transaction_id, reason)
        id_tag = kw.get("id_tag")
        extra = {"id_tag_info": {"status": self._tag_status(id_tag, timestamp)}} if id_tag else {}
        return call_result.StopTransaction(**extra)

    IDLE_W = 100        # less than this while allowed to charge: the car isn't taking power

    def _track_idle(self, connector_id: int) -> None:
        """Note since when a car in a session takes no power though it may: it's full (or
        waits for its own schedule). The charger may say so (SuspendedEV), or keep saying
        Charging with about 0 W, as some do."""
        status = self.connectors.get(connector_id, {}).get("status")
        power = self.meter.get(connector_id, {}).get("power_w")
        idle = connector_id in self.transactions and self.limit_a != 0 and (
            status == "SuspendedEV" or (status == "Charging" and power is not None and power < self.IDLE_W))
        if not idle:
            self.idle_since.pop(connector_id, None)
        elif connector_id not in self.idle_since:
            self.idle_since[connector_id] = since = utcnow()
            log.info("%s: the car on connector %s isn't taking power (%s, %s W)", self.id, connector_id, status, power)
            spawn(self._notify_full_later(connector_id, self.transactions[connector_id]["transaction_id"], since))

    FULL_AFTER_S = 180.0    # the same 3 minutes after which the page says so
    FULL_MIN_WH = 200       # it took some energy first: a car that never charged is "not charging"

    async def _notify_full_later(self, connector_id: int, transaction_id: int, since: str) -> None:
        """Still taking no power after FULL_AFTER_S: tell the phone the car is most likely
        full. Once per session (a car tops up a little near full and stops again)."""
        await asyncio.sleep(self.FULL_AFTER_S)
        tx = self.transactions.get(connector_id)
        if self.idle_since.get(connector_id) != since or tx is None or tx["transaction_id"] != transaction_id \
                or tx.get("full_notified"):
            return
        wh = self._session_energy(tx, self.meter.get(connector_id, {}))
        if wh is None or wh < self.FULL_MIN_WH:
            return
        tx["full_notified"] = True
        lang = self.notifier.lang if self.notifier else "en"
        start = parse_ts(tx.get("start"))
        self._notify("full", time=notify_mod.clock(parse_ts(since)), kwh=notify_mod.number(wh / 1000, lang),
                     dur=notify_mod.duration((parse_ts(since) - start).total_seconds()) if start else "?")

    STOP_WAIT_S = 20.0

    async def _stop_not_received(self, connector_id: int, transaction_id: int) -> None:
        """"Finishing" means the session has ended. If its StopTransaction doesn't come
        (lost, or too broken to repair), end the session here with the last meter reading,
        so the page stops showing it and a resumed pause can start a new one."""
        await asyncio.sleep(self.STOP_WAIT_S)
        tx = self.transactions.get(connector_id)
        if tx is None or tx["transaction_id"] != transaction_id \
                or self.connectors.get(connector_id, {}).get("status") != "Finishing":
            return
        m = self.meter.get(connector_id, {})
        last = (self.samples.get(transaction_id) or [[None, None, None]])[-1][2]
        meter_stop = m.get("energy_wh") if m.get("energy_wh") is not None \
            else tx["meter_start"] + last if last is not None else tx.get("last_wh", tx["meter_start"])
        log.warning("%s: connector %s is Finishing but no StopTransaction came for session %s; ending it",
                    self.id, connector_id, transaction_id)
        self._stale_tx[connector_id] = transaction_id   # the charger may still hold it: see _open_session
        await self._session_stopped(transaction_id, meter_stop, m.get("energy_ts") or utcnow(), reason="Other")
        # A pause stopped it and has ended since (resuming skipped this connector while
        # the lost session still looked open): charge again.
        if connector_id in self._rate_stops and self.limit_a != 0 and self.uses_rate:
            await self._start_plugged()

    # The e-Vision sends "transactionId": null with readings outside a session (e.g. after
    # Refresh status), which the schema forbids; so this message is checked here instead.
    @on("MeterValues", skip_schema_validation=True)
    async def on_meter_values(self, connector_id=None, meter_value=None, **kw):
        if isinstance(connector_id, bool) or not isinstance(connector_id, int) or connector_id < 0 \
                or not isinstance(meter_value, list) or not meter_value:
            raise TypeConstraintViolationError(description="MeterValues needs a connectorId and a list of meterValue")
        meter_value = [mv for mv in meter_value
                       if isinstance(mv, dict) and isinstance(pick(mv, "sampled_value", "sampledValue"), list)]
        for mv in meter_value:
            key = "sampled_value" if "sampled_value" in mv else "sampledValue"
            mv[key] = [sv for sv in mv[key] if isinstance(sv, dict) and isinstance(sv.get("value"), str)]
        self._apply_meter_values(connector_id, meter_value)
        self._track_idle(connector_id)
        await self._learn_watts_per_amp(self.meter.get(connector_id, {}))
        await self._split_energy(connector_id)
        await self._sample(connector_id)
        if self.goal is not None:
            spawn(self.apply_goal())
        return call_result.MeterValues()

    # -- a session's power over time ------------------------------------------------
    def _tx_for(self, connector_id: int) -> dict | None:
        tx = self.transactions.get(connector_id)
        if tx is None and connector_id == 0 and len(self.transactions) == 1:
            tx = next(iter(self.transactions.values()))   # the whole charger's meter, one session
        return tx

    async def _sample(self, connector_id: int) -> None:
        tx = self._tx_for(connector_id)
        m = self.meter.get(connector_id, {})
        if tx is None or m.get("energy_wh") is None:
            return
        now = time.monotonic()
        if now - tx.get("sample_t", -1e9) < SAMPLE_EVERY_S:
            return
        tx["sample_t"] = now
        point = (datetime.now(timezone.utc).isoformat(timespec="milliseconds"), m.get("power_w"),
                 max(0.0, m["energy_wh"] - tx["meter_start"]))
        self.samples.setdefault(tx["transaction_id"], []).append(point)
        try:
            await self.store.add_sample(tx["transaction_id"], *point)
        except sqlite3.Error as e:
            log.warning("%s: could not save a power sample: %s", self.id, e)

    def _samples_shown(self, tx_id: int) -> list:
        """The running session's samples for the page: at most SAMPLES_SHOWN, evenly thinned."""
        pts = self.samples.get(tx_id) or []
        if len(pts) > SAMPLES_SHOWN:
            step = len(pts) / SAMPLES_SHOWN
            pts = [pts[int(i * step)] for i in range(SAMPLES_SHOWN - 1)] + [pts[-1]]
        return [[ts, None if w is None else round(w), None if wh is None else round(wh)] for ts, w, wh in pts]

    # -- a charging goal: add this much energy, optionally by a time -------------------
    # Counted across sessions (a pause on a ChargeRate charger stops the session), so
    # done_wh holds what finished sessions delivered toward it. Reaching it pauses
    # charging (reason "goal"); unplugging the car or a resume after that ends it.
    def goal_progress(self) -> float:
        g = self.goal
        if g is None:
            return 0.0
        done = g.get("done_wh", 0.0)
        for conn, tx in self.transactions.items():
            if tx["transaction_id"] == g.get("tx"):
                meter = self.meter.get(conn) or (self.meter.get(0) if len(self.transactions) == 1 else None) or {}
                done += max(0.0, (self._session_energy(tx, meter) or 0) - g.get("offset_wh", 0.0))
        return done

    def charge_watts(self) -> float:
        """What charging gives now, or would at the current limit."""
        live = [m.get("power_w") or 0 for m in self.meter.values()]
        if any(w > 300 for w in live) and self.connectors.get(1, {}).get("status") == "Charging":
            return max(live)
        amps = self.limit_a if self.limit_a else (self.resume_a if self.limit_a == 0 and self.resume_a else self.cfg.max_amps)
        return (self.watts_per_amp or DEFAULT_W_PER_A) * amps

    def _goal_low_rate_wh(self) -> float | None:
        """Energy the low-rate hours before the goal's deadline can still deliver; None
        when that doesn't matter (no deadline, or not charging only at the low rate)."""
        g = self.goal
        if g is None or not g.get("by") or not self.tariff.auto:
            return None
        now = datetime.now(timezone.utc)
        by = parse_ts(g["by"])
        if by is None or by <= now:
            return 0.0
        hours = sum((b - a).total_seconds() for a, b in self.tariff.cheap_spans(now, (by - now).total_seconds() / 3600)) / 3600
        return hours * self.charge_watts()

    def _goal_needs_high(self) -> bool:
        """The goal can't be met by its deadline in the low-rate hours alone."""
        g = self.goal
        if g is None or g.get("reached"):
            return False
        cheap = self._goal_low_rate_wh()
        if cheap is None:
            return False
        left = g["add_wh"] - self.goal_progress()
        return left > cheap * (GOAL_RELEASE if self._goal_forced else GOAL_FORCE) and left > 0

    async def set_goal(self, add_wh, by: str | None = None, meta: dict | None = None) -> str:
        if isinstance(add_wh, bool) or not isinstance(add_wh, (int, float)) or not 100 <= add_wh <= 300_000:
            raise ValueError("add_wh must be 100-300000 (Wh)")
        if by is not None:
            end = parse_ts(by)
            now = datetime.now(timezone.utc)
            if end is None or not now < end <= now + timedelta(hours=72):
                raise ValueError("by must be a time in the next 72 hours")
            by = end.isoformat(timespec="seconds")
        if meta is not None and (not isinstance(meta, dict) or len(json.dumps(meta)) > 300):
            raise ValueError("meta must be a small JSON object")
        tx = next(iter(self.transactions.values()), None)
        offset = 0.0
        if tx is not None:
            conn = next(c for c, t in self.transactions.items() if t is tx)
            offset = self._session_energy(tx, self.meter.get(conn, {})) or 0.0
        self.goal = {"add_wh": float(add_wh), "by": by, "meta": meta or {}, "done_wh": 0.0,
                     "tx": tx["transaction_id"] if tx else None, "offset_wh": offset,
                     "plugged": tx is not None, "set": utcnow(), "reached": None}
        self._goal_forced = False
        await self._save_goal()
        self.last_goal = {"add_wh": float(add_wh), "by": by, "meta": meta or {}}
        await self._persist(self.store.set_setting(f"goal_last:{self.id}", json.dumps(self.last_goal)))
        log.info("%s: goal: add %.1f kWh%s", self.id, add_wh / 1000, f" by {by}" if by else "")
        if self.limit_a == 0 and self.pause_reason == "goal":
            await self._end_goal_pause()
        await self.apply_goal()
        return "Accepted"

    async def clear_goal(self, why: str = "cleared") -> str:
        had = self.goal is not None
        self.goal = None
        self._goal_forced = False
        await self._save_goal()
        if had:
            log.info("%s: goal %s", self.id, why)
        if self.limit_a == 0 and self.pause_reason == "goal":
            await self._end_goal_pause()
        return "Accepted"

    async def _save_goal(self) -> None:
        await self._persist(self.store.set_setting(self._goal_key, json.dumps(self.goal)) if self.goal
                            else self.store.delete_setting(self._goal_key))

    async def _end_goal_pause(self) -> None:
        if self.resume_a:
            await self.set_limit(self.resume_a)
        else:
            await self.clear_limit()

    async def apply_goal(self) -> None:
        """Bind the goal to a new session, pause when it's reached, and charge at the
        high rate only when the low-rate hours left before the deadline aren't enough."""
        g = self.goal
        if g is None or not self.online:
            return
        if g.get("tx") is None and self.transactions:
            g["tx"] = next(iter(self.transactions.values()))["transaction_id"]
            g["offset_wh"] = 0.0
            g["plugged"] = True
            await self._save_goal()
        if g.get("reached"):
            if self.limit_a != 0:           # resumed by hand after the goal: the goal is over
                await self.clear_goal("ended: charging resumed after it was reached")
            return
        if self.goal_progress() >= g["add_wh"]:
            g["reached"] = utcnow()
            self._goal_forced = False
            await self._save_goal()
            log.info("%s: goal reached (%.1f kWh); pausing", self.id, self.goal_progress() / 1000)
            self._log("--", "charging goal reached: pausing")
            self._notify("goal", kwh=notify_mod.number(g["add_wh"] / 1000, self.notifier.lang if self.notifier else "en"))
            await self.set_limit(0, reason="goal")
            return
        needs = self._goal_needs_high()
        if needs and not self._goal_forced:
            self._goal_forced = True
            if self.limit_a == 0 and self.pause_reason == "tariff":
                log.info("%s: the goal needs the high rate too; charging now", self.id)
                self._log("--", "charging goal needs the high rate: charging now")
                await self._end_tariff_pause()
        elif not needs and self._goal_forced:
            self._goal_forced = False
            period = self.tariff.now() if self.tariff.auto else None
            if period and not period["cheap"] and self.limit_a != 0:
                log.info("%s: the low-rate hours are enough for the goal again; waiting for them", self.id)
                await self._tariff_pause(period)


    # -- what a session cost: its energy in the cheap and the expensive hours -----------
    def _split_add(self, tx: dict, energy_wh: float, at: datetime | None) -> None:
        """Count the energy since the last reading at the rate of the time it was read."""
        delta = energy_wh - tx.get("last_wh", tx["meter_start"])
        if delta < 0:            # meter reset or replaced: start counting again from here
            tx["last_wh"] = energy_wh
            return
        side = "wh_low" if self.tariff.is_cheap(at) else "wh_high"
        tx[side] = tx.get(side, 0) + delta
        tx["last_wh"] = energy_wh

    async def _split_energy(self, connector_id: int) -> None:
        tx = self.transactions.get(connector_id)
        if tx is None and connector_id == 0 and len(self.transactions) == 1:
            tx = next(iter(self.transactions.values()))   # the whole charger's meter, one session
        m = self.meter.get(connector_id, {})
        if tx is None or m.get("energy_wh") is None:
            return
        taken, start = parse_ts(m.get("energy_ts")), parse_ts(tx["start"])
        if taken is not None and start is not None and taken < start:
            return               # a reading from before the session
        self._split_add(tx, m["energy_wh"], taken)
        now = time.monotonic()
        if now - tx.get("split_saved", 0) >= SPLIT_SAVE_S:
            tx["split_saved"] = now
            try:
                await self.store.save_split(tx["transaction_id"], tx["wh_low"], tx["wh_high"], None, None)
            except sqlite3.Error as e:
                log.warning("%s: could not save the session's energy split: %s", self.id, e)

    def _notify_finished(self, tx: dict, meter_stop, timestamp) -> None:
        try:
            wh = float(meter_stop) - float(tx["meter_start"])
        except (TypeError, ValueError):
            return
        if wh < 50:                      # plugged in and out, or a car that was already full
            return
        start, end = parse_ts(tx.get("start")), parse_ts(timestamp) or datetime.now(timezone.utc)
        lang = self.notifier.lang if self.notifier else "en"
        cost = self.tariff.cost(tx.get("wh_low"), tx.get("wh_high"))
        self._notify("finished", kwh=notify_mod.number(wh / 1000, lang),
                     dur=notify_mod.duration((end - start).total_seconds()) if start else "?",
                     cost=f", {notify_mod.number(cost, lang, 2)} {self.tariff.currency}" if cost is not None else "")

    async def _finish_split(self, transaction_id: int, meter_stop, at: datetime | None) -> None:
        """At the end of a session: count the last energy and save what it cost."""
        tx = next((t for t in self.transactions.values() if t["transaction_id"] == transaction_id), None)
        if tx is None:
            return
        try:
            self._split_add(tx, float(meter_stop), at)
        except (TypeError, ValueError):
            pass
        cost = self.tariff.cost(tx.get("wh_low"), tx.get("wh_high"))
        try:
            await self.store.save_split(transaction_id, tx.get("wh_low", 0), tx.get("wh_high", 0),
                                        cost, self.tariff.currency if cost is not None else None)
        except sqlite3.Error as e:
            log.warning("%s: could not save what session %s cost: %s", self.id, transaction_id, e)

    async def _learn_watts_per_amp(self, m: dict) -> None:
        """Watts per amp of current (about 230 on one phase, 690 on three), so the
        UI can say what a limit means in kW and estimate the night. Saved when it
        changes by more than 5 %."""
        amps = max((m.get("current_a") or {}).values(), default=0)
        if not (m.get("power_w") or 0) > 0 or amps <= 1:
            return
        w = _clean_wpa(m["power_w"] / amps)
        if w is None or (self.watts_per_amp and abs(w - self.watts_per_amp) <= self.watts_per_amp * 0.05):
            return
        self.watts_per_amp = w
        try:
            await self.store.set_setting(self._wpa_key, str(w))
        except sqlite3.Error as e:
            log.warning("%s: could not save watts per amp: %s", self.id, e)

    def _apply_meter_values(self, connector_id: int, meter_value) -> None:
        """Apply each sample in time order. A sample older than what we already
        show is skipped, and one older than LIVE_MAX_AGE (replayed after an outage)
        only updates the energy register, not the live power and current."""
        m = self.meter.setdefault(connector_id, {})
        far_past = datetime.min.replace(tzinfo=timezone.utc)
        samples = [(self._our_time(pick(mv, "timestamp")), mv) for mv in meter_value or []]
        for ts, mv in sorted(samples, key=lambda s: s[0] or far_past):
            shown = parse_ts(m.get("updated"))
            if ts is not None and shown is not None and ts < shown:
                continue
            live = ts is None or datetime.now(timezone.utc) - ts <= LIVE_MAX_AGE
            got_energy = self._apply_sample(
                m, pick(mv, "sampled_value", "sampledValue", default=[]) or [], live)
            at = ts or datetime.now(timezone.utc)
            m["updated"] = at.isoformat(timespec="seconds")
            if got_energy:
                # When the register was read (session energy), to the millisecond: compared
                # with the session's start, which can be in the same second.
                m["energy_ts"] = at.isoformat(timespec="milliseconds")

    def _our_time(self, value) -> datetime | None:
        """A charger timestamp converted to our clock, using the measured offset of
        its clock. None (= "now") if missing, unreadable, or in the future: a single
        future-dated sample would otherwise make every later one look older."""
        ts = parse_ts(value)
        if ts is None:
            return None
        if self.clock_skew is not None:
            ts -= timedelta(seconds=self.clock_skew)
        if ts > datetime.now(timezone.utc) + FUTURE_TOLERANCE:
            return None
        return ts

    @staticmethod
    def _apply_sample(m: dict, sampled_values, live: bool) -> bool:
        """Returns True if the sample had the energy register in it."""
        got_energy = False
        power_total, power_phases, current, voltage = None, {}, {}, {}
        for sv in sampled_values:
            measurand = pick(sv, "measurand", default="Energy.Active.Import.Register")
            full_phase = pick(sv, "phase") or ""
            phase = full_phase.split("-")[0]      # L1-N -> L1 (power, current)
            unit = pick(sv, "unit", default="")
            try:
                value = float(pick(sv, "value"))
            except (TypeError, ValueError):
                continue
            if unit in ("kWh", "kW"):
                value *= 1000
            if measurand == "Energy.Active.Import.Register":
                if not phase:
                    m["energy_wh"] = value
                    got_energy = True
            elif measurand == "Power.Active.Import":
                if phase:
                    power_phases[phase] = value
                else:
                    power_total = value
            elif measurand == "Current.Import":
                current[phase or "total"] = value
            elif measurand == "Current.Offered" and live:
                m["offered_a"] = value
            elif measurand == "Voltage":
                voltage[full_phase or "total"] = value   # keep L1-N and L1-L2 apart
            elif measurand == "SoC" and live:
                m["soc"] = value
            elif measurand == "Temperature" and live:
                m["temperature_c"] = value
        if not live:
            return got_energy
        if power_total is None and power_phases:
            power_total = sum(power_phases.values())
        if power_total is not None:
            m["power_w"] = power_total
        if current:
            m["current_a"] = current
        if voltage:
            m["voltage_v"] = voltage
        return got_energy

    @on("DataTransfer")
    async def on_data_transfer(self, vendor_id, **kw):
        return call_result.DataTransfer(status="UnknownVendorId")

    @on("DiagnosticsStatusNotification")
    async def on_diagnostics_status(self, **kw):
        return call_result.DiagnosticsStatusNotification()

    @on("FirmwareStatusNotification")
    async def on_firmware_status(self, **kw):
        return call_result.FirmwareStatusNotification()

    # -- commands to the charger -------------------------------------------
    async def _request(self, payload):
        if not self.online:
            raise CommandError("charger is offline")
        try:
            return await self.call(payload, suppress=False)
        except asyncio.TimeoutError:
            raise CommandError("charger did not answer in time") from None
        except OCPPError as e:
            raise CommandError(f"charger returned an error: {e}") from None
        except Exception as e:  # connection closed mid-call, etc.
            raise CommandError(f"request failed: {e}") from None

    @staticmethod
    def _expect(result, ok=("Accepted",)) -> str:
        status = getattr(result, "status", None)
        status = getattr(status, "value", status)
        if status not in ok:
            raise CommandError(f"charger answered {status}")
        return status

    async def remote_start(self, connector_id: int = 1) -> str:
        res = await self._request(call.RemoteStartTransaction(
            id_tag=self.cfg.remote_id_tag, connector_id=connector_id))
        return self._expect(res)

    async def remote_stop(self, connector_id: int = 1, by_user: bool = True) -> str:
        tx = self.transactions.get(connector_id)
        if not tx:
            raise CommandError("no active session on this connector")
        if by_user:
            self._user_stopped.add(connector_id)     # don't open a new one while the car stays plugged in
        res = await self._request(call.RemoteStopTransaction(transaction_id=tx["transaction_id"]))
        return self._expect(res)

    def _check_amps(self, amps) -> float | int:
        amps = _clean_amps(amps)
        if amps != 0 and not (self.cfg.min_amps <= amps <= self.cfg.max_amps):
            raise ValueError(f"limit must be 0 (pause) or {self.cfg.min_amps:g}-{self.cfg.max_amps:g} A")
        return amps

    async def set_limit(self, amps, until: str | None = None, reason: str | None = None) -> str:
        """Set the limit; 0 pauses. `until` (ISO time, pauses only) ends the pause
        by itself at that time. `reason` "tariff" marks a pause for the expensive hours."""
        amps = self._check_amps(amps)
        end = None
        if until is not None:
            end = parse_ts(until)
            now = datetime.now(timezone.utc)
            if amps != 0:
                raise ValueError("an end time is only for a pause (0 A)")
            if end is None or not now < end <= now + timedelta(hours=24):
                raise ValueError("a pause can end at most 24 hours from now")
        async with self._limit_lock:
            result = await self._apply_limit(amps)
            self.pause_until = end.isoformat(timespec="seconds") if end else None
            self.pause_reason = reason if amps == 0 else None
            writes = [self.store.set_setting(self._pause_until_key, self.pause_until) if end
                      else self.store.delete_setting(self._pause_until_key),
                      self.store.set_setting(self._pause_reason_key, self.pause_reason) if self.pause_reason
                      else self.store.delete_setting(self._pause_reason_key)]
            if amps > 0 and amps != self.resume_a:
                self.resume_a = amps
                writes.append(self.store.set_setting(self._resume_key, str(amps)))
            for write in writes:
                problem = await self._persist(write)
                if problem and "(" not in result:
                    result = f"{result} ({problem})"
            return result

    async def _apply_limit(self, amps) -> str:
        """Send the limit to the charger and record it. Caller holds _limit_lock."""
        if await self.limit_method() == "rate":
            status = await self._apply_rate(amps)
            self.limit_a = amps
            self.limit_expires = None
            self.lease_error = None
            self._limit_sent = time.monotonic()
            problem = await self._persist(self.store.set_setting(self._limit_key, str(amps)))
            return f"{status} ({problem})" if problem else status
        lease = self.cfg.limit_lease_minutes
        if lease > 0 and self.cfg.require_clock_sync and not clock_trusted():
            raise CommandError("the Pi's clock isn't synchronized (NTP) yet, so the limit can't "
                               "get a reliable expiry time; it will be applied once it is")
        profile = {
            "chargingProfileId": PROFILE_ID,
            "stackLevel": 0,
            "chargingProfilePurpose": "TxDefaultProfile",
            "chargingProfileKind": self.cfg.profile_kind,
            "chargingSchedule": {
                "chargingRateUnit": "A",
                "chargingSchedulePeriod": [{"startPeriod": 0, "limit": amps}],
            },
        }
        if self.cfg.profile_kind == "Absolute":
            # An absolute schedule is anchored to its start time; some chargers
            # reject one without it.
            profile["chargingSchedule"]["startSchedule"] = utcnow()
        if lease > 0:
            # Fail-open: the charger drops this limit by itself unless we renew it.
            valid_to = datetime.now(timezone.utc) + timedelta(minutes=lease)
            profile["validTo"] = valid_to.isoformat(timespec="seconds")
        # Connector 0 = applies to every connector. Chargers that refuse that get
        # the profile on each connector instead, so none of them is left unlimited.
        # The per-connector way always goes to the connectors known *now*: one that
        # reported itself after the first limit must not be left out.
        each = tuple(self.connector_ids())
        first = (0,) if self._profile_targets == (0,) else each
        plans = [first] + [p for p in ((0,), each) if p != first]
        status = None
        for targets in plans:
            for connector_id in targets:
                res = await self._request(call.SetChargingProfile(
                    connector_id=connector_id, cs_charging_profiles=profile))
                status = getattr(res.status, "value", res.status)
                if status != "Accepted":
                    break
            if status == "Accepted":
                self._profile_targets = targets
                break
        if status != "Accepted":
            raise CommandError(f"charger answered {status}")
        self.limit_a = amps
        self.limit_expires = profile.get("validTo")
        self.lease_error = None
        self._limit_sent = time.monotonic()
        problem = await self._persist(self.store.set_setting(self._limit_key, str(amps)))
        return f"{status} ({problem})" if problem else status

    async def _persist(self, write) -> str | None:
        """Save to the database without letting a disk error undo what the charger
        already accepted (a full or read-only SD card is a real possibility on a Pi)."""
        try:
            await write
        except sqlite3.Error as e:
            log.error("%s: could not save the limit to the database: %s", self.id, e)
            return f"not saved, it won't survive a restart: {e}"
        return None

    async def _forget_limit(self) -> str | None:
        self.pause_until = None
        self.pause_reason = None
        await self._persist(self.store.delete_setting(self._pause_until_key))
        await self._persist(self.store.delete_setting(self._pause_reason_key))
        self.limit_a = None
        self.limit_expires = None
        self.lease_error = None
        self._limit_sent = None
        return await self._persist(self.store.delete_setting(self._limit_key))

    async def clear_limit(self) -> str:
        async with self._limit_lock:
            if await self.limit_method() == "rate":
                status = await self._apply_rate(self.cfg.max_amps)
            else:
                res = await self._request(call.ClearChargingProfile(id=PROFILE_ID))
                status = self._expect(res, ok=("Accepted", "Unknown"))  # Unknown = nothing to clear
            problem = await self._forget_limit()
        return f"{status} ({problem})" if problem else status

    # -- limits through a configuration key ------------------------------------
    # Some chargers (the evpartner e-Vision Flex Ultra among them) accept charging
    # profiles but don't act on them; they take the current from a configuration
    # key, ChargeRate. That key has no expiry and can't go below the charger's
    # minimum, so with it a limit stays on the charger if the Pi dies, and a pause
    # is a stopped session, started again when the pause ends.

    async def limit_method(self) -> str:
        """"rate" (ChargeRate key) or "profile" (SetChargingProfile). LIMIT_METHOD=auto:
        "rate" when the charger lists a writable ChargeRate key."""
        if self.cfg.limit_method != "auto":
            self._method = self.cfg.limit_method
            return self._method
        if self._method is None:
            try:
                if not self._config_read:            # the connect-time check usually has read it
                    await self.get_configuration()   # finds rate_key
            except CommandError as e:
                log.info("%s: could not read the configuration (%s); limiting with charging profiles", self.id, e)
                return "profile"                    # decided again next time
            self._method = "rate" if self.rate_key else "profile"
            log.info("%s: limiting the current with %s", self.id,
                     f"the {self.rate_key} configuration key" if self.rate_key else "charging profiles")
        return self._method

    @property
    def uses_rate(self) -> bool:
        return self._method == "rate"

    async def _apply_rate(self, amps) -> str:
        """Set the current with the ChargeRate key; 0 stops the running sessions.
        Caller holds _limit_lock and has not yet updated self.limit_a."""
        if amps == 0:
            failed = None
            for cid in list(self.transactions):
                try:
                    await self._remote_stop_for_pause(cid)
                except CommandError as e:
                    log.warning("%s: could not stop the session on connector %s: %s", self.id, cid, e)
                    failed = f"couldn't stop the running session: {e}"
            return f"Accepted ({failed})" if failed else "Accepted"
        key = self.rate_key or "ChargeRate"
        res = await self._request(call.ChangeConfiguration(key=key, value=str(int(amps))))
        status = self._expect(res, ok=("Accepted", "RebootRequired"))
        if self.limit_a == 0:                        # the end of a pause: charge again
            problem = await self._start_plugged()
            if problem:
                status = f"{status} ({problem})"
        return status

    async def _remote_stop_for_pause(self, connector_id: int) -> None:
        self._rate_stops[connector_id] = time.monotonic()
        log.info("%s: paused: stopping the session on connector %s", self.id, connector_id)
        self._log("--", f"paused: stopping the session on connector {connector_id}")
        await self.remote_stop(connector_id, by_user=False)

    PAUSE_STOP_RETRY_S = 5.0

    async def _stop_while_paused(self, connector_id: int) -> None:
        """A session started during a "rate" pause (the car was plugged in): stop it."""
        await asyncio.sleep(0.5)
        last = self._rate_stops.get(connector_id)
        if last is not None and time.monotonic() - last < RATE_STOP_EVERY_S:
            log.warning("%s: a session started again right after the pause stopped one; leaving it", self.id)
            return
        # The e-Vision refuses a stop half a second after the start (still preparing): try again.
        for attempt in range(4):
            try:
                await self._remote_stop_for_pause(connector_id)
                return
            except CommandError as e:
                log.warning("%s: could not stop the session during the pause: %s", self.id, e)
            await asyncio.sleep(self.PAUSE_STOP_RETRY_S)
            if self.limit_a != 0 or connector_id not in self.transactions:
                return                                  # resumed, or it stopped by itself

    # The e-Vision doesn't answer a RemoteStart sent right after a ChargeRate change (every
    # pause that ended at the start of the low rate failed so), but takes one a little
    # later: wait a moment, and keep trying in the background before telling anyone.
    START_SETTLE_S = 5.0
    START_RETRY_S = (20.0, 60.0, 180.0, 600.0)

    def _waits_for_start(self, cid: int) -> bool:
        return (cid not in self.transactions and self.limit_a != 0
                and self.connectors.get(cid, {}).get("status") in PLUGGED_IDLE)

    async def _start_plugged(self) -> str | None:
        """Start a session on each connector where a car waits without one."""
        waiting = [cid for cid in self.connector_ids()
                   if cid not in self.transactions and self.connectors.get(cid, {}).get("status") in PLUGGED_IDLE]
        if not waiting:
            return None
        await asyncio.sleep(self.START_SETTLE_S)
        for cid in waiting:
            if cid in self.transactions or self.connectors.get(cid, {}).get("status") not in PLUGGED_IDLE:
                continue
            try:
                await self._open_session(cid)
            except CommandError as e:
                log.warning("%s: could not start charging again on connector %s (%s); trying again", self.id, cid, e)
                spawn(self._retry_start(cid))
                continue
            log.info("%s: pause over: started a session on connector %s", self.id, cid)
        return None

    # A car plugged in while charging is allowed (no pause, not disabled): start it, as
    # FreeCharging would. If FreeCharging is on, the charger has started by then itself.
    # Only "Preparing" (just plugged in): after a Stop the connector stays "Finishing".
    PLUG_START_S = 15.0

    async def _start_on_plug(self, cid: int) -> None:
        await asyncio.sleep(self.PLUG_START_S)
        if not self.online or self.disabled or self.limit_a == 0 or cid in self.transactions \
                or self.connectors.get(cid, {}).get("status") != "Preparing":
            return
        try:
            await self.remote_start(cid)
        except CommandError as e:
            log.warning("%s: car plugged in, but starting on connector %s failed (%s); trying again", self.id, cid, e)
            spawn(self._retry_start(cid))
            return
        log.info("%s: car plugged in: started a session on connector %s", self.id, cid)
        self._log("--", f"car plugged in: started a session on connector {cid}")

    async def _retry_start(self, cid: int) -> None:
        for n, wait in enumerate(self.START_RETRY_S, 2):
            await asyncio.sleep(wait)
            if not self._waits_for_start(cid):
                return                     # started after all (a late answer), unplugged, or paused again
            if not self.online:
                continue
            try:
                await self._open_session(cid)
            except CommandError as e:
                log.warning("%s: start attempt %d on connector %s failed: %s", self.id, n, cid, e)
                continue
            log.info("%s: pause over: started a session on connector %s (attempt %d)", self.id, cid, n)
            return
        if self._waits_for_start(cid):
            log.warning("%s: could not start charging again on connector %s", self.id, cid)
            self._notify("no_charge_start")

    # -- keeping a session open while the car stays plugged in ------------------------
    # The e-Vision ends the session ("Finishing") when the car stops drawing (it reached
    # its own charge limit), and then gives no power until the car is unplugged: a car
    # that wants to heat before departure gets nothing from the mains. So while charging
    # is allowed and nobody stopped it, open a new session: it costs nothing while the
    # car draws nothing. A session that stays empty and ends again makes the next wait
    # longer; empty ones are left out of the history.
    KEEP_OPEN_S = (30.0, 300.0, 900.0, 1800.0, 3600.0)   # by how many opened sessions stayed empty
    KEEP_OPEN_RETRY_S = (60.0, 180.0, 600.0, 1800.0)     # after the charger refused
    KEEP_OPEN_EMPTY_WH = 200
    STALE_STOP_SETTLE_S = 10.0   # at most, for the old session's StopTransaction
    # Someone ended it (at the charger, in its app, or Stop on the page): leave it ended.
    USER_STOP_REASONS = {"Local", "Remote", "DeAuthorized", "EmergencyStop", "UnlockCommand"}

    def _plug_state(self, cid: int) -> dict:
        return self._plugged.setdefault(cid, {"empty": 0, "gen": 0})

    def _schedule_keep_open(self, cid: int) -> None:
        st = self._plug_state(cid)
        st["gen"] += 1                       # a newer Finishing replaces a waiting attempt
        spawn(self._keep_open(cid, st["gen"]))

    def _may_keep_open(self, cid: int) -> bool:
        return (self.online and not self.disabled and self.limit_a != 0
                and cid not in self.transactions and cid not in self._user_stopped
                and self.connectors.get(cid, {}).get("status") == "Finishing"
                and time.monotonic() - self._rate_stops.get(cid, -1e9) >= 120)

    async def _keep_open(self, cid: int, gen: int) -> None:
        st = self._plug_state(cid)
        first = self.KEEP_OPEN_S[min(st["empty"], len(self.KEEP_OPEN_S) - 1)]
        for n, wait in enumerate((first, *self.KEEP_OPEN_RETRY_S), 1):
            await asyncio.sleep(wait)
            if st["gen"] != gen or not self._may_keep_open(cid):
                return
            try:
                await self._open_session(cid)
            except CommandError as e:
                log.warning("%s: car still plugged in, but opening a session on connector %s failed (try %d): %s",
                            self.id, cid, n, e)
                self._log("--", f"car still plugged in: opening a session failed (try {n}): {e}")
                continue
            log.info("%s: car still plugged in: opened a session on connector %s, so it can draw power again",
                     self.id, cid)
            self._log("--", f"car still plugged in: opened a session on connector {cid}")
            return
        if st["gen"] == gen and self._may_keep_open(cid):
            log.warning("%s: could not open a session on connector %s; the car gets power again once re-plugged",
                        self.id, cid)

    async def _open_session(self, cid: int) -> None:
        """RemoteStart; but first end a session the charger may still hold (it went Finishing
        and never sent its StopTransaction): the e-Vision refuses a start while it does."""
        stale = self._stale_tx.get(cid)
        if stale is not None:
            try:
                res = await self._request(call.RemoteStopTransaction(transaction_id=stale))
                answer = getattr(res.status, "value", res.status)
            except CommandError as e:
                answer = str(e)
            log.info("%s: asked the charger to end its old session %s on connector %s: %s", self.id, stale, cid, answer)
            self._log("--", f"asked the charger to end its old session {stale}: {answer}")
            end = time.monotonic() + self.STALE_STOP_SETTLE_S
            while answer == "Accepted" and self._stale_tx.get(cid) == stale and time.monotonic() < end:
                await asyncio.sleep(0.05)            # until its StopTransaction is in
            await asyncio.sleep(min(1.0, self.STALE_STOP_SETTLE_S))
            if cid in self.transactions or self.connectors.get(cid, {}).get("status") not in PLUGGED_IDLE:
                return
        self._plug_state(cid)["opening"] = time.monotonic()
        await self.remote_start(cid)

    async def set_availability(self, operative: bool) -> str:
        kind = "Operative" if operative else "Inoperative"
        res = await self._request(call.ChangeAvailability(connector_id=0, type=kind))
        status = self._expect(res, ok=("Accepted", "Scheduled"))
        # "Scheduled" = it happens when the running session ends. Asking for the state
        # the charger is already in replaces (cancels) a change scheduled earlier.
        already = self.disabled == (not operative)
        self.pending_availability = kind if status == "Scheduled" and not already else None
        return status

    async def reset(self, hard: bool = False) -> str:
        res = await self._request(call.Reset(type="Hard" if hard else "Soft"))
        return self._expect(res)

    async def trigger(self, message: str, connector_id: int | None = None) -> str:
        if message not in TRIGGERABLE:
            raise ValueError(f"cannot trigger {message!r}")
        res = await self._request(call.TriggerMessage(
            requested_message=message, connector_id=connector_id))
        return self._expect(res)

    async def probe_configuration(self, keys: list[str]) -> dict:
        """Asks for configuration keys by name (read-only): some chargers leave keys out of
        the answer to "all keys" but still answer for them by name."""
        if not isinstance(keys, list) or not 1 <= len(keys) <= 20 \
                or not all(isinstance(k, str) and 0 < len(k) <= 50 for k in keys):
            raise ValueError("keys must be a list of 1-20 key names (up to 50 characters)")
        # The e-Vision (fw SW:A1B_2.9) rebooted when asked for "ResetRetries": it seems to act
        # on names that start like a command, so those are never asked for.
        risky = [k for k in keys if k.lower().startswith(PROBE_UNSAFE)]
        if risky:
            raise ValueError(f"not asking for {', '.join(risky)}: some chargers act on such a name as a command")
        res = await self._request(call.GetConfiguration(key=keys))
        known = [{"key": pick(k, "key"), "readonly": bool(pick(k, "readonly")), "value": pick(k, "value")}
                 for k in (res.configuration_key or [])]
        return {"known": known, "unknown": list(res.unknown_key or [])}

    async def get_configuration(self) -> dict:
        res = await self._request(call.GetConfiguration())
        keys = [{"key": pick(k, "key"), "readonly": bool(pick(k, "readonly")),
                 "value": pick(k, "value")} for k in (res.configuration_key or [])]
        keys = [k for k in keys if isinstance(k["key"], str) and k["key"]]  # nameless: can't be changed
        keys.sort(key=lambda k: k["key"])
        free_vend = set()
        for k in keys:
            name = k["key"].lower().replace("_", "").replace("-", "")
            if "freevend" in name and "tag" in name and k["value"]:
                free_vend.add(str(k["value"]))
            if name == "chargerate" and not k["readonly"]:
                self.rate_key = k["key"]
            if k["key"] == "NumberOfConnectors":
                try:
                    self.num_connectors = max(1, int(k["value"]))
                except (TypeError, ValueError):
                    pass
        self.free_vend_tags = free_vend
        self._config_read = True
        return {"keys": keys, "unknown": res.unknown_key or []}

    async def change_configuration(self, key: str, value: str) -> str:
        res = await self._request(call.ChangeConfiguration(key=key, value=value))
        return self._expect(res, ok=("Accepted", "RebootRequired"))

    # -- state for the web UI ----------------------------------------------
    def connector_ids(self) -> list[int]:
        ids = {cid for cid in self.connectors if cid > 0} | set(self.transactions)
        if self.num_connectors:
            ids |= set(range(1, self.num_connectors + 1))
        return sorted(ids) or [1]

    @staticmethod
    def _session_energy(tx: dict, meter: dict) -> float | None:
        energy = meter.get("energy_wh")
        if energy is None:
            return None
        taken, start = parse_ts(meter.get("energy_ts")), parse_ts(tx["start"])
        if taken is not None and start is not None and taken < start:
            return 0          # no reading since the session began yet
        if energy < tx["meter_start"]:
            return None       # meter reset or replaced: unknown
        return energy - tx["meter_start"]

    @property
    def disabled(self) -> bool:
        """Made Inoperative (ChangeAvailability): the whole charger, or every connector."""
        if self.connectors.get(0, {}).get("status") == "Unavailable":
            return True
        statuses = [self.connectors[c]["status"] for c in self.connectors if c > 0]
        return bool(statuses) and all(st == "Unavailable" for st in statuses)

    def to_dict(self) -> dict:
        ids = self.connector_ids()
        connectors = []
        for cid in ids:
            # Connector 0 is the whole charger's meter: only stands in for a
            # connector's own readings when there is just one connector.
            meter = self.meter.get(cid) or (self.meter.get(0) if len(ids) == 1 else None) or {}
            tx = self.transactions.get(cid)
            session = ({k: v for k, v in tx.items() if k not in ("last_wh", "split_saved", "sample_t", "full_notified")}
                       | {"energy_wh": self._session_energy(tx, meter),
                          "samples": self._samples_shown(tx["transaction_id"])}) if tx else None
            connectors.append({
                "id": cid,
                **self.connectors.get(cid, {"status": "Unknown"}),
                "meter": meter,
                "session": session,
                "idle_since": self.idle_since.get(cid),
            })
        return {
            "id": self.id,
            "online": self.online,
            "connected_at": self.connected_at,
            "last_seen": self.last_seen,
            "info": self.info,
            "charger_status": self.connectors.get(0, {}).get("status"),
            "disabled": self.disabled,
            "clock_skew": self.clock_skew,
            "limit_a": self.limit_a,
            "limit_expires": self.limit_expires,
            "limit_state": self.limit_state(),
            "resume_a": self.resume_a,
            "watts_per_amp": self.watts_per_amp,
            "pause_until": self.pause_until if self.limit_a == 0 else None,
            "pause_reason": self.pause_reason if self.limit_a == 0 else None,
            "pending_disable": self.pending_availability == "Inoperative",
            "lease_error": self.lease_error,
            "last_goal": self.last_goal,
            "goal": None if self.goal is None else {
                "add_wh": self.goal["add_wh"], "done_wh": round(self.goal_progress()), "by": self.goal.get("by"),
                "meta": self.goal.get("meta") or {}, "reached": self.goal.get("reached"),
                "high_rate": self._goal_forced, "low_rate_wh": self._goal_low_rate_wh(),
                "watts": round(self.charge_watts())},
            "limit_method": self._method or ("rate" if self.cfg.limit_method == "rate" else None),
            "safety": self.safety,
            "connectors": connectors,
        }
