import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import auto_post
import bluesky
import comment_replies as cr

CH = -1001
GR = -1002


class AnnouncementTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.hist = Path(self.tmp.name) / "posted_urls.json"
        self.hist.write_text("[]")
        self.repo = {
            "full_name": "owner/tool", "html_url": "https://github.com/owner/tool",
            "description": "Automate repetitive workflows with agents.",
            "stargazers_count": 1200, "language": "Python",
            "license": {"spdx_id": "MIT"},
        }

    def response(self, data):
        r = mock.MagicMock()
        r.__enter__.return_value.read.return_value = json.dumps(data).encode()
        return r

    def test_records_both_platforms_and_sends_text_link(self):
        calls = []
        def fake(req, timeout=0):
            body = json.loads(req.data)
            calls.append((req.full_url, body))
            if "telegram.org" in req.full_url:
                return self.response({"ok": True, "result": {"message_id": 55}})
            if req.full_url.endswith("createSession"):
                return self.response({"accessJwt": "jwt", "did": "did:plc:test"})
            if req.full_url.endswith("createRecord"):
                return self.response({"uri": "at://did:plc:test/app.bsky.feed.post/abc", "cid": "cid-abc"})
            raise AssertionError(req.full_url)

        env = {"TELEGRAM_BOT_TOKEN": "test", "BLUESKY_HANDLE": "test.invalid", "BLUESKY_APP_PASSWORD": "pw"}
        with mock.patch.object(auto_post, "HIST_FILE", self.hist), \
             mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(auto_post, "search_repos", return_value=[self.repo]), \
             mock.patch("urllib.request.urlopen", side_effect=fake), \
             contextlib.redirect_stdout(io.StringIO()):
            auto_post.main([])
        self.assertEqual(json.loads(self.hist.read_text()), [self.repo["html_url"]])
        m = json.loads((self.hist.parent / "post_messages.json").read_text())["github.com/owner/tool"]
        self.assertEqual(m["telegram"]["message_id"], 55)
        self.assertEqual(m["bluesky"]["cid"], "cid-abc")
        self.assertNotIn("reply_markup", calls[0][1])
        self.assertIn('<a href="https://github.com/owner/tool">github.com/owner/tool</a>', calls[0][1]["text"])
        self.assertEqual(calls[0][1]["text"].count('href="https://github.com/owner/tool"'), 1)
        self.assertIn("📦", calls[0][1]["text"])
        self.assertIn("Python", calls[0][1]["text"])

    def test_telegram_adds_missing_link_without_keyboard(self):
        with mock.patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "test"}, clear=True), \
             mock.patch("urllib.request.urlopen") as send:
            def response():
                return self.response({"ok": True, "result": {"message_id": 55}})
            send.return_value = response()
            url = "https://example.com/tool?a=1&b=2"
            auto_post.send_telegram("📦 A tool", url)
            body = json.loads(send.call_args.args[0].data)
            self.assertNotIn("reply_markup", body)
            self.assertEqual(body["text"], '📦 A tool\n\n🔗 <a href="https://example.com/tool?a=1&amp;b=2">example.com/tool?a=1&amp;b=2</a>')
            send.return_value = response()
            auto_post.send_telegram(body["text"], url)
            self.assertEqual(json.loads(send.call_args.args[0].data)["text"], body["text"])

    def test_missing_mapping_is_compatible_and_bluesky_reply(self):
        with mock.patch.object(auto_post, "HIST_FILE", self.hist):
            self.assertEqual(auto_post.load_mapping(), {})
        calls = []
        def fake(url, payload, token=None, timeout=20):
            calls.append(payload)
            if url.endswith("createSession"):
                return {"accessJwt": "jwt", "did": "did:plc:test"}
            return {"uri": "at://x/y/z", "cid": "c"}
        with mock.patch.object(bluesky, "_post_json", side_effect=fake):
            bluesky.post_to_bluesky("h", "p", "hello", reply={"uri": "at://root", "cid": "root"})
        self.assertEqual(calls[-1]["record"]["reply"]["root"], {"uri": "at://root", "cid": "root"})

    def test_corrupt_mapping_does_not_prevent_post_history(self):
        (self.hist.parent / "post_messages.json").write_text("broken")
        with mock.patch.object(auto_post, "HIST_FILE", self.hist), \
             mock.patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "test"}, clear=True), \
             mock.patch.object(auto_post, "search_repos", return_value=[self.repo]), \
             mock.patch.object(auto_post, "send_telegram", return_value=5), \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            auto_post.main([])
        self.assertEqual(len(json.loads(self.hist.read_text())), 1)
        self.assertEqual((self.hist.parent / "post_messages.json").read_text(), "broken")


class FakeBot:
    def __init__(self, updates, member=True, fail=None):
        self.updates = updates
        self.member = member
        self.fail = fail
        self.sent = []
        self.calls = []

    def call(self, method, data=None):
        self.calls.append((method, data or {}))
        if method == "getChat":
            return {"id": CH, "linked_chat_id": GR}
        if method == "getMe":
            return {"id": 99, "can_read_all_group_messages": False}
        if method == "getChatMember":
            if not self.member:
                raise cr.APIError(403, "Forbidden")
            return {"status": "administrator"}
        if method == "getWebhookInfo":
            return {"url": ""}
        if method == "getUpdates":
            off = (data or {}).get("offset", 0)
            return [u for u in self.updates if u["update_id"] >= off]
        if method == "sendMessage":
            if self.fail:
                raise self.fail
            self.sent.append(data)
            return {"message_id": 1000 + len(self.sent)}
        raise AssertionError(method)


class CommentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.state = self.base / "comment_state.json"
        cr.write(self.base / "post_messages.json", {
            "github.com/owner/tool": {
                "repo_url": "https://github.com/owner/tool", "name": "owner/tool",
                "description": "Automate repetitive workflows.", "license": "MIT",
                "language": "Python", "telegram": {"message_id": 14},
            }
        })
        p = mock.patch.object(cr, "BASE", self.base)
        p.start()
        self.addCleanup(p.stop)
        self.root = {
            "message_id": 100, "chat": {"id": GR}, "is_automatic_forward": True,
            "from": {"id": 777, "is_bot": False}, "sender_chat": {"id": CH},
            "forward_origin": {"type": "channel", "chat": {"id": CH}, "message_id": 14},
            "text": "owner/tool",
        }

    def comment(self, mid, text, user=1, **kw):
        m = {"message_id": mid, "chat": {"id": GR}, "from": {"id": user, "is_bot": False},
             "message_thread_id": 100, "reply_to_message": self.root, "text": text}
        m.update(kw)
        return m

    def updates(self, messages):
        return [{"update_id": i + 1, "message": m} for i, m in enumerate(messages)]

    def run_bot(self, bot, send=True):
        with contextlib.redirect_stdout(io.StringIO()):
            return cr.run(bot, "@channel", send=send, state_path=self.state)

    def test_answers_questions_ignores_spam_and_never_repeats(self):
        bot = FakeBot(self.updates([
            self.root,
            self.comment(101, "What license does it use?"),
            self.comment(102, "Join our crypto airdrop!", user=2),
            self.comment(103, "Where is the repo?", user=3, **{"from": {"id": 3, "is_bot": True}}),
            self.comment(104, "👍", user=4),
            self.comment(105, "What is this?", chat={"id": -999}, user=5),
            self.comment(106, "Thanks, very helpful!", user=6),
        ]))
        self.run_bot(bot, send=False)
        self.assertEqual(bot.sent, [])
        self.assertFalse(self.state.exists())
        self.run_bot(bot)
        self.assertEqual([s["reply_parameters"]["message_id"] for s in bot.sent], [101, 106])
        self.assertIn("MIT", bot.sent[0]["text"])
        self.assertEqual(bot.sent[0]["message_thread_id"], 100)
        self.run_bot(bot)
        self.assertEqual(len(bot.sent), 2)
        saved = self.state.read_text()
        self.assertNotIn("What license", saved)

    def test_nested_comment_and_uncertain_delivery(self):
        bot = FakeBot(self.updates([
            self.root,
            self.comment(101, "Where is the repo?", reply_to_message=None),
        ]), fail=RuntimeError("timeout"))
        with self.assertRaises(RuntimeError):
            self.run_bot(bot)
        self.assertEqual(cr.read(self.state, {})["comments"][f"{GR}:101"]["status"], "uncertain")
        bot.fail = None
        self.run_bot(bot)
        self.assertEqual(bot.sent, [])

    def test_missing_bot_membership_exits_quietly(self):
        bot = FakeBot([], member=False)
        self.assertEqual(self.run_bot(bot), [])
        self.assertFalse(any(m == "getUpdates" for m, _ in bot.calls))

    def test_reservation_is_saved_before_sending(self):
        bot = FakeBot(self.updates([self.root, self.comment(101, "What license?")]))
        original = bot.call
        def check(method, data=None):
            if method == "sendMessage":
                self.assertEqual(cr.read(self.state, {})["comments"][f"{GR}:101"]["status"], "pending")
            return original(method, data)
        bot.call = check
        self.run_bot(bot)
        self.assertEqual(len(bot.sent), 1)

    def test_run_limit_resumes_remaining_comments(self):
        msgs = [self.root] + [self.comment(101 + i, "What license?", user=10 + i) for i in range(12)]
        bot = FakeBot(self.updates(msgs))
        self.run_bot(bot)
        self.assertEqual(len(bot.sent), 10)
        self.run_bot(bot)
        self.assertEqual(len(bot.sent), 12)


if __name__ == "__main__":
    unittest.main()
