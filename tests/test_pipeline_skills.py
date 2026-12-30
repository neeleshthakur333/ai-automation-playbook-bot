import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import auto_post  # noqa: E402
import claim_check  # noqa: E402
import discover_topics  # noqa: E402
import smoke_webapp  # noqa: E402

REPO = {
    "full_name": "owner/tool",
    "html_url": "https://github.com/owner/tool",
    "stargazers_count": 1200,
    "license": {"spdx_id": "MIT"},
    "archived": False,
}


def no_network(path, timeout=20):
    raise AssertionError(f"unexpected network call {path}")


class ClaimCheckTests(unittest.TestCase):
    def test_matching_stars_and_license_pass(self):
        draft = "📦 owner/tool\n\n⭐ 1,200 stars · 📄 MIT\n\nhttps://github.com/owner/tool"
        rep = claim_check.check(draft, known_repos={"owner/tool": REPO}, fetch=no_network)
        self.assertEqual(rep["verdict"], "pass")

    def test_wrong_star_count_is_softened_to_actual(self):
        draft = "owner/tool has 99,999 stars. https://github.com/owner/tool"
        rep = claim_check.check(draft, known_repos={"owner/tool": REPO}, fetch=no_network)
        self.assertEqual(rep["verdict"], "softened")
        self.assertIn("1,200 stars", rep["text"])

    def test_wrong_license_blocks(self):
        draft = "Released under Apache-2.0. https://github.com/owner/tool"
        rep = claim_check.check(draft, known_repos={"owner/tool": REPO}, fetch=no_network)
        self.assertEqual(rep["verdict"], "block")

    def test_unreachable_repo_blocks(self):
        rep = claim_check.check("See https://github.com/owner/missing", fetch=lambda p, timeout=20: (None, "HTTP 404"))
        self.assertEqual(rep["verdict"], "block")

    def test_measured_number_needs_evidence(self):
        draft = "It finished in 42 ms. https://github.com/owner/tool"
        rep = claim_check.check(draft, known_repos={"owner/tool": REPO}, fetch=no_network)
        self.assertEqual(rep["verdict"], "block")
        with tempfile.TemporaryDirectory() as d:
            ev = Path(d) / "test-report.md"
            ev.write_text("run took 41.8 ms")
            rep = claim_check.check(draft, evidence_paths=[str(ev)], known_repos={"owner/tool": REPO}, fetch=no_network)
        self.assertEqual(rep["verdict"], "pass")

    def test_hype_is_softened(self):
        rep = claim_check.check("The fastest agent. https://github.com/owner/tool", known_repos={"owner/tool": REPO}, fetch=no_network)
        self.assertEqual(rep["verdict"], "softened")
        self.assertNotIn("fastest", rep["text"])


class GateTests(unittest.TestCase):
    def test_gate_passes_and_keeps_html(self):
        text = auto_post.build_telegram_text("https://github.com/owner/tool", "owner/tool", 1200, "Automate workflows with agents.", {"license": "MIT"})
        teaser = auto_post.build_bluesky_announcement("https://github.com/owner/tool", "owner/tool", 1200, "Automate workflows with agents.")
        out = auto_post.quality_gate(text, teaser, "https://github.com/owner/tool", REPO)
        self.assertEqual(out, (text, teaser))

    def test_gate_softens_hype_and_keeps_link(self):
        desc = "The best agent for workflows and automation."
        text = auto_post.build_telegram_text("https://github.com/owner/tool", "owner/tool", 1200, desc, {})
        teaser = auto_post.build_bluesky_announcement("https://github.com/owner/tool", "owner/tool", 1200, desc)
        out = auto_post.quality_gate(text, teaser, "https://github.com/owner/tool", REPO)
        self.assertIsNotNone(out)
        self.assertNotIn("best", out[0])
        self.assertIn('<a href="https://github.com/owner/tool">', out[0])
        self.assertIn("<b>owner/tool</b>", out[0])
        self.assertNotIn("best", out[1])

    def test_gate_blocks_license_mismatch(self):
        text = auto_post.build_telegram_text("https://github.com/owner/tool", "owner/tool", 1200, "Automate workflows.", {"license": "GPL-3.0"})
        teaser = auto_post.build_bluesky_announcement("https://github.com/owner/tool", "owner/tool", 1200, "Automate workflows.")
        self.assertIsNone(auto_post.quality_gate(text, teaser, "https://github.com/owner/tool", REPO))


class DiscoveryTests(unittest.TestCase):
    def test_engine_env_drops_secrets_and_disables_cookies(self):
        with mock.patch.dict("os.environ", {"TELEGRAM_BOT_TOKEN": "x", "GH_TOKEN": "y", "GITHUB_TOKEN": "z", "BLUESKY_APP_PASSWORD": "w"}):
            env = discover_topics.engine_env("/tmp/x")
        for key in ("TELEGRAM_BOT_TOKEN", "GH_TOKEN", "GITHUB_TOKEN", "BLUESKY_APP_PASSWORD"):
            self.assertNotIn(key, env)
        self.assertEqual(env["FROM_BROWSER"], "off")
        self.assertEqual(env["LAST30DAYS_ENGINE"], "python")

    def test_queue_skips_posted_and_ranks_repos_first(self):
        raw = [
            {"source": "hackernews", "title": "Big story", "url": "https://example.com/a", "engagement": {"points": 900}},
            {"source": "hackernews", "title": "Show HN: Tool", "url": "https://github.com/New/Tool", "engagement": {"points": 5}},
            {"source": "hackernews", "title": "Old", "url": "https://github.com/simstudioai/sim", "engagement": {"points": 50}},
        ]
        q = discover_topics.build_queue(raw, {"github.com/simstudioai/sim"})
        self.assertEqual([c["title"] for c in q], ["Show HN: Tool", "Big story"])
        self.assertEqual(q[0]["github_repos"], ["https://github.com/New/Tool"])

    def test_reddit_rss_parser(self):
        xml = b'''<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"><entry><title>New agent</title>
        <link href="https://www.reddit.com/r/AI_Agents/comments/abc/new_agent/"/><updated>2026-12-29T10:00:00+00:00</updated>
        <content type="html">&lt;a href="https://github.com/acme/agent"&gt;repo&lt;/a&gt;</content></entry></feed>'''
        items = discover_topics.parse_reddit_rss(xml, "AI_Agents")
        self.assertEqual(items[0]["linked_repos"], ["https://github.com/acme/agent"])

    def test_unchanged_queue_is_not_rewritten(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "q.json"
            args = ["--skip-engine", "--output", str(out)]
            with mock.patch.object(discover_topics, "reddit_rss", return_value=([], "unreachable", "HTTP 429")):
                discover_topics.main(args)
                first = out.stat().st_mtime_ns
                before = out.read_text()
                discover_topics.main(args)
            self.assertEqual(out.read_text(), before)
            self.assertEqual(out.stat().st_mtime_ns, first)
            self.assertEqual(json.loads(before)["candidates"], [])


class SmokeTests(unittest.TestCase):
    def test_remote_urls_rejected_by_default(self):
        self.assertTrue(smoke_webapp.is_local("http://localhost:4173/"))
        self.assertTrue(smoke_webapp.is_local("file:///tmp/a.html"))
        self.assertFalse(smoke_webapp.is_local("https://example.com/"))


if __name__ == "__main__":
    unittest.main()
