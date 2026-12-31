import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import crosspost_blog as cb


TEXT = """🧪 Example: hands-on review

🔗 [github.com/acme/example](https://github.com/acme/example)

We installed Example on Linux.

⚙️ Setup
1. Cloned the repo.
2. Ran BTnpm testBT.

🧪 Test results
• All 10 tests passed.

⚠️ Limits
We only tested Linux.

📌 Verdict
It worked for this test.

💬 Have you tried it?

[#AIAutomation](?q=%23AIAutomation)
""".replace("BT", chr(96))


def review(**changes):
    r = {
        "name": "Example",
        "repo": "https://github.com/acme/example",
        "tested": True,
        "published": True,
        "text": TEXT,
        "posts": {"telegram_review": "https://t.me/AIAutomationPlaybook/99"},
    }
    r.update(changes)
    return r


class CrosspostTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state = self.root / "crossposts.json"
        self.env = {
            "DEVTO_API_KEY": "test-devto",
            "HASHNODE_TOKEN": "test-hashnode",
            "HASHNODE_PUBLICATION_ID": "pub123",
        }
        self.write([review()])

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, reviews):
        (self.root / "tested_repos.json").write_text(json.dumps(reviews))

    def run_cli(self, *args, env=None):
        parsed = cb.parser().parse_args(["--offline", *args])
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = cb.run(parsed, self.env if env is None else env, self.root)
        return code, out.getvalue()

    def test_article_sections_and_links(self):
        a = cb.build_article(review(name="acme/example"), offline=True)
        md = a["markdown"]
        self.assertTrue(md.startswith("# Example: hands-on review and setup"))
        for heading in ("## Setup", "## Test results", "### Limits", "## Verdict"):
            self.assertIn(heading, md)
        self.assertIn("https://t.me/AIAutomationPlaybook/99", md)
        self.assertEqual(a["canonical_url"], "https://t.me/AIAutomationPlaybook/99")
        self.assertIn("(https://t.me/AIAutomationPlaybook)", md.strip().splitlines()[-1])
        self.assertNotIn("#AIAutomation", md)
        self.assertNotIn("Have you tried it?", md)

    def test_structured_review(self):
        r = review(text="", intro="An open-source tool.", setup=["Clone it", "Run tests"],
                   test=["Passed"], verdict="Worth a try.")
        a = cb.build_article(r, fetch=mock.Mock(side_effect=AssertionError("unexpected fetch")))
        self.assertIn("1. Clone it\n2. Run tests", a["markdown"])

    def test_telegram_html(self):
        page = '<div class="other">ignore</div><div class="tgme_widget_message_text"><b>Title</b><br><a href="https://example.com/?utm_source=x&amp;a=1">link</a> <code>npm test</code></div>'
        p = cb.TelegramHTML()
        p.feed(page)
        tick = chr(96)
        self.assertEqual(p.result(), "Title\n[link](https://example.com/?a=1) " + tick + "npm test" + tick)

    def test_incomplete_and_unpublished(self):
        with self.assertRaises(ValueError):
            cb.build_article(review(text="Only an introduction."), offline=True)
        with self.assertRaises(ValueError):
            cb.build_article(review(published=False), offline=True)

    def test_dry_run_never_publishes_or_changes_state(self):
        self.state.write_text('{"articles": {}}\n')
        before = self.state.read_bytes()
        out = self.root / "drafts"
        with mock.patch.object(cb, "request", side_effect=AssertionError("network")):
            code, _ = self.run_cli("--dry-run", "--output-dir", str(out), env={})
        self.assertEqual(code, 0)
        self.assertTrue((out / "example.md").exists())
        self.assertEqual(before, self.state.read_bytes())

    @mock.patch.object(cb, "find_devto", return_value=None)
    def test_publishes_both_and_skips_duplicates(self, _):
        calls = []

        def fake(method, url, payload=None, headers=None):
            calls.append((url, payload, headers))
            if url == cb.DEVTO:
                return {"id": 1, "url": "https://dev.to/test/example"}
            return {"data": {"publishPost": {"post": {"id": "h1", "url": "https://example.hashnode.dev/x"}}}}

        with mock.patch.object(cb, "request_json", side_effect=fake):
            code, _ = self.run_cli("--enable-hashnode-pro")
            self.assertEqual(code, 0)
            code, _ = self.run_cli("--enable-hashnode-pro")
            self.assertEqual(code, 0)
        self.assertEqual(len(calls), 2)
        dev = calls[0][1]["article"]
        self.assertEqual(dev["canonical_url"], "https://t.me/AIAutomationPlaybook/99")
        self.assertTrue(dev["published"])
        self.assertFalse(dev["body_markdown"].startswith("# "))
        self.assertEqual(calls[0][2], {"api-key": "test-devto"})
        hn = calls[1][1]["variables"]["input"]
        self.assertEqual(hn["publicationId"], "pub123")
        self.assertEqual(hn["originalArticleURL"], dev["canonical_url"])
        self.assertEqual(calls[1][0], "https://gql-beta.hashnode.com")
        self.assertNotIn("test-devto", self.state.read_text())

    def test_hashnode_disabled_by_default_for_zero_cost(self):
        with mock.patch.object(cb, "find_devto", return_value=None), \
             mock.patch.object(cb, "publish_devto", return_value={"id": "1", "url": "u"}), \
             mock.patch.object(cb, "publish_hashnode") as hn:
            code, _ = self.run_cli()
        self.assertEqual(code, 0)
        hn.assert_not_called()

    @mock.patch.object(cb, "find_devto", return_value=None)
    def test_partial_failure_retries_only_failed_platform(self, _):
        with mock.patch.object(cb, "publish_devto", side_effect=cb.PublishError("HTTP 401")), \
             mock.patch.object(cb, "publish_hashnode", return_value={"id": "h", "url": "u"}) as hn:
            code, _ = self.run_cli("--enable-hashnode-pro")
        self.assertEqual(code, 1)
        with mock.patch.object(cb, "publish_devto", return_value={"id": "d", "url": "u"}) as dev, \
             mock.patch.object(cb, "publish_hashnode") as hn2:
            code, _ = self.run_cli("--enable-hashnode-pro")
        self.assertEqual(code, 0)
        self.assertEqual(hn.call_count, 1)
        dev.assert_called_once()
        hn2.assert_not_called()

    @mock.patch.object(cb, "find_devto", return_value=None)
    def test_uncertain_result_blocks_retry(self, _):
        with mock.patch.object(cb, "publish_devto", side_effect=cb.PublishError("timeout", True)) as pub:
            code, _ = self.run_cli("--platform", "devto")
            code2, _ = self.run_cli("--platform", "devto")
        self.assertEqual((code, code2), (1, 1))
        self.assertEqual(pub.call_count, 1)
        record = json.loads(self.state.read_text())["articles"]["github.com/acme/example"]["devto"]
        self.assertEqual(record["status"], "uncertain")

    def test_remote_duplicate_is_recorded(self):
        existing = {"id": "5", "url": "https://dev.to/x", "status": "published"}
        with mock.patch.object(cb, "find_devto", return_value=existing), \
             mock.patch.object(cb, "publish_devto") as pub:
            code, _ = self.run_cli("--platform", "devto")
        self.assertEqual(code, 0)
        pub.assert_not_called()
        self.assertEqual(json.loads(self.state.read_text())["articles"]["github.com/acme/example"]["devto"]["id"], "5")

    def test_missing_credentials(self):
        code, _ = self.run_cli(env={})
        self.assertEqual(code, 2)
        self.assertFalse(self.state.exists())

    def test_limit_and_merge(self):
        second = review(name="Second", repo="https://github.com/acme/second",
                        posts={"telegram_review": "https://t.me/AIAutomationPlaybook/100"})
        self.write([review(), second])
        (self.root / "published_reviews.json").write_text(json.dumps({
            "github.com/acme/third": {
                "name": "acme/third", "repo_url": "https://github.com/acme/third",
                "telegram_review": {"url": "https://t.me/AIAutomationPlaybook/101"}, "text": TEXT}}))
        self.assertEqual(len(cb.load_reviews(self.root)), 3)
        with mock.patch.object(cb, "find_devto", return_value=None), \
             mock.patch.object(cb, "publish_devto", return_value={"id": "1", "url": "u"}) as pub:
            code, _ = self.run_cli("--platform", "devto", "--draft")
        self.assertEqual(code, 0)
        self.assertEqual(pub.call_count, 1)
        self.assertTrue(pub.call_args.kwargs["draft"])

    def test_corrupt_state_stops_publishing(self):
        self.state.write_text("not json")
        with mock.patch.object(cb, "publish_devto") as pub:
            with self.assertRaises(ValueError):
                self.run_cli("--platform", "devto")
        pub.assert_not_called()

    def test_hashnode_graphql_error(self):
        a = cb.build_article(review(), offline=True)
        response = {"errors": [{"extensions": {"code": "FORBIDDEN"}}]}
        with mock.patch.object(cb, "request_json", return_value=response):
            with self.assertRaises(cb.PublishError) as err:
                cb.publish_hashnode(a, self.env)
        self.assertFalse(err.exception.uncertain)


if __name__ == "__main__":
    unittest.main()
