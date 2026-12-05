"""Tests for the two-rate tariff: the cheap hours, charging only in them, and what
a session cost.

    python -m unittest discover -s tests -v
"""
from __future__ import annotations

import base64
import unittest
from datetime import datetime, timedelta, timezone

from aiohttp.test_utils import TestClient, TestServer
from ocpp.v16 import call

from test_sim import SimTestCase, eventually  # noqa: E402  (also sets up sys.path)

from app import build_web_app  # noqa: E402
from tariff import Tariff  # noqa: E402


def local(day_offset: int, hhmm: str) -> datetime:
    """A local wall-clock time, as UTC: tests don't depend on the machine's time zone."""
    h, m = map(int, hhmm.split(":"))
    d = datetime.now().date() + timedelta(days=day_offset)
    return datetime(d.year, d.month, d.day, h, m).astimezone().astimezone(timezone.utc)


def hhmm_in(minutes: int) -> str:
    t = datetime.now() + timedelta(minutes=minutes)
    return f"{t.hour:02d}:{t.minute:02d}"


def window(start_min: int, end_min: int) -> dict:
    """A cheap window from start_min to end_min minutes from now."""
    return {"start": hhmm_in(start_min), "end": hhmm_in(end_min)}


class TariffTests(unittest.TestCase):

    def test_windows_are_checked(self):
        for bad in ({"windows": [{"start": "25:00", "end": "06:00"}]},
                    {"windows": [{"start": "22:00", "end": "22:00"}]},     # every day, all day: the whole week
                    {"windows": [{"start": "00:00", "end": "12:00"}, {"start": "12:00", "end": "00:00"}]},
                    {"auto": True},
                    {"windows": [], "price_low": "3"},
                    {"windows": [{"start": "22:00", "end": "06:00"}], "auto": "yes"}):
            with self.assertRaises(ValueError, msg=bad):
                Tariff.from_dict(bad)
        t = Tariff.from_dict({"windows": [{"start": "22:00", "end": "06:00"}], "price_low": 2.5,
                              "price_high": 6, "auto": True})
        self.assertEqual(Tariff.from_dict(t.to_dict()), t)
        self.assertEqual(Tariff.load("not json"), Tariff())

    def test_a_window_past_midnight(self):
        t = Tariff.from_dict({"windows": [{"start": "22:00", "end": "06:00"}]})
        self.assertTrue(t.is_cheap(local(0, "23:30")))
        self.assertTrue(t.is_cheap(local(1, "05:59")))
        self.assertFalse(t.is_cheap(local(1, "06:00")))
        now = t.now(local(1, "12:00"))
        self.assertEqual((now["cheap"], now["since"], now["until"]), (False, local(1, "06:00"), local(1, "22:00")))
        spans = t.cheap_spans(local(0, "20:00"), hours=24)
        self.assertEqual(spans, [(local(0, "22:00"), local(1, "06:00"))])

    def test_two_windows_and_overlaps_merge(self):
        t = Tariff.from_dict({"windows": [{"start": "13:00", "end": "15:00"}, {"start": "14:00", "end": "16:00"},
                                          {"start": "22:00", "end": "06:00"}]})
        spans = t.cheap_spans(local(0, "12:00"), hours=24)
        self.assertEqual(spans, [(local(0, "13:00"), local(0, "16:00")), (local(0, "22:00"), local(1, "06:00"))])
        self.assertEqual(t.cheap_minutes(), 11 * 60)

    def test_windows_on_chosen_days(self):
        # Weekdays 22:00-06:00 (each night belongs to the day it starts on), weekends all day long.
        t = Tariff.from_dict({"windows": [{"start": "22:00", "end": "06:00", "days": [0, 1, 2, 3, 4]},
                                          {"start": "00:00", "end": "23:59", "days": [5, 6]}]})
        friday = next(d for d in range(7) if local(d, "12:00").astimezone().weekday() == 4)
        self.assertFalse(t.is_cheap(local(friday, "12:00")))
        self.assertTrue(t.is_cheap(local(friday, "23:00")))
        self.assertTrue(t.is_cheap(local(friday + 1, "03:00")))      # Friday's night, on Saturday
        self.assertTrue(t.is_cheap(local(friday + 1, "15:00")))      # Saturday
        self.assertFalse(t.is_cheap(local(friday + 3, "05:00")))     # Monday early: Sunday has no night window
        self.assertTrue(t.is_cheap(local(friday + 3, "23:00")))      # Monday night
        self.assertFalse(t.is_cheap(local(friday + 2, "23:59") + timedelta(seconds=30)))  # Sunday 23:59-24:00
        spans = t.cheap_spans(local(friday, "20:00"), hours=12)
        self.assertEqual(spans, [(local(friday, "22:00"), local(friday + 1, "08:00"))])

    def test_days_are_checked_and_default_to_every_day(self):
        old = Tariff.from_dict({"windows": [{"start": "22:00", "end": "06:00"}]})
        self.assertEqual(old.to_dict()["windows"], [{"start": "22:00", "end": "06:00", "days": [0, 1, 2, 3, 4, 5, 6]}])
        self.assertEqual(Tariff.from_dict(old.to_dict()), old)
        for days in ([], [7], ["mon"], [True], "0,1"):
            with self.assertRaises(ValueError, msg=days):
                Tariff.from_dict({"windows": [{"start": "22:00", "end": "06:00", "days": days}]})
        self.assertEqual(Tariff.from_dict({"windows": [{"start": "22:00", "end": "06:00", "days": [4, 0, 4]}]})
                         .to_dict()["windows"][0]["days"], [0, 4])
        # The same start and end: a whole day, from that time.
        monday = next(d for d in range(1, 8) if local(d, "12:00").astimezone().weekday() == 0)
        whole = Tariff.from_dict({"windows": [{"start": "00:00", "end": "00:00", "days": [0]}]})
        self.assertEqual(whole.cheap_spans(local(monday - 1, "12:00"), hours=48),
                         [(local(monday, "00:00"), local(monday + 1, "00:00"))])
        with self.assertRaises(ValueError):
            Tariff.from_dict({"windows": [{"start": "00:00", "end": "12:00"}, {"start": "12:00", "end": "00:00"}]})
        # Every day of the week but Sunday all day is fine.
        Tariff.from_dict({"windows": [{"start": "00:00", "end": "12:00", "days": [0, 1, 2, 3, 4, 5]},
                                      {"start": "12:00", "end": "00:00", "days": [0, 1, 2, 3, 4, 5]}]})

    def test_cost(self):
        t = Tariff(price_low=2.5, price_high=6.0)
        self.assertEqual(t.cost(4000, 1000), 16.0)
        self.assertEqual(t.cost(0, 0), 0.0)
        self.assertIsNone(Tariff(price_low=2.5).cost(1000, 1000))     # the high price is missing
        self.assertEqual(Tariff(price_low=2.5).cost(1000, 0), 2.5)     # but wasn't needed


class ChargingInCheapHoursTests(SimTestCase):

    async def use(self, **tariff):
        await self.cs.set_tariff(Tariff.from_dict(tariff))

    async def test_pauses_in_the_expensive_hours_until_the_cheap_ones(self):
        await self.start_server()
        await self.connect_sim()
        await self.charger.set_limit(12)
        await self.use(windows=[window(120, 240)], auto=True)
        c = self.charger
        self.assertEqual((c.limit_a, c.pause_reason), (0, "tariff"))
        self.assertAlmostEqual(datetime.fromisoformat(c.pause_until).timestamp(),
                               datetime.now(timezone.utc).replace(second=0, microsecond=0).timestamp() + 7200,
                               delta=90)
        self.assertEqual(c.to_dict()["pause_reason"], "tariff")

    async def test_charge_now_lasts_until_the_next_expensive_period(self):
        await self.start_server()
        await self.connect_sim()
        await self.charger.set_limit(12)
        await self.use(windows=[window(120, 240)], auto=True)
        await self.charger.set_limit(12)            # "charge now"
        self.assertIsNone(self.charger.pause_reason)
        await self.charger.apply_tariff()           # the next tick of the lease loop
        self.assertEqual(self.charger.limit_a, 12)

    async def test_charge_now_ends_with_the_session(self):
        await self.start_server()
        sim = await self.connect_sim()
        await self.charger.set_limit(12)
        await self.charger.remote_start(1)
        await eventually(lambda: self.charger.transactions, what="session started")
        await self.use(windows=[window(120, 240)], auto=True)
        await self.charger.set_limit(12)            # "charge now"
        await sim.stop_tx("Local")
        await eventually(lambda: not self.charger.transactions, what="session stopped")
        await self.charger.apply_tariff()
        self.assertEqual((self.charger.limit_a, self.charger.pause_reason), (0, "tariff"))

    async def test_nothing_happens_in_the_cheap_hours(self):
        await self.start_server()
        await self.connect_sim()
        await self.charger.set_limit(12)
        await self.use(windows=[window(-60, 60)], auto=True)
        self.assertEqual(self.charger.limit_a, 12)

    async def test_turning_it_off_ends_the_tariff_pause(self):
        await self.start_server()
        await self.connect_sim()
        await self.charger.set_limit(12)
        await self.use(windows=[window(120, 240)], auto=True)
        await self.use(windows=[window(120, 240)], auto=False)
        self.assertEqual((self.charger.limit_a, self.charger.pause_reason), (12, None))

    async def test_a_pause_of_your_own_is_left_alone(self):
        await self.start_server()
        await self.connect_sim()
        await self.charger.set_limit(0)             # until I resume
        await self.use(windows=[window(120, 240)], auto=True)
        self.assertEqual((self.charger.limit_a, self.charger.pause_reason, self.charger.pause_until), (0, None, None))

    async def test_a_pause_ending_in_the_expensive_hours_waits_for_the_cheap_ones(self):
        await self.start_server()
        await self.connect_sim()
        await self.charger.set_limit(12)
        await self.charger.set_limit(0, until=(datetime.now(timezone.utc) + timedelta(seconds=0.3)).isoformat())
        await self.use(windows=[window(120, 240)], auto=True)
        await eventually(lambda: self.charger.pause_reason == "tariff", what="waiting for the cheap rate")
        self.assertEqual(self.charger.limit_a, 0)

    async def test_the_tariff_pause_survives_a_restart(self):
        await self.start_server()
        await self.connect_sim()
        await self.charger.set_limit(12)
        await self.use(windows=[window(120, 240)], auto=True)
        await self.charger._connection.close()
        await eventually(lambda: not self.charger.online, what="disconnected")
        await self.connect_sim()
        self.assertEqual((self.charger.limit_a, self.charger.pause_reason), (0, "tariff"))
        self.assertIsNotNone(self.charger._tariff_handled)


class SessionCostTests(SimTestCase):

    async def energy(self, sim, wh):
        sim.box.energy_wh = wh
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        await sim.call(call.MeterValues(connector_id=1, transaction_id=self.tx, meter_value=[{"timestamp": now, "sampledValue": [
            {"measurand": "Energy.Active.Import.Register", "value": str(wh), "unit": "Wh"}]}]))

    async def test_energy_is_split_and_the_session_priced(self):
        await self.start_server()
        sim = await self.connect_sim()
        await self.cs.set_tariff(Tariff.from_dict({"windows": [window(-60, 60)], "price_low": 2.5, "price_high": 6}))
        start = sim.box.energy_wh
        await self.charger.remote_start(1)
        await eventually(lambda: self.charger.transactions, what="session started")
        self.tx = self.charger.transactions[1]["transaction_id"]
        await self.energy(sim, start + 3000)                      # cheap
        await self.cs.set_tariff(Tariff.from_dict({"windows": [window(120, 240)], "price_low": 2.5, "price_high": 6}))
        await self.energy(sim, start + 4000)                      # expensive
        session = self.charger.to_dict()["connectors"][0]["session"]
        self.assertEqual((session["wh_low"], session["wh_high"]), (3000, 1000))
        self.assertNotIn("last_wh", session)
        await sim.stop_tx("Local")
        await eventually(lambda: not self.charger.transactions, what="session stopped")
        row = await self.session_row(self.tx)
        self.assertEqual((row["energy_low_wh"], row["energy_high_wh"], row["cost"], row["currency"]),
                         (3000, 1000, 13.5, "Kč"))


class TariffApiTests(SimTestCase):

    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.start_server()
        await self.connect_sim()
        self.client = TestClient(TestServer(build_web_app(self.cs)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.auth = {"Authorization": "Basic " + base64.b64encode(b"admin:x").decode()}

    async def test_saved_checked_and_shown(self):
        post = lambda body: self.client.post("/api/tariff", json=body, headers=self.auth)
        self.assertEqual((await post({"windows": [{"start": "22:00", "end": "6:00"}]})).status, 400)
        self.assertEqual((await post({"auto": True})).status, 400)
        r = await post({"windows": [{"start": "22:00", "end": "06:00"}], "price_low": 2.4,
                        "price_high": 5.9, "auto": True})
        self.assertEqual(r.status, 200)
        state = await (await self.client.get("/api/state", headers=self.auth)).json()
        t = state["tariff"]
        self.assertEqual((t["windows"], t["price_low"], t["auto"]),
                         ([{"start": "22:00", "end": "06:00", "days": [0, 1, 2, 3, 4, 5, 6]}], 2.4, True))
        self.assertIn(t["now"]["cheap"], (True, False))
        self.assertTrue(t["cheap"])
        self.assertEqual(await self.cs.store.get_setting("tariff"), Tariff.from_dict(t).dumps())


if __name__ == "__main__":
    unittest.main()
