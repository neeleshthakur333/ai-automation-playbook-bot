import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import schedule_gate

TZ = ZoneInfo("America/Toronto")


def toronto(value):
    return datetime.fromisoformat(value).replace(tzinfo=TZ)


class Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


class HistoryFallbackTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.source = base / "source"
        self.source.mkdir()
        self.git("init", "-q")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.com")
        (self.source / "posted_urls.json").write_text('["https://github.com/owner/tool"]\n')
        self.commit("Add post", "2026-12-30T14:00:00-05:00")
        (self.source / "posted_slots.json").write_text(json.dumps({"slots": [], "last_posted_at": None}))
        self.commit("Initialize scheduler", "2026-12-30T14:30:00-05:00")
        self.shallow = base / "shallow"
        subprocess.run(["git", "clone", "-q", "--depth", "1", self.source.as_uri(), str(self.shallow)],
                       check=True, capture_output=True)

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.source, check=True, capture_output=True, text=True).stdout

    def commit(self, message, date):
        self.git("add", ".")
        env = dict(os.environ, GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date)
        subprocess.run(["git", "commit", "-qm", message], cwd=self.source, env=env, check=True, capture_output=True)

    def use(self, directory):
        previous = os.getcwd()
        os.chdir(directory)
        self.addCleanup(os.chdir, previous)

    def api_response(self):
        return Response(json.dumps([{"commit": {"committer": {"date": "2026-12-30T19:00:00Z"}}}]).encode())

    def test_shallow_first_run_uses_github_api(self):
        self.use(self.shallow)
        self.assertTrue(schedule_gate.repository_is_shallow())
        # Older Git versions return nothing here; newer ones may report the
        # unrelated shallow boundary commit. Neither result should be trusted
        # when the API provides the actual history.
        requests = []

        def open_api(req, timeout=20):
            requests.append(req)
            return self.api_response()

        env = {"GITHUB_REPOSITORY": "owner/repo", "GITHUB_TOKEN": "test-token", "GITHUB_SHA": "abc123"}
        with mock.patch.dict(os.environ, env), mock.patch.object(schedule_gate.urllib.request, "urlopen", side_effect=open_api):
            early = schedule_gate.decide(now=toronto("2026-12-30T15:17:00"))
            self.assertFalse(early["should_post"])
            self.assertIn("waiting", early["reason"])
            late = schedule_gate.decide(now=toronto("2026-12-30T17:17:00"))
            self.assertTrue(late["should_post"])

        url = urlsplit(requests[0].full_url)
        self.assertEqual(url.path, "/repos/owner/repo/commits")
        self.assertEqual(parse_qs(url.query)["path"], ["posted_urls.json"])
        self.assertEqual(parse_qs(url.query)["sha"], ["abc123"])
        self.assertEqual(requests[0].get_header("Authorization"), "Bearer test-token")

    def test_shallow_late_run_is_not_delayed_by_unrelated_commit(self):
        self.use(self.shallow)
        with mock.patch.object(schedule_gate, "github_history_time", return_value=toronto("2026-12-30T14:00:00")):
            decision = schedule_gate.decide(now=toronto("2026-12-30T17:17:00"))
        self.assertTrue(decision["should_post"])

    def test_full_history_uses_local_git(self):
        self.use(self.source)
        with mock.patch.object(schedule_gate.urllib.request, "urlopen", side_effect=AssertionError("unexpected network")):
            last = schedule_gate.last_posted_at(schedule_gate.empty_state())
            self.assertEqual(last, toronto("2026-12-30T14:00:00"))
            self.assertFalse(schedule_gate.decide(now=toronto("2026-12-30T15:17:00"))["should_post"])

    def test_unknown_history_skips_scheduled_post(self):
        self.use(self.shallow)
        env = {"GITHUB_REPOSITORY": "owner/repo"}
        with mock.patch.dict(os.environ, env), \
             mock.patch.object(schedule_gate.urllib.request, "urlopen", side_effect=OSError("offline")), \
             mock.patch("sys.stderr", new_callable=io.StringIO):
            with mock.patch.object(schedule_gate, "history_commit_time", return_value=None):
                decision = schedule_gate.decide(now=toronto("2026-12-30T15:17:00"))
            self.assertFalse(decision["should_post"])
            self.assertFalse(decision["record_slot"])
            self.assertIn("unknown", decision["reason"])
            self.assertTrue(schedule_gate.decide(now=toronto("2026-12-30T15:17:00"), event="workflow_dispatch")["should_post"])
            self.assertTrue(schedule_gate.decide(now=toronto("2026-12-30T15:17:00"), dry_run=True)["should_post"])

    def test_recorded_state_still_enforces_gap(self):
        self.use(self.shallow)
        state = {"slots": [], "last_posted_at": "2026-12-30T14:10:00-05:00"}
        with mock.patch.object(schedule_gate, "github_history_time", return_value=None):
            decision = schedule_gate.decide(now=toronto("2026-12-30T15:17:00"), state=state)
        self.assertFalse(decision["should_post"])

    def test_empty_history_allows_initial_post(self):
        self.use(self.shallow)
        Path("posted_urls.json").write_text("[]")
        with mock.patch.object(schedule_gate, "github_history_time", return_value=None), \
             mock.patch.object(schedule_gate, "history_commit_time", return_value=None):
            self.assertTrue(schedule_gate.decide(now=toronto("2026-12-30T15:17:00"))["should_post"])

    def test_workflow_fetches_full_history(self):
        workflow = (ROOT / ".github" / "workflows" / "daily_post.yml").read_text()
        checkout = workflow.split("- uses: actions/checkout@v4", 1)[1].split("- uses:", 1)[0]
        self.assertRegex(checkout, r"(?m)^\s+fetch-depth:\s*0\s*$")
        gate = workflow.split("- name: Decide whether this run should post", 1)[1].split("- name:", 1)[0]
        self.assertIn("GITHUB_TOKEN:", gate)


if __name__ == "__main__":
    unittest.main()
