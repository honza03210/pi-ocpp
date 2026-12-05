"""Simulated OCPP 1.6J charger, for testing the server without a real charger.

    python sim_charger.py ws://localhost:9000/SIM1
    python sim_charger.py ws://raspberrypi.local:9000/SIM1 --password secret

It behaves like a 3-phase 11 kW wallbox with a car plugged in: it accepts remote
start/stop, follows the current limit you set (including its validTo expiry), and
reports meter values every 5 s. Like a real charger it keeps charging when the
server goes away, and reconnects when it comes back. Stop the server while a
limit or pause is active to watch the failsafe: once the limit's validTo passes,
the simulator goes back to full power.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import logging
import random
from datetime import datetime, timedelta, timezone

from ocpp.routing import on
from ocpp.v16 import ChargePoint, call, call_result
from websockets.asyncio.client import connect

HARDWARE_MAX_A = 16.0
CAR_MAX_A = 16.0
VOLTS = 230.0
SAMPLE_S = 5

_tasks: set = set()


def spawn(coro):
    t = asyncio.create_task(coro)
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def pick(d, *keys, default=None):
    if isinstance(d, dict):
        for k in keys:
            if k in d:
                return d[k]
    return default


class Wallbox:
    """The physical charger. Survives connection drops; `cp` is set while connected."""

    def __init__(self, charge_rate: bool = False):
        """charge_rate: like the evpartner e-Vision, take the current from a ChargeRate
        configuration key (6-16 A, kept until changed) and ignore charging profiles."""
        self.cp: SimCharger | None = None
        self.charge_rate = charge_rate
        self.stopping = False            # a RemoteStopTransaction is being carried out
        self.car_stays_plugged = False   # after a remote stop: Finishing (a real car), not Available
        self.status = "Available"
        self.available = True
        self.tx_id = None
        self.energy_wh = float(random.randint(100_000, 900_000))
        self.limit_a = HARDWARE_MAX_A
        self.limit_valid_to: datetime | None = None
        self.clock_offset = 0.0   # seconds its clock is ahead of real time; set from BootNotification
        self.config = {  # key -> [value, readonly]
            "HeartbeatInterval": ["60", False],
            "MeterValueSampleInterval": [str(SAMPLE_S), False],
            "MeterValuesSampledData": ["Energy.Active.Import.Register,Power.Active.Import,Current.Import", False],
            "LocalAuthorizeOffline": ["true", False],
            "AllowOfflineTxForUnknownId": ["false", False],
            "AuthorizationCacheEnabled": ["true", False],
            "AuthorizeRemoteTxRequests": ["false", False],
            "FreeVendActive": ["true", False],   # vendor-specific, like many real chargers
            "ChargeProfileMaxStackLevel": ["10", True],
            "NumberOfConnectors": ["1", True],
        }
        if charge_rate:
            self.config["ChargeRate"] = [str(int(HARDWARE_MAX_A)), False]

    def clock(self) -> datetime:
        """What the wallbox believes the time is."""
        return datetime.now(timezone.utc) + timedelta(seconds=self.clock_offset)

    def now(self) -> str:
        return self.clock().isoformat(timespec="seconds")

    def amps(self) -> float:
        return min(self.limit_a, CAR_MAX_A) if self.status == "Charging" else 0.0

    async def set_status(self, status):
        self.status = status
        if self.cp:
            await self.cp.send_status()

    async def update_charging_state(self):
        if self.tx_id is None:
            return
        new = "Charging" if self.limit_a > 0 else "SuspendedEVSE"
        if new != self.status:
            await self.set_status(new)

    async def physics(self):
        while True:
            await asyncio.sleep(SAMPLE_S)
            if self.limit_valid_to and self.clock() >= self.limit_valid_to:
                logging.info("limit of %s A expired (validTo passed) -> back to %s A",
                             self.limit_a, HARDWARE_MAX_A)
                self.limit_a, self.limit_valid_to = HARDWARE_MAX_A, None
                await self.update_charging_state()
            self.energy_wh += self.amps() * VOLTS * 3 * SAMPLE_S / 3600
            if self.cp and self.tx_id is not None:
                try:
                    await self.cp.send_meter()
                except Exception as e:
                    logging.info("could not send meter values: %s", e)
            if self.cp is None:
                logging.info("offline: %s, %.1f A, meter %.0f Wh", self.status, self.amps(), self.energy_wh)


class SimCharger(ChargePoint):
    def __init__(self, cid, ws, box: Wallbox):
        super().__init__(cid, ws)
        self.box = box

    # -- outgoing --------------------------------------------------------
    async def boot(self):
        res = await self.call(call.BootNotification(
            charge_point_vendor="SimVendor", charge_point_model="SimCharger 11kW",
            firmware_version="1.0.0", charge_point_serial_number="SIM-0001"))
        logging.info("boot: %s", res.status)
        # Like a real charger, take the central system's time as our own.
        server_time = datetime.fromisoformat(res.current_time.replace("Z", "+00:00"))
        self.box.clock_offset = (server_time - datetime.now(timezone.utc)).total_seconds()
        await self.send_status()

    async def send_status(self):
        await self.call(call.StatusNotification(connector_id=1, error_code="NoError",
                                                status=self.box.status, timestamp=self.box.now()))

    async def send_meter(self):
        b = self.box
        a = b.amps()
        power = a * VOLTS * 3
        values = [
            {"value": str(round(b.energy_wh)), "measurand": "Energy.Active.Import.Register", "unit": "Wh"},
            {"value": f"{power:.0f}", "measurand": "Power.Active.Import", "unit": "W"},
            *[{"value": f"{a:.1f}", "measurand": "Current.Import", "unit": "A", "phase": p}
              for p in ("L1", "L2", "L3")],
        ]
        await self.call(call.MeterValues(
            connector_id=1, transaction_id=b.tx_id,
            meter_value=[{"timestamp": b.now(), "sampledValue": values}]))

    async def heartbeats(self):
        while True:
            await asyncio.sleep(60)
            await self.call(call.Heartbeat())

    async def start_tx(self, id_tag):
        b = self.box
        await b.set_status("Preparing")
        res = await self.call(call.StartTransaction(
            connector_id=1, id_tag=id_tag, meter_start=round(b.energy_wh), timestamp=b.now()))
        b.tx_id = res.transaction_id
        await b.set_status("Charging" if b.limit_a > 0 else "SuspendedEVSE")

    async def stop_tx(self, reason):
        b = self.box
        await asyncio.sleep(0.3)
        tx, b.tx_id, b.stopping = b.tx_id, None, False
        if tx is None:
            return
        b.status = "Finishing"
        await self.call(call.StopTransaction(
            meter_stop=round(b.energy_wh), timestamp=b.now(), transaction_id=tx, reason=reason))
        await self.send_status()
        if reason == "Remote" and b.car_stays_plugged:
            return
        await b.set_status("Available" if b.available else "Unavailable")

    # -- incoming --------------------------------------------------------
    @on("RemoteStartTransaction")
    async def on_remote_start(self, id_tag, **kw):
        ok = self.box.available and self.box.tx_id is None
        if ok:
            spawn(self.start_tx(id_tag))
        return call_result.RemoteStartTransaction(status="Accepted" if ok else "Rejected")

    @on("RemoteStopTransaction")
    async def on_remote_stop(self, transaction_id):
        ok = transaction_id == self.box.tx_id and not self.box.stopping
        if ok:
            self.box.stopping = True       # a second stop while this one runs is rejected
            spawn(self.stop_tx("Remote"))
        return call_result.RemoteStopTransaction(status="Accepted" if ok else "Rejected")

    @on("SetChargingProfile")
    async def on_set_profile(self, connector_id, cs_charging_profiles):
        b = self.box
        sched = pick(cs_charging_profiles, "charging_schedule", "chargingSchedule", default={})
        periods = pick(sched, "charging_schedule_period", "chargingSchedulePeriod", default=[])
        valid_to = pick(cs_charging_profiles, "valid_to", "validTo")
        if b.charge_rate:
            logging.info("profile accepted and ignored (this charger uses ChargeRate)")
            return call_result.SetChargingProfile(status="Accepted")
        b.limit_a = min(float(periods[0]["limit"]), HARDWARE_MAX_A)
        b.limit_valid_to = datetime.fromisoformat(valid_to.replace("Z", "+00:00")) if valid_to else None
        logging.info("limit set to %s A (valid to %s)", b.limit_a, valid_to or "forever")
        spawn(b.update_charging_state())
        return call_result.SetChargingProfile(status="Accepted")

    @on("ClearChargingProfile")
    async def on_clear_profile(self, **kw):
        if self.box.charge_rate:
            return call_result.ClearChargingProfile(status="Accepted")
        self.box.limit_a, self.box.limit_valid_to = HARDWARE_MAX_A, None
        spawn(self.box.update_charging_state())
        return call_result.ClearChargingProfile(status="Accepted")

    @on("ChangeAvailability")
    async def on_change_availability(self, connector_id, type):
        b = self.box
        b.available = type == "Operative"
        if b.tx_id is None:
            spawn(b.set_status("Available" if b.available else "Unavailable"))
            return call_result.ChangeAvailability(status="Accepted")
        return call_result.ChangeAvailability(status="Scheduled")

    @on("Reset")
    async def on_reset(self, type):
        async def reboot():
            if self.box.tx_id is not None:
                await self.stop_tx("SoftReset" if type == "Soft" else "HardReset")
            if not self.box.charge_rate:       # a configuration key survives a reboot
                self.box.limit_a, self.box.limit_valid_to = HARDWARE_MAX_A, None
            await asyncio.sleep(1)
            await self.boot()
        spawn(reboot())
        return call_result.Reset(status="Accepted")

    @on("TriggerMessage")
    async def on_trigger(self, requested_message, **kw):
        actions = {
            "StatusNotification": self.send_status,
            "MeterValues": self.send_meter,
            "BootNotification": self.boot,
            "Heartbeat": lambda: self.call(call.Heartbeat()),
        }
        fn = actions.get(requested_message)
        if fn is None:
            return call_result.TriggerMessage(status="NotImplemented")
        spawn(fn())
        return call_result.TriggerMessage(status="Accepted")

    @on("GetConfiguration")
    async def on_get_configuration(self, key=None):
        cfg = self.box.config
        wanted = key or list(cfg)
        known = [{"key": k, "readonly": cfg[k][1], "value": cfg[k][0]} for k in wanted if k in cfg]
        unknown = [k for k in wanted if k not in cfg]
        return call_result.GetConfiguration(configuration_key=known, unknown_key=unknown or None)

    @on("ChangeConfiguration")
    async def on_change_configuration(self, key, value):
        cfg = self.box.config
        if key not in cfg:
            return call_result.ChangeConfiguration(status="NotSupported")
        if cfg[key][1]:
            return call_result.ChangeConfiguration(status="Rejected")
        if key == "ChargeRate":
            try:
                amps = int(value)
            except ValueError:
                return call_result.ChangeConfiguration(status="Rejected")
            if not 6 <= amps <= HARDWARE_MAX_A:
                return call_result.ChangeConfiguration(status="Rejected")
            self.box.limit_a, self.box.limit_valid_to = float(amps), None
            logging.info("ChargeRate set to %s A", amps)
            spawn(self.box.update_charging_state())
        cfg[key][0] = value
        return call_result.ChangeConfiguration(status="Accepted")


async def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("url", help="e.g. ws://localhost:9000/SIM1 (last path part = charger id)")
    p.add_argument("--password", help="OCPP_CHARGER_PASSWORD, if the server uses one")
    p.add_argument("--charge-rate", action="store_true",
                   help="act like an evpartner e-Vision: current from the ChargeRate key, profiles ignored")
    args = p.parse_args()
    cid = args.url.rstrip("/").rsplit("/", 1)[-1]
    headers = {}
    if args.password:
        headers["Authorization"] = "Basic " + base64.b64encode(f"{cid}:{args.password}".encode()).decode()

    box = Wallbox(charge_rate=args.charge_rate)
    spawn(box.physics())
    first = True
    while True:
        try:
            async with connect(args.url, subprotocols=["ocpp1.6"], additional_headers=headers) as ws:
                cp = SimCharger(cid, ws, box)
                box.cp = cp
                logging.info("connected to %s", args.url)
                runner = asyncio.create_task(cp.start())
                spawn(cp.boot() if first else cp.send_status())
                first = False
                hb = asyncio.create_task(cp.heartbeats())
                try:
                    await runner
                finally:
                    hb.cancel()
        except (OSError, Exception) as e:
            if box.cp is not None:
                logging.info("lost connection to server (%s); charging on by myself", type(e).__name__)
        box.cp = None
        await asyncio.sleep(5)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s sim: %(message)s")
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
