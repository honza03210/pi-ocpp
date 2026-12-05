"""Phone notifications (ntfy): what is sent, when, and what is not.

    python -m unittest discover -s tests -v
"""
from __future__ import annotations

import asyncio
import base64
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from ocpp.v16 import call

from test_sim import CID, SimTestCase, eventually  # noqa: E402  (also sets up sys.path)

import notify as notify_mod  # noqa: E402
from app import build_web_app  # noqa: E402
from notify import NotifySettings  # noqa: E402
from sim_charger import Wallbox  # noqa: E402


class SettingsTests(unittest.TestCase):

    def test_checked(self):
        for bad in ({"url": "ntfy.sh/x"}, {"url": "https://ntfy.sh/"}, {"url": 5},
                    {"events": ["finished", "lunch"]}, {"healthcheck_url": "ftp://x"}):
            with self.assertRaises(ValueError, msg=bad):
                NotifySettings.from_dict(bad)
        n = NotifySettings.from_dict({"url": " https://ntfy.sh/abc ", "events": ["fault", "finished"]})
        self.assertEqual((n.url, n.events), ("https://ntfy.sh/abc", ("finished", "fault")))
        self.assertEqual(NotifySettings.from_dict(n.to_dict()), n)
        self.assertEqual(NotifySettings.load("{broken"), NotifySettings())
        self.assertEqual(notify_mod.split_topic("https://example.org/ntfy/my-topic"),
                         ("https://example.org/ntfy", "my-topic"))

    def test_formats(self):
        self.assertEqual(notify_mod.number(12.345, "cs"), "12,3")
        self.assertEqual(notify_mod.number(12.345, "en", 2), "12.35")
        self.assertEqual(notify_mod.duration(3 * 3600 + 25 * 60), "3 h 25 min")
        self.assertEqual(notify_mod.duration(59), "1 min")


class NotifyTestCase(SimTestCase):
    """A server, a simulated charger, and a fake ntfy server that keeps what it gets."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        for name, value in (("NO_CHARGE_AFTER_S", 0.3), ("OFFLINE_AFTER_S", 0.3)):
            p = mock.patch.object(notify_mod, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.got: list[dict] = []
        self.ntfy_status = 200

        async def publish(request):
            self.got.append(await request.json())
            return web.json_response({"id": "x"}, status=self.ntfy_status)
        app = web.Application()
        app.router.add_post("/", publish)
        self.ntfy = TestServer(app)
        await self.ntfy.start_server()
        self.addAsyncCleanup(self.ntfy.close)
        self.url = f"http://127.0.0.1:{self.ntfy.port}/secret-topic"

    async def setup(self, events=notify_mod.EVENTS, box=None):
        await self.start_server()
        await self.cs.set_notify(NotifySettings(self.url, tuple(events)))
        self.sim = await self.connect_sim(box=box)
        await eventually(lambda: self.charger.safety is not None, what="connect-time check")

    def titles(self) -> list[str]:
        return [m["title"] for m in self.got]

    async def session(self, wh: float):
        await self.charger.remote_start(1)
        await eventually(lambda: self.charger.transactions and self.sim.box.status == "Charging", what="charging")
        self.sim.box.energy_wh += wh
        await self.sim.stop_tx("EVDisconnected")
        await eventually(lambda: not self.charger.transactions, what="session over")


class EventTests(NotifyTestCase):

    async def test_a_finished_session(self):
        await self.setup()
        await self.session(12_345)
        await eventually(lambda: self.got, what="notification")
        m = self.got[0]
        self.assertEqual((m["topic"], m["title"]), ("secret-topic", "Nabíjení skončilo"))
        self.assertIn(f"{CID}: 12,3 kWh za ", m["message"])

    async def test_nothing_for_events_turned_off(self):
        await self.setup(events=["fault"])
        await self.session(5_000)                        # "finished" is off
        await self.charger.set_limit(12)
        await self.setup_nothing_more()

    async def setup_nothing_more(self):
        await asyncio.sleep(0.2)
        self.assertEqual(self.got, [])

    async def test_a_fault_is_reported_once_until_it_clears(self):
        await self.setup()
        for _ in range(2):
            await self.sim.call(call.StatusNotification(connector_id=1, error_code="GroundFailure", status="Faulted"))
        await eventually(lambda: self.got, what="fault notification")
        await asyncio.sleep(0.1)
        self.assertEqual(self.titles(), ["Porucha nabíječky"])
        self.assertIn("GroundFailure", self.got[0]["message"])
        await self.sim.call(call.StatusNotification(connector_id=1, error_code="NoError", status="Available"))
        await self.sim.call(call.StatusNotification(connector_id=1, error_code="GroundFailure", status="Faulted"))
        await eventually(lambda: len(self.got) == 2, what="the same fault again, after it cleared")

    async def test_offline_and_back(self):
        await self.setup()
        box = self.sim.box
        await self.charger._connection.close()
        await eventually(lambda: self.got, what="offline notification")
        self.assertEqual(self.titles(), ["Nabíječka je offline"])
        await self.connect_sim(box=box)
        await eventually(lambda: len(self.got) == 2, what="back online")
        self.assertEqual(self.got[1]["title"], "Nabíječka je zpět")

    async def test_a_short_drop_says_nothing(self):
        await self.setup()
        box = self.sim.box
        await self.charger._connection.close()
        await eventually(lambda: not self.charger.online, what="disconnected")
        await self.connect_sim(box=box)
        await asyncio.sleep(0.5)
        self.assertEqual(self.got, [])

    async def test_car_not_charging_after_a_pause(self):
        await self.setup()
        await self.charger.set_limit(12)
        await self.charger.remote_start(1)
        await eventually(lambda: self.sim.box.status == "Charging", what="charging")
        await self.charger.set_limit(0, until=(datetime.now(timezone.utc) + timedelta(seconds=0.3)).isoformat())
        await eventually(lambda: self.sim.box.status == "SuspendedEVSE", what="paused")
        await eventually(lambda: self.charger.limit_a == 12, what="pause over")
        await self.sim.box.set_status("SuspendedEVSE")    # but the charger doesn't deliver
        await eventually(lambda: self.got, what="no-charge notification")
        self.assertEqual(self.titles(), ["Auto nenabíjí"])
        self.assertIn("pauza skončila", self.got[0]["message"])

    async def test_a_pause_stopping_the_session_is_not_finished(self):
        await self.setup(box=Wallbox(charge_rate=True))
        await self.charger.set_limit(12)
        await self.charger.remote_start(1)
        await eventually(lambda: self.charger.transactions and self.sim.box.status == "Charging", what="charging")
        self.sim.box.energy_wh += 3000
        await self.charger.set_limit(0)
        await eventually(lambda: not self.charger.transactions, what="stopped by the pause")
        await asyncio.sleep(0.2)
        self.assertEqual(self.got, [])

    async def test_a_failing_ntfy_server_doesnt_break_anything(self):
        self.ntfy_status = 500
        await self.setup()
        await self.session(4_000)
        await eventually(lambda: self.cs.notifier.last_error, what="error noted")
        self.assertIn("500", self.cs.notifier.last_error)


class ApiTests(NotifyTestCase):

    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.setup()
        self.client = TestClient(TestServer(build_web_app(self.cs)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.auth = {"Authorization": "Basic " + base64.b64encode(b"admin:x").decode()}

    async def test_saved_tested_and_shown(self):
        post = lambda path, body: self.client.post(path, json=body, headers=self.auth)
        self.assertEqual((await post("/api/notify", {"url": "nope"})).status, 400)
        r = await post("/api/notify", {"url": self.url, "events": ["finished"],
                                       "healthcheck_url": "https://hc-ping.com/abc"})
        self.assertEqual(r.status, 200)
        state = await (await self.client.get("/api/state", headers=self.auth)).json()
        self.assertEqual((state["notify"]["events"], state["notify"]["env_healthcheck"]), (["finished"], False))
        self.assertEqual(self.cs.healthcheck_url, "https://hc-ping.com/abc")
        r = await post("/api/notify/test", {"url": self.url})
        self.assertEqual(r.status, 200)
        self.assertEqual(self.titles(), ["Zkouška"])
        self.ntfy_status = 403
        r = await post("/api/notify/test", {"url": self.url})
        self.assertEqual(r.status, 502)
        self.assertIn("403", (await r.json())["error"])


if __name__ == "__main__":
    unittest.main()
