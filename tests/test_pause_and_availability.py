"""Tests for the state the web UI shows on every device: the limit to resume at,
timed pauses, and a disable the charger scheduled for the end of a session.

    python -m unittest discover -s tests -v
"""
from __future__ import annotations

import base64
import time
import unittest
from datetime import datetime, timedelta, timezone

from aiohttp.test_utils import TestClient, TestServer
from ocpp.v16 import call

from test_sim import CID, SimTestCase, eventually  # noqa: E402  (also sets up sys.path)

from app import Config, build_web_app  # noqa: E402


def soon(seconds: float) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(timespec="milliseconds")


class ResumeTests(SimTestCase):

    async def test_resume_limit_is_kept_on_the_server(self):
        await self.start_server()
        await self.connect_sim()
        await self.charger.set_limit(10)
        await self.charger.set_limit(0)
        self.assertEqual((self.charger.to_dict()["limit_a"], self.charger.to_dict()["resume_a"]), (0, 10))
        self.assertEqual(await self.cs.store.get_setting(f"resume_a:{CID}"), "10")

    async def test_resume_limit_survives_a_restart(self):
        await self.start_server()
        await self.connect_sim()
        await self.charger.set_limit(12)
        await self.charger.set_limit(0)
        await self.charger._connection.close()
        await eventually(lambda: not self.charger.online, what="disconnected")
        await self.connect_sim()                       # a new Charger, loaded from the database
        self.assertEqual(self.cs.chargers[CID].resume_a, 12)


class TimedPauseTests(SimTestCase):

    async def test_timed_pause_resumes_at_the_earlier_limit(self):
        await self.start_server()
        sim = await self.connect_sim()
        await self.charger.set_limit(10)
        await self.charger.set_limit(0, until=soon(0.3))
        self.assertIsNotNone(self.charger.to_dict()["pause_until"])
        await eventually(lambda: self.charger.limit_a == 10, what="resumed")
        self.assertIsNone(self.charger.pause_until)
        self.assertEqual(sim.sets()[-1][1], 10)

    async def test_timed_pause_without_earlier_limit_removes_the_limit(self):
        await self.start_server()
        await self.connect_sim()
        await self.charger.set_limit(0, until=soon(0.3))
        await eventually(lambda: self.charger.limit_a is None, what="limit removed")

    async def test_an_ordinary_limit_cancels_the_end_time(self):
        await self.start_server()
        await self.connect_sim()
        await self.charger.set_limit(0, until=soon(3600))
        await self.charger.set_limit(8)
        self.assertIsNone(self.charger.pause_until)
        self.assertIsNone(await self.cs.store.get_setting(f"pause_until:{CID}"))

    async def test_end_time_is_checked(self):
        await self.start_server()
        await self.connect_sim()
        for amps, until in ((10, soon(60)), (0, soon(-60)), (0, soon(25 * 3600)), (0, "tomorrow")):
            with self.assertRaises(ValueError, msg=(amps, until)):
                await self.charger.set_limit(amps, until=until)


class ScheduledDisableTests(SimTestCase):

    async def charging(self):
        await self.start_server()
        sim = await self.connect_sim()
        await self.charger.remote_start(1)
        await eventually(lambda: self.charger.transactions, what="session started")
        return sim

    async def test_disable_during_a_session_is_pending_until_it_ends(self):
        sim = await self.charging()
        self.assertEqual(await self.charger.set_availability(False), "Scheduled")
        self.assertTrue(self.charger.to_dict()["pending_disable"])
        await sim.stop_tx("Local")
        await eventually(lambda: self.charger.disabled, what="disabled after the session")
        self.assertFalse(self.charger.to_dict()["pending_disable"])

    async def test_scheduled_disable_can_be_cancelled(self):
        sim = await self.charging()
        await self.charger.set_availability(False)
        await self.charger.set_availability(True)
        self.assertFalse(self.charger.to_dict()["pending_disable"])
        await sim.stop_tx("Local")
        await eventually(lambda: self.charger.connectors.get(1, {}).get("status") == "Available",
                         what="available after the session")
        self.assertFalse(self.charger.disabled)


class WattsPerAmpTests(SimTestCase):
    """The kW a limit means, learned from the meter and the same on every device."""

    async def meter(self, sim, watts, amps):
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        await sim.call(call.MeterValues(connector_id=1, meter_value=[{"timestamp": now, "sampledValue": [
            {"measurand": "Power.Active.Import", "value": str(watts), "unit": "W"},
            *({"measurand": "Current.Import", "phase": p, "value": str(amps), "unit": "A"} for p in ("L1", "L2", "L3"))]}]))

    async def test_learned_saved_and_sent(self):
        await self.start_server()
        sim = await self.connect_sim()
        await self.meter(sim, 6900, 10)                     # three phases at 230 V
        self.assertEqual(self.charger.to_dict()["watts_per_amp"], 690)
        self.assertEqual(await self.cs.store.get_setting(f"watts_per_amp:{CID}"), "690")
        await self.charger._connection.close()
        await eventually(lambda: not self.charger.online, what="disconnected")
        await self.connect_sim()
        self.assertEqual(self.cs.chargers[CID].watts_per_amp, 690)   # loaded again

    async def test_implausible_values_are_ignored(self):
        await self.start_server()
        sim = await self.connect_sim()
        await self.meter(sim, 50, 10)                       # 5 W per amp: not a real reading
        await self.meter(sim, 7000, 0.5)                    # barely any current
        self.assertIsNone(self.charger.watts_per_amp)


class ApiTests(SimTestCase):

    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.start_server(morning_hour=6, battery_kwh=60)
        await self.connect_sim()
        self.client = TestClient(TestServer(build_web_app(self.cs)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.auth = {"Authorization": "Basic " + base64.b64encode(b"admin:x").decode()}

    async def test_pause_until_through_the_api(self):
        r = await self.client.post(f"/api/chargers/{CID}/limit", json={"amps": 0, "until": soon(3600)},
                                   headers=self.auth)
        self.assertEqual(r.status, 200)
        r = await self.client.post(f"/api/chargers/{CID}/limit", json={"amps": 0, "until": 5},
                                   headers=self.auth)
        self.assertEqual(r.status, 400)

    async def test_removing_a_charger(self):
        charger = self.cs.chargers[CID]
        await charger.set_limit(10)
        self.assertEqual(await self.cs.store.get_setting(f"limit_a:{CID}"), "10")
        url = f"/api/chargers/{CID}/delete"
        self.assertEqual((await self.client.post(url, json={}, headers=self.auth)).status, 409)   # connected: it would be back
        r = await self.client.post("/api/accounts", json={"name": "eva", "password": "long enough"}, headers=self.auth)
        self.assertEqual(r.status, 200)
        eva = {"Authorization": "Basic " + base64.b64encode(b"eva:long enough").decode()}
        charger.online = False
        self.assertEqual((await self.client.post(url, json={}, headers=eva)).status, 403)          # the main account only
        self.assertEqual((await self.client.post(url, json={}, headers=self.auth)).status, 200)
        self.assertNotIn(CID, self.cs.chargers)
        self.assertIsNone(await self.cs.store.get_setting(f"limit_a:{CID}"))
        state = await (await self.client.get("/api/state", headers=self.auth)).json()
        self.assertEqual(state["chargers"], [])
        self.assertEqual((await self.client.post(url, json={}, headers=self.auth)).status, 404)

    async def test_state_has_the_display_settings(self):
        r = await self.client.get("/api/state", headers=self.auth)
        self.assertEqual((await r.json())["display"], {"morning_hour": 6, "battery_kwh": 60, "car_name": ""})

    async def test_only_a_page_on_screen_asks_for_live_readings(self):
        charger = self.cs.chargers[CID]
        await self.client.get("/api/state", headers=self.auth)
        self.assertLess(charger.watched_until, time.monotonic())
        await self.client.get("/api/state?watch=1", headers=self.auth)
        self.assertGreater(charger.watched_until, time.monotonic())

    async def test_wrong_passwords_lock_out_that_address(self):
        from unittest import mock
        from app import LoginGuard
        wrong_n = lambda n: {"Authorization": "Basic " + base64.b64encode(f"admin:nope{n}".encode()).decode()}
        # behind the tunnel: the requests come from cloudflared on this machine
        visitor = lambda ip, h: {**h, "CF-Connecting-IP": ip}
        with mock.patch.object(LoginGuard, "TRIES", 3):
            self.assertEqual((await self.client.get("/api/state")).status, 401)       # no login: not counted
            for _ in range(5):                                                    # the same one again: no lockout
                self.assertEqual((await self.client.get("/api/state", headers=visitor("203.0.113.7", wrong_n(0)))).status, 401)
            for n in (1, 2):
                self.assertEqual((await self.client.get("/api/state", headers=visitor("203.0.113.7", wrong_n(n)))).status, 401)
            r = await self.client.get("/api/state", headers=visitor("203.0.113.7", self.auth))
            self.assertEqual(r.status, 429)                                      # even with the right password
            self.assertIn("Retry-After", r.headers)
            # someone else is not affected
            self.assertEqual((await self.client.get("/api/state", headers=visitor("198.51.100.1", self.auth))).status, 200)
        rows = await self.cs.store.activity()
        self.assertEqual(rows[0]["action"], "login-locked")
        self.assertIn("203.0.113.7", rows[0]["detail"])

    async def test_a_right_password_clears_the_count(self):
        from unittest import mock
        from app import LoginGuard
        wrong = lambda n: {"Authorization": "Basic " + base64.b64encode(f"admin:nope{n}".encode()).decode()}
        with mock.patch.object(LoginGuard, "TRIES", 3):
            for n in range(2):
                await self.client.get("/api/state", headers=wrong(n))
            self.assertEqual((await self.client.get("/api/state", headers=self.auth)).status, 200)
            for n in range(2):
                await self.client.get("/api/state", headers=wrong(n))
            self.assertEqual((await self.client.get("/api/state", headers=self.auth)).status, 200)

    async def test_safety_suggestions_can_be_dismissed_for_every_device(self):
        post = lambda body: self.client.post("/api/safety/dismiss", json=body, headers=self.auth)
        self.assertEqual((await post({"id": "health", "dismissed": True})).status, 200)
        self.assertEqual((await post({"id": "lease", "dismissed": True})).status, 400)
        self.assertEqual((await post({"id": "auth", "dismissed": "yes"})).status, 400)
        state = await (await self.client.get("/api/state", headers=self.auth)).json()
        self.assertEqual(state["failsafe"]["dismissed"], ["health"])
        await post({"id": "health", "dismissed": False})
        state = await (await self.client.get("/api/state", headers=self.auth)).json()
        self.assertEqual(state["failsafe"]["dismissed"], [])


    async def test_icons_and_manifest_need_no_login(self):
        for path in ("/manifest.webmanifest", "/icon-192.png", "/apple-touch-icon.png"):
            r = await self.client.get(path)
            self.assertEqual(r.status, 200, path)
        self.assertEqual((await self.client.get("/api/state")).status, 401)
        self.assertEqual((await self.client.get("/")).status, 401)


class ConfigTests(unittest.TestCase):

    def test_display_settings_from_env(self):
        cfg = Config.from_env({"MORNING_HOUR": "6", "BATTERY_KWH": "77.5"})
        self.assertEqual((cfg.morning_hour, cfg.battery_kwh), (6, 77.5))


if __name__ == "__main__":
    unittest.main()
