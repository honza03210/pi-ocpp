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

import base64
from aiohttp.test_utils import TestClient, TestServer
from ocpp.v16 import call
from websockets.asyncio.client import connect

from test_sim import CID, SimTestCase, eventually  # noqa: E402  (also sets up sys.path)

import chargepoint  # noqa: E402
from app import build_web_app, ensure_ui_password  # noqa: E402
from chargepoint import Charger  # noqa: E402
from sim_charger import Wallbox  # noqa: E402


def basic_auth(user: str, password: str) -> dict:
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": "Basic " + token}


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
        # Wait until all three have been set up (a Charger is online from creation,
        # before it's registered), then exactly one may be left.
        await eventually(lambda: len(created) == 3 and "RACE" in self.cs.chargers
                         and len(online_chargers("RACE")) == 1, what="one connection left")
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
        # The connect-time check reads NumberOfConnectors: let it finish before faking a second one.
        await eventually(lambda: self.charger.safety is not None, what="connect-time check")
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
        self.auth = basic_auth("admin", "x")

    async def post(self, path, body):
        r = await self.client.post(f"/api/chargers/{CID}/{path}", json=body, headers=self.auth)
        return r.status, await r.json()

    async def test_security_headers_everywhere(self):
        for path, auth, status in (("/", self.auth, 200), ("/api/state", None, 401),
                                   ("/nope", self.auth, 404)):
            self.client.session.cookie_jar.clear()                  # no login cookie from the one before
            r = await self.client.get(path, headers=auth or {})
            self.assertEqual(r.status, status, path)
            self.assertEqual(r.headers.get("X-Frame-Options"), "DENY", path)
            self.assertIn("frame-ancestors 'none'", r.headers.get("Content-Security-Policy", ""), path)

    async def test_a_login_cookie_keeps_you_signed_in(self):
        from app import LOGIN_COOKIE
        r = await self.client.get("/api/state", headers=self.auth)
        self.assertEqual(r.status, 200)
        cookie = r.cookies[LOGIN_COOKIE]
        self.assertTrue(cookie["httponly"])
        self.assertEqual(cookie["samesite"], "Lax")
        r = await self.client.get("/api/state")                      # no password: the cookie does it
        self.assertEqual(r.status, 200)
        self.assertNotIn(LOGIN_COOKIE, r.cookies)                     # still fresh: not sent again
        r = await self.client.post(f"/api/chargers/{CID}/availability", json={"operative": True})
        self.assertEqual(r.status, 200)
        # forged or tampered with: refused
        name, issued, fp, mac = cookie.value.split(".")
        for bad in (f"{name}.{int(issued) + 1}.{fp}.{mac}", "x", f"{name}.{issued}.{fp}.{'0' * 64}"):
            self.client.session.cookie_jar.clear()
            r = await self.client.get("/api/state", cookies={LOGIN_COOKIE: bad})
            self.assertEqual(r.status, 401, bad)

    async def test_a_changed_password_or_removed_account_ends_the_cookie(self):
        from app import LOGIN_COOKIE
        r = await self.client.post("/api/accounts", json={"name": "lukas", "password": "first-password"}, headers=self.auth)
        self.assertEqual(r.status, 200)
        self.client.session.cookie_jar.clear()
        r = await self.client.get("/api/state", headers=basic_auth("lukas", "first-password"))
        lukas = r.cookies[LOGIN_COOKIE].value
        self.client.session.cookie_jar.clear()
        r = await self.client.get("/api/state", cookies={LOGIN_COOKIE: lukas})
        self.assertEqual(r.status, 200)
        await self.client.post("/api/accounts", json={"name": "lukas", "password": "second-password"}, headers=self.auth)
        self.client.session.cookie_jar.clear()
        r = await self.client.get("/api/state", cookies={LOGIN_COOKIE: lukas})
        self.assertEqual(r.status, 401)
        r = await self.client.get("/api/state", headers=basic_auth("lukas", "second-password"))
        lukas = r.cookies[LOGIN_COOKIE].value
        await self.client.post("/api/accounts/delete", json={"name": "lukas"}, headers=self.auth)
        self.client.session.cookie_jar.clear()
        r = await self.client.get("/api/state", cookies={LOGIN_COOKIE: lukas})
        self.assertEqual(r.status, 401)

    async def test_a_refusal_by_the_charger_is_not_a_gateway_error(self):
        async def refuse(key, value):
            raise chargepoint.CommandError("charger answered Rejected")
        self.cs.chargers[CID].change_configuration = refuse
        status, body = await self.post("config", {"key": "ChargeRate", "value": "0"})
        self.assertEqual((status, body["error"]), (409, "charger answered Rejected"))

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



class IdentifiedChargerTests(SimTestCase):
    """14. A device that never identifies itself as a charger is forgotten."""

    async def test_device_that_only_sends_heartbeats_is_forgotten(self):
        await self.start_server(healthcheck_grace=0)
        sim = await self.connect_sim(cid="REAL")
        ws = await connect(f"ws://127.0.0.1:{self.port}/JUNK", subprotocols=["ocpp1.6"])
        await ws.send('[2, "1", "Heartbeat", {}]')
        await ws.recv()
        self.assertIn("JUNK", self.cs.chargers)
        await ws.close()
        await eventually(lambda: "JUNK" not in self.cs.chargers, what="junk forgotten")
        self.assertIsNone(self.cs.health_problem())
        self.assertTrue(self.cs.chargers["REAL"].online)
        await sim._connection.close()
        await eventually(lambda: not self.cs.chargers["REAL"].online, what="real charger offline")
        self.assertIn("REAL", self.cs.chargers)       # a real charger is remembered


class DatabaseErrorTests(SimTestCase):
    """15. A database error while recording a session still gets the charger an answer."""

    async def test_start_and_stop_are_answered_when_the_database_fails(self):
        import sqlite3
        await self.start_server()
        sim = await self.connect_sim()
        broken = sqlite3.OperationalError("disk I/O error")
        with mock.patch.object(self.cs.store, "start_session", side_effect=broken), \
                mock.patch.object(self.cs.store, "stop_session", side_effect=broken):
            started = await sim.call(call.StartTransaction(
                connector_id=1, id_tag="x", meter_start=0, timestamp=iso(datetime.now(timezone.utc))))
            self.assertGreaterEqual(started.transaction_id, 1_000_000_000)
            self.assertEqual(self.charger.transactions[1]["transaction_id"], started.transaction_id)
            stopped = await sim.call(call.StopTransaction(
                meter_stop=10, timestamp=iso(datetime.now(timezone.utc)),
                transaction_id=started.transaction_id))
            self.assertIsNotNone(stopped)
        self.assertNotIn(1, self.charger.transactions)

    async def test_state_page_works_without_the_history(self):
        import sqlite3
        await self.start_server()
        await self.connect_sim()
        client = TestClient(TestServer(build_web_app(self.cs)))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        with mock.patch.object(self.cs.store, "recent_sessions",
                               side_effect=sqlite3.OperationalError("disk I/O error")):
            r = await client.get("/api/state", headers=basic_auth("admin", "x"))
            body = await r.json()
        self.assertEqual((r.status, body["sessions"], len(body["chargers"])), (200, [], 1))


class AbsoluteProfileTests(SimTestCase):
    """16. An Absolute profile carries its start time."""

    async def test_absolute_profile_has_start_schedule(self):
        await self.start_server(profile_kind="Absolute")
        sim = await self.connect_sim()
        await self.charger.set_limit(10)
        sent = [e["msg"] for e in self.charger.events if '"SetChargingProfile"' in e["msg"]][-1]
        self.assertIn('"chargingProfileKind":"Absolute"', sent.replace(" ", ""))
        self.assertIn('"startSchedule"', sent)

    async def test_relative_profile_has_none(self):
        await self.start_server()
        await self.connect_sim()
        await self.charger.set_limit(10)
        sent = [e["msg"] for e in self.charger.events if '"SetChargingProfile"' in e["msg"]][-1]
        self.assertNotIn('"startSchedule"', sent)


if __name__ == "__main__":
    unittest.main()
