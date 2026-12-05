"""Simulated OCPP 1.6J charger, for testing the server without a real charger.

    python sim_charger.py ws://localhost:9000/SIM1
    python sim_charger.py ws://raspberrypi.local:9000/SIM1 --password secret

It behaves like a 3-phase 11 kW wallbox with a car plugged in: it accepts remote
start/stop, follows the current limit you set, and reports meter values every 5 s.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import logging
import random
from datetime import datetime, timezone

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


class SimCharger(ChargePoint):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.status = "Available"
        self.available = True
        self.tx_id = None
        self.energy_wh = float(random.randint(100_000, 900_000))
        self.limit_a = HARDWARE_MAX_A
        self.config = {  # key -> [value, readonly]
            "HeartbeatInterval": ["60", False],
            "MeterValueSampleInterval": [str(SAMPLE_S), False],
            "MeterValuesSampledData": ["Energy.Active.Import.Register,Power.Active.Import,Current.Import", False],
            "LocalAuthorizeOffline": ["true", False],
            "AllowOfflineTxForUnknownId": ["false", False],
            "AuthorizeRemoteTxRequests": ["false", False],
            "ChargeProfileMaxStackLevel": ["10", True],
            "NumberOfConnectors": ["1", True],
        }

    # -- outgoing --------------------------------------------------------
    async def boot(self):
        res = await self.call(call.BootNotification(
            charge_point_vendor="SimVendor", charge_point_model="SimCharger 11kW",
            firmware_version="1.0.0", charge_point_serial_number="SIM-0001"))
        logging.info("boot: %s", res.status)
        await self.send_status()

    async def send_status(self):
        await self.call(call.StatusNotification(connector_id=1, error_code="NoError", status=self.status))

    def amps(self) -> float:
        return min(self.limit_a, CAR_MAX_A) if self.status == "Charging" else 0.0

    async def send_meter(self):
        a = self.amps()
        power = a * VOLTS * 3
        values = [
            {"value": str(round(self.energy_wh)), "measurand": "Energy.Active.Import.Register", "unit": "Wh"},
            {"value": f"{power:.0f}", "measurand": "Power.Active.Import", "unit": "W"},
            *[{"value": f"{a:.1f}", "measurand": "Current.Import", "unit": "A", "phase": p}
              for p in ("L1", "L2", "L3")],
        ]
        await self.call(call.MeterValues(
            connector_id=1, transaction_id=self.tx_id,
            meter_value=[{"timestamp": now(), "sampledValue": values}]))

    async def run(self):
        await self.boot()
        ticks = 0
        while True:
            await asyncio.sleep(SAMPLE_S)
            ticks += 1
            self.energy_wh += self.amps() * VOLTS * 3 * SAMPLE_S / 3600
            if self.tx_id is not None:
                await self.send_meter()
            if ticks % 12 == 0:
                await self.call(call.Heartbeat())

    async def start_tx(self, id_tag):
        self.status = "Preparing"
        await self.send_status()
        res = await self.call(call.StartTransaction(
            connector_id=1, id_tag=id_tag, meter_start=round(self.energy_wh), timestamp=now()))
        self.tx_id = res.transaction_id
        self.status = "Charging" if self.limit_a > 0 else "SuspendedEVSE"
        await self.send_status()

    async def stop_tx(self, reason):
        await asyncio.sleep(0.3)
        tx, self.tx_id = self.tx_id, None
        self.status = "Finishing"
        await self.call(call.StopTransaction(
            meter_stop=round(self.energy_wh), timestamp=now(), transaction_id=tx, reason=reason))
        await self.send_status()
        self.status = "Available" if self.available else "Unavailable"
        await self.send_status()

    async def update_charging_state(self):
        if self.tx_id is None:
            return
        new = "Charging" if self.limit_a > 0 else "SuspendedEVSE"
        if new != self.status:
            self.status = new
            await self.send_status()

    # -- incoming --------------------------------------------------------
    @on("RemoteStartTransaction")
    async def on_remote_start(self, id_tag, **kw):
        ok = self.available and self.tx_id is None
        if ok:
            spawn(self.start_tx(id_tag))
        return call_result.RemoteStartTransaction(status="Accepted" if ok else "Rejected")

    @on("RemoteStopTransaction")
    async def on_remote_stop(self, transaction_id):
        ok = transaction_id == self.tx_id
        if ok:
            spawn(self.stop_tx("Remote"))
        return call_result.RemoteStopTransaction(status="Accepted" if ok else "Rejected")

    @on("SetChargingProfile")
    async def on_set_profile(self, connector_id, cs_charging_profiles):
        sched = pick(cs_charging_profiles, "charging_schedule", "chargingSchedule", default={})
        periods = pick(sched, "charging_schedule_period", "chargingSchedulePeriod", default=[])
        self.limit_a = min(float(periods[0]["limit"]), HARDWARE_MAX_A)
        logging.info("limit set to %s A", self.limit_a)
        spawn(self.update_charging_state())
        return call_result.SetChargingProfile(status="Accepted")

    @on("ClearChargingProfile")
    async def on_clear_profile(self, **kw):
        self.limit_a = HARDWARE_MAX_A
        spawn(self.update_charging_state())
        return call_result.ClearChargingProfile(status="Accepted")

    @on("ChangeAvailability")
    async def on_change_availability(self, connector_id, type):
        self.available = type == "Operative"
        if self.tx_id is None:
            self.status = "Available" if self.available else "Unavailable"
            spawn(self.send_status())
            return call_result.ChangeAvailability(status="Accepted")
        return call_result.ChangeAvailability(status="Scheduled")

    @on("Reset")
    async def on_reset(self, type):
        async def reboot():
            if self.tx_id is not None:
                await self.stop_tx("SoftReset" if type == "Soft" else "HardReset")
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
        wanted = key or list(self.config)
        known = [{"key": k, "readonly": self.config[k][1], "value": self.config[k][0]}
                 for k in wanted if k in self.config]
        unknown = [k for k in wanted if k not in self.config]
        return call_result.GetConfiguration(configuration_key=known, unknown_key=unknown or None)

    @on("ChangeConfiguration")
    async def on_change_configuration(self, key, value):
        if key not in self.config:
            return call_result.ChangeConfiguration(status="NotSupported")
        if self.config[key][1]:
            return call_result.ChangeConfiguration(status="Rejected")
        self.config[key][0] = value
        return call_result.ChangeConfiguration(status="Accepted")


async def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("url", help="e.g. ws://localhost:9000/SIM1 (last path part = charger id)")
    p.add_argument("--password", help="OCPP_CHARGER_PASSWORD, if the server uses one")
    args = p.parse_args()
    cid = args.url.rstrip("/").rsplit("/", 1)[-1]
    headers = {}
    if args.password:
        headers["Authorization"] = "Basic " + base64.b64encode(f"{cid}:{args.password}".encode()).decode()
    async with connect(args.url, subprotocols=["ocpp1.6"], additional_headers=headers) as ws:
        cp = SimCharger(cid, ws)
        await asyncio.gather(cp.start(), cp.run())


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s sim: %(message)s")
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
