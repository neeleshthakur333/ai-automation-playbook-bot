import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import auto_post
import channel_index as ci


def repo(name):
    return {"full_name": name, "html_url": "https://github.com/" + name,
            "description": "Automate repetitive workflows with agents and scripts.",
            "stargazers_count": 1200}


class OrganisedPostTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.hist = self.base / "posted_urls.json"
        self.save("posted_urls.json", [])
        (self.base / "docs").mkdir()
        self.index = self.base / ci.INDEX
        self.index.write_text((ROOT / ci.INDEX).read_text())
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch.object(auto_post, "HIST_FILE", self.hist))
        stack.enter_context(mock.patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "test"}, clear=True))
        stack.enter_context(mock.patch("urllib.request.urlopen", side_effect=AssertionError("network disabled")))
        self.out = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        stack.enter_context(contextlib.redirect_stderr(io.StringIO()))

    def save(self, name, data):
        (self.base / name).write_text(json.dumps(data))

    def run_post(self, repos, args=None):
        with mock.patch.object(auto_post, "search_repos", return_value=repos), \
             mock.patch.object(auto_post, "send_telegram", return_value=900) as send:
            auto_post.main(args or [])
        return send

    def test_skips_every_history_source_and_indexes_new_post(self):
        self.save("posted_urls.json", ["https://github.com/a/one"])
        self.save("post_messages.json", {"github.com/a/two": {"repo_url": "https://github.com/a/two"}})
        self.save("tested_repos.json", [{"repo": "http://www.github.com/A/Three.git/", "published": True}])
        self.save("published_reviews.json", {"github.com/a/four": {"repo_url": "https://github.com/a/four"}})
        send = self.run_post([repo(n) for n in [
            "a/one", "a/two", "a/three", "a/four", "Paca-AI/paca", "taehnkim/webxtract", "a/new"]])
        send.assert_called_once()
        text, url = send.call_args.args
        self.assertEqual(url, "https://github.com/a/new")
        self.assertIn('<a href="https://github.com/a/new">github.com/a/new</a>', text)
        rows = ci.parse_rows(self.index.read_text())
        self.assertEqual(rows[900]["type"], "Announcement")
        self.assertEqual(ci.row_key(rows[900]), "github.com/a/new")
        saved = json.loads((self.base / "post_messages.json").read_text())["github.com/a/new"]
        self.assertEqual(saved["telegram"]["content"]["text"], auto_post.bluesky.html_to_text(text))

        # The same repository must not be announced on the following run.
        again = self.run_post([repo("a/new")])
        again.assert_not_called()

    def test_dry_run_changes_nothing(self):
        before = self.index.read_text()
        send = self.run_post([repo("a/new")], ["--dry-run"])
        send.assert_not_called()
        self.assertEqual(self.index.read_text(), before)
        self.assertEqual(json.loads(self.hist.read_text()), [])

    def test_remote_review_published_during_run_is_skipped(self):
        calls = [set(), {"github.com/a/new"}, {"github.com/a/new"}]
        with mock.patch.dict(os.environ, {"AAPB_REFRESH_HISTORY": "true"}), \
             mock.patch.object(auto_post, "remote_duplicates", side_effect=calls):
            send = self.run_post([repo("a/new"), repo("a/other")])
        self.assertEqual(send.call_args.args[1], "https://github.com/a/other")

    def test_corrupt_test_history_stops_publishing(self):
        (self.base / "tested_repos.json").write_text("broken")
        with mock.patch.object(auto_post, "search_repos", return_value=[repo("a/new")]), \
             mock.patch.object(auto_post, "send_telegram") as send:
            with self.assertRaises(RuntimeError):
                auto_post.main([])
        send.assert_not_called()

    def test_review_index_links_are_idempotent(self):
        base = self.index.read_text()
        entries = [
            {"id": 28, "type": "Announcement", "name": "Paca", "repo": "https://github.com/Paca-AI/paca"},
            {"id": 900, "type": "Review photo", "name": "Paca", "repo": "https://github.com/Paca-AI/paca"},
            {"id": 901, "type": "Review text", "name": "Paca", "repo": "https://github.com/Paca-AI/paca"},
        ]
        out = ci.add_posts(base, entries, setup=("Paca", 901))
        self.assertEqual(out, ci.add_posts(out, entries, setup=("Paca", 901)))
        rows = ci.parse_rows(out)
        self.assertEqual(rows[28]["links"], [900, 901])
        self.assertIn("[Paca](https://github.com/Paca-AI/paca)", rows[28]["tool"])
        self.assertIn("- Paca: setup steps are in review [901]", out)

    def test_entity_preserving_edit(self):
        original = ci.from_html(
            '📦 <b>a/new</b>\n\nUse <code>a &amp; b</code> and <a href="https://example.com">docs</a>.\n\n'
            '🔗 <a href="https://github.com/a/new">github.com/a/new</a>\n\n'
            '💬 Have you used this tool?\n\n#AIAutomation')
        url = "https://t.me/AIAutomationPlaybook/901"
        out = ci.add_review_link(original, "https://github.com/a/new", url)
        self.assertIn("🔗 github.com/a/new\n\n🧪 Hands-on review: " + url + "\n\n💬", out["text"])
        def values(c):
            return [(e["type"], ci.slice16(c["text"], e["offset"], e["offset"] + e["length"]), e.get("url"))
                    for e in c["entities"]]
        self.assertEqual([v for v in values(out) if v[2] != url], values(original))
        self.assertEqual(ci.add_review_link(out, "https://github.com/a/new", url), out)
        media = dict(original, kind="media")
        media["text"] = "x" * 1000
        media["entities"] = []
        with self.assertRaises(ValueError):
            ci.add_review_link(media, "https://github.com/a/new", url)


class PersistenceTests(unittest.TestCase):
    def test_concurrent_index_and_history_writes_are_merged(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            remote, a, b = tmp / "remote.git", tmp / "a", tmp / "b"

            def run(cwd, *args):
                return subprocess.run(["git", *args], cwd=cwd, check=True, text=True,
                                      capture_output=True).stdout

            run(tmp, "init", "--bare", "-b", "main", str(remote))
            run(tmp, "clone", str(remote), str(a))
            for d in [a]:
                run(d, "config", "user.name", "test")
                run(d, "config", "user.email", "test@example.invalid")
            (a / "docs").mkdir()
            (a / ci.INDEX).write_text((ROOT / ci.INDEX).read_text())
            (a / "posted_urls.json").write_text("[]\n")
            (a / "post_messages.json").write_text("{}\n")
            run(a, "add", ".")
            run(a, "commit", "-m", "initial")
            run(a, "push", "origin", "HEAD:main")
            run(tmp, "clone", str(remote), str(b))
            run(b, "config", "user.name", "test")
            run(b, "config", "user.email", "test@example.invalid")

            xb = ci.add_posts((b / ci.INDEX).read_text(), [
                {"id": 800, "type": "Review text", "name": "Remote", "repo": "https://github.com/a/remote"}])
            (b / ci.INDEX).write_text(xb)
            (b / "posted_urls.json").write_text(json.dumps(["https://github.com/a/remote"]))
            run(b, "commit", "-am", "remote review")
            run(b, "push", "origin", "HEAD:main")

            xa = ci.add_posts((a / ci.INDEX).read_text(),
                              ci.announcement_entries("https://github.com/a/local", "Local", 801))
            (a / ci.INDEX).write_text(xa)
            (a / "posted_urls.json").write_text(json.dumps(["https://github.com/a/local"]))
            cwd = Path.cwd()
            try:
                os.chdir(a)
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(ci.persist("main"), 0)
            finally:
                os.chdir(cwd)
            rows = ci.parse_rows(run(tmp, "--git-dir", str(remote), "show", "main:" + ci.INDEX))
            self.assertIn(800, rows)
            self.assertIn(801, rows)
            history = json.loads(run(tmp, "--git-dir", str(remote), "show", "main:posted_urls.json"))
            self.assertEqual(set(history), {"https://github.com/a/local", "https://github.com/a/remote"})


if __name__ == "__main__":
    unittest.main()
