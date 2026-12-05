"""Tests for the second analysis' medium and low findings: connection setup races,
meter timestamps, per-connector limits, the saved UI password, web security
headers, API input checks, and more.

    python -m unittest discover -s tests -v
"""
from __future__ import annotations

import asyncio
import os
import stat
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from aiohttp import BasicAuth
from aiohttp.test_utils import TestClient, TestServer
from ocpp.v16 import call
from websockets.asyncio.client import connect

from test_sim import CID, SimTestCase, eventually  # noqa: E402  (also sets up sys.path)

from app import build_web_app, ensure_ui_password  # noqa: E402
from chargepoint import Charger  # noqa: E402
from sim_charger import Wallbox  # noqa: E402


def iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


class SetupRaceTests(SimTestCase):
    """5. Simultaneous connections under one id leave exactly one connected."""

    async def test_simultaneous_connections_leave_no_orphan(self):
        created: list[Charger] = []
        original_init = Charger.__init__

        def recording_init(cp, *args, **kw):
            original_init(cp, *args, **kw)
            created.append(cp)

        def online_chargers(cid):
            return [cp for cp in created if cp.online and cp.id == cid]

        p = mock.patch.object(Charger, "__init__", recording_init)
        p.start()
        self.addCleanup(p.stop)
        await self.start_server()
        url = f"ws://127.0.0.1:{self.port}/RACE"
        sockets = await asyncio.gather(*(connect(url, subprotocols=["ocpp1.6"]) for _ in range(3)))
        self.sockets.extend(sockets)
        await eventually(lambda: len(online_chargers("RACE")) == 1, what="one connection left")
        self.assertIs(online_chargers("RACE")[0], self.cs.chargers["RACE"])
        await eventually(lambda: sum(ws.state.name == "OPEN" for ws in sockets) == 1,
                         what="the others closed")


class MeterTimeTests(SimTestCase):
    """6. Meter timestamps: future dates and a charger clock that runs behind."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        # Leave the charger's clock as it is: these tests are about reading timestamps.
        p = mock.patch.object(Charger, "set_charger_clock_if_needed", return_value=False)
        p.start()
        self.addCleanup(p.stop)

    async def power(self, sim, watts, ts: str):
        await sim.call(call.MeterValues(connector_id=1, meter_value=[{"timestamp": ts, "sampledValue": [
            {"measurand": "Power.Active.Import", "value": str(watts), "unit": "W"}]}]))

    async def test_future_dated_sample_does_not_freeze_the_meter(self):
        await self.start_server()
        sim = await self.connect_sim()
        now = datetime.now(timezone.utc)
        await self.power(sim, 1111, iso(now + timedelta(days=1)))
        await self.power(sim, 7000, iso(now))
        self.assertEqual(self.charger.meter[1]["power_w"], 7000)

    async def test_charger_clock_behind_still_shows_live_values(self):
        await self.start_server()
        box = Wallbox()
        box.clock_offset = -20 * 60                     # 20 min behind
        sim = await self.connect_sim(box=box, boot=False)
        await eventually(lambda: self.charger.clock_skew is not None, what="clock measured")
        await self.power(sim, 7000, box.now())
        self.assertEqual(self.charger.meter[1]["power_w"], 7000)
        updated = datetime.fromisoformat(self.charger.meter[1]["updated"])
        self.assertLess(abs((updated - datetime.now(timezone.utc)).total_seconds()), 60)


class PerConnectorTests(SimTestCase):
    """7. A connector that shows up later still gets the limit."""

    async def test_connector_reported_later_gets_the_limit(self):
        await self.start_server()
        sim = await self.connect_sim()
        sim.reject_connector_0 = True
        await self.charger.set_limit(8)
        self.assertEqual(sorted(op[3] for op in sim.sets()), [1])
        self.charger.num_connectors = 2                 # learned later
        sim.ops.clear()
        await self.charger.renew_limit()
        self.assertEqual(sorted(op[3] for op in sim.sets()), [1, 2])


class UiPasswordFileTests(unittest.TestCase):
    """8. An empty or cut-short password file is never used."""

    def run_with(self, content: str | None):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ui_password"
            if content is not None:
                path.write_text(content)
            pw, file, created = ensure_ui_password(str(Path(tmp) / "ocpp.db"))
            mode = stat.S_IMODE(os.stat(file).st_mode)
            saved = file.read_text().strip()
            leftovers = sorted(p.name for p in Path(tmp).iterdir())
        return pw, created, mode, saved, leftovers

    def test_empty_file_is_replaced(self):
        pw, created, mode, saved, leftovers = self.run_with("")
        self.assertTrue(created)
        self.assertGreaterEqual(len(pw), 12)
        self.assertEqual((saved, mode, leftovers), (pw, 0o600, ["ui_password"]))

    def test_short_file_is_replaced(self):
        pw, created, *_ = self.run_with("abc\n")
        self.assertTrue(created)
        self.assertNotEqual(pw, "abc")

    def test_good_file_is_kept(self):
        pw, created, *_ = self.run_with("a-good-long-password\n")
        self.assertEqual((pw, created), ("a-good-long-password", False))


class WebTests(SimTestCase):
    """9 and 10. Security headers on every response; API values are checked."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.start_server()
        self.sim = await self.connect_sim()
        self.client = TestClient(TestServer(build_web_app(self.cs)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.auth = BasicAuth("admin", "x")

    async def post(self, path, body):
        r = await self.client.post(f"/api/chargers/{CID}/{path}", json=body, auth=self.auth)
        return r.status, await r.json()

    async def test_security_headers_everywhere(self):
        for path, auth, status in (("/", self.auth, 200), ("/api/state", None, 401),
                                   ("/nope", self.auth, 404)):
            r = await self.client.get(path, auth=auth)
            self.assertEqual(r.status, status, path)
            self.assertEqual(r.headers.get("X-Frame-Options"), "DENY", path)
            self.assertIn("frame-ancestors 'none'", r.headers.get("Content-Security-Policy", ""), path)

    async def test_booleans_must_be_booleans(self):
        status, body = await self.post("availability", {"operative": "false"})
        self.assertEqual(status, 400)
        self.assertIn("operative", body["error"])
        status, _ = await self.post("reset", {"hard": "yes"})
        self.assertEqual(status, 400)
        status, _ = await self.post("availability", {"operative": True})
        self.assertEqual(status, 200)

    async def test_connector_ids_must_be_whole_numbers(self):
        for bad in ("1", 1.5, True, -1, 0):
            status, _ = await self.post("start", {"connector_id": bad})
            self.assertEqual(status, 400, bad)
        status, _ = await self.post("trigger", {"message": "StatusNotification", "connector_id": "x"})
        self.assertEqual(status, 400)
        status, _ = await self.post("trigger", {"message": "StatusNotification", "connector_id": 0})
        self.assertEqual(status, 200)


if __name__ == "__main__":
    unittest.main()
