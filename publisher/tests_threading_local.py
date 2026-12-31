import contextlib
import copy
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, "/workspace/telegram-ai-channel")
import review_thread as rt
import post

class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.env = {"TELEGRAM_BOT_TOKEN":"fake","TELEGRAM_CHANNEL":"@AIAutomationPlaybook",
                    "BLUESKY_HANDLE":"test","BLUESKY_APP_PASSWORD":"fake"}
        self.ann = {
            "source":"github",
            "telegram":{"message_id":18,"url":"https://t.me/AIAutomationPlaybook/18"},
            "bluesky":{"uri":"at://did/app.bsky.feed.post/a","cid":"c"},
        }
        self.spec = {
            "name":"Tool <&>", "repo":"https://github.com/owner/tool",
            "test":["Ran the real tool."], "verdict":"Useful for this test.",
            "setup":["git clone https://github.com/owner/tool","Run the tool."],
            "photo":"/workspace/tool-tests/not-just-x/not-just-x-test.png",
        }
        self.calls=[]
        self.fail_method=None
        self.delete_original=False
        stack=contextlib.ExitStack()
        self.addCleanup(stack.close)
        for obj,name,value in [
            (rt,"BASE",self.base),(rt,"STATE_DIR",self.base/"review-state"),
        ]:
            stack.enter_context(mock.patch.object(obj,name,value))
        stack.enter_context(mock.patch.object(post,"load_env",return_value=self.env))
        self.lookup=stack.enter_context(mock.patch.object(rt,"find_announcement",side_effect=lambda _:copy.deepcopy(self.ann)))
        stack.enter_context(mock.patch.object(rt,"telegram",side_effect=self.tg))
        stack.enter_context(mock.patch.object(rt,"verify_bluesky_parent",side_effect=lambda x:x or None))
        self.bs=stack.enter_context(mock.patch.object(rt.bluesky,"create_post",return_value={"uri":"at://b","cid":"b","url":"https://bsky.app/b"}))
        self.sync=stack.enter_context(mock.patch.object(rt,"sync_review",return_value=True))
        self.authors=stack.enter_context(mock.patch.object(rt.author_tags,"find_authors",
            return_value={"bluesky":None,"x":None,"x_source":None}))
        stack.enter_context(mock.patch.object(rt.author_tags,"TOOL_TESTS",self.base/"tool-tests"))
        self.live=rt.ci.from_html('📦 <b>owner/tool</b>\n\n🔗 <a href="https://github.com/owner/tool">github.com/owner/tool</a>\n\n#AIAutomation')
        stack.enter_context(mock.patch.object(rt,"read_public_message",side_effect=lambda _:copy.deepcopy(self.live)))
        self.index=stack.enter_context(mock.patch.object(rt,"sync_index",return_value="# index\n"))
        self.tested=stack.enter_context(mock.patch.object(rt,"sync_tested",return_value=""))
        stack.enter_context(mock.patch("urllib.request.urlopen",side_effect=AssertionError("network disabled")))
        stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        stack.enter_context(contextlib.redirect_stderr(io.StringIO()))

    def tg(self,env,method,data,photo=None):
        if method=="getChat":
            return {"available_reactions":[]}
        self.calls.append((method,copy.deepcopy(data)))
        if method==self.fail_method:
            self.fail_method=None
            raise rt.TelegramError(429,"Too Many Requests")
        if self.delete_original and (data.get("reply_parameters") or {}).get("message_id")==18:
            raise rt.TelegramError(400,"Bad Request: message to be replied not found")
        return {"message_id":100+len(self.calls)}

    def test_existing_announcement_and_duplicate_prevention(self):
        rt.publish_review(self.spec,dry_run=True)
        self.assertEqual(self.calls,[])
        self.bs.assert_not_called()
        self.assertFalse((self.base/"review-state").exists())
        rt.publish_review(self.spec,poll=True)
        self.assertEqual([m for m,_ in self.calls[:3]],["sendPhoto","sendMessage","sendPoll"])
        self.assertEqual([m for m,_ in self.calls[3:]],["editMessageCaption","editMessageText"])
        for _,d in self.calls[:3]:
            self.assertEqual(d["reply_parameters"]["message_id"],18)
        self.assertEqual(self.bs.call_args.kwargs["reply"]["cid"],"c")
        self.assertIn("Tool &lt;&amp;&gt;",self.calls[1][1]["text"])
        rt.publish_review(self.spec)
        self.assertEqual(len(self.calls),5)
        self.assertEqual(self.bs.call_count,1)

    def test_no_announcement(self):
        self.ann={}
        state=rt.publish_review(self.spec)
        self.assertNotIn("reply_parameters",self.calls[0][1])
        self.assertEqual(self.calls[1][1]["reply_parameters"]["message_id"],state["tg_photo"]["id"])
        self.assertIsNone(self.bs.call_args.kwargs["reply"])

    def test_resume_after_rejection(self):
        self.fail_method="sendMessage"
        with self.assertRaises(rt.TelegramError):
            rt.publish_review(self.spec)
        rt.publish_review(self.spec)
        self.assertEqual([m for m,_ in self.calls],["sendPhoto","sendMessage","sendMessage","editMessageCaption","editMessageText"])

    def test_deleted_original(self):
        self.delete_original=True
        state=rt.publish_review(self.spec)
        self.assertNotIn("reply_parameters",self.calls[1][1])
        self.assertEqual(self.calls[2][1]["reply_parameters"]["message_id"],state["tg_photo"]["id"])

    def test_uncertain_bluesky_is_not_retried(self):
        self.bs.side_effect=RuntimeError("timeout")
        with self.assertRaises(RuntimeError):
            rt.publish_review(self.spec)
        with self.assertRaises(RuntimeError):
            rt.publish_review(self.spec)
        self.assertEqual(self.bs.call_count,1)

    def test_multipart_encodes_reply(self):
        # Use the original function through a separately loaded module.
        import importlib.util
        spec=importlib.util.spec_from_file_location("rt_original","/workspace/telegram-ai-channel/review_thread.py")
        mod=importlib.util.module_from_spec(spec);spec.loader.exec_module(mod)
        captured=[]
        response=mock.MagicMock()
        response.__enter__.return_value.read.return_value=b'{"ok":true,"result":{"message_id":1}}'
        def fake(req,timeout=0):
            captured.append(req)
            return response
        with mock.patch("urllib.request.urlopen",side_effect=fake):
            mod.telegram(self.env,"sendPhoto",{"chat_id":"@x","reply_parameters":mod.reply(18)},
                         photo=mod.prepare_image(self.spec["photo"]))
        self.assertIn(b'"message_id": 18',captured[0].data)

    def assert_text_link_only(self, calls):
        link = '<a href="https://github.com/owner/tool">github.com/owner/tool</a>'
        for method, data in calls:
            self.assertNotIn("reply_markup", data)
            if method in ("sendPhoto", "sendMessage"):
                text = data["caption"] if method == "sendPhoto" else data["text"]
                self.assertIn("🔗 " + link, text)
                self.assertEqual(text.count(link), 1)

    def test_channel_reviews_use_text_links_without_keyboards(self):
        preview=rt.publish_review(self.spec,dry_run=True)
        self.assert_text_link_only([("sendPhoto",preview["telegram_photo"]),("sendMessage",preview["telegram_review"])])
        self.delete_original=True
        rt.publish_review(self.spec,poll=True)
        self.assert_text_link_only(self.calls)
        self.assertTrue(self.calls[2][1]["text"].startswith("🧪 <b>Tool &lt;&amp;&gt;"))

    def test_existing_link_is_not_duplicated(self):
        self.spec["body_html"]='Tested <a href="https://github.com/owner/tool">this tool</a>.'
        text=rt.render(self.spec,self.ann)
        self.assertEqual(text.count('href="https://github.com/owner/tool"'),1)
        self.assertIn("Original repo post",text)
        different=rt.with_repo_link("https://github.com/owner/tool-other","https://github.com/owner/tool")
        self.assertIn("🔗 ",different)
        escaped=rt.with_repo_link("Text","https://example.com/?a=1&b=2")
        self.assertIn('href="https://example.com/?a=1&amp;b=2"',escaped)

    def test_resume_old_saved_review_adds_link(self):
        self.fail_method="sendMessage"
        with self.assertRaises(rt.TelegramError):
            rt.publish_review(self.spec)
        path=rt.state_path(self.spec["repo"])
        state=rt.read_json(path,{})
        state["rendered_review"]=state["rendered_review"].replace(rt.repo_link(self.spec["repo"])+"\n\n","")
        rt.write_json(path,state)
        self.calls.clear()
        rt.publish_review(self.spec)
        self.assert_text_link_only(self.calls)

    def test_legacy_post_moves_supplied_buttons_into_text(self):
        with mock.patch.object(post,"load_history",return_value=[]), \
             mock.patch.object(post,"save_history"):
            post.post_message("📣 Hello <b>there</b>","https://github.com/owner/tool",
                              markup={"inline_keyboard":[[{"text":"Demo","url":"https://example.com/demo"}]]})
        data=self.calls[0][1]
        self.assertNotIn("reply_markup",data)
        self.assertEqual(data["reply_parameters"]["message_id"],18)
        self.assertIn("📣 Hello <b>there</b>",data["text"])
        self.assertIn('<a href="https://github.com/owner/tool">',data["text"])
        self.assertIn('<a href="https://example.com/demo">',data["text"])

    def test_legacy_compatibility_messages_and_photos(self):
        import legacy_compat as lc
        repo=self.spec["repo"]
        base="https://api.telegram.org/botfake/"
        with mock.patch.object(lc,"current",return_value=(repo,"Old review",{})), \
             mock.patch.object(lc,"_photos",{}):
            data,_=lc.prepare(base+"sendMessage",{
                "chat_id":"@AIAutomationPlaybook","text":"Old review","parse_mode":"HTML"}, {})
            self.assert_text_link_only([("sendMessage",data)])
            self.assertEqual(data["reply_parameters"]["message_id"],18)

            boundary="testboundary"
            image=b"\x00\xffbinary\r\nimage"
            fields={"chat_id":"@AIAutomationPlaybook","caption":"📸 Screenshot","parse_mode":"HTML",
                    "reply_markup":json.dumps({"inline_keyboard":[[{"text":"Demo","url":"https://example.com/demo"}]]})}
            raw=b"".join(
                f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
                for k,v in fields.items())
            raw += (f'--{boundary}\r\nContent-Disposition: form-data; name="photo"; filename="a.png"\r\n'
                    'Content-Type: image/png\r\n\r\n').encode()+image+f"\r\n--{boundary}--\r\n".encode()
            headers={"Content-Type":f"multipart/form-data; boundary={boundary}"}
            data,_=lc.prepare(base+"sendPhoto",raw,headers)
            parsed=lc.parse_parts(data,headers)[1]
            self.assert_text_link_only([("sendPhoto",parsed)])
            self.assertIn("https://example.com/demo",parsed["caption"])
            self.assertEqual(json.loads(parsed["reply_parameters"])["message_id"],18)
            self.assertIn(image,data)

        with mock.patch.object(lc,"current",return_value=None):
            data,_=lc.prepare(base+"sendMessage",{
                "chat_id":-1005739046468,"text":"Hello",
                "reply_markup":{"inline_keyboard":[[{"text":"Repo","url":repo}]]}}, {})
            self.assertNotIn("reply_markup",data)
            self.assertIn("🔗 "+repo,data["text"])
            group={"chat_id":-1005608684367,"text":"Discussion",
                   "reply_markup":{"inline_keyboard":[[{"text":"Repo","url":repo}]]}}
            self.assertEqual(lc.prepare(base+"sendMessage",group,{})[0],group)



    def test_missing_setup_refuses_dry_run_and_publish(self):
        for value in (None, [], "", [" "], [1]):
            spec=dict(self.spec)
            if value is None:
                spec.pop("setup")
            else:
                spec["setup"]=value
            for dry in (True,False):
                with self.assertRaisesRegex(ValueError,"setup"):
                    rt.publish_review(spec,dry_run=dry)
        self.assertEqual(self.calls,[])
        self.assertFalse((self.base/"review-state").exists())

    def test_organised_review_crosslinks_and_index(self):
        self.spec["setup"]=["Run "+chr(96)+"npm test <check>"+chr(96),"git clone https://github.com/owner/tool"]
        state=rt.publish_review(self.spec,no_bluesky=True)
        photo=state["tg_photo"]["url"]
        review=state["tg_review"]["url"]
        sent=[d for m,d in self.calls if m=="sendMessage"][0]["text"]
        self.assertIn("""⚙️ Setup
1. Run <code>npm test &lt;check&gt;</code>
2. <code>git clone""",sent)
        self.assertIn(photo,sent)
        self.assertIn("https://t.me/AIAutomationPlaybook/18",sent)
        edits=[(m,d) for m,d in self.calls if m.startswith("edit")]
        self.assertEqual(edits[0][0],"editMessageCaption")
        self.assertIn(review,edits[0][1]["caption"])
        self.assertIn("https://t.me/AIAutomationPlaybook/18",edits[0][1]["caption"])
        self.assertEqual(edits[1][0],"editMessageText")
        self.assertEqual(edits[1][1]["message_id"],18)
        c=edits[1][1]
        self.assertIn("🧪 Hands-on review: "+review,c["text"])
        self.assertTrue(any(e["type"]=="bold" for e in c["entities"]))
        for _,d in self.calls:
            self.assertNotIn("reply_markup",d)
        self.index.assert_called_once()
        self.assertEqual((self.base/"CHANNEL_INDEX.md").read_text(),"# index\n")

    def test_media_announcement_and_retry_only_failed_organisation(self):
        self.live["kind"]="media"
        self.index.side_effect=[RuntimeError("GitHub conflict"),"# index\n"]
        with self.assertRaisesRegex(RuntimeError,"index_synced"):
            rt.publish_review(self.spec,no_bluesky=True)
        first=list(self.calls)
        self.assertEqual([m for m,_ in first],["sendPhoto","sendMessage","editMessageCaption","editMessageCaption"])
        self.assertIn("caption_entities",first[-1][1])
        rt.publish_review(self.spec,no_bluesky=True)
        self.assertEqual(self.calls,first)
        self.assertEqual(self.index.call_count,2)

    def test_github_index_conflict_reapplies_to_latest_version(self):
        import base64, urllib.error
        current=["first","latest"]
        writes=[]
        def read_remote(name,allow_missing=False):
            text=current[min(len(writes),1)]
            return text,"sha-"+text
        def put(req,timeout=0):
            writes.append(json.loads(req.data))
            if len(writes)==1:
                raise urllib.error.HTTPError(req.full_url,409,"conflict",{},None)
            return mock.MagicMock()
        with mock.patch.object(rt,"github_read_text",side_effect=read_remote),              mock.patch.object(rt,"gh_token",return_value="fake"),              mock.patch.object(rt.time,"sleep"),              mock.patch("urllib.request.urlopen",side_effect=put):
            out=rt.github_update(rt.ci.INDEX,lambda x:x+"+new","save")
        self.assertEqual(out,"latest+new")
        self.assertEqual(writes[1]["sha"],"sha-latest")

    def test_old_completed_review_is_not_edited_again(self):
        rt.write_json(rt.state_path(self.spec["repo"]),{
            "repo_key":rt.key_for(self.spec["repo"]),"announcement":{},
            "rendered_review":"Old review",
            "tg_photo":{"id":1,"url":"https://t.me/AIAutomationPlaybook/1"},
            "tg_review":{"id":2,"url":"https://t.me/AIAutomationPlaybook/2"},
            "context_synced":True})
        self.spec.pop("setup")
        rt.publish_review(self.spec,no_bluesky=True)
        self.assertEqual(self.calls,[])
        self.index.assert_not_called()


if __name__=="__main__":
    unittest.main()
