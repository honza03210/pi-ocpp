"""The public widget endpoint: no login, nothing private, the right texts."""
from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from aiohttp.test_utils import TestClient, TestServer

from test_sim import SimTestCase  # noqa: E402  (also sets up sys.path)
from app import build_web_app  # noqa: E402
from widget import widget_state  # noqa: E402

NOW = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)


def charger(status="Available", session=None, meter=None, **kw):
    return {"online": True, "last_seen": NOW.isoformat(), "limit_a": None, "pause_reason": None,
            "pause_until": None, "goal": None, **kw,
            "connectors": [{"id": 1, "status": status, "meter": meter or {}, "session": session,
                            "idle_since": kw.pop("idle_since", None)}]}


class TextTests(unittest.TestCase):
    def test_charging_with_live_values(self):
        w = widget_state(charger("Charging", session={"energy_wh": 3456},
                                 meter={"power_w": 2130, "current_a": {"L1": 9.6}, "voltage_v": {"L1": 229.0, "L2": 0.0}}),
                         {}, "cs", NOW)
        self.assertEqual((w["head"], w["tone"]), ("Nabíjí 2,1 kW", "run"))
        self.assertEqual(w["live"], "2,1 kW · 9,6 A · 229 V")
        self.assertEqual(w["session"], "nabito 3,46 kWh")

    def test_three_phases(self):
        w = widget_state(charger("Charging", session={"energy_wh": 0},
                                 meter={"power_w": 11000, "current_a": {"L1": 16, "L2": 16, "L3": 16}}), {}, "en", NOW)
        self.assertEqual(w["live"], "11.0 kW · 3× 16.0 A")

    def test_a_full_car(self):
        since = (NOW - timedelta(minutes=10)).isoformat()
        c = charger("Charging", session={"energy_wh": 9000}, meter={"power_w": 0})
        c["connectors"][0]["idle_since"] = since
        w = widget_state(c, {}, "cs", NOW)
        self.assertEqual(w["head"], "Auto si nebere proud")
        self.assertTrue(w["sub"].startswith("Nejspíš je plné"))

    def test_waiting_for_the_low_rate(self):
        w = widget_state(charger("Finishing", limit_a=0, pause_reason="tariff",
                                 pause_until="2026-12-07T00:45:00+00:00"), {}, "en", NOW)
        self.assertEqual(w["head"], "Waiting for the low rate")
        self.assertIn("Starts at", w["sub"])
        self.assertEqual(w["live"], "")                     # no session: no live values

    def test_offline_and_goal(self):
        c = charger("Charging", session={"energy_wh": 1000}, online=False,
                    goal={"add_wh": 4000, "done_wh": 2000, "meta": {"from_pct": 60, "to_pct": 80}, "reached": None})
        w = widget_state(c, {"battery_kwh": 39}, "cs", NOW)
        self.assertEqual((w["head"], w["tone"]), ("Nabíječka je offline", "bad"))
        self.assertEqual(w["goal"]["battery_pct"], 65)
        self.assertEqual(w["goal"]["text"], "≈ 65 % · cíl 80 %")


class EndpointTests(SimTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.start_server()
        await self.connect_sim()
        self.client = TestClient(TestServer(build_web_app(self.cs)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def test_no_login_and_nothing_private(self):
        r = await self.client.get("/api/widget")
        self.assertEqual(r.status, 200)
        self.assertEqual(r.headers["Cache-Control"], "no-store")
        body = await r.text()
        for private in ("id_tag", "admin", "ntfy", "password", "safety"):
            self.assertNotIn(private, body)
        self.assertTrue((await r.json())["ok"])
        self.assertEqual((await self.client.get("/api/widget?charger=nope")).status, 404)
        self.assertEqual((await self.client.get("/api/state")).status, 401)     # the rest still needs it

if __name__ == "__main__":
    unittest.main()
