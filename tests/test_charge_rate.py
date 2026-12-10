"""Chargers that take the current from a ChargeRate configuration key instead of
charging profiles (the evpartner e-Vision Flex Ultra).

    python -m unittest discover -s tests -v
"""
from __future__ import annotations

import asyncio
import unittest
from test_sim import SimTestCase, eventually  # noqa: E402  (also sets up sys.path)

from sim_charger import Wallbox  # noqa: E402
from tariff import Tariff  # noqa: E402
from test_tariff import window  # noqa: E402


class ChargeRateTests(SimTestCase):

    async def connect(self, **cfg):
        await self.start_server(**cfg)
        self.box = Wallbox(charge_rate=True)
        self.sim = await self.connect_sim(box=self.box)
        return self.sim

    async def car_waits(self):
        """After a stop the simulator says Available; a real car left plugged in is Finishing."""
        await eventually(lambda: self.box.status == "Available", what="session over")
        await self.box.set_status("Finishing")
        await eventually(lambda: self.charger.connectors[1]["status"] == "Finishing", what="car waits")

    async def charging(self):
        await self.charger.remote_start(1)
        await eventually(lambda: self.charger.transactions and self.box.status == "Charging", what="charging")

    async def test_nothing_is_asked_before_the_boot(self):
        await self.start_server()
        self.box = Wallbox(charge_rate=True)
        sim = await self.connect_sim(box=self.box, boot=False)       # connected, not booted yet
        await asyncio.sleep(0.15)                                    # longer than the settle time
        self.assertIsNone(self.charger.safety)                       # still waiting
        await sim.boot()
        await eventually(lambda: self.charger.safety is not None, what="safety check after the boot")
        self.assertIsNone(self.charger.safety["error"])

    async def test_found_and_used_for_limits(self):
        await self.connect()
        self.assertEqual(await self.charger.set_limit(10), "Accepted")
        self.assertEqual((self.box.config["ChargeRate"][0], self.box.limit_a), ("10", 10.0))
        self.assertEqual(self.sim.ops, [])                     # no charging profile sent
        d = self.charger.to_dict()
        self.assertEqual((d["limit_method"], d["limit_state"], d["limit_expires"]), ("rate", "active", None))

    async def test_no_limit_means_the_maximum(self):
        await self.connect()
        await self.charger.set_limit(8)
        await self.charger.clear_limit()
        self.assertEqual(self.box.config["ChargeRate"][0], "16")
        self.assertIsNone(self.charger.limit_a)

    async def test_profiles_when_the_key_is_missing_or_chosen(self):
        await self.start_server()
        sim = await self.connect_sim()                         # an ordinary charger
        await self.charger.set_limit(10)
        self.assertEqual(self.charger.to_dict()["limit_method"], "profile")
        self.assertEqual(sim.ops[-1][1], 10.0)

    async def test_limit_method_profile_overrides(self):
        await self.connect(limit_method="profile")
        await self.charger.set_limit(10)
        self.assertEqual(self.box.config["ChargeRate"][0], "16")
        self.assertTrue(self.sim.ops)

    async def test_pause_stops_the_session_and_resume_starts_it(self):
        await self.connect()
        await self.charger.set_limit(12)
        await self.charging()
        await self.charger.set_limit(0)
        await eventually(lambda: not self.charger.transactions, what="session stopped")
        self.assertEqual(self.box.config["ChargeRate"][0], "12")   # the key keeps the limit
        await self.car_waits()
        await self.charger.set_limit(12)
        await eventually(lambda: self.charger.transactions and self.box.status == "Charging", what="charging again")

    async def test_an_unanswered_start_after_the_pause_is_tried_again(self):
        # the e-Vision doesn't answer a RemoteStart right after a ChargeRate change
        from chargepoint import Charger, CommandError
        await self.connect()
        await self.charger.set_limit(12)
        await self.charging()
        await self.charger.set_limit(0)
        await eventually(lambda: not self.charger.transactions, what="session stopped")
        await self.car_waits()
        self.charger.START_RETRY_S = (0.2, 0.2)
        real, calls = Charger.remote_start, []

        async def silent_first(cp, cid=1):
            calls.append(cid)
            if len(calls) == 1:
                raise CommandError("charger did not answer in time")
            return await real(cp, cid)
        Charger.remote_start = silent_first
        self.addCleanup(setattr, Charger, "remote_start", real)
        notes = []
        self.charger._notify = lambda kind, **kw: notes.append(kind)
        await self.charger.set_limit(12)
        await eventually(lambda: self.charger.transactions and self.box.status == "Charging", what="charging on the retry")
        self.assertEqual(len(calls), 2)
        self.assertNotIn("no_charge_start", notes)

    async def test_the_owner_hears_when_every_start_fails(self):
        from chargepoint import Charger, CommandError
        await self.connect()
        await self.charger.set_limit(12)
        await self.charging()
        await self.charger.set_limit(0)
        await eventually(lambda: not self.charger.transactions, what="session stopped")
        await self.car_waits()
        self.charger.START_RETRY_S = (0.1, 0.1)

        async def silent(cp, cid=1):
            raise CommandError("charger did not answer in time")
        real = Charger.remote_start
        Charger.remote_start = silent
        self.addCleanup(setattr, Charger, "remote_start", real)
        notes = []
        self.charger._notify = lambda kind, **kw: notes.append(kind)
        await self.charger.set_limit(12)
        await eventually(lambda: "no_charge_start" in notes, what="told after the last try")

    async def test_a_plugged_in_car_is_started(self):
        # FreeCharging off: plugging in only makes the connector Preparing
        await self.connect()
        await self.box.set_status("Preparing")
        await eventually(lambda: self.charger.transactions and self.box.status == "Charging", what="started on plug-in")

    async def test_a_plugged_in_car_waits_during_a_pause(self):
        await self.connect()
        await self.charger.set_limit(0)
        await self.box.set_status("Preparing")
        await asyncio.sleep(0.4)
        self.assertFalse(self.charger.transactions)
        await self.charger.set_limit(12)                            # the pause ends: now it starts
        await eventually(lambda: self.charger.transactions and self.box.status == "Charging", what="started after the pause")

    # The e-Vision when the car stops drawing (its own charge limit): it goes Finishing,
    # keeps the session without a StopTransaction, and refuses a start while it does.
    async def car_done(self):
        self.box.car_stays_plugged = True
        self.box.energy_wh += 1000      # it charged a while (and the next start isn't a repeat of this one)
        await self.box.set_status("Finishing")

    def keep_open_fast(self):
        from unittest import mock
        from chargepoint import Charger
        for name, value in (("STOP_WAIT_S", 0.05), ("KEEP_OPEN_S", (0.2,)), ("KEEP_OPEN_RETRY_S", (0.2, 0.2)),
                            ("STALE_STOP_SETTLE_S", 1.0)):
            p = mock.patch.object(Charger, name, value)
            p.start()
            self.addCleanup(p.stop)

    async def test_a_session_is_opened_again_when_the_car_stops(self):
        self.keep_open_fast()
        await self.connect()
        await self.charging()
        old = self.box.tx_id
        await self.car_done()
        await eventually(lambda: self.box.tx_id not in (None, old) and self.box.status == "Charging",
                         what="a new session after the charger let go of the old one")
        rows = self.cs.store.sync._db.execute("SELECT stop_reason FROM sessions WHERE id = ?", (old,)).fetchone()
        self.assertEqual(rows[0], "Remote")          # its real end came in after we asked
        self.assertIn(1, self.charger.transactions)

    async def test_no_new_session_after_a_stop(self):
        self.keep_open_fast()
        await self.connect()
        await self.charging()
        self.box.car_stays_plugged = True
        await self.charger.remote_stop(1)
        await eventually(lambda: self.box.status == "Finishing" and not self.charger.transactions, what="stopped")
        await asyncio.sleep(0.6)
        self.assertIsNone(self.box.tx_id)
        await self.box.set_status("Available")       # unplugged: the next plug-in may be kept open again
        self.assertNotIn(1, self.charger._user_stopped)

    async def test_no_new_session_during_a_pause(self):
        self.keep_open_fast()
        await self.connect()
        await self.charger.set_limit(0)
        self.box.car_stays_plugged = True
        await self.box.set_status("Finishing")
        await asyncio.sleep(0.6)
        self.assertIsNone(self.box.tx_id)

    async def test_an_empty_opened_session_is_left_out_of_the_history(self):
        self.keep_open_fast()
        await self.connect()
        await self.charging()
        await self.car_done()
        await eventually(lambda: self.charger.transactions.get(1, {}).get("keep_open"), what="opened")
        opened = self.charger.transactions[1]["transaction_id"]
        await self.box.set_status("SuspendedEV")      # the car takes nothing
        await self.box.set_status("Finishing")
        await eventually(lambda: self.cs.store.sync._db.execute(
            "SELECT 1 FROM sessions WHERE id = ?", (opened,)).fetchone() is None, what="forgotten")
        self.assertEqual(self.charger._plug_state(1)["empty"], 1)

    async def test_a_session_started_while_paused_is_stopped(self):
        await self.connect()
        await self.charger.set_limit(0)
        await self.sim.start_tx("plug-and-charge")             # the car is plugged in
        await eventually(lambda: not self.charger.transactions and self.box.tx_id is None,
                         what="session stopped again")

    async def test_a_refused_stop_during_the_pause_is_tried_again(self):
        # the e-Vision answers Rejected to a stop sent right after the start
        from chargepoint import Charger, CommandError
        await self.connect()
        await self.charger.set_limit(0)
        self.charger.PAUSE_STOP_RETRY_S = 0.1
        real, calls = Charger._remote_stop_for_pause, []

        async def refuse_first(cp, cid):
            calls.append(cid)
            if len(calls) == 1:
                raise CommandError("charger answered Rejected")
            return await real(cp, cid)
        Charger._remote_stop_for_pause = refuse_first
        self.addCleanup(setattr, Charger, "_remote_stop_for_pause", real)
        await self.sim.start_tx("plug-and-charge")
        await eventually(lambda: not self.charger.transactions and self.box.tx_id is None,
                         what="session stopped on the second try")
        self.assertEqual(len(calls), 2)

    async def test_the_tariff_pause_and_the_cheap_hours(self):
        await self.connect()
        await self.charger.set_limit(12)
        await self.charging()
        await self.cs.set_tariff(Tariff.from_dict({"windows": [window(120, 240)], "auto": True}))
        await eventually(lambda: not self.charger.transactions, what="stopped for the high rate")
        self.assertEqual((self.charger.limit_a, self.charger.pause_reason), (0, "tariff"))
        await self.car_waits()
        await self.cs.set_tariff(Tariff.from_dict({"windows": [window(-60, 60)], "auto": True}))
        await eventually(lambda: self.charger.transactions and self.box.status == "Charging", what="low rate: charging")
        self.assertEqual(self.charger.limit_a, 12)

    async def test_put_back_after_a_restart_without_renewals(self):
        await self.connect()
        await self.charger.set_limit(9)
        self.box.config["ChargeRate"][0] = "16"
        await self.charger._connection.close()
        await eventually(lambda: not self.charger.online, what="disconnected")
        self.sim = await self.connect_sim(box=self.box)
        await eventually(lambda: self.charger._limit_sent is not None, what="limit put back")
        self.assertEqual(self.box.config["ChargeRate"][0], "9")
        sent = self.charger._limit_sent
        self.lease_renew_s = 0.01                              # renewals would be due all the time
        await asyncio.sleep(0.3)                               # several lease-loop ticks
        self.assertEqual(self.charger._limit_sent, sent)      # but ChargeRate isn't sent again


if __name__ == "__main__":
    unittest.main()
