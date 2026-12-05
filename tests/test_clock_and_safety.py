"""Tests for the Pi's clock, the charger's clock, Disable / ALLOWED_TAGS and the
overnight safety check.

    python -m unittest discover -s tests -v
"""
from __future__ import annotations

import asyncio
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from ocpp.v16 import call

from test_sim import SimTestCase, eventually  # noqa: E402  (also sets up sys.path)

import chargepoint  # noqa: E402
from chargepoint import Charger, bool_value, clock_trusted  # noqa: E402
from sim_charger import Wallbox  # noqa: E402


def iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


class ClockTrustTests(unittest.TestCase):
    """1. The Pi's clock is trusted once it has synced since boot, even if NTP is
    out of reach later (the kernel then reports "not synchronized" after ~9 h)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for p in (mock.patch("chargepoint._synced_this_boot", False),
                  mock.patch("chargepoint.TIMESYNCD_MARKER", Path(self.tmp.name) / "no-such-file"),
                  mock.patch("chargepoint._boot_id", return_value="boot-1"),
                  mock.patch.dict("os.environ", {"RUNTIME_DIRECTORY": self.tmp.name})):
            p.start()
            self.addCleanup(p.stop)

    def synced(self, value):
        return mock.patch("chargepoint.clock_synced", return_value=value)

    def test_never_synced_is_not_trusted(self):
        with self.synced(False):
            self.assertFalse(clock_trusted())

    def test_synced_once_stays_trusted_through_an_outage(self):
        with self.synced(True):
            self.assertTrue(clock_trusted())
        with self.synced(False):
            self.assertTrue(clock_trusted())

    def test_restarted_server_remembers_this_boot(self):
        with self.synced(True):
            clock_trusted()
        chargepoint._synced_this_boot = False          # a new server process
        with self.synced(False):
            self.assertTrue(clock_trusted())

    def test_marker_from_an_earlier_boot_does_not_count(self):
        with self.synced(True):
            clock_trusted()
        chargepoint._synced_this_boot = False
        with mock.patch("chargepoint._boot_id", return_value="boot-2"), self.synced(False):
            self.assertFalse(clock_trusted())

    def test_timesyncd_marker_counts(self):
        marker = Path(self.tmp.name) / "synchronized"
        marker.touch()
        with mock.patch("chargepoint.TIMESYNCD_MARKER", marker), self.synced(False):
            self.assertTrue(clock_trusted())

    def test_not_linux_is_trusted(self):
        with self.synced(None):
            self.assertTrue(clock_trusted())


class OutageTests(SimTestCase):
    """1. Renewals continue when NTP becomes unreachable after the clock synced."""
    lease_renew_s = 0.15

    async def test_limit_keeps_renewing_after_ntp_is_lost(self):
        await self.start_server()
        sim = await self.connect_sim()
        await self.charger.set_limit(10)
        with mock.patch("chargepoint.clock_synced", return_value=False):   # internet down for hours
            count = len(sim.sets())
            await eventually(lambda: len(sim.sets()) >= count + 3, what="renewals during outage")
        self.assertIsNone(self.charger.lease_error)


class ChargerClockTests(SimTestCase):
    """2. The charger's clock is checked and set."""

    def boots(self):
        calls = []
        original = Charger._after_boot

        async def spy(cp):
            calls.append(cp.id)
            await original(cp)
        p = mock.patch.object(Charger, "_after_boot", spy)
        p.start()
        self.addCleanup(p.stop)
        return calls

    async def test_time_given_before_sync_is_corrected_without_a_reboot(self):
        after_boot = self.boots()
        three_hours_ago = iso(datetime.now(timezone.utc) - timedelta(hours=3))
        unsynced = mock.patch("chargepoint.clock_synced", return_value=False)
        unsynced.start()
        with mock.patch("chargepoint.utcnow", return_value=three_hours_ago):  # stale Pi clock
            await self.start_server()
            sim = await self.connect_sim()
        self.assertLess(sim.box.clock_offset, -3 * 3600 + 60)   # the charger took the stale time
        unsynced.stop()                                         # NTP syncs
        await eventually(lambda: abs(sim.box.clock_offset) < 60, what="charger clock set")
        self.assertEqual(len(after_boot), 1)    # the requested boot wasn't treated as a reboot
        self.assertFalse(self.charger._untrusted_time_sent)

    async def test_charger_clock_far_off_is_set_at_most_once_an_hour(self):
        await self.start_server()
        box = Wallbox()
        box.clock_offset = 600                  # 10 min ahead
        sim = await self.connect_sim(box=box, boot=False)
        await eventually(lambda: abs(sim.box.clock_offset) < 60, what="charger clock set")
        sim.box.clock_offset = 600              # drifts away again at once
        await sim.send_status()
        await eventually(lambda: (self.charger.clock_skew or 0) > 500, what="skew seen again")
        await asyncio.sleep(0.3)
        self.assertGreater(sim.box.clock_offset, 500)   # not set again within the hour
        self.assertGreater(self.charger.to_dict()["clock_skew"], 500)

    async def test_small_skew_is_left_alone(self):
        await self.start_server()
        box = Wallbox()
        box.clock_offset = 30
        sim = await self.connect_sim(box=box, boot=False)
        await asyncio.sleep(0.3)
        self.assertEqual(sim.box.clock_offset, 30)


class FailOpenTests(SimTestCase):
    """3. ALLOWED_TAGS doesn't stop sessions started offline; Disable is visible."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.start_server(allowed_tags={"good"})
        box = Wallbox()
        box.config["FreeVendIdTag"] = ["FREE", False]
        self.sim = await self.connect_sim(box=box)
        await eventually(lambda: self.charger.safety is not None, what="configuration read")

    async def start(self, tag, started: datetime, connector=1):
        res = await self.sim.call(call.StartTransaction(
            connector_id=connector, id_tag=tag, meter_start=0, timestamp=iso(started)))
        return res.id_tag_info["status"]

    async def test_unknown_tag_is_rejected_when_live(self):
        self.assertEqual(await self.start("stranger", datetime.now(timezone.utc)), "Invalid")

    async def test_session_started_while_offline_is_accepted(self):
        two_hours_ago = datetime.now(timezone.utc) - timedelta(hours=2)
        self.assertEqual(await self.start("stranger", two_hours_ago), "Accepted")

    async def test_free_vend_tag_is_accepted(self):
        self.assertEqual(await self.start("FREE", datetime.now(timezone.utc)), "Accepted")

    async def test_disabled_charger_is_reported(self):
        self.assertFalse(self.charger.to_dict()["disabled"])
        await self.charger.set_availability(False)
        await eventually(lambda: self.charger.to_dict()["disabled"], what="disabled")
        await self.charger.set_availability(True)
        await eventually(lambda: not self.charger.to_dict()["disabled"], what="enabled")


class SafetyCheckTests(SimTestCase):
    """4. The safety check reads switches correctly and fixes them in their own format."""

    async def check(self, **config) -> dict:
        await self.start_server()
        box = Wallbox()
        del box.config["FreeVendActive"]
        for key, value in config.items():
            box.config[key] = [value, False]
        await self.connect_sim(box=box)
        return await self.charger.check_safety()

    async def test_delay_of_zero_is_not_autostart_off(self):
        result = await self.check(AutoStartDelay="0")
        self.assertEqual(result["autostart"], "unknown")
        self.assertEqual(result["fixes"], [{"key": "AllowOfflineTxForUnknownId", "value": "true",
                                            "label": "Accept any RFID card while offline"}])

    async def test_fix_keeps_the_value_format(self):
        result = await self.check(FreeVendEnabled="0")
        self.assertEqual(result["autostart"], "no")
        self.assertIn({"key": "FreeVendEnabled", "value": "1", "label": "Start charging on plug-in"},
                      result["fixes"])

    async def test_fix_keeps_capitalized_words(self):
        result = await self.check(FreeVendMode="Disabled")
        self.assertIn({"key": "FreeVendMode", "value": "Enabled", "label": "Start charging on plug-in"},
                      result["fixes"])

    async def test_rfid_any_card(self):
        result = await self.check(AllowOfflineTxForUnknownId="true")
        self.assertEqual(result["offline_rfid"], "any")

    async def test_rfid_only_cached_cards(self):
        result = await self.check()     # LocalAuthorizeOffline + AuthorizationCacheEnabled
        self.assertEqual(result["offline_rfid"], "cached")

    async def test_rfid_no_cards_without_cache(self):
        result = await self.check(AuthorizationCacheEnabled="false")
        self.assertEqual(result["offline_rfid"], "none")

    def test_bool_value(self):
        self.assertEqual(bool_value("false", True), "true")
        self.assertEqual(bool_value("0", True), "1")
        self.assertEqual(bool_value("No", True), "Yes")
        self.assertEqual(bool_value("OFF", True), "ON")
        self.assertEqual(bool_value("Enabled", False), "Disabled")
        self.assertEqual(bool_value("weird", True), "true")


if __name__ == "__main__":
    unittest.main()
