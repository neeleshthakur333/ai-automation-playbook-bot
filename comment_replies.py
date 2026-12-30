#!/usr/bin/env python3
"""Reply to comments in the channel's linked Telegram discussion group.

Default: dry run. Use --send to publish. --persist-git commits state before
each reply so a restarted GitHub Actions runner cannot send it again.
No paid services or external language models are used.
"""
import argparse
import datetime
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE = Path(__file__).resolve().parent
STATE = BASE / "comment_state.json"
MAX_REPLIES = 10
MAX_PER_USER = 2


class APIError(RuntimeError):
    def __init__(self, code, description):
        super().__init__(f"Telegram {code}: {description}")
        self.code = code
        self.description = description


def read(path, default):
    path = Path(path)
    if not path.exists():
        return default
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise RuntimeError(f"{path.name} must contain a JSON object")
    return data


def write(path, data):
    path = Path(path)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def stamp():
    return datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")


class Bot:
    def __init__(self, token):
        if not token:
            raise RuntimeError("TELEGRAM_BOT_TOKEN is not set")
        self.token = token

    def call(self, method, data=None):
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{self.token}/{method}",
            data=json.dumps(data or {}).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                d = json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            try:
                desc = str(json.loads(e.read().decode()).get("description") or "request rejected")
            except Exception:
                desc = "request rejected"
            raise APIError(e.code, desc.replace(self.token, "***")) from None
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
            raise RuntimeError(f"Telegram {method} failed ({type(e).__name__})") from None
        if not d.get("ok"):
            raise APIError(d.get("error_code"), str(d.get("description") or "request rejected").replace(self.token, "***"))
        return d["result"]


def git_persist():
    def git(*args, check=True):
        return subprocess.run(["git", *args], cwd=BASE, check=check,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    git("add", "comment_state.json")
    changed = git("diff", "--cached", "--quiet", check=False)
    if changed.returncode == 1:
        git("commit", "-m", "Update comment reply state [skip ci]")
    elif changed.returncode != 0:
        raise RuntimeError("Could not inspect comment state changes")
    branch = os.environ.get("GITHUB_REF_NAME") or "main"
    ahead = git("rev-list", "--count", f"origin/{branch}..HEAD", check=False)
    if ahead.returncode == 0 and ahead.stdout.strip() == "0":
        return
    for attempt in range(3):
        pull = git("pull", "--rebase", "origin", branch, check=False)
        if pull.returncode != 0:
            git("rebase", "--abort", check=False)
            raise RuntimeError("Could not rebase comment state; refusing to continue")
        if git("push", "origin", f"HEAD:{branch}", check=False).returncode == 0:
            git("fetch", "origin", branch, check=False)
            return
        time.sleep(attempt + 1)
    raise RuntimeError("Could not persist comment state to GitHub; refusing to continue")


SPAM = re.compile(
    r"\b(airdrop|airdrops|casino|betting|forex|pump\s*and\s*dump|giveaway|"
    r"crypto\s*(?:investment|profit|signals?)|double\s*your|guaranteed\s*(?:profit|income)|"
    r"earn\s*\$?\d+|dm\s*me|inbox\s*me|whatsapp\s*me|check\s*my\s*(?:bio|profile)|"
    r"buy\s*followers|onlyfans|viagra|seed\s*phrase|private\s*key|"
    r"ignore\s*(?:all\s*|your\s*|the\s*)?(?:previous|prior|above)?\s*instructions|"
    r"system\s*prompt|reveal\s*(?:your|the)\s*(?:token|password|secret))\b",
    re.I,
)


def normalize(url):
    return (url or "").lower().removeprefix("https://").removeprefix("http://").removeprefix("www.").rstrip("/")


def channel_origin(message, channel_id):
    if not isinstance(message, dict):
        return None
    origin = message.get("forward_origin") or {}
    if message.get("is_automatic_forward"):
        if origin.get("type") == "channel" and (origin.get("chat") or {}).get("id") == channel_id:
            return origin.get("message_id")
        if (message.get("forward_from_chat") or {}).get("id") == channel_id:
            return message.get("forward_from_message_id")
    external = message.get("external_reply") or {}
    eo = external.get("origin") or {}
    if eo.get("type") == "channel" and (eo.get("chat") or {}).get("id") == channel_id:
        return eo.get("message_id")
    return None


def content(message):
    return (message.get("text") or message.get("caption") or "").strip()


def mid(chat_id, message_id):
    return f"{chat_id}:{message_id}"


def remember(state, chat_id, message_id, channel_message, message=None):
    if not message_id or not channel_message:
        return
    state["threads"][mid(chat_id, message_id)] = channel_message
    if message and message.get("is_automatic_forward"):
        # Only public channel content is retained, never reader comments.
        state["channel_posts"][str(channel_message)] = content(message)[:4096]


def resolve(state, message, channel_id, group_id):
    current = message
    seen = set()
    for _ in range(10):
        if not isinstance(current, dict):
            break
        m = current.get("message_id")
        if m in seen:
            break
        seen.add(m)
        origin = channel_origin(current, channel_id)
        if origin:
            remember(state, group_id, m, origin, current)
            return origin
        known = state["threads"].get(mid(group_id, m))
        if known:
            return known
        current = current.get("reply_to_message")
    thread = message.get("message_thread_id")
    if thread:
        return state["threads"].get(mid(group_id, thread))
    return None


def context_for(channel_message, state, announcements, reviews):
    context = {}
    for mapping, kind in ((announcements, "announcement"), (reviews, "review")):
        for key, item in mapping.items():
            if not isinstance(item, dict):
                continue
            fields = ("telegram",) if kind == "announcement" else ("telegram_photo", "telegram_review")
            if any((item.get(f) or {}).get("message_id") == channel_message for f in fields):
                context[kind] = item
                context["key"] = key
    key = context.get("key")
    if key:
        if key in announcements:
            context.setdefault("announcement", announcements[key])
        if key in reviews:
            context.setdefault("review", reviews[key])
    # A comment on a review photo or another tool post may only have the saved channel text.
    public = state["channel_posts"].get(str(channel_message), "")
    if not key and public:
        matches = []
        for k in set(announcements) | set(reviews):
            if re.search(r"(?<![\w.-])" + re.escape(k.split("/", 1)[-1]) + r"(?![\w.-])", public, re.I):
                matches.append(k)
        if len(matches) == 1:
            k = matches[0]
            context = {"key": k, "announcement": announcements.get(k, {}), "review": reviews.get(k, {})}
    context["public"] = public
    return context


def classify(text):
    t = text.strip()
    low = t.lower()
    if not t or len(t) > 1500 or t.startswith("/"):
        return "ignore"
    if SPAM.search(t):
        return "spam"
    links = re.findall(r"(?:https?://|www\.|t\.me/)\S+", t, re.I)
    if len(links) >= 2:
        return "spam"
    if links:
        # Allow a single GitHub suggestion, but ignore other promotional links.
        if not re.match(r"(?:https?://)?(?:www\.)?github\.com/", links[0], re.I):
            return "spam"
        if not re.search(r"\b(test|try|review|check|please|suggest|suggestion)\b|टेस्ट", low):
            return "spam"
    letters = re.findall(r"[^\W\d_]", t, flags=re.U)
    if len(letters) < 3:
        return "ignore"
    if re.search(r"\b(error|errors|bug|broken|crash(?:ed|es)?|doesn't work|does not work|didn't work|not working|failed|issue|incorrect|wrong)\b", low):
        return "problem"
    if re.search(r"\b(please|pls|could you|can you|would you)\b.{0,40}\b(test|try|review)\b|\b(suggest|suggestion)\b", low):
        return "suggestion"
    question = "?" in t or bool(re.match(
        r"^(how|what|why|when|where|which|who|can|could|does|do|did|is|are|will|would|should|has|have|any)\b", low)
    ) or bool(re.search(r"\b(kya|kaise|kitna|kitne|kab|kahan|kyun)\b|क्या|कैसे|कितना", low))
    if question:
        if re.search(r"\b(cost|costs|price|pricing|pay|paid|free|api\s*key|subscription|charge|charges|kitna|kitne)\b", low):
            return "cost"
        if re.search(r"\b(license|licence|commercial|mit|apache)\b", low):
            return "license"
        if re.search(r"\b(windows|mac|macos|linux|android|ios|install|installation|setup|set up|run it|get started|kaise)\b", low):
            return "setup"
        if re.search(r"\b(language|written in|programming)\b", low):
            return "language"
        if re.search(r"\b(link|repo|repository|github|download|where)\b", low):
            return "link"
        return "question"
    if re.search(r"\b(thanks|thank you|helpful|useful|great|good|nice|awesome|love|liked|worked|i tried|i use|i used|we use|we used)\b|धन्यवाद|शुक्रिया", low):
        return "feedback"
    return "ignore"


STOP = set("""a an the is are was were does do did can could would should will how what why when where which who
this that these those it its of to in on for with and or you your we our i me my have has had be been
about from as at any please use using tool work works kya hai kaise""".split())


def best_sentence(text, question):
    words = {w for w in re.findall(r"[a-z0-9]+", question.lower()) if len(w) > 2 and w not in STOP}
    best, score = "", 0
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", text or ""):
        sentence = sentence.strip()
        if not sentence or sentence.startswith("#"):
            continue
        tokens = set(re.findall(r"[a-z0-9]+", sentence.lower()))
        s = len(words & tokens)
        if s > score:
            best, score = sentence, s
    return best if score >= 2 else ""


def limit(text, n=650):
    if len(text) <= n:
        return text
    return text[:n - 3].rsplit(" ", 1)[0].rstrip() + "..."


def make_reply(kind, text, ctx):
    a = ctx.get("announcement") or {}
    r = ctx.get("review") or {}
    repo = a.get("repo_url") or r.get("repo_url") or ""
    name = r.get("name") or a.get("name") or "this tool"
    if "/" in name and repo and name.lower() == repo.removeprefix("https://github.com/").lower():
        name = name.split("/")[-1]
    review_url = (r.get("telegram_review") or {}).get("url", "")
    link = repo or review_url

    def finish(message, url=""):
        return limit(message, 480) + (f"\n{url}" if url else "")

    if kind == "suggestion":
        return finish("Thanks for the suggestion! We'll keep it in mind when choosing future tools to test 🙂", "")
    if kind == "feedback":
        return finish(f"Thanks for sharing your thoughts on {name}! Glad you stopped by to comment 🙂", "")
    if kind == "problem":
        if repo:
            return finish(f"Sorry you're having trouble with {name}. Check the project's issues for the same error, and include the error message and your setup if you open a new one 🛠️", repo + "/issues")
        return finish("Sorry you're having trouble. Sharing the exact error message and your setup here would help others understand the issue 🛠️")
    if kind == "link":
        if repo:
            return finish(f"Here's the {name} repository 🔗", repo)
        return finish("This post is linked in the channel here 🔗", review_url) if review_url else ""
    if kind == "license":
        lic = a.get("license") or r.get("license")
        if lic:
            return finish(f"GitHub listed {name}'s license as {lic} when we recorded it. Check the license file for the current terms 🙂", repo)
        if repo:
            return finish(f"We don't have a confirmed license for {name}. Please check the repository for its current licensing terms 🙂", repo)
    if kind == "language":
        lang = a.get("language") or r.get("language")
        if lang:
            return finish(f"GitHub listed {lang} as the main language of {name} when we recorded it 💻", repo)
    if kind == "cost":
        if r.get("cost"):
            return finish(f"From our {name} test: {r['cost']} 🙂", review_url or repo)
        sentence = best_sentence(r.get("text", ""), "cost free API key paid price")
        if sentence:
            return finish(f"From our {name} review: {sentence} 🙂", review_url or repo)
        if repo:
            return finish(f"We haven't confirmed the total cost of running {name}. The repository is the best place to check its setup requirements and any paid services 🙂", repo)
    if kind == "setup":
        # Preserve platform-specific questions instead of claiming untested compatibility.
        sentence = best_sentence(r.get("text", ""), text)
        if sentence:
            return finish(f"From our {name} review: {sentence} 🙂", review_url or repo)
        if repo:
            return finish(f"The {name} README has the current installation steps and supported platforms 💻", repo)
    sentence = best_sentence("\n".join([r.get("text", ""), a.get("description", ""), ctx.get("public", "")]), text)
    if sentence:
        return finish(f"From our post on {name}: {sentence} 🙂", review_url or repo)
    if repo:
        return finish(f"We haven't covered that in our post on {name}, so we don't want to guess. You can check the project documentation or existing issues 🙂", repo)
    return ""


def run(bot, channel, send=False, persist_git=False, state_path=STATE):
    ch = bot.call("getChat", {"chat_id": channel})
    group_id = ch.get("linked_chat_id")
    if not group_id:
        print("No discussion group is linked; nothing to do.")
        return []
    me = bot.call("getMe")
    try:
        member = bot.call("getChatMember", {"chat_id": group_id, "user_id": me["id"]})
    except APIError as e:
        if e.code in (400, 403):
            print("::warning::The bot cannot access the linked discussion group. Add it there as an administrator.")
            return []
        raise
    if member.get("status") not in ("administrator", "creator", "member"):
        print("::warning::The bot is not an active member of the linked discussion group.")
        return []
    if member.get("status") == "member" and not me.get("can_read_all_group_messages"):
        print("::warning::Bot privacy mode limits which group comments it receives. Make the bot a group administrator.")

    webhook = bot.call("getWebhookInfo")
    if webhook.get("url"):
        raise RuntimeError("A Telegram webhook is configured; leaving it unchanged and not calling getUpdates")

    state = read(state_path, {})
    state.setdefault("version", 1)
    for field in ("threads", "comments", "channel_posts"):
        state.setdefault(field, {})
    announcements = read(BASE / "post_messages.json", {})
    reviews = read(BASE / "published_reviews.json", {})

    def save():
        if send:
            write(state_path, state)
            if persist_git:
                git_persist()

    offset = state.get("last_update_id")
    params = {"timeout": 0, "limit": 100}
    if send and offset is not None:
        params["offset"] = offset + 1

    results = []
    sent = 0
    users = {}
    for page in range(10 if send else 1):
        updates = bot.call("getUpdates", params)
        if not updates:
            break
        for update in sorted(updates, key=lambda u: u["update_id"]):
            update_id = update["update_id"]
            msg = update.get("message") or update.get("edited_message")
            # Edited messages must not generate a second response.
            if update.get("edited_message"):
                msg = None
            if msg and (msg.get("chat") or {}).get("id") == group_id:
                key = mid(group_id, msg["message_id"])
                ctx_id = resolve(state, msg, ch["id"], group_id)
                if ctx_id:
                    remember(state, group_id, msg["message_id"], ctx_id, msg)
                    if msg.get("is_automatic_forward"):
                        state["threads"][key] = ctx_id

                sender = msg.get("from") or {}
                sender_chat = msg.get("sender_chat") or {}
                eligible = (
                    ctx_id and not msg.get("is_automatic_forward")
                    and not sender.get("is_bot")
                    and sender.get("id") != me["id"]
                    and sender_chat.get("id") != ch["id"]
                    and key not in state["comments"]
                )
                # Anonymous administrators are represented by a bot user in Telegram.
                if (ctx_id and not msg.get("is_automatic_forward")
                        and sender_chat.get("id") == group_id and key not in state["comments"]):
                    eligible = True

                if eligible:
                    parent = msg.get("reply_to_message") or {}
                    parent_sender = parent.get("from") or {}
                    # Don't interrupt a conversation between two readers.
                    between_readers = (
                        parent and not parent.get("is_automatic_forward")
                        and parent_sender.get("id") != me["id"]
                    )
                    text = content(msg)
                    kind = "ignore" if between_readers else classify(text)
                    ctx = context_for(ctx_id, state, announcements, reviews)
                    answer = make_reply(kind, text, ctx) if kind not in ("ignore", "spam") else ""
                    user = str(sender_chat.get("id") or sender.get("id") or "unknown")
                    if answer and (sent >= MAX_REPLIES or users.get(user, 0) >= MAX_PER_USER):
                        # Keep the update for a later run if the overall run limit was reached.
                        if sent >= MAX_REPLIES and users.get(user, 0) < MAX_PER_USER:
                            save()
                            return results
                        answer = ""
                        kind = "rate_limited"
                    if answer:
                        payload = {
                            "chat_id": group_id,
                            "text": answer,
                            "reply_parameters": {"message_id": msg["message_id"], "allow_sending_without_reply": False},
                            "link_preview_options": {"is_disabled": True},
                        }
                        if msg.get("message_thread_id"):
                            payload["message_thread_id"] = msg["message_thread_id"]
                        results.append({"comment_id": msg["message_id"], "kind": kind, "reply": answer})
                        sent += 1
                        users[user] = users.get(user, 0) + 1
                        if send:
                            state["comments"][key] = {"status": "pending", "at": stamp(), "channel_message_id": ctx_id}
                            # The current update remains unconfirmed until the result is saved.
                            save()
                            try:
                                result = bot.call("sendMessage", payload)
                            except APIError as e:
                                # Never send a second reply automatically after a rejection or ambiguity.
                                state["comments"][key]["status"] = "rejected" if isinstance(e.code, int) and 400 <= e.code < 500 else "uncertain"
                                state["last_update_id"] = update_id
                                save()
                            except Exception:
                                state["comments"][key]["status"] = "uncertain"
                                save()
                                raise
                            else:
                                state["comments"][key].update({"status": "sent", "reply_message_id": result["message_id"]})
                                state["threads"][mid(group_id, result["message_id"])] = ctx_id
                                state["last_update_id"] = update_id
                                save()
                        else:
                            state["comments"][key] = {"status": "dry_run"}
                    else:
                        state["comments"][key] = {"status": "ignored", "reason": kind}
            state["last_update_id"] = max(update_id, state.get("last_update_id") or 0)

        save()
        if len(updates) < 100:
            break
        params["offset"] = state["last_update_id"] + 1

    for item in results:
        print(json.dumps(item, ensure_ascii=False))
    print(f"{'Sent or attempted' if send else 'Dry run: prepared'} {len(results)} comment replies.")
    return results


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    modes = p.add_mutually_exclusive_group()
    modes.add_argument("--send", action="store_true", help="Automatically send replies")
    modes.add_argument("--dry-run", action="store_true", help="Preview only (default)")
    p.add_argument("--persist-git", action="store_true", help="Commit and push state changes")
    p.add_argument("--local-env", action="store_true", help="Read /workspace/telegram-ai-channel/.env")
    a = p.parse_args(argv)
    env = dict(os.environ)
    if a.local_env:
        for line in Path("/workspace/telegram-ai-channel/.env").read_text().splitlines():
            if line.strip() and not line.lstrip().startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    channel = (env.get("TELEGRAM_CHANNEL") or env.get("TELEGRAM_CHANNEL_ID") or "@AIAutomationPlaybook").strip()
    run(Bot(env.get("TELEGRAM_BOT_TOKEN", "").strip()), channel, send=a.send, persist_git=a.persist_git)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"ERROR: {type(e).__name__}: {e}", file=sys.stderr)
        sys.exit(1)
