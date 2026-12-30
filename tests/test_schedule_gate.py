import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import schedule_gate

TZ = ZoneInfo("America/Toronto")


def toronto(text):
    return datetime.fromisoformat(text).replace(tzinfo=TZ)


class ScheduleGateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state_path = Path(self.tmp.name) / "posted_slots.json"
        self.hist_path = Path(self.tmp.name) / "posted_urls.json"
        self.hist_path.write_text("[]\n", encoding="utf-8")
        self.state_path.write_text(json.dumps({"slots": [], "last_posted_at": None}), encoding="utf-8")
        self.stack_state = mock.patch.object(schedule_gate, "STATE_FILE", self.state_path)
        self.stack_hist = mock.patch.object(schedule_gate, "HIST_FILE", self.hist_path)
        self.stack_git = mock.patch.object(schedule_gate, "history_commit_time", return_value=None)
        for name, value in (("github_history_time", None), ("repository_is_shallow", False)):
            patcher = mock.patch.object(schedule_gate, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.stack_state.start()
        self.stack_hist.start()
        self.stack_git.start()
        self.addCleanup(self.stack_state.stop)
        self.addCleanup(self.stack_hist.stop)
        self.addCleanup(self.stack_git.stop)

    def decide(self, when, **kwargs):
        kwargs.setdefault("state", schedule_gate.load_state(self.state_path))
        kwargs.setdefault("posted_at", schedule_gate.parse_timestamp(kwargs["state"].get("last_posted_at")))
        return schedule_gate.decide(now=toronto(when) if isinstance(when, str) else when, **kwargs)

    def test_slot_windows_cover_toronto_day_and_overnight(self):
        self.assertEqual(schedule_gate.slot_id(schedule_gate.current_slot(toronto("2026-12-29T10:17:00"))), "2026-12-29T10:17")
        self.assertEqual(schedule_gate.slot_id(schedule_gate.current_slot(toronto("2026-12-29T15:16:00"))), "2026-12-29T10:17")
        self.assertEqual(schedule_gate.slot_id(schedule_gate.current_slot(toronto("2026-12-29T15:17:00"))), "2026-12-29T15:17")
        self.assertEqual(schedule_gate.slot_id(schedule_gate.current_slot(toronto("2026-12-29T20:17:00"))), "2026-12-29T20:17")
        self.assertEqual(schedule_gate.slot_id(schedule_gate.current_slot(toronto("2026-12-30T03:22:00"))), "2026-12-29T20:17")
        self.assertEqual(schedule_gate.slot_id(schedule_gate.current_slot(toronto("2026-12-30T10:16:00"))), "2026-12-29T20:17")

    def test_dst_keeps_local_slot_times(self):
        winter = schedule_gate.current_slot(toronto("2026-01-15T10:17:00"))
        summer = schedule_gate.current_slot(toronto("2026-07-15T10:17:00"))
        self.assertEqual(winter.utcoffset(), timedelta(hours=-5))
        self.assertEqual(summer.utcoffset(), timedelta(hours=-4))
        self.assertEqual(schedule_gate.slot_id(winter), "2026-01-15T10:17")
        self.assertEqual(schedule_gate.slot_id(summer), "2026-07-15T10:17")

    def test_open_slot_posts_once(self):
        first = self.decide("2026-12-29T10:20:00")
        self.assertTrue(first["should_post"])
        self.assertEqual(first["slot_id"], "2026-12-29T10:17")
        schedule_gate.record_slot(first["slot_id"], posted_at=toronto("2026-12-29T10:20:00"), path=self.state_path)
        second = self.decide("2026-12-29T10:47:00")
        self.assertFalse(second["should_post"])
        self.assertIn("already filled", second["reason"])

    def test_missed_slot_expires_when_next_slot_begins(self):
        decision = self.decide("2026-12-29T15:17:00")
        self.assertTrue(decision["should_post"])
        self.assertEqual(decision["slot_id"], "2026-12-29T15:17")

    def test_late_runs_do_not_burst_across_a_slot_boundary(self):
        morning = self.decide("2026-12-29T14:49:00")
        self.assertTrue(morning["should_post"])
        schedule_gate.record_slot(morning["slot_id"], posted_at=toronto("2026-12-29T14:49:00"), path=self.state_path)

        too_soon = self.decide("2026-12-29T15:17:00")
        self.assertFalse(too_soon["should_post"])
        self.assertIn("waiting", too_soon["reason"])

        afternoon = self.decide("2026-12-29T17:50:00")
        self.assertTrue(afternoon["should_post"])
        self.assertEqual(afternoon["slot_id"], "2026-12-29T15:17")

    def test_delayed_burst_posts_only_the_current_slot(self):
        first = self.decide("2026-12-29T19:12:00")
        self.assertTrue(first["should_post"])
        self.assertEqual(first["slot_id"], "2026-12-29T15:17")
        schedule_gate.record_slot(first["slot_id"], posted_at=toronto("2026-12-29T19:12:00"), path=self.state_path)

        for later in ("2026-12-29T19:13:00", "2026-12-29T19:40:00", "2026-12-29T20:10:00"):
            skipped = self.decide(later)
            self.assertFalse(skipped["should_post"], later)

    def test_observed_late_runs_fill_at_most_one_slot_each(self):
        # Map the observed UTC starts onto America/Toronto and keep one post per slot.
        observed = [
            "2026-12-27T14:49:00",  # 19:49 UTC, intended 10:17
            "2026-12-27T18:57:00",  # 23:57 UTC, intended 15:17
            "2026-12-28T03:09:00",  # 08:09 UTC, intended 20:17 previous evening
            "2026-12-28T19:12:00",  # 00:12 UTC next day; morning slot was dropped
            "2026-12-29T03:22:00",  # 08:22 UTC, intended 20:17 previous evening
        ]
        posted = []
        for stamp in observed:
            decision = self.decide(stamp)
            if decision["should_post"]:
                posted.append(decision["slot_id"])
                schedule_gate.record_slot(decision["slot_id"], posted_at=toronto(stamp), path=self.state_path)
        self.assertEqual(posted, [
            "2026-12-27T10:17",
            "2026-12-27T15:17",
            "2026-12-27T20:17",
            "2026-12-28T15:17",
            "2026-12-28T20:17",
        ])
        self.assertEqual(len(posted), len(set(posted)))

    def test_history_commit_time_prevents_repost_after_upgrade(self):
        last_post = toronto("2026-12-29T03:22:00")
        with mock.patch.object(schedule_gate, "history_commit_time", return_value=last_post):
            decision = schedule_gate.decide(
                now=toronto("2026-12-29T04:17:00"),
                event="schedule",
                state={"slots": [], "last_posted_at": None},
            )
        self.assertFalse(decision["should_post"])
        self.assertEqual(decision["slot_id"], "2026-12-28T20:17")

        with mock.patch.object(schedule_gate, "history_commit_time", return_value=last_post):
            newer_history = schedule_gate.decide(
                now=toronto("2026-12-29T04:17:00"),
                event="schedule",
                state={"slots": [], "last_posted_at": "2026-12-28T12:00:00-05:00"},
            )
        self.assertFalse(newer_history["should_post"])

    def test_dry_run_previews_without_recording(self):
        decision = schedule_gate.decide(now=toronto("2026-12-29T12:00:00"), event="workflow_dispatch", dry_run=True)
        self.assertTrue(decision["should_post"])
        self.assertFalse(decision["record_slot"])
        before = self.state_path.read_text(encoding="utf-8")
        self.assertEqual(json.loads(before)["slots"], [])

    def test_manual_dispatch_posts_immediately_and_records(self):
        schedule_gate.record_slot("2026-12-29T10:17", posted_at=toronto("2026-12-29T10:20:00"), path=self.state_path)
        decision = schedule_gate.decide(now=toronto("2026-12-29T11:00:00"), event="workflow_dispatch", dry_run=False)
        self.assertTrue(decision["should_post"])
        self.assertTrue(decision["record_slot"])

    def test_corrupt_state_fails_closed(self):
        self.state_path.write_text("{", encoding="utf-8")
        with self.assertRaises(RuntimeError):
            schedule_gate.load_state(self.state_path)
        self.state_path.write_text(json.dumps({"slots": "nope"}), encoding="utf-8")
        with self.assertRaises(RuntimeError):
            schedule_gate.load_state(self.state_path)

    def test_record_keeps_recent_slots_only(self):
        for index in range(35):
            day = datetime(2026, 11, 1, 10, 17, tzinfo=TZ) + timedelta(days=index)
            schedule_gate.record_slot(schedule_gate.slot_id(day), posted_at=day, path=self.state_path)
        state = schedule_gate.load_state(self.state_path)
        self.assertEqual(len(state["slots"]), schedule_gate.KEEP_SLOTS)
        self.assertEqual(state["slots"][0], "2026-11-06T10:17")
        self.assertEqual(state["slots"][-1], "2026-12-05T10:17")


if __name__ == "__main__":
    unittest.main()
