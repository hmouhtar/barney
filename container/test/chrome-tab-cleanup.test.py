#!/usr/bin/env python3
"""Safety regressions for browser housekeeping; no live browser or tab closures."""
import importlib.util
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone

spec = importlib.util.spec_from_file_location("cleanup", Path(__file__).resolve().parents[1] / "chrome-tab-cleanup.py")
cleanup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cleanup)


class CleanupSafetyTest(unittest.TestCase):
    def snapshots(self, count=8):
        return {str(i): {"url": f"https://example.com/{i}", "origin": i * 1000, "protected": False} for i in range(count)}

    def test_first_observation_never_closes_old_documents(self):
        records = cleanup.update_observations(self.snapshots(), {}, 100000, [])
        self.assertEqual(cleanup.candidates(records, 100000), [])

    def test_desktop_selection_retained_without_protecting_background_tabs(self):
        snapshot = {"url": "https://example.com", "title": "Active page", "origin": 123, "protected": False}
        self.assertTrue(cleanup.protect_selected(snapshot, "Active page")["protected"])
        self.assertFalse(cleanup.protect_selected(snapshot, "Other page")["protected"])
        snapshot["protected"] = True
        self.assertTrue(cleanup.protect_selected(snapshot, "Other page")["protected"])

    def test_age_threshold_and_five_newest_retained(self):
        records = cleanup.update_observations(self.snapshots(), {}, 100000, [])
        self.assertEqual(cleanup.candidates(records, 100000 + cleanup.AGE_SECONDS - 1), [])
        self.assertEqual(set(cleanup.candidates(records, 100000 + cleanup.AGE_SECONDS)), {"0", "1", "2"})

    def test_navigation_resets_age(self):
        snapshots = self.snapshots()
        records = cleanup.update_observations(snapshots, {}, 100000, [])
        snapshots["0"]["origin"] = 999999
        records = cleanup.update_observations(snapshots, records, 150000, [])
        self.assertNotIn("0", cleanup.candidates(records, 150000))

    def test_focus_editor_dirty_form_or_media_protection_resets_age(self):
        snapshots = self.snapshots()
        records = cleanup.update_observations(snapshots, {}, 100000, [])
        snapshots["0"]["protected"] = True
        records = cleanup.update_observations(snapshots, records, 150000, [])
        self.assertNotIn("0", cleanup.candidates(records, 150000))
        snapshots["0"]["protected"] = False
        records = cleanup.update_observations(snapshots, records, 150001, [])
        self.assertNotIn("0", cleanup.candidates(records, 150001))

    def test_user_keep_patterns_and_no_urls_in_state(self):
        records = cleanup.update_observations(self.snapshots(), {}, 100000, ["https://example.com/0"])
        self.assertNotIn("0", cleanup.candidates(records, 150000))
        self.assertNotIn("https://", json.dumps(records))

    def test_tab_becoming_unprotected_waits_another_twelve_hours(self):
        snapshots = self.snapshots()
        snapshots["0"]["protected"] = True
        records = cleanup.update_observations(snapshots, {}, 100000, [])
        snapshots["0"]["protected"] = False
        now = 100000 + cleanup.AGE_SECONDS
        records = cleanup.update_observations(snapshots, records, now, [])
        self.assertNotIn("0", cleanup.candidates(records, now))
        self.assertIn("0", cleanup.candidates(records, now + cleanup.AGE_SECONDS))

    def test_always_retains_a_tab_even_with_zero_keep(self):
        records = cleanup.update_observations(self.snapshots(1), {}, 100000, [])
        self.assertEqual(cleanup.candidates(records, 150000, keep=0), [])

    def test_missing_and_stale_activity_state_skip_cleanup(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            self.assertIsNotNone(cleanup.busy_reason(home, 100000))
            (home / "gateway_state.json").write_text(json.dumps({"gateway_state": "running", "active_agents": 0,
                "updated_at": datetime.fromtimestamp(90000, timezone.utc).isoformat()}))
            self.assertIsNotNone(cleanup.busy_reason(home, 100000))

    def test_foreground_and_background_work_prevent_cleanup(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            state = {"gateway_state": "running", "active_agents": 1,
                "updated_at": datetime.fromtimestamp(100000, timezone.utc).isoformat()}
            (home / "gateway_state.json").write_text(json.dumps(state))
            self.assertEqual(cleanup.busy_reason(home, 100001), "gateway has active work")
            state["active_agents"] = 0
            (home / "gateway_state.json").write_text(json.dumps(state))
            with sqlite3.connect(home / "state.db") as db:
                db.execute("CREATE TABLE async_delegations(state TEXT)")
                db.execute("INSERT INTO async_delegations VALUES ('running')")
            self.assertEqual(cleanup.busy_reason(home, 100001), "background delegation is active")


if __name__ == "__main__":
    unittest.main()
