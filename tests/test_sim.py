"""End-to-end tests: the real server talking to the simulated charger over a socket.

    python -m unittest discover -s tests -v
"""
from __future__ import annotations

import asyncio
import logging
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ocpp.routing import on  # noqa: E402
from ocpp.v16 import call, call_result  # noqa: E402
from websockets.asyncio.client import connect  # noqa: E402
from websockets.asyncio.server import serve  # noqa: E402

import chargepoint  # noqa: E402
from app import CentralSystem, Config  # noqa: E402
from chargepoint import Charger, CommandError  # noqa: E402
from sim_charger import HARDWARE_MAX_A, SimCharger, Wallbox, now  # noqa: E402
from store import AsyncStore, Store  # noqa: E402

# The real charger needs a few seconds between a current change and a start; tests don't.
Charger.START_SETTLE_S = 0.05
Charger.PLUG_START_S = 0.1

CID = "SIM1"
REAL_CLOCK_SYNCED = chargepoint.clock_synced   # before the tests patch it

# Several tests inject failures on purpose; keep their (expected) error logs quiet.
for _name in ("ocpp-server", "ocpp", "asyncio", "websockets"):
    logging.getLogger(_name).setLevel(logging.CRITICAL)


class RecordingSim(SimCharger):
    """The simulator, plus a record of the profile commands it got, an optional
    delay before answering them, and a switch to reject them."""

    def __init__(self, cid, ws, box):
        super().__init__(cid, ws, box)
        self.ops: list[tuple] = []
        self.delay = 0.0
        self.reject_profiles = False
        self.reject_connector_0 = False   # like chargers that only take per-connector profiles

    @on("SetChargingProfile")
    async def on_set_profile(self, connector_id, cs_charging_profiles):
        await asyncio.sleep(self.delay)
        if self.reject_profiles or (self.reject_connector_0 and connector_id == 0):
            return call_result.SetChargingProfile(status="Rejected")
        res = await super().on_set_profile(connector_id, cs_charging_profiles)
        self.ops.append(("set", self.box.limit_a, self.box.limit_valid_to, connector_id))
        return res

    @on("ClearChargingProfile")
    async def on_clear_profile(self, **kw):
        await asyncio.sleep(self.delay)
        res = await super().on_clear_profile(**kw)
        self.ops.append(("clear",))
        return res

    def sets(self) -> list[tuple]:
        return [op for op in self.ops if op[0] == "set"]


async def eventually(pred, timeout=5.0, what="condition"):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while not pred():
        if loop.time() > end:
            raise AssertionError(f"timed out waiting for {what}")
        await asyncio.sleep(0.02)


class SimTestCase(unittest.IsolatedAsyncioTestCase):
    lease_renew_s = 30.0   # long by default, so renewals happen only where a test wants them

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / "test.db")
        patches = [
            mock.patch.object(Charger, "CONNECT_SETTLE_S", 0.05),
            mock.patch.object(Charger, "BOOT_SETTLE_S", 0.05),
            mock.patch.object(Charger, "BOOT_WAIT_S", 0.3),
            mock.patch.object(Charger, "TRIGGER_SETTLE_S", 0.02),
            mock.patch.object(Charger, "SAFETY_RETRY_S", 0.05),
            mock.patch.object(Charger, "LEASE_TICK_S", 0.05),
            mock.patch.object(Charger, "lease_renew_seconds", lambda _self: self.lease_renew_s),
            mock.patch("chargepoint.clock_synced", return_value=True),
            # Each test starts as if the Pi had just booted and never synced.
            mock.patch("chargepoint._synced_this_boot", False),
            mock.patch("chargepoint.synced_earlier_this_boot", return_value=False),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.server = None
        self.sockets: list = []
        self.cs: CentralSystem | None = None

    async def asyncTearDown(self):
        for ws in self.sockets:
            await ws.close()
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()
        if self.cs is not None:
            self.cs.store.close()
        self.tmp.cleanup()

    async def start_server(self, **cfg) -> CentralSystem:
        config = Config(db_path=self.db_path, ui_password="x", response_timeout=5, **cfg)
        self.cs = CentralSystem(config, AsyncStore(Store(self.db_path)))
        self.server = await serve(self.cs.handle_charger, "127.0.0.1", 0,
                                  select_subprotocol=self.cs.select_subprotocol,
                                  process_request=self.cs.process_request)
        self.port = self.server.sockets[0].getsockname()[1]
        return self.cs

    async def connect_sim(self, boot=True, box: Wallbox | None = None, cid=CID, **kw) -> RecordingSim:
        ws = await connect(f"ws://127.0.0.1:{self.port}/{cid}", subprotocols=["ocpp1.6"], **kw)
        self.sockets.append(ws)
        box = box or Wallbox()
        sim = RecordingSim(cid, ws, box)
        box.cp = sim
        task = asyncio.create_task(sim.start())
        self.addCleanup(task.cancel)
        await (sim.boot() if boot else sim.send_status())
        await eventually(lambda: cid in self.cs.chargers, what="charger registered")
        return sim

    @property
    def charger(self) -> Charger:
        return self.cs.chargers[CID]

    async def session_row(self, tx_id: int) -> dict:
        return await self.cs.store.get_session(tx_id)

    async def saved_limit(self) -> str | None:
        return await self.cs.store.get_setting(f"limit_a:{CID}")

    def seed(self, *, limit=None, open_session=False) -> int | None:
        """Put state in the database as a previous server run would have left it.
        Returns the id of the open session, if one was asked for."""
        store = Store(self.db_path)
        tx_id = None
        if limit is not None:
            store.set_setting(f"limit_a:{CID}", str(limit))
        if open_session:
            tx_id, _ = store.start_session(CID, 1, "webui", "2026-01-01T00:00:00+00:00", 1000)
        store.close()
        return tx_id


class StaleSessionTests(SimTestCase):
    """1. A session whose StopTransaction never arrived must not block the charger."""

    async def test_idle_connector_closes_stale_session_and_start_works(self):
        stale = self.seed(open_session=True)
        await self.start_server()
        sim = await self.connect_sim()   # the simulator reports connector 1 Available
        await eventually(lambda: not self.charger.transactions, what="stale session closed")
        row = await self.session_row(stale)
        self.assertEqual(row["stop_reason"], "NoStopReceived")
        self.assertIsNotNone(row["stop_ts"])
        self.assertIsNone(self.charger.to_dict()["connectors"][0]["session"])

        self.assertEqual(await self.charger.remote_start(1), "Accepted")
        await eventually(lambda: 1 in self.charger.transactions, what="new session")
        self.assertEqual(self.charger.transactions[1]["transaction_id"], stale + 1)
        self.assertEqual(await self.charger.remote_stop(1), "Accepted")
        await eventually(lambda: sim.box.tx_id is None, what="session stopped")

    async def test_late_stop_transaction_still_fills_in_the_session(self):
        stale = self.seed(open_session=True)
        await self.start_server()
        sim = await self.connect_sim()
        await eventually(lambda: not self.charger.transactions, what="stale session closed")
        await sim.call(call.StopTransaction(meter_stop=1500, timestamp=now(),
                                            transaction_id=stale, reason="EVDisconnected"))
        row = await self.session_row(stale)
        self.assertEqual(row["meter_stop"], 1500)
        self.assertEqual(row["stop_reason"], "EVDisconnected")

    async def test_running_session_is_kept(self):
        await self.start_server()
        await self.connect_sim()
        await self.charger.remote_start(1)
        await eventually(lambda: 1 in self.charger.transactions, what="session")
        await self.charger.trigger("StatusNotification")
        await asyncio.sleep(0.2)
        self.assertIn(1, self.charger.transactions)


class ReapplyTests(SimTestCase):
    """2. REAPPLY_LIMIT is honoured, and a boot sends the limit only once."""

    async def test_reapply_off_drops_limit_after_charger_boot(self):
        self.seed(limit=10)
        await self.start_server(reapply_limit=False)
        sim = await self.connect_sim(boot=True)
        await eventually(lambda: self.charger.limit_a is None, what="limit dropped")
        await asyncio.sleep(0.3)   # give the lease loop a chance to (wrongly) send it
        self.assertEqual(sim.sets(), [])
        self.assertIn(("clear",), sim.ops)
        self.assertIsNone(await self.saved_limit())

    async def test_reapply_on_sends_limit_once_after_boot(self):
        self.seed(limit=10)
        await self.start_server(reapply_limit=True)
        sim = await self.connect_sim(boot=True)
        await eventually(lambda: sim.sets(), what="limit re-applied")
        await asyncio.sleep(0.4)
        self.assertEqual(len(sim.sets()), 1)
        self.assertEqual(sim.box.limit_a, 10)

    async def test_server_restart_keeps_renewing_limit_without_boot(self):
        # The charger didn't reboot, it still holds the profile: keep its lease alive.
        self.seed(limit=10)
        await self.start_server(reapply_limit=False)
        sim = await self.connect_sim(boot=False)
        await eventually(lambda: sim.sets(), what="lease renewed")
        self.assertEqual(sim.box.limit_a, 10)
        self.assertEqual(self.charger.limit_a, 10)


class LimitRaceTests(SimTestCase):
    """3. A renewal that is waiting on the charger must not undo a newer user command."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.start_server()
        self.sim = await self.connect_sim()
        # Let the re-apply after the boot happen first, or it lands inside the race being tested.
        await eventually(lambda: not self.charger._boot_pending, what="boot handled")
        await self.charger.set_limit(10)
        self.sim.delay = 0.3

    async def test_remove_limit_during_renewal(self):
        renewal = asyncio.create_task(self.charger.renew_limit())
        await asyncio.sleep(0.05)              # renewal is now waiting for the charger
        await self.charger.clear_limit()
        await renewal
        self.assertIsNone(self.charger.limit_a)
        self.assertIsNone(await self.saved_limit())
        self.assertEqual(self.sim.ops[-1], ("clear",))
        self.assertEqual(self.sim.box.limit_a, HARDWARE_MAX_A)

    async def test_new_limit_during_renewal(self):
        renewal = asyncio.create_task(self.charger.renew_limit())
        await asyncio.sleep(0.05)
        await self.charger.set_limit(8)
        await renewal
        self.assertEqual(self.charger.limit_a, 8)
        self.assertEqual(await self.saved_limit(), "8")
        self.assertEqual(self.sim.box.limit_a, 8)

    async def test_renewal_queued_behind_remove_sends_nothing(self):
        self.sim.ops.clear()
        clear = asyncio.create_task(self.charger.clear_limit())
        await asyncio.sleep(0.05)
        self.assertFalse(await self.charger.renew_limit())
        await clear
        self.assertEqual(self.sim.ops, [("clear",)])


class LeaseLoopTests(SimTestCase):
    """4. The lease loop survives errors, and failures are visible."""
    lease_renew_s = 0.15

    async def test_survives_database_errors(self):
        await self.start_server()
        sim = await self.connect_sim()
        with mock.patch.object(self.cs.store, "set_setting",
                               side_effect=sqlite3.OperationalError("disk I/O error")):
            result = await self.charger.set_limit(10)
            self.assertIn("Accepted", result)
            self.assertIn("not saved", result)
            self.assertEqual(self.charger.limit_a, 10)
            count = len(sim.sets())
            await eventually(lambda: len(sim.sets()) >= count + 3, what="renewals continuing")

    async def test_runs_even_if_safety_check_crashes(self):
        self.seed(limit=10)
        with mock.patch.object(Charger, "check_safety", side_effect=RuntimeError("boom")):
            await self.start_server(reapply_limit=False)
            sim = await self.connect_sim(boot=False)
            await eventually(lambda: len(sim.sets()) >= 3, what="renewals")

    async def test_failing_renewal_is_reported_and_health_alerts_when_lapsed(self):
        await self.start_server()
        sim = await self.connect_sim()
        await self.charger.set_limit(10)
        sim.reject_profiles = True
        await eventually(lambda: self.charger.lease_error, what="renewal error recorded")
        state = self.charger.to_dict()
        self.assertEqual(state["lease_error"], "charger answered Rejected")
        self.assertEqual(state["limit_state"], "active")   # old lease still running
        self.assertIsNone(self.cs.health_problem())

        # Time passes: the lease the charger holds runs out.
        self.charger.limit_expires = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        self.assertEqual(self.charger.to_dict()["limit_state"], "lapsed")
        self.assertIn("limit expired", self.cs.health_problem())

        sim.reject_profiles = False
        await eventually(lambda: self.charger.lease_error is None, what="renewal recovered")
        self.assertEqual(self.charger.to_dict()["limit_state"], "active")
        self.assertIsNone(self.cs.health_problem())


class ClockTests(SimTestCase):
    """5. No limit goes out with a validTo computed from an unsynchronized clock."""

    async def test_unsynced_clock_holds_limits_back_until_synced(self):
        self.seed(limit=10)
        synced = mock.patch("chargepoint.clock_synced", return_value=False)
        synced.start()
        self.addCleanup(synced.stop)
        await self.start_server()
        sim = await self.connect_sim(boot=False)

        with self.assertRaisesRegex(CommandError, "clock"):
            await self.charger.set_limit(8)
        # The lease loop tries too (after the wait for a boot) and is held back as well.
        await eventually(lambda: "clock" in (self.charger.lease_error or ""), what="renewal held back")
        self.assertEqual(sim.sets(), [])
        self.assertEqual(self.charger.to_dict()["limit_state"], "pending")

        synced.stop()   # NTP catches up: the saved limit goes out by itself
        await eventually(lambda: sim.sets(), what="limit applied after sync")
        valid_to = sim.sets()[0][2]
        expected = datetime.now(timezone.utc) + timedelta(minutes=self.cs.cfg.limit_lease_minutes)
        self.assertLess(abs((valid_to - expected).total_seconds()), 10)

    async def test_clock_check_can_be_turned_off(self):
        with mock.patch("chargepoint.clock_synced", return_value=False):
            await self.start_server(require_clock_sync=False)
            await self.connect_sim()
            self.assertEqual(await self.charger.set_limit(8), "Accepted")

    def test_clock_synced_reads_kernel_state(self):
        result = REAL_CLOCK_SYNCED()
        self.assertIn(result, (True, False, None))
        if sys.platform.startswith("linux"):
            self.assertIsNotNone(result)


if __name__ == "__main__":
    unittest.main()
