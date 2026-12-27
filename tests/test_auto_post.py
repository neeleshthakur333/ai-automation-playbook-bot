import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import auto_post
import bluesky


def repo(name="owner/tool", **kw):
    data = {
        "full_name": name,
        "html_url": "https://github.com/" + name,
        "description": "Automate repetitive workflows with <agents> & scripts.",
        "stargazers_count": 1200,
    }
    data.update(kw)
    return data


class PosterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.hist = Path(self.tmp.name) / "posted_urls.json"
        self.hist.write_text(json.dumps(["https://github.com/owner/tool"]))
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(mock.patch.object(auto_post, "HIST_FILE", self.hist))
        self.stack.enter_context(mock.patch.dict(os.environ, {
            "TELEGRAM_BOT_TOKEN": "test-token",
            "BLUESKY_HANDLE": "test.invalid",
            "BLUESKY_APP_PASSWORD": "test-password",
        }, clear=True))
        self.stack.enter_context(mock.patch("urllib.request.urlopen", side_effect=AssertionError("network disabled in tests")))
        self.out = self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.err = self.stack.enter_context(contextlib.redirect_stderr(io.StringIO()))

    def test_normalized_duplicates(self):
        expected = auto_post.normalize_url("https://github.com/owner/tool")
        for url in [
            "http://www.github.com/Owner/Tool/",
            "https://github.com/owner/tool.git",
            "https://github.com/owner/tool?utm_source=x#readme",
            "github.com/OWNER/TOOL",
        ]:
            self.assertEqual(auto_post.normalize_url(url), expected)

    def test_escaping_and_markdown(self):
        text = auto_post.build_telegram_text(
            "https://github.com/owner/new", "owner/new", 1200,
            auto_post.clean_description("**Build** [agents](https://example.com) with <agent> & scripts."))
        self.assertIn("Build agents with &lt;agent&gt; &amp; scripts.", text)
        self.assertNotIn("**", text)
        self.assertIn("Build agents with <agent> & scripts.", bluesky.html_to_text(text))

    def test_filters(self):
        for flag in ("archived", "fork", "disabled", "private"):
            self.assertIsNone(auto_post.candidate(repo(**{flag: True}), set()))
        self.assertIsNone(auto_post.candidate({"full_name": "bad"}, set()))
        self.assertIsNone(auto_post.candidate(repo(description=None), set()))
        self.assertIsNone(auto_post.candidate(repo(description="利用人工智能大模型和自动化工作流根据主题生成视频内容以及更多功能"), set()))

    def test_dry_run_does_not_publish(self):
        before = self.hist.read_text()
        with mock.patch.object(auto_post, "search_repos", return_value=[repo(), repo("owner/new")]), \
             mock.patch.object(auto_post, "send_telegram") as tg, \
             mock.patch.object(bluesky, "post_to_bluesky") as bs:
            auto_post.main(["--dry-run"])
        tg.assert_not_called()
        bs.assert_not_called()
        self.assertEqual(before, self.hist.read_text())
        self.assertIn("owner/new", self.out.getvalue())

    def test_fallback_and_bluesky_failure_keeps_history(self):
        with mock.patch.object(auto_post, "search_repos", side_effect=[RuntimeError("failed"), [repo("owner/new")]]), \
             mock.patch.object(auto_post, "send_telegram", return_value=10) as tg, \
             mock.patch.object(bluesky, "post_to_bluesky", side_effect=RuntimeError("bad test-password")):
            auto_post.main([])
        tg.assert_called_once()
        self.assertIn("https://github.com/owner/new", json.loads(self.hist.read_text()))
        self.assertNotIn("test-password", self.err.getvalue())

    def test_missing_history_fails_closed(self):
        self.hist.unlink()
        with self.assertRaises(RuntimeError):
            auto_post.load_history()
        self.hist.write_text("{}")
        with self.assertRaises(RuntimeError):
            auto_post.load_history()

    def test_all_searches_fail(self):
        with mock.patch.object(auto_post, "search_repos", side_effect=RuntimeError("failed")):
            with self.assertRaises(RuntimeError):
                auto_post.main([])

    def test_telegram_timeout_not_retried_or_leaked(self):
        with mock.patch("urllib.request.urlopen", side_effect=urllib.error.URLError("test-token")) as call:
            with self.assertRaises(RuntimeError) as cm:
                auto_post.send_telegram("hello")
        self.assertEqual(call.call_count, 1)
        self.assertNotIn("test-token", str(cm.exception))

    def test_telegram_rate_limit_retry(self):
        err = urllib.error.HTTPError("https://example.invalid", 429, "rate", {}, io.BytesIO(
            b'{"ok":false,"description":"Too Many Requests","parameters":{"retry_after":1}}'))
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = b'{"ok":true,"result":{"message_id":42}}'
        with mock.patch("urllib.request.urlopen", side_effect=[err, response]) as call, \
             mock.patch("time.sleep"):
            self.assertEqual(auto_post.send_telegram("hello"), 42)
        self.assertEqual(call.call_count, 2)

    def test_bluesky_limits(self):
        family = "👨‍👩‍👧‍👦"
        samples = [
            "", "short", "word " * 200, "e\u0301" * 400, family * 400,
            "🇨🇦" * 400, "a" + "\u0301" * 4000,
            "x" * 400 + " " + bluesky.TELEGRAM_LINK,
            bluesky.TELEGRAM_LINK + " " + "tail " * 200,
        ]
        for sample in samples:
            for override in (False, True):
                result = bluesky.build_bluesky_text(override=sample) if override else bluesky.build_bluesky_text(sample)
                self.assertLessEqual(len(bluesky.graphemes(result)), 300)
                self.assertLessEqual(len(result.encode("utf-8")), 3000)
                self.assertIn(bluesky.TELEGRAM_LINK, result)
        self.assertEqual(len(bluesky.graphemes(family)), 1)
        self.assertEqual(len(bluesky.graphemes("🇨🇦🇺🇸")), 2)
        shortened = bluesky.shorten(family * 20, 10)
        self.assertEqual(shortened, family * 7 + "...")

    def test_facets_utf8(self):
        text = "🚀 Try github.com/owner/tool.\n\nhttps://t.me/AIAutomationPlaybook"
        facets = bluesky.build_facets(text)
        self.assertEqual([f["features"][0]["uri"] for f in facets], [
            "https://github.com/owner/tool", "https://t.me/AIAutomationPlaybook"])
        encoded = text.encode()
        self.assertEqual(encoded[facets[0]["index"]["byteStart"]:facets[0]["index"]["byteEnd"]].decode(),
                         "github.com/owner/tool")


if __name__ == "__main__":
    unittest.main()
