"""Settings in the page, accounts, the activity log, power samples, statistics,
the export, connection history, the backup, and charging goals.

    python -m unittest discover -s tests -v
"""
from __future__ import annotations

import asyncio
import base64
import csv
import io
import sqlite3
import unittest
from datetime import datetime, timedelta, timezone

from aiohttp.test_utils import TestClient, TestServer
from ocpp.v16 import call

from test_sim import CID, SimTestCase, eventually  # noqa: E402  (also sets up sys.path)

from app import build_web_app, session_stats, uptime_summary  # noqa: E402
from sim_charger import Wallbox  # noqa: E402
from tariff import Tariff  # noqa: E402
from test_tariff import window  # noqa: E402


def basic(user: str, password: str) -> dict:
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()}


class WebTestCase(SimTestCase):
    cfg: dict = {}

    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.start_server(**self.cfg)
        self.sim = await self.connect_sim(box=self.make_box())
        self.client = TestClient(TestServer(build_web_app(self.cs)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.auth = basic("admin", "x")

    def make_box(self):
        return Wallbox()

    async def get(self, path, auth=None):
        return await self.client.get(path, headers=auth or self.auth)

    async def post(self, path, body, auth=None):
        return await self.client.post(path, json=body, headers=auth or self.auth)

    async def state(self):
        return await (await self.get("/api/state")).json()

    async def meter(self, wh, power_w=3600):
        b = self.sim.box
        b.energy_wh = wh
        now = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        await self.sim.call(call.MeterValues(connector_id=1, transaction_id=b.tx_id, meter_value=[{
            "timestamp": now, "sampledValue": [
                {"measurand": "Energy.Active.Import.Register", "value": str(wh), "unit": "Wh"},
                {"measurand": "Power.Active.Import", "value": str(power_w), "unit": "W"}]}]))

    async def charging(self):
        await self.charger.remote_start(1)
        await eventually(lambda: self.charger.transactions and self.sim.box.status == "Charging", what="charging")
        return self.charger.transactions[1]["transaction_id"]


class DisplayTests(WebTestCase):
    cfg = {"battery_kwh": 60, "morning_hour": 6}

    async def test_saved_in_the_page_wins_over_the_environment(self):
        self.assertEqual((await self.state())["display"]["battery_kwh"], 60)
        r = await self.post("/api/display", {"battery_kwh": 39.2, "morning_hour": 7, "car_name": "Kona"})
        self.assertEqual(r.status, 200)
        d = (await self.state())["display"]
        self.assertEqual((d["battery_kwh"], d["morning_hour"], d["car_name"]), (39.2, 7, "Kona"))
        self.cs.display = None                                   # as after a restart
        self.assertEqual((await self.state())["display"]["car_name"], "Kona")
        for bad in ({"battery_kwh": 0, "morning_hour": 7}, {"battery_kwh": 40, "morning_hour": 24},
                    {"battery_kwh": "40", "morning_hour": 7}, {"morning_hour": True}):
            self.assertEqual((await self.post("/api/display", bad)).status, 400, bad)


class AccountTests(WebTestCase):

    async def test_an_account_can_log_in_until_removed(self):
        self.assertEqual((await self.get("/api/state", basic("eva", "secret-pass"))).status, 401)
        self.assertEqual((await self.post("/api/accounts", {"name": "eva", "password": "short"})).status, 400)
        self.assertEqual((await self.post("/api/accounts", {"name": "admin", "password": "long enough"})).status, 400)
        self.assertEqual((await self.post("/api/accounts", {"name": "eva", "password": "secret-pass"})).status, 200)
        r = await self.get("/api/state", basic("eva", "secret-pass"))
        self.assertEqual(r.status, 200)
        self.assertEqual((await r.json())["me"], "eva")
        self.assertEqual((await self.get("/api/state", basic("eva", "wrong-pass"))).status, 401)
        listed = (await (await self.get("/api/accounts")).json())["result"]
        self.assertEqual(([a["name"] for a in listed["accounts"]], listed["main"]), (["eva"], "admin"))
        # A new password: the old one stops working at once, even though it was remembered.
        await self.post("/api/accounts", {"name": "eva", "password": "another-pass"})
        self.assertEqual((await self.get("/api/state", basic("eva", "secret-pass"))).status, 401)
        self.assertEqual((await self.get("/api/state", basic("eva", "another-pass"))).status, 200)
        self.assertEqual((await self.post("/api/accounts/delete", {"name": "eva"})).status, 200)
        self.assertEqual((await self.get("/api/state", basic("eva", "another-pass"))).status, 401)
        self.assertEqual((await self.post("/api/accounts/delete", {"name": "eva"})).status, 404)

    async def test_the_password_is_stored_hashed(self):
        await self.post("/api/accounts", {"name": "eva", "password": "secret-pass"})
        row = self.cs.store.sync.get_user("eva")
        self.assertNotIn(b"secret-pass", row["hash"] + row["salt"])

    async def test_changes_are_logged_with_the_account_and_without_passwords(self):
        await self.post("/api/accounts", {"name": "eva", "password": "secret-pass"})
        await self.post(f"/api/chargers/{CID}/limit", {"amps": 10}, basic("eva", "secret-pass"))
        acts = (await (await self.get("/api/activity")).json())["result"]
        self.assertEqual((acts[0]["user"], acts[0]["charger_id"], acts[0]["action"]), ("eva", CID, "limit"))
        self.assertIn('"amps": 10', acts[0]["detail"])
        self.assertEqual((acts[1]["user"], acts[1]["action"]), ("admin", "accounts"))
        self.assertNotIn("secret", acts[1]["detail"])


class HistoryTests(WebTestCase):

    async def test_samples_detail_stats_and_export(self):
        tx = await self.charging()
        start = self.charger.transactions[1]["meter_start"]
        await self.meter(start + 1500)
        self.charger.transactions[1]["sample_t"] = -1e9             # the next one is due
        await self.meter(start + 2500)
        shown = self.charger.to_dict()["connectors"][0]["session"]["samples"]
        self.assertEqual([p[2] for p in shown], [1500, 2500])
        await self.sim.stop_tx("Local")
        await eventually(lambda: not self.charger.transactions, what="stopped")
        detail = (await (await self.get(f"/api/sessions/{tx}")).json())["result"]
        self.assertEqual([p[2] for p in detail["samples"]], [1500, 2500])
        self.assertEqual((await self.get("/api/sessions/123")).status, 404)
        stats = (await (await self.get("/api/stats")).json())["result"]
        this_month = datetime.now().strftime("%Y-%m")
        self.assertEqual(stats["months"][-1]["month"], this_month)
        self.assertEqual(stats["months"][-1]["sessions"], 1)
        self.assertEqual(len(stats["days"]), 31)
        self.assertEqual(stats["days"][-1]["sessions"], 1)
        r = await self.get("/api/sessions.csv")
        self.assertIn("attachment", r.headers["Content-Disposition"])
        rows = list(csv.reader(io.StringIO((await r.read()).decode("utf-8-sig"))))
        self.assertEqual(rows[0][0], "session")
        self.assertEqual(rows[1][0], str(tx))

    async def test_backup_is_a_working_database(self):
        await self.post("/api/display", {"battery_kwh": 39.2, "morning_hour": 7})
        r = await self.get("/api/backup")
        self.assertEqual(r.status, 200)
        data = await r.read()
        self.assertTrue(data.startswith(b"SQLite format 3"))
        db = sqlite3.connect(":memory:")
        db.deserialize(data)
        self.assertEqual(db.execute("SELECT count(*) FROM settings WHERE key = 'display'").fetchone()[0], 1)

    async def test_connection_history(self):
        await eventually(lambda: self.cs.store.sync.connections(CID, "2000-01-01"), what="connect recorded")
        await self.charger._connection.close()
        await eventually(lambda: len(self.cs.store.sync.connections(CID, "2000-01-01")) == 2, what="drop recorded")
        self.sim = await self.connect_sim()
        await eventually(lambda: len(self.cs.store.sync.connections(CID, "2000-01-01")) == 3, what="back")
        r = (await (await self.get(f"/api/chargers/{CID}/connections")).json())["result"]
        self.assertEqual([e[1] for e in r["events"]], ["up", "down", "up"])
        self.assertEqual(r["day"]["drops"], 1)


class SummaryTests(unittest.TestCase):

    def test_uptime(self):
        now = datetime(2026, 1, 2, 12, tzinfo=timezone.utc)
        since = now - timedelta(hours=24)
        iso = lambda h: (since + timedelta(hours=h)).isoformat()
        events = [((since - timedelta(hours=5)).isoformat(), "up"), (iso(6), "down"), (iso(12), "up")]
        s = uptime_summary(events, since, now)
        self.assertEqual((s["online_pct"], s["drops"]), (75.0, 1))
        self.assertIsNone(uptime_summary([], since, now))
        self.assertEqual(uptime_summary([(iso(18), "up")], since, now)["online_pct"], 100.0)

    def test_stats_by_local_month(self):
        now = datetime.now(timezone.utc)
        rows = [{"start_ts": now.isoformat(), "energy_wh": 5000, "energy_low_wh": 4000, "energy_high_wh": 1000,
                 "cost": 20.0, "currency": "Kč"},
                {"start_ts": now.isoformat(), "energy_wh": None, "energy_low_wh": None, "energy_high_wh": None,
                 "cost": None, "currency": None}]
        s = session_stats(rows, now)
        m = s["months"][-1]
        self.assertEqual((m["sessions"], m["wh"], m["wh_low"], m["cost"], m["currency"]), (1, 5000, 4000, 20.0, "Kč"))


class GoalTests(WebTestCase):

    def make_box(self):
        box = Wallbox(charge_rate=True)             # like the e-Vision: a pause stops the session
        box.car_stays_plugged = True
        return box

    async def test_reaching_the_goal_pauses_and_unplugging_ends_it(self):
        await self.charging()
        start = self.charger.transactions[1]["meter_start"]
        r = await self.post(f"/api/chargers/{CID}/goal", {"add_wh": 2000, "meta": {"to_pct": 80}})
        self.assertEqual(r.status, 200)
        await self.meter(start + 1000)
        self.assertEqual((await self.state())["chargers"][0]["goal"]["done_wh"], 1000)
        await self.meter(start + 2100)
        await eventually(lambda: self.charger.limit_a == 0 and self.charger.pause_reason == "goal", what="goal pause")
        await eventually(lambda: not self.charger.transactions, what="session stopped (ChargeRate pause)")
        self.assertIsNotNone(self.charger.goal["reached"])
        await self.sim.box.set_status("Available")                    # unplugged
        await eventually(lambda: self.charger.goal is None, what="goal cleared")
        await eventually(lambda: self.charger.limit_a != 0, what="goal pause ended")

    async def test_progress_carries_over_a_stopped_session(self):
        await self.post(f"/api/chargers/{CID}/goal", {"add_wh": 5000})
        self.assertIsNone(self.charger.goal["tx"])
        await self.charging()
        start = self.charger.transactions[1]["meter_start"]
        await self.charger.apply_goal()
        await self.meter(start + 2000)
        await self.sim.stop_tx("Remote")
        await eventually(lambda: not self.charger.transactions, what="stopped")
        await self.sim.box.set_status("Finishing")                    # still plugged in
        self.assertEqual(self.charger.goal_progress(), 2000)
        await self.charging()
        await self.charger.apply_goal()
        start = self.charger.transactions[1]["meter_start"]
        await self.meter(start + 1000)
        self.assertEqual(self.charger.goal_progress(), 3000)

    async def test_configuration_keys_can_be_asked_for_by_name(self):
        res = await (await self.post(f"/api/chargers/{CID}/config/probe", {"keys": ["HeartbeatInterval", "NoSuchKey"]})).json()
        self.assertEqual([k["key"] for k in res["result"]["known"]], ["HeartbeatInterval"])
        self.assertEqual(res["result"]["unknown"], ["NoSuchKey"])
        # it only reads, so it isn't listed under "who changed what"
        activity = (await (await self.get("/api/activity")).json())["result"]
        self.assertNotIn("config/probe", [x["action"] for x in activity])
        self.assertEqual((await self.post(f"/api/chargers/{CID}/config/probe", {"keys": ["x"] * 21})).status, 400)
        # the e-Vision rebooted on "ResetRetries": command-like names are refused before they're sent
        self.assertEqual((await self.post(f"/api/chargers/{CID}/config/probe", {"keys": ["ResetRetries"]})).status, 400)

    async def test_the_last_goal_is_remembered_for_every_phone(self):
        self.assertIsNone((await self.state())["chargers"][0]["last_goal"])
        await self.post(f"/api/chargers/{CID}/goal", {"add_wh": 15000, "meta": {"from_pct": 40, "to_pct": 80}})
        await self.post(f"/api/chargers/{CID}/goal/clear", {})
        last = (await self.state())["chargers"][0]["last_goal"]
        self.assertEqual((last["add_wh"], last["meta"]["to_pct"]), (15000, 80))
        self.charger.last_goal = None
        await self.charger.load()                                   # as after a restart
        self.assertEqual(self.charger.last_goal["meta"]["to_pct"], 80)

    async def test_resuming_after_the_goal_ends_it(self):
        await self.charging()
        start = self.charger.transactions[1]["meter_start"]
        await self.post(f"/api/chargers/{CID}/goal", {"add_wh": 500})
        await self.meter(start + 600)
        await eventually(lambda: self.charger.pause_reason == "goal", what="goal pause")
        await self.charger.set_limit(16)
        await self.charger.apply_goal()
        self.assertIsNone(self.charger.goal)

    async def test_the_high_rate_only_when_the_low_rate_hours_are_not_enough(self):
        await self.charger.set_limit(16)
        # Low rate starts in 2 h and lasts 1 h: about 3.7 kWh at 16 A.
        await self.cs.set_tariff(Tariff.from_dict({"windows": [window(120, 180)], "auto": True}))
        self.assertEqual(self.charger.pause_reason, "tariff")
        by = (datetime.now(timezone.utc) + timedelta(hours=4)).isoformat()
        await self.post(f"/api/chargers/{CID}/goal", {"add_wh": 2000, "by": by})
        self.assertEqual(self.charger.pause_reason, "tariff")         # the low rate is enough: waits
        await self.post(f"/api/chargers/{CID}/goal", {"add_wh": 8000, "by": by})
        self.assertEqual(self.charger.limit_a, 16)                    # not enough: charges now
        self.assertTrue((await self.state())["chargers"][0]["goal"]["high_rate"])
        for bad in ({"add_wh": 10}, {"add_wh": 2000, "by": "tomorrow"},
                    {"add_wh": 2000, "by": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()}):
            self.assertEqual((await self.post(f"/api/chargers/{CID}/goal", bad)).status, 400, bad)
        await self.post(f"/api/chargers/{CID}/goal/clear", {})
        self.assertIsNone(self.charger.goal)


if __name__ == "__main__":
    unittest.main()
