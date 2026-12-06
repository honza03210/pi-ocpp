"""Tests for charger identity, sessions, meter data, multiple connectors,
settings, the health check and the database.

    python -m unittest discover -s tests -v
"""
from __future__ import annotations

import asyncio
import base64
import socket
import sqlite3
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from ocpp.v16 import call
from websockets.exceptions import InvalidStatus

from test_sim import CID, SimTestCase, eventually  # noqa: E402  (also sets up sys.path)

from app import Config, ConfigError, ensure_ui_password, fail_url  # noqa: E402
from chargepoint import Charger, lease_renew_interval  # noqa: E402
from sim_charger import Wallbox  # noqa: E402
from store import MIGRATIONS, AsyncStore, Store  # noqa: E402


def iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


async def refused(port: int, cid: str, **kw) -> int:
    """Connect as `cid` and return the close code the server answers with."""
    from websockets.asyncio.client import connect
    ws = await connect(f"ws://127.0.0.1:{port}/{cid}", subprotocols=["ocpp1.6"], **kw)
    await asyncio.wait_for(ws.wait_closed(), 10)
    return ws.close_code


def _loopback_alias_works() -> bool:
    """127.0.0.2 works out of the box on Linux; macOS needs `sudo ifconfig lo0 alias 127.0.0.2`."""
    try:
        with socket.socket() as s:
            s.bind(("127.0.0.2", 0))
        return True
    except OSError:
        return False


needs_second_address = unittest.skipUnless(
    _loopback_alias_works(), "needs 127.0.0.2 (on macOS: sudo ifconfig lo0 alias 127.0.0.2)")


def basic(user: str, password: str) -> dict:
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"additional_headers": {"Authorization": "Basic " + token}}


class ChargerIdentityTests(SimTestCase):
    """8. Nobody can take over a charger's connection or flood the charger list."""

    async def test_password_login_must_use_the_charger_id(self):
        await self.start_server(charger_password="pw")
        with self.assertRaises(InvalidStatus):
            await self.connect_sim(**basic("OTHER", "pw"))
        with self.assertRaises(InvalidStatus):
            await self.connect_sim(**basic(CID, "wrong"))
        await self.connect_sim(**basic(CID, "pw"))
        self.assertTrue(self.charger.online)

    @needs_second_address
    async def test_live_charger_cannot_be_pushed_out_from_another_address(self):
        await self.start_server()
        real = await self.connect_sim()
        original = self.charger
        self.assertEqual(await refused(self.port, CID, local_addr=("127.0.0.2", 0)), 1008)
        self.assertIs(self.charger, original)
        self.assertTrue(original.online)
        await real.call(call.Heartbeat())   # the real charger is still connected

    @needs_second_address
    async def test_charger_replaces_its_own_dead_connection(self):
        await self.start_server()
        await self.connect_sim()
        first = self.charger
        # Same address: a charger reconnecting (its old socket may be half-open).
        await self.connect_sim(boot=False)
        await eventually(lambda: self.charger is not first, what="new connection used")
        self.assertFalse(first.online)
        # From another address, but the old socket no longer answers pings.
        second = self.charger
        with mock.patch("app.CentralSystem._still_alive", return_value=False):
            await self.connect_sim(local_addr=("127.0.0.2", 0), boot=False)
            await eventually(lambda: self.charger is not second, what="dead connection replaced")

    async def test_number_of_unknown_chargers_is_capped(self):
        await self.start_server()
        with mock.patch("app.MAX_CHARGERS", 2):
            await self.connect_sim(cid="A")
            await self.connect_sim(cid="B")
            self.assertEqual(await refused(self.port, "C"), 1008)
        self.assertEqual(set(self.cs.chargers), {"A", "B"})

    async def test_silent_connections_are_forgotten(self):
        await self.start_server()
        from websockets.asyncio.client import connect
        ws = await connect(f"ws://127.0.0.1:{self.port}/PROBE", subprotocols=["ocpp1.6"])
        await eventually(lambda: "PROBE" in self.cs.chargers, what="probe registered")
        await ws.close()
        await eventually(lambda: "PROBE" not in self.cs.chargers, what="probe forgotten")


class SessionTests(SimTestCase):
    """9 and 10. Sessions belong to their charger; repeats don't make new ones."""

    async def test_fresh_database_starts_ids_far_from_1(self):
        await self.start_server()
        await self.connect_sim()
        await self.charger.remote_start(1)
        await eventually(lambda: 1 in self.charger.transactions, what="session")
        self.assertGreater(self.charger.transactions[1]["transaction_id"], 1_000_000)

    async def test_stop_transaction_only_touches_own_sessions(self):
        await self.start_server()
        await self.connect_sim(cid=CID)
        other = await self.connect_sim(cid="SIM2")
        await self.charger.remote_start(1)
        await eventually(lambda: 1 in self.charger.transactions, what="session")
        tx_id = self.charger.transactions[1]["transaction_id"]
        await other.call(call.StopTransaction(meter_stop=5, timestamp=iso(datetime.now(timezone.utc)),
                                              transaction_id=tx_id, reason="Local"))
        row = await self.session_row(tx_id)
        self.assertIsNone(row["stop_ts"])
        self.assertIn(1, self.charger.transactions)

    async def test_repeated_start_transaction_gets_the_same_id(self):
        await self.start_server()
        sim = await self.connect_sim()
        msg = dict(connector_id=1, id_tag="card", meter_start=1000, timestamp="2026-12-05T10:00:00+00:00")
        first = await sim.call(call.StartTransaction(**msg))
        again = await sim.call(call.StartTransaction(**msg))
        self.assertEqual(first.transaction_id, again.transaction_id)
        sessions = await self.cs.store.recent_sessions(10)
        self.assertEqual(len(sessions), 1)
        self.assertIsNone(sessions[0]["stop_ts"])


class MeterTests(SimTestCase):
    """11. Meter samples: time order, replays, suspended states, phases, session energy."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.start_server()
        self.sim = await self.connect_sim()

    async def send(self, *samples):
        """samples: (datetime, {measurand: value, ...}) pairs, sent in one MeterValues."""
        mv = [{"timestamp": iso(ts), "sampledValue": [
            {"measurand": m, "value": str(v), "unit": {"Energy.Active.Import.Register": "Wh",
                                                       "Power.Active.Import": "W"}.get(m, "A"),
             **({"phase": m.split("@")[1]} if "@" in m else {})} for m, v in values.items()]}
              for ts, values in samples]
        for entry in mv:
            for sv in entry["sampledValue"]:
                sv["measurand"] = sv["measurand"].split("@")[0]
                if sv["measurand"] == "Voltage":
                    sv["unit"] = "V"
        await self.sim.call(call.MeterValues(connector_id=1, meter_value=mv))

    @property
    def meter(self) -> dict:
        return self.charger.meter[1]

    async def raw(self, payload: dict):
        """Sends a MeterValues frame as is, bypassing the simulator's own schema checks."""
        from ocpp.messages import Call
        msg = Call(unique_id=f"raw-{id(payload)}", action="MeterValues", payload=payload)
        await self.sim._send(msg.to_json())
        return await self.sim._get_specific_response(msg.unique_id, 5)

    async def test_a_reading_outside_a_session_with_a_null_transaction_is_accepted(self):
        # exactly what the e-Vision sends after TriggerMessage(MeterValues) with no car charging
        res = await self.raw({"connectorId": 1, "transactionId": None, "meterValue": [{
            "timestamp": iso(datetime.now(timezone.utc)), "sampledValue": [
                {"value": "0", "context": "Sample.Periodic", "measurand": "Energy.Active.Import.Register", "unit": "Wh", "location": "Outlet"},
                {"value": "0", "context": "Sample.Periodic", "measurand": "Power.Active.Import", "unit": "W", "location": "Outlet"}]}]})
        self.assertEqual(type(res).__name__, "CallResult")
        self.assertEqual(self.meter["power_w"], 0)

    async def test_a_malformed_reading_is_still_refused(self):
        for bad in ({"connectorId": "1", "meterValue": []}, {"connectorId": 1}, {"connectorId": 1, "meterValue": "x"}):
            res = await self.raw(bad)
            self.assertEqual(type(res).__name__, "CallError", bad)
        # junk entries inside an otherwise good frame are dropped, the rest applies
        res = await self.raw({"connectorId": 1, "meterValue": [7, {"timestamp": iso(datetime.now(timezone.utc)),
              "sampledValue": [5, {"value": 3, "measurand": "Power.Active.Import"}, {"value": "1500", "measurand": "Power.Active.Import", "unit": "W"}]}]})
        self.assertEqual(type(res).__name__, "CallResult")
        self.assertEqual(self.meter["power_w"], 1500)

    async def test_samples_apply_in_time_order_and_are_not_merged(self):
        now = datetime.now(timezone.utc)
        # Newest first in the message; per-phase power must not be summed across samples.
        await self.send((now, {"Power.Active.Import@L1": 2000, "Energy.Active.Import.Register": 2000}),
                        (now - timedelta(seconds=30), {"Power.Active.Import@L1": 1000,
                                                        "Power.Active.Import@L2": 1000,
                                                        "Power.Active.Import@L3": 1000,
                                                        "Energy.Active.Import.Register": 1900}))
        self.assertEqual(self.meter["power_w"], 2000)
        self.assertEqual(self.meter["energy_wh"], 2000)
        # The newest sample's time (the server may stamp it on arrival, a moment later).
        updated = datetime.fromisoformat(self.meter["updated"])
        self.assertLessEqual(abs((updated - now).total_seconds()), 2)

    async def test_replayed_old_samples_do_not_overwrite_live_values(self):
        now = datetime.now(timezone.utc)
        await self.send((now, {"Power.Active.Import": 7000, "Energy.Active.Import.Register": 2000}))
        await self.send((now - timedelta(hours=2), {"Power.Active.Import": 1000,
                                                    "Energy.Active.Import.Register": 500}))
        self.assertEqual(self.meter["power_w"], 7000)
        self.assertEqual(self.meter["energy_wh"], 2000)

    async def test_history_updates_energy_but_not_live_power(self):
        old = datetime.now(timezone.utc) - timedelta(hours=1)
        await self.send((old, {"Power.Active.Import": 9000, "Energy.Active.Import.Register": 3000}))
        self.assertEqual(self.meter["energy_wh"], 3000)
        self.assertNotIn("power_w", self.meter)

    async def test_suspended_connector_shows_no_power(self):
        await self.send((datetime.now(timezone.utc), {"Power.Active.Import": 7000, "Current.Import@L1": 10}))
        await self.sim.call(call.StatusNotification(connector_id=1, error_code="NoError", status="SuspendedEV"))
        self.assertEqual(self.meter["power_w"], 0)
        self.assertNotIn("current_a", self.meter)

    async def test_voltage_phases_are_kept_apart(self):
        await self.send((datetime.now(timezone.utc), {"Voltage@L1-N": 230, "Voltage@L1-L2": 400}))
        self.assertEqual(self.meter["voltage_v"], {"L1-N": 230, "L1-L2": 400})

    async def test_session_energy_is_zero_until_first_reading(self):
        before = datetime.now(timezone.utc) - timedelta(minutes=1)
        await self.send((before, {"Energy.Active.Import.Register": 5000}))
        # A status the server asks for on connect must not say the connector is idle,
        # or the session below gets closed as never stopped.
        self.sim.box.status = "Charging"
        await self.sim.call(call.StartTransaction(connector_id=1, id_tag="x", meter_start=5200,
                                                  timestamp=iso(datetime.now(timezone.utc))))
        session = self.charger.to_dict()["connectors"][0]["session"]
        self.assertEqual(session["energy_wh"], 0)
        await self.send((datetime.now(timezone.utc) + timedelta(seconds=1),
                         {"Energy.Active.Import.Register": 5450}))
        session = self.charger.to_dict()["connectors"][0]["session"]
        self.assertEqual(session["energy_wh"], 250)


class MultiConnectorTests(SimTestCase):
    """12. Two-connector chargers: every connector is limited; no borrowed readings."""

    def two_connector_box(self) -> Wallbox:
        box = Wallbox()
        box.config["NumberOfConnectors"] = ["2", True]
        return box

    async def test_limit_goes_to_every_connector_when_0_is_refused(self):
        await self.start_server()
        sim = await self.connect_sim(box=self.two_connector_box())
        await eventually(lambda: self.charger.num_connectors == 2, what="connector count read")
        sim.reject_connector_0 = True
        await self.charger.set_limit(8)
        self.assertEqual(sorted(op[3] for op in sim.sets()), [1, 2])
        sim.ops.clear()
        await self.charger.set_limit(10)   # remembered: straight to the connectors
        self.assertEqual(sorted(op[3] for op in sim.sets()), [1, 2])

    async def test_charger_meter_is_not_shown_as_a_connectors_own(self):
        await self.start_server()
        sim = await self.connect_sim(box=self.two_connector_box())
        await eventually(lambda: self.charger.num_connectors == 2, what="connector count read")
        await sim.call(call.MeterValues(connector_id=0, meter_value=[{
            "timestamp": iso(datetime.now(timezone.utc)),
            "sampledValue": [{"measurand": "Power.Active.Import", "value": "5000", "unit": "W"}]}]))
        connectors = self.charger.to_dict()["connectors"]
        self.assertEqual([c["id"] for c in connectors], [1, 2])
        self.assertTrue(all(c["meter"] == {} for c in connectors))

    async def test_single_connector_still_uses_charger_meter(self):
        await self.start_server()
        sim = await self.connect_sim()
        await sim.call(call.MeterValues(connector_id=0, meter_value=[{
            "timestamp": iso(datetime.now(timezone.utc)),
            "sampledValue": [{"measurand": "Power.Active.Import", "value": "5000", "unit": "W"}]}]))
        self.assertEqual(self.charger.to_dict()["connectors"][0]["meter"]["power_w"], 5000)


class EVisionStopTests(SimTestCase):
    """The e-Vision's StopTransaction: "transactionId":, with no value, and times without a zone."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.start_server()
        self.sim = await self.connect_sim()

    async def start(self) -> int:
        await asyncio.sleep(0.3)            # the connection checks (triggered status) are done
        self.sim.box.status = "Charging"    # a status the Pi asks for now won't end the session
        res = await self.sim.call(call.StartTransaction(
            connector_id=1, id_tag="FreeChargingIdTag", meter_start=0, timestamp="2026-12-06T10:22:40.830"))
        return res.transaction_id

    async def frame(self, text: str):
        await self.sim._send(text)
        return await self.sim._get_specific_response("raw-stop", 5)

    async def test_the_start_time_without_a_zone_is_taken_as_utc(self):
        await self.start()
        self.assertEqual(self.charger.transactions[1]["start"], "2026-12-06T10:22:40.830+00:00")
        rows = await self.cs.store.open_sessions(CID)
        self.assertEqual(rows[0]["start_ts"], "2026-12-06T10:22:40.830+00:00")

    async def test_a_stop_with_the_id_missing_still_ends_the_session(self):
        tx = await self.start()
        res = await self.frame('[2,"raw-stop","StopTransaction",{"idTag":"FreeChargingIdTag","meterStop":80,'
                               '"reason":"Remote","transactionId":,"timestamp":"2026-12-06T10:25:17.474",'
                               '"transactionData":[{"timestamp":"2026-12-06T10:25:17.474","sampledValue":'
                               '[{"context":"Transaction.Begin","measurand":"Energy.Active.Import.Register","unit":"Wh","value":"0"}]}]}]')
        self.assertEqual(type(res).__name__, "CallResult")
        self.assertNotIn(1, self.charger.transactions)
        row = self.cs.store.sync._db.execute("SELECT stop_ts, meter_stop, stop_reason FROM sessions WHERE id = ?", (tx,)).fetchone()
        self.assertEqual(tuple(row), ("2026-12-06T10:25:17.474+00:00", 80, "Remote"))

    async def test_a_really_broken_message_is_still_refused(self):
        await self.start()
        await self.sim._send('[2,"raw-stop","StopTransaction",{"meterStop":,,}]')
        await asyncio.sleep(0.3)
        self.assertIn(1, self.charger.transactions)
        self.assertTrue(self.charger.online)

    async def test_finishing_without_a_stop_ends_the_session(self):
        self.charger.STOP_WAIT_S = 0.05
        tx = await self.start()
        # the status as the charger would report it, without the simulator moving on to Available
        self.charger.connectors[1] = {"status": "Finishing", "error_code": "NoError"}
        await self.charger._stop_not_received(1, tx)
        self.assertNotIn(1, self.charger.transactions)
        row = self.cs.store.sync._db.execute("SELECT stop_reason FROM sessions WHERE id = ?", (tx,)).fetchone()
        self.assertEqual(row[0], "Other")

    def test_old_sessions_get_a_zone(self):
        db = sqlite3.connect(":memory:")
        for m in MIGRATIONS[:3]:
            db.executescript(m)
        db.execute("INSERT INTO sessions (charger_id, connector_id, id_tag, start_ts, stop_ts, meter_start) VALUES "
                   "('9', 1, 't', '2026-12-06T10:22:40.830', '2026-12-06T11:00:00Z', 0), "
                   "('9', 1, 't', '2026-12-05T10:00:00+01:00', NULL, 0)")
        db.executescript(MIGRATIONS[3])
        self.assertEqual([tuple(r) for r in db.execute("SELECT start_ts, stop_ts FROM sessions ORDER BY id")],
                         [("2026-12-06T10:22:40.830+00:00", "2026-12-06T11:00:00Z"), ("2026-12-05T10:00:00+01:00", None)])


class LiveReadingTests(SimTestCase):
    """While a page is on screen and the car charges, the Pi asks for a reading every few seconds."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        with mock.patch.object(Charger, "LIVE_EVERY_S", 0.2):
            await self.start_server()
            self.sim = await self.connect_sim()
        self.charger.LIVE_EVERY_S, self.charger.WATCH_S = 0.2, 1.0
        await asyncio.sleep(0.3)
        self.sim.box.status = "Charging"
        await self.sim.call(call.StartTransaction(connector_id=1, id_tag="t", meter_start=0,
                                                  timestamp=datetime.now(timezone.utc).isoformat()))
        await self.sim.call(call.StatusNotification(connector_id=1, error_code="NoError", status="Charging"))
        self.triggers = 0
        real = Charger.trigger

        async def counting(cp, message, connector_id=None):
            if message == "MeterValues":
                self.triggers += 1
            return await real(cp, message, connector_id)
        patcher = mock.patch.object(Charger, "trigger", counting)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_readings_come_often_only_while_watched(self):
        await asyncio.sleep(1.0)
        self.assertEqual(self.triggers, 0)              # nobody watching
        before = len(self.charger.events)
        self.charger.watch()
        await asyncio.sleep(0.9)
        self.assertGreaterEqual(self.triggers, 2)
        self.assertIsNotNone(self.charger.meter[1].get("energy_wh"))
        # the requests and readings stay out of the message log
        self.assertFalse([e for e in list(self.charger.events)[before:] if "MeterValues" in e["msg"]])
        await asyncio.sleep(1.2)                         # the page went away
        n = self.triggers
        await asyncio.sleep(0.6)
        self.assertEqual(self.triggers, n)


class LoginGuardTests(unittest.TestCase):
    def test_locks_after_the_tries_and_opens_again(self):
        from app import LoginGuard
        g = LoginGuard()
        for i in range(LoginGuard.TRIES - 1):
            self.assertFalse(g.failed("a", f"p{i}", now=i))
        self.assertTrue(g.failed("a", "p last", now=20))
        self.assertGreater(g.locked_for("a", now=21), 0)
        self.assertEqual(g.locked_for("b", now=21), 0)
        self.assertEqual(g.locked_for("a", now=20 + LoginGuard.LOCK_S + 1), 0)

    def test_the_same_wrong_password_again_is_not_another_try(self):
        # a tab with an old saved password polls every 3 s
        from app import LoginGuard
        g = LoginGuard()
        for i in range(50):
            self.assertFalse(g.failed("a", "old", now=i * 3))
        self.assertEqual(g.locked_for("a", now=151), 0)
        for i in range(LoginGuard.TRIES - 2):
            self.assertFalse(g.failed("a", f"guess{i}", now=160 + i))
        self.assertTrue(g.failed("a", "one more", now=200))

    def test_old_failures_are_forgotten(self):
        from app import LoginGuard
        g = LoginGuard()
        for i in range(LoginGuard.TRIES - 1):
            g.failed("a", f"p{i}", now=i)
        self.assertFalse(g.failed("a", "p new", now=LoginGuard.WINDOW_S + 100))

    def test_the_tunnel_header_is_believed_only_from_this_machine(self):
        from app import client_ip
        req = lambda remote, ip: mock.Mock(remote=remote, headers={"CF-Connecting-IP": ip})
        self.assertEqual(client_ip(req("127.0.0.1", "203.0.113.7")), "203.0.113.7")
        self.assertEqual(client_ip(req("192.168.0.50", "203.0.113.7")), "192.168.0.50")
        self.assertEqual(client_ip(mock.Mock(remote="::1", headers={})), "::1")


class CarFullTests(SimTestCase):
    """A car that stops taking power (full): noted, whether the charger says SuspendedEV or
    keeps saying Charging at 0 W."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.start_server()
        self.sim = await self.connect_sim()
        await asyncio.sleep(0.3)
        self.sim.box.status = "Charging"
        await self.sim.call(call.StartTransaction(connector_id=1, id_tag="t", meter_start=0,
                                                  timestamp=(datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()))
        await self.status("Charging")

    async def status(self, st):
        await self.sim.call(call.StatusNotification(connector_id=1, error_code="NoError", status=st))

    async def power(self, w):
        await self.sim.call(call.MeterValues(connector_id=1, meter_value=[{
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "sampledValue": [{"measurand": "Power.Active.Import", "value": str(w), "unit": "W"}]}]))

    def idle(self):
        return self.charger.to_dict()["connectors"][0]["idle_since"]

    async def test_charging_at_zero_watts_is_noted_and_cleared(self):
        await self.power(2100)
        self.assertIsNone(self.idle())
        await self.power(0)
        since = self.idle()
        self.assertIsNotNone(since)
        await self.power(20)
        self.assertEqual(self.idle(), since)          # still idle: the time it started stays
        await self.power(2100)
        self.assertIsNone(self.idle())

    async def test_suspended_ev_is_noted(self):
        await self.status("SuspendedEV")
        self.assertIsNotNone(self.idle())
        await self.status("Charging")
        self.assertIsNone(self.idle())                # no reading yet: not idle

    async def test_the_phone_hears_once_that_the_car_is_full(self):
        sent = []
        self.charger.notifier = mock.Mock(lang="cs")
        self.charger._notify = lambda kind, **v: sent.append((kind, v))
        self.charger.FULL_AFTER_S = 0.1
        await self.sim.call(call.MeterValues(connector_id=1, meter_value=[{
            "timestamp": datetime.now(timezone.utc).isoformat(), "sampledValue": [
                {"measurand": "Energy.Active.Import.Register", "value": "5400", "unit": "Wh"},
                {"measurand": "Power.Active.Import", "value": "2100", "unit": "W"}]}]))
        await self.power(0)
        await asyncio.sleep(0.3)
        self.assertEqual([k for k, _ in sent], ["full"])
        self.assertEqual(sent[0][1]["kwh"], "5,4")
        await self.power(1500)                         # tops up a little, stops again
        await self.power(0)
        await asyncio.sleep(0.3)
        self.assertEqual(len(sent), 1)

    async def test_no_full_message_for_a_car_that_never_charged(self):
        sent = []
        self.charger._notify = lambda kind, **v: sent.append(kind)
        self.charger.FULL_AFTER_S = 0.1
        await self.power(0)
        await asyncio.sleep(0.3)
        self.assertEqual(sent, [])

    async def test_not_while_paused_or_after_the_session(self):
        await self.charger.set_limit(0)               # a pause takes power away, the car didn't refuse it
        await self.status("SuspendedEVSE")
        await self.status("SuspendedEV")
        self.assertIsNone(self.idle())


class BrowserOnOcppPortTests(SimTestCase):
    """http://charge.local/ hits an OCPP port (80): a browser is sent to the web page."""

    async def http(self, host: str) -> tuple[int, str]:
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        writer.write(f"GET / HTTP/1.1\r\nHost: {host}\r\n\r\n".encode())
        await writer.drain()
        head = (await asyncio.wait_for(reader.read(4096), 5)).decode()
        writer.close()
        status = int(head.split()[1])
        location = next((line.split(": ", 1)[1].strip() for line in head.split("\r\n") if line.lower().startswith("location:")), "")
        return status, location

    async def test_a_browser_is_sent_to_the_web_page(self):
        await self.start_server(web_port=8080)
        self.assertEqual(await self.http("charge.local"), (302, "http://charge.local:8080/"))
        self.assertEqual(await self.http("192.168.31.148:80"), (302, "http://192.168.31.148:8080/"))
        self.assertEqual(await self.http("[fd7a::1]:80"), (302, "http://[fd7a::1]:8080/"))
        self.assertEqual((await self.http("evil.example/x\"><script>"))[0], 400)

    async def test_a_charger_still_connects(self):
        await self.start_server(web_port=8080)
        await self.connect_sim()
        self.assertTrue(self.charger.online)


class LivenessTests(SimTestCase):
    """A charger that's gone without closing the link is noticed in about a minute."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        for name, value in (("SILENCE_S", 0.4), ("PROBE_WAIT_S", 0.4), ("LIVENESS_TICK_S", 0.05)):
            p = mock.patch.object(Charger, name, value)
            p.start()
            self.addCleanup(p.stop)
        await self.start_server()
        self.sim = await self.connect_sim()

    async def test_the_heartbeat_is_shortened_on_connect(self):
        await eventually(lambda: self.sim.box.config["HeartbeatInterval"][0] == "30", what="HeartbeatInterval 30")

    async def test_a_quiet_charger_that_answers_stays_online(self):
        await asyncio.sleep(1.5)                       # several silences, each answered by a heartbeat
        self.assertTrue(self.charger.online)

    async def test_a_charger_that_went_silent_is_dropped(self):
        async def deaf(raw):                           # power or Wi-Fi lost: nothing comes back
            return None
        self.sim.route_message = deaf
        await eventually(lambda: not self.charger.online, what="offline", timeout=5)
        # offline since it was last heard from, not since the Pi noticed
        heard = datetime.fromisoformat(self.charger.last_seen)
        self.assertLess((self.charger.offline_at - heard).total_seconds(), 0.1)


class ConfigTests(unittest.TestCase):
    """13. Settings are checked, with every problem reported at once."""

    def test_defaults_and_empty_values(self):
        cfg = Config.from_env({"MIN_AMPS": "", "HEARTBEAT_INTERVAL": " "})
        self.assertEqual((cfg.min_amps, cfg.heartbeat_interval, cfg.db_path), (6.0, 60, "ocpp.db"))

    def test_state_directory_is_the_default_database_location(self):
        cfg = Config.from_env({"STATE_DIRECTORY": "/var/lib/ocpp-server"})
        self.assertEqual(cfg.db_path, "/var/lib/ocpp-server/ocpp.db")
        cfg = Config.from_env({"STATE_DIRECTORY": "/x", "DB_PATH": "/y/z.db"})
        self.assertEqual(cfg.db_path, "/y/z.db")

    def test_profile_kind_is_case_insensitive(self):
        self.assertEqual(Config.from_env({"PROFILE_KIND": "absolute"}).profile_kind, "Absolute")

    def test_bad_values_are_all_reported(self):
        with self.assertRaises(ConfigError) as ctx:
            Config.from_env({"MIN_AMPS": "20", "MAX_AMPS": "16", "PROFILE_KIND": "Rel",
                             "HEARTBEAT_INTERVAL": "abc", "LIMIT_LEASE_MINUTES": "-5",
                             "REAPPLY_LIMIT": "maybe", "LOG_LEVEL": "chatty",
                             "HEALTHCHECK_URL": "hc-ping.com/abc", "WEB_PORT": "70000"})
        text = "\n".join(ctx.exception.errors)
        for name in ("MIN_AMPS", "PROFILE_KIND", "HEARTBEAT_INTERVAL", "LIMIT_LEASE_MINUTES",
                     "REAPPLY_LIMIT", "LOG_LEVEL", "HEALTHCHECK_URL", "WEB_PORT"):
            self.assertIn(name, text)

    def test_nan_is_rejected(self):
        with self.assertRaises(ConfigError):
            Config.from_env({"MAX_AMPS": "nan"})


class HealthTests(SimTestCase):
    """14. Failure URL keeps its query; every charger counts."""

    def test_fail_url(self):
        self.assertEqual(fail_url("https://hc-ping.com/abc"), "https://hc-ping.com/abc/fail")
        self.assertEqual(fail_url("https://hc-ping.com/abc/"), "https://hc-ping.com/abc/fail")
        self.assertEqual(fail_url("https://hc-ping.com/abc?rid=1"), "https://hc-ping.com/abc/fail?rid=1")

    async def test_one_offline_charger_is_reported_even_if_another_is_online(self):
        await self.start_server(healthcheck_grace=0)
        await self.connect_sim(cid="A")
        b = await self.connect_sim(cid="B")
        self.assertIsNone(self.cs.health_problem())
        await b._connection.close()
        await eventually(lambda: not self.cs.chargers["B"].online, what="B offline")
        self.assertEqual(self.cs.health_problem(), "charger offline: B")

    async def test_allowed_charger_that_never_connects_is_reported(self):
        await self.start_server(healthcheck_grace=0, allowed_chargers={"A", "GARAGE"})
        await self.connect_sim(cid="A")
        self.assertEqual(self.cs.health_problem(), "charger offline: GARAGE")

    async def test_grace_time_applies(self):
        await self.start_server(healthcheck_grace=300)
        sim = await self.connect_sim(cid="A")
        await sim._connection.close()
        await eventually(lambda: not self.cs.chargers["A"].online, what="A offline")
        self.assertIsNone(self.cs.health_problem())


class StoreTests(unittest.IsolatedAsyncioTestCase):
    """15. WAL, schema version, old databases, and the worker thread."""

    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = str(Path(self.tmp.name) / "t.db")

    def test_wal_and_schema_version(self):
        store = Store(self.path)
        self.assertEqual(store._db.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self.assertEqual(store._db.execute("PRAGMA user_version").fetchone()[0], len(MIGRATIONS))
        store.close()

    def test_database_from_before_versioning_is_kept(self):
        db = sqlite3.connect(self.path)
        db.executescript(MIGRATIONS[0])
        db.execute("INSERT INTO sessions (charger_id, connector_id, start_ts, meter_start) "
                   "VALUES ('X', 1, '2025-01-01T00:00:00+00:00', 0)")
        db.commit()
        db.close()
        store = Store(self.path)
        self.assertEqual(store._db.execute("PRAGMA user_version").fetchone()[0], len(MIGRATIONS))
        self.assertEqual([s["id"] for s in store.recent_sessions()], [1])
        tx_id, _ = store.start_session("X", 2, None, "2025-01-02T00:00:00+00:00", 0)
        self.assertEqual(tx_id, 2)   # an existing database keeps counting from where it was
        store.close()

    def test_negative_energy_is_unknown(self):
        store = Store(self.path)
        tx_id, _ = store.start_session("X", 1, None, "2025-01-01T00:00:00+00:00", 9000)
        store.stop_session("X", tx_id, "2025-01-01T01:00:00+00:00", 100, "Local")
        self.assertIsNone(store.recent_sessions()[0]["energy_wh"])
        store.close()

    async def test_async_store_runs_on_one_worker_thread(self):
        store = AsyncStore(Store(self.path))
        threads = set()
        real = store.sync.get_setting

        def spy(key):
            threads.add(threading.current_thread().name)
            time.sleep(0.01)
            return real(key)

        with mock.patch.object(store.sync, "get_setting", side_effect=spy):
            await asyncio.gather(*(store.get_setting("k") for _ in range(5)))
        self.assertEqual(len(threads), 1)
        self.assertNotEqual(threads, {threading.main_thread().name})
        store.close()



class UiPasswordTests(unittest.TestCase):
    """18. A generated UI password is made once, kept private, and reused."""

    def test_generated_once_and_reused(self):
        import os
        import stat
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "ocpp.db")
            pw, path, created = ensure_ui_password(db)
            self.assertTrue(created)
            self.assertGreaterEqual(len(pw), 16)
            self.assertEqual(path, Path(tmp).resolve() / "ui_password")
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
            again, _, created = ensure_ui_password(db)
            self.assertEqual((again, created), (pw, False))


class LeaseIntervalTests(unittest.TestCase):
    """20. Renewals come often enough for short leases too."""

    def test_quarter_of_the_lease(self):
        self.assertEqual(lease_renew_interval(1), 15)
        self.assertEqual(lease_renew_interval(5), 75)
        self.assertEqual(lease_renew_interval(60), 900)


class NamelessConfigKeyTests(SimTestCase):
    """19. A configuration key without a name doesn't break the configuration list."""

    async def test_nameless_keys_are_left_out(self):
        await self.start_server()
        box = Wallbox()
        box.config[""] = ["x", False]
        await self.connect_sim(box=box)
        keys = [k["key"] for k in (await self.charger.get_configuration())["keys"]]
        self.assertNotIn("", keys)
        self.assertIn("HeartbeatInterval", keys)


if __name__ == "__main__":
    unittest.main()
