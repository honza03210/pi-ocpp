"""One connected charger: OCPP 1.6J message handlers, live state and commands."""
from __future__ import annotations

import asyncio
import logging
from collections import deque
from datetime import datetime, timedelta, timezone

from ocpp.exceptions import OCPPError
from ocpp.routing import on
from ocpp.v16 import ChargePoint as _ChargePoint
from ocpp.v16 import call, call_result

log = logging.getLogger("ocpp-server")

PROFILE_ID = 1  # id of the one charging profile this server manages
TRIGGERABLE = {"BootNotification", "Heartbeat", "MeterValues", "StatusNotification",
               "DiagnosticsStatusNotification", "FirmwareStatusNotification"}

TRUE = {"true", "1", "yes", "on", "enabled"}
FALSE = {"false", "0", "no", "off", "disabled"}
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


def spawn(coro) -> None:
    """Run a coroutine in the background (keeps a reference so it isn't GC'd)."""
    task = asyncio.create_task(coro)
    _background.add(task)
    task.add_done_callback(_background.discard)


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


def _clean_amps(amps) -> float | int:
    a = float(amps)
    return int(a) if a.is_integer() else round(a, 1)


class Charger(_ChargePoint):
    def __init__(self, charger_id: str, connection, cfg, store):
        super().__init__(charger_id, connection, response_timeout=cfg.response_timeout)
        self.cfg = cfg
        self.store = store
        self.online = True
        self.connected_at = utcnow()
        self.last_seen = self.connected_at
        self.info: dict = {}
        self.connectors: dict[int, dict] = {}     # connector id -> status (0 = whole charger)
        self.meter: dict[int, dict] = {}          # connector id -> latest readings
        self.transactions: dict[int, dict] = {}   # connector id -> running session
        self.events: deque = deque(maxlen=200)    # raw OCPP traffic, for the log view
        saved = store.get_setting(self._limit_key)
        self.limit_a = _clean_amps(saved) if saved is not None else None
        self.limit_expires: str | None = None     # when the charger drops the limit on its own
        self._profile_connector = 0               # connector id the charger accepted profiles on
        self.safety: dict | None = None           # result of check_safety()
        for row in store.open_sessions(charger_id):
            self.transactions[row["connector_id"]] = {
                "transaction_id": row["id"], "id_tag": row["id_tag"],
                "start": row["start_ts"], "meter_start": row["meter_start"]}

    @property
    def _limit_key(self) -> str:
        return f"limit_a:{self.id}"

    # -- traffic log --------------------------------------------------------
    def _log(self, direction: str, text) -> None:
        text = text.decode(errors="replace") if isinstance(text, bytes) else str(text)
        if len(text) > 800:
            text = text[:800] + "…"
        self.events.append({"ts": utcnow(), "dir": direction, "msg": text})

    async def route_message(self, raw_msg):
        self.last_seen = utcnow()
        self._log("rx", raw_msg)
        await super().route_message(raw_msg)

    async def _send(self, message):
        self._log("tx", message)
        await super()._send(message)

    # -- messages from the charger -----------------------------------------
    @on("BootNotification")
    async def on_boot_notification(self, charge_point_vendor, charge_point_model, **kw):
        self.info = {
            "vendor": charge_point_vendor,
            "model": charge_point_model,
            "serial": kw.get("charge_point_serial_number") or kw.get("charge_box_serial_number"),
            "firmware": kw.get("firmware_version"),
        }
        log.info("%s booted: %s %s (fw %s)", self.id, charge_point_vendor,
                 charge_point_model, self.info["firmware"])
        spawn(self._after_boot())
        return call_result.BootNotification(
            current_time=utcnow(), interval=self.cfg.heartbeat_interval, status="Accepted")

    async def _after_boot(self):
        # A fresh boot may have wiped charging profiles: put our limit back.
        await asyncio.sleep(2)
        if self.limit_a is not None and self.cfg.reapply_limit:
            try:
                await self.set_limit(self.limit_a)
                log.info("%s: re-applied %s A limit after boot", self.id, self.limit_a)
            except CommandError as e:
                log.warning("%s: could not re-apply limit after boot: %s", self.id, e)

    async def on_connected(self):
        """Called right after the WebSocket opens: fresh status, safety check, lease loop."""
        await asyncio.sleep(3)
        try:
            await self.trigger("StatusNotification")
        except CommandError as e:
            log.info("%s: StatusNotification trigger not accepted: %s", self.id, e)
        await self.check_safety()
        await self.lease_loop()

    async def lease_loop(self):
        """Keep renewing the current limit while we're connected.

        Every limit is sent with a validTo a few minutes/hours ahead (the lease).
        If this server or the Pi dies, nobody renews it, the profile expires on
        the charger and it goes back to full power: the car still gets charged.
        """
        lease = self.cfg.limit_lease_minutes
        if lease <= 0:
            return
        every = max(60.0, lease * 60 / 4)
        while self.online:
            if self.limit_a is not None:
                try:
                    await self.set_limit(self.limit_a)
                    log.debug("%s: renewed %s A limit until %s", self.id, self.limit_a, self.limit_expires)
                except (CommandError, ValueError) as e:
                    log.warning("%s: could not renew limit lease: %s", self.id, e)
            await asyncio.sleep(every)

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
            if val not in TRUE | FALSE:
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
                    autostart_fix = {"key": key, "value": "true" if good else "false",
                                     "label": "Start charging on plug-in"}
        if autostart_fix:
            result["fixes"].append(autostart_fix)

        offline_unknown = keys.get("AllowOfflineTxForUnknownId")
        local_offline = keys.get("LocalAuthorizeOffline")
        if offline_unknown is not None or local_offline is not None:
            result["offline_rfid"] = any(
                k is not None and str(k["value"]).lower() in TRUE for k in (offline_unknown, local_offline))
            # Only worth loosening card checks if the charger doesn't start by itself anyway.
            if (result["autostart"] != "yes" and offline_unknown is not None
                    and not offline_unknown["readonly"]
                    and str(offline_unknown["value"]).lower() not in TRUE):
                result["fixes"].append({"key": "AllowOfflineTxForUnknownId", "value": "true",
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
        self.connectors[connector_id] = {
            "status": status,
            "error_code": error_code,
            "info": kw.get("info") or kw.get("vendor_error_code"),
            "updated": utcnow(),
        }
        if status in ("Available", "Unavailable", "Faulted") and connector_id in self.meter:
            self.meter[connector_id]["power_w"] = 0
        return call_result.StatusNotification()

    def _tag_status(self, id_tag: str) -> str:
        tags = self.cfg.allowed_tags
        if not tags or id_tag in tags or id_tag == self.cfg.remote_id_tag:
            return "Accepted"
        return "Invalid"

    @on("Authorize")
    async def on_authorize(self, id_tag, **kw):
        return call_result.Authorize(id_tag_info={"status": self._tag_status(id_tag)})

    @on("StartTransaction")
    async def on_start_transaction(self, connector_id, id_tag, meter_start, timestamp, **kw):
        tx_id = self.store.start_session(self.id, connector_id, id_tag, timestamp, meter_start)
        self.transactions[connector_id] = {
            "transaction_id": tx_id, "id_tag": id_tag, "start": timestamp, "meter_start": meter_start}
        log.info("%s: session %s started on connector %s (tag %s)", self.id, tx_id, connector_id, id_tag)
        return call_result.StartTransaction(
            transaction_id=tx_id, id_tag_info={"status": self._tag_status(id_tag)})

    @on("StopTransaction")
    async def on_stop_transaction(self, meter_stop, timestamp, transaction_id, **kw):
        reason = kw.get("reason") or "Local"
        self.store.stop_session(transaction_id, timestamp, meter_stop, reason)
        for cid, tx in list(self.transactions.items()):
            if tx["transaction_id"] == transaction_id:
                del self.transactions[cid]
                self.meter.setdefault(cid, {})["power_w"] = 0
        log.info("%s: session %s stopped (%s)", self.id, transaction_id, reason)
        id_tag = kw.get("id_tag")
        extra = {"id_tag_info": {"status": self._tag_status(id_tag)}} if id_tag else {}
        return call_result.StopTransaction(**extra)

    @on("MeterValues")
    async def on_meter_values(self, connector_id, meter_value, **kw):
        self._apply_meter_values(connector_id, meter_value)
        return call_result.MeterValues()

    def _apply_meter_values(self, connector_id: int, meter_value) -> None:
        m = self.meter.setdefault(connector_id, {})
        power_total, power_phases, current, voltage = None, {}, {}, {}
        for mv in meter_value or []:
            for sv in pick(mv, "sampled_value", "sampledValue", default=[]) or []:
                measurand = pick(sv, "measurand", default="Energy.Active.Import.Register")
                phase = (pick(sv, "phase") or "").split("-")[0]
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
                elif measurand == "Power.Active.Import":
                    if phase:
                        power_phases[phase] = value
                    else:
                        power_total = value
                elif measurand == "Current.Import":
                    current[phase or "total"] = value
                elif measurand == "Current.Offered":
                    m["offered_a"] = value
                elif measurand == "Voltage":
                    voltage[phase or "total"] = value
                elif measurand == "SoC":
                    m["soc"] = value
        if power_total is None and power_phases:
            power_total = sum(power_phases.values())
        if power_total is not None:
            m["power_w"] = power_total
        if current:
            m["current_a"] = current
        if voltage:
            m["voltage_v"] = voltage
        m["updated"] = utcnow()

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

    async def remote_stop(self, connector_id: int = 1) -> str:
        tx = self.transactions.get(connector_id)
        if not tx:
            raise CommandError("no active session on this connector")
        res = await self._request(call.RemoteStopTransaction(transaction_id=tx["transaction_id"]))
        return self._expect(res)

    async def set_limit(self, amps) -> str:
        amps = _clean_amps(amps)
        if amps != 0 and not (self.cfg.min_amps <= amps <= self.cfg.max_amps):
            raise ValueError(f"limit must be 0 (pause) or {self.cfg.min_amps:g}-{self.cfg.max_amps:g} A")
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
        if self.cfg.limit_lease_minutes > 0:
            # Fail-open: the charger drops this limit by itself unless we renew it.
            valid_to = datetime.now(timezone.utc) + timedelta(minutes=self.cfg.limit_lease_minutes)
            profile["validTo"] = valid_to.isoformat(timespec="seconds")
        status = None
        # Connector 0 = applies to every connector; some chargers only accept 1.
        order = (self._profile_connector,) + tuple(c for c in (0, 1) if c != self._profile_connector)
        for connector_id in order:
            res = await self._request(call.SetChargingProfile(
                connector_id=connector_id, cs_charging_profiles=profile))
            status = getattr(res.status, "value", res.status)
            if status == "Accepted":
                self._profile_connector = connector_id
                break
        if status != "Accepted":
            raise CommandError(f"charger answered {status}")
        self.limit_a = amps
        self.limit_expires = profile.get("validTo")
        self.store.set_setting(self._limit_key, str(amps))
        return status

    async def clear_limit(self) -> str:
        res = await self._request(call.ClearChargingProfile(id=PROFILE_ID))
        status = self._expect(res, ok=("Accepted", "Unknown"))  # Unknown = nothing to clear
        self.limit_a = None
        self.limit_expires = None
        self.store.delete_setting(self._limit_key)
        return status

    async def set_availability(self, operative: bool) -> str:
        res = await self._request(call.ChangeAvailability(
            connector_id=0, type="Operative" if operative else "Inoperative"))
        return self._expect(res, ok=("Accepted", "Scheduled"))

    async def reset(self, hard: bool = False) -> str:
        res = await self._request(call.Reset(type="Hard" if hard else "Soft"))
        return self._expect(res)

    async def trigger(self, message: str, connector_id: int | None = None) -> str:
        if message not in TRIGGERABLE:
            raise ValueError(f"cannot trigger {message!r}")
        res = await self._request(call.TriggerMessage(
            requested_message=message, connector_id=connector_id))
        return self._expect(res)

    async def get_configuration(self) -> dict:
        res = await self._request(call.GetConfiguration())
        keys = [{"key": pick(k, "key"), "readonly": bool(pick(k, "readonly")),
                 "value": pick(k, "value")} for k in (res.configuration_key or [])]
        keys.sort(key=lambda k: k["key"] or "")
        return {"keys": keys, "unknown": res.unknown_key or []}

    async def change_configuration(self, key: str, value: str) -> str:
        res = await self._request(call.ChangeConfiguration(key=key, value=value))
        return self._expect(res, ok=("Accepted", "RebootRequired"))

    # -- state for the web UI ----------------------------------------------
    def to_dict(self) -> dict:
        known = {cid for cid in self.connectors if cid > 0} | set(self.transactions)
        connectors = []
        for cid in sorted(known or {1}):
            meter = self.meter.get(cid) or self.meter.get(0) or {}
            tx = self.transactions.get(cid)
            session = None
            if tx:
                energy = meter.get("energy_wh")
                session = {**tx, "energy_wh": energy - tx["meter_start"] if energy is not None else None}
            connectors.append({
                "id": cid,
                **self.connectors.get(cid, {"status": "Unknown"}),
                "meter": meter,
                "session": session,
            })
        return {
            "id": self.id,
            "online": self.online,
            "connected_at": self.connected_at,
            "last_seen": self.last_seen,
            "info": self.info,
            "charger_status": self.connectors.get(0, {}).get("status"),
            "limit_a": self.limit_a,
            "limit_expires": self.limit_expires,
            "safety": self.safety,
            "connectors": connectors,
        }
