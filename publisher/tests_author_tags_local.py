import base64
import json
import sys
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

sys.path.insert(0, "/workspace/telegram-ai-channel")
import author_tags as at
import review_thread as rt
import tests_threading_local as local


def person(handle, did="did:plc:author", description=""):
    return {"handle": handle, "did": did, "description": description}


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.spec = {
            "name": "Tool", "repo": "https://github.com/owner/tool",
            "test": ["Ran it."], "verdict": "Worked in our test.",
        }
        self.user = {}
        self.social = []
        self.readme = ""
        self.profiles = {}
        self.search = []
        self.calls = []
        p = mock.patch.object(at, "fetch_json", side_effect=self.fetch)
        p.start()
        self.addCleanup(p.stop)

    def fetch(self, url, github=False):
        self.calls.append(url)
        u = urllib.parse.urlsplit(url)
        q = urllib.parse.parse_qs(u.query)
        if u.path == "/users/owner":
            return self.user
        if u.path == "/users/owner/social_accounts":
            return self.social
        if u.path == "/repos/owner/tool/readme":
            return {"encoding": "base64", "content": base64.b64encode(self.readme.encode()).decode()}
        if u.path.endswith("getProfile"):
            h = q["actor"][0]
            for p in self.profiles.values():
                if h in (p["handle"], p["did"]):
                    return p
            return None
        if u.path.endswith("searchActors"):
            return {"actors": self.search}
        raise AssertionError(url)

    def add(self, p):
        self.profiles[p["handle"]] = p
        return p

    def test_github_profile_links(self):
        self.social = [{"provider": "bluesky", "url": "https://bsky.app/profile/owner.bsky.social"}]
        self.user = {"twitter_username": "owner_x"}
        self.add(person("owner.bsky.social"))
        found = at.find_authors(self.spec)
        self.assertEqual(found["bluesky"]["did"], "did:plc:author")
        self.assertEqual(found["x"], "owner_x")

    def test_readme_first_party_link(self):
        self.readme = "Follow us on Bluesky: https://bsky.app/profile/owner.bsky.social"
        self.add(person("owner.bsky.social"))
        self.assertEqual(at.find_authors(self.spec)["bluesky"]["handle"], "owner.bsky.social")

    def test_search_requires_identity_evidence(self):
        same_name = self.add(person("owner.bsky.social", "did:plc:wrong", "I like automation."))
        self.search = [same_name]
        self.readme = "Thanks to https://bsky.app/profile/owner.bsky.social"
        self.assertIsNone(at.find_authors(self.spec)["bluesky"])

        real = self.add(person("real.example", "did:plc:real", "Maintainer of github.com/owner/tool"))
        self.search = [same_name, {"handle": real["handle"], "did": real["did"]}]
        self.assertEqual(at.find_authors(self.spec)["bluesky"]["did"], "did:plc:real")

    def test_ambiguous_authors_are_not_tagged(self):
        a = self.add(person("one.bsky.social", "did:plc:one", "https://github.com/owner"))
        b = self.add(person("two.bsky.social", "did:plc:two", "https://github.com/owner"))
        self.search = [a, b]
        with mock.patch.object(at, "warn"):
            self.assertIsNone(at.find_authors(self.spec)["bluesky"])

    def test_manual_handles_and_invalid_input(self):
        self.add(person("chosen.bsky.social"))
        self.spec.update(author_bluesky="https://bsky.app/profile/chosen.bsky.social", author_x="@chosen")
        at.validate(self.spec)
        found = at.find_authors(self.spec)
        self.assertEqual(found["bluesky"]["handle"], "chosen.bsky.social")
        self.assertEqual(found["x"], "chosen")
        with self.assertRaises(ValueError):
            at.validate(dict(self.spec, author_x="not a valid handle"))

    def test_mention_uses_utf8_bytes_and_preserves_links(self):
        author = {"handle": "owner.bsky.social", "did": "did:plc:author"}
        url = "https://t.me/AIAutomationPlaybook/101"
        self.spec["verdict"] = "Works well. " * 60
        text = at.tagged_text(self.spec, url, author)
        self.assertLessEqual(len(at.bluesky.graphemes(text)), 280)
        self.assertIn(url, text)
        fs = at.facets(text, author)
        mentions = [f for f in fs if f["features"][0]["$type"].endswith("#mention")]
        self.assertEqual(len(mentions), 1)
        f = mentions[0]
        raw = text.encode("utf-8")[f["index"]["byteStart"]:f["index"]["byteEnd"]]
        self.assertEqual(raw.decode(), "@owner.bsky.social")
        self.assertEqual(f["features"][0]["did"], "did:plc:author")
        self.assertTrue(any(f["features"][0]["$type"].endswith("#link") for f in fs))

    def test_bluesky_record_contains_mention(self):
        import bluesky
        text = "🧪 Try this\nAuthor: @owner.bsky.social"
        fs = at.facets(text, {"handle": "owner.bsky.social", "did": "did:plc:author"})
        with mock.patch.object(bluesky, "_post_json", side_effect=[
            {"accessJwt": "jwt", "did": "did:plc:me"}, {"uri": "at://x/y/z", "cid": "c"}
        ]) as call:
            bluesky.create_post("me", "fake", text, facets=fs)
        self.assertEqual(call.call_args.args[1]["record"]["facets"], fs)

    def test_x_text_length(self):
        self.spec["verdict"] = "Very long result 🚀 " * 100
        text = at.x_text(self.spec, "https://t.me/AIAutomationPlaybook/1", "owner_x")
        self.assertIn("@owner_x", text)
        self.assertLessEqual(at.x_weight(text), 280)


class PublishingTagTests(unittest.TestCase):
    def setUp(self):
        self.fixture = local.ReviewTests("test_no_announcement")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def test_publish_tags_both_and_dry_run_only_previews(self):
        f = self.fixture
        f.authors.return_value = {
            "bluesky": {"handle": "owner.bsky.social", "did": "did:plc:author", "source": "GitHub owner profile"},
            "x": "owner_x", "x_source": "review JSON",
        }
        f.spec["author_x"] = "owner_x"
        out = rt.publish_review(f.spec, dry_run=True)
        path = Path(out["x_post"]["path"])
        self.assertFalse(path.exists())
        self.assertEqual(len(out["bluesky"]["mentions"]), 1)
        f.bs.assert_not_called()

        state = rt.publish_review(f.spec)
        args = f.bs.call_args
        text = args.args[2]
        facets = args.kwargs["facets"]
        mention = next(x for x in facets if x["features"][0]["$type"].endswith("#mention"))
        self.assertEqual(mention["features"][0]["did"], "did:plc:author")
        self.assertEqual(text.encode()[mention["index"]["byteStart"]:mention["index"]["byteEnd"]].decode(),
                         "@owner.bsky.social")
        self.assertIn("@owner_x", path.read_text())
        self.assertIn(state["tg_review"]["url"], path.read_text())

    def test_unknown_author_publishes_without_tags(self):
        f = self.fixture
        state = rt.publish_review(f.spec)
        self.assertNotIn("@", f.bs.call_args.args[2])
        self.assertNotIn("@", Path(state["x_post"]).read_text())
        self.assertNotIn("facets", f.bs.call_args.kwargs)


if __name__ == "__main__":
    unittest.main()
