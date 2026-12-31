#!/usr/bin/env python3
"""Publish a hands-on review as replies to the matching repo announcement.

Use: post.py <review.json> --review [--dry-run]
"""
import base64
import datetime
import difflib
import fcntl
import html
import io
import json
import mimetypes
import os
import re
import struct
import time
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from html.parser import HTMLParser
from pathlib import Path

BASE = Path("/workspace/telegram-ai-channel")
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))
import bluesky
import channel_index as ci
import author_tags

GH_REPO = "neeleshthakur333/ai-automation-playbook-bot"
CHANNEL_USER = "AIAutomationPlaybook"
STATE_DIR = BASE / "review-state"


class TelegramError(RuntimeError):
    def __init__(self, code, description):
        super().__init__(f"Telegram HTTP/API {code}: {description}")
        self.code = code
        self.description = description


def warn(msg):
    print(f"WARNING: {msg}", file=sys.stderr)


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")


def key_for(url):
    url = (url or "").strip()
    if url and "://" not in url:
        url = "https://" + url
    p = urllib.parse.urlsplit(url)
    host = p.netloc.lower().removeprefix("www.")
    parts = [x for x in p.path.split("/") if x]
    if host == "github.com" and len(parts) >= 2:
        repo = parts[1]
        if repo.lower().endswith(".git"):
            repo = repo[:-4]
        return f"github.com/{parts[0]}/{repo}".lower()
    return host + p.path.rstrip("/")


def read_json(path, default):
    path = Path(path)
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def gh_token():
    return os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""


def get_bytes(url, headers=None, timeout=25):
    h = {"User-Agent": "AIAutomationPlaybook/1.0"}
    h.update(headers or {})
    with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout) as r:
        return r.read()


def github_get(name):
    h = {"Accept": "application/vnd.github+json"}
    if gh_token():
        h["Authorization"] = "Bearer " + gh_token()
    url = f"https://api.github.com/repos/{GH_REPO}/contents/{name}?ref=main"
    d = json.loads(get_bytes(url, h))
    if d.get("encoding") == "base64" and d.get("content") is not None:
        content = base64.b64decode(d["content"]).decode("utf-8")
    else:
        h["Accept"] = "application/vnd.github.raw+json"
        content = get_bytes(url, h).decode("utf-8")
    return json.loads(content), d.get("sha")


class ChannelParser(HTMLParser):
    """Extract posts from Telegram's public t.me/s preview."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.posts = []
        self.current = None
        self.depth = 0
        self.in_text = False
        self.text_depth = 0

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        classes = (a.get("class") or "").split()
        if tag == "div":
            self.depth += 1
            if a.get("data-post"):
                try:
                    mid = int(a["data-post"].split("/")[-1])
                except ValueError:
                    mid = 0
                self.current = {"id": mid, "text": "", "links": [], "reply": None}
                self.posts.append(self.current)
                self.msg_depth = self.depth
            if self.current is not None and not self.in_text and "tgme_widget_message_text" in classes:
                if not self.current["text"]:
                    self.in_text = True
                    self.text_depth = self.depth
        if self.current is not None:
            if tag == "br" and self.in_text:
                self.current["text"] += "\n"
            if tag == "a":
                href = a.get("href") or ""
                if "tgme_widget_message_reply" in classes:
                    self.current["reply"] = href
                elif self.in_text:
                    self.current["links"].append(href)

    def handle_endtag(self, tag):
        if tag == "div":
            if self.in_text and self.depth == self.text_depth:
                self.in_text = False
            if self.current is not None and self.depth == getattr(self, "msg_depth", -1):
                self.current = None
            self.depth -= 1

    def handle_data(self, data):
        if self.in_text and self.current is not None:
            self.current["text"] += data


def is_announcement(text, key):
    first = (text or "").strip().split("\n", 1)[0].strip()
    if not key.startswith("github.com/"):
        return False
    name = key.split("/", 1)[1]
    low = first.lower()
    if low == "📦 " + name:
        return True
    low = low.removeprefix("📦 ") if low.endswith("github stars)") else low
    return bool(re.match(re.escape(name) + r" \([\d,]+ github stars\)$", low))


_public_cache = {}


def public_telegram():
    if "telegram" in _public_cache:
        return _public_cache["telegram"]
    posts = {}
    url = f"https://t.me/s/{CHANNEL_USER}"
    for _ in range(10):
        parser = ChannelParser()
        parser.feed(get_bytes(url).decode("utf-8"))
        new = [p for p in parser.posts if p["id"] and p["id"] not in posts]
        if not new:
            break
        for p in new:
            posts[p["id"]] = p
        first = min(posts)
        if first <= 1:
            break
        url = f"https://t.me/s/{CHANNEL_USER}?before={first}"
    _public_cache["telegram"] = [posts[k] for k in sorted(posts)]
    return _public_cache["telegram"]


def public_bluesky():
    if "bluesky" in _public_cache:
        return _public_cache["bluesky"]
    feed = []
    cursor = None
    for _ in range(5):
        q = {"actor": CHANNEL_USER.lower(), "limit": 100, "filter": "posts_no_replies"}
        q["actor"] = "aiautoplaybook.bsky.social"
        if cursor:
            q["cursor"] = cursor
        d = json.loads(get_bytes("https://public.api.bsky.app/xrpc/app.bsky.feed.getAuthorFeed?" + urllib.parse.urlencode(q)))
        feed.extend(d.get("feed", []))
        cursor = d.get("cursor")
        if not cursor:
            break
    _public_cache["bluesky"] = feed
    return feed


def find_announcement(repo_url):
    """Return saved announcement records, falling back to public channel history."""
    key = key_for(repo_url)
    found = {}
    available = {"github": False, "telegram": False, "bluesky": False}

    try:
        mapping, _ = github_get("post_messages.json")
        if not isinstance(mapping, dict):
            raise ValueError("invalid mapping")
        available["github"] = True
    except Exception as e:
        warn(f"GitHub mapping unavailable ({type(e).__name__}); using local copy and public history")
        try:
            mapping = read_json(BASE / "github-actions" / "post_messages.json", {})
        except (OSError, ValueError):
            mapping = {}

    for k, v in mapping.items():
        if isinstance(v, dict) and (k == key or key_for(v.get("repo_url", "")) == key):
            found = dict(v)
            found["source"] = "github" if available["github"] else "local"
            break

    if not (found.get("telegram") or {}).get("message_id"):
        try:
            for p in public_telegram():
                if is_announcement(p["text"], key) and any(key_for(link) == key for link in p["links"]):
                    found.setdefault("repo_url", repo_url)
                    found["telegram"] = {"message_id": p["id"], "url": f"https://t.me/AIAutomationPlaybook/{p['id']}"}
                    found.setdefault("source", "public")
                    break
            available["telegram"] = True
        except Exception as e:
            warn(f"Telegram public history unavailable ({type(e).__name__})")

    bs = found.get("bluesky") or {}
    if not (bs.get("uri") and bs.get("cid")):
        try:
            matches = []
            for f in public_bluesky():
                p = f.get("post") or {}
                rec = p.get("record") or {}
                author = ((p.get("author") or {}).get("handle") or "").lower()
                if author and author != "aiautoplaybook.bsky.social":
                    continue
                if not rec.get("reply") and is_announcement(rec.get("text", ""), key):
                    matches.append(p)
            if matches:
                matches.sort(key=lambda p: (p.get("record") or {}).get("createdAt", ""))
                p = matches[0]
                found["bluesky"] = {
                    "uri": p["uri"], "cid": p["cid"],
                    "url": "https://bsky.app/profile/aiautoplaybook.bsky.social/post/" + p["uri"].rsplit("/", 1)[-1],
                }
                found.setdefault("source", "public")
            available["bluesky"] = True
        except Exception as e:
            warn(f"Bluesky public history unavailable ({type(e).__name__})")

    tg_ok = bool((found.get("telegram") or {}).get("message_id"))
    bs = found.get("bluesky") or {}
    bs_ok = bool(bs.get("uri") and bs.get("cid"))
    # Do not silently publish outside a thread when the lookup itself failed.
    if not tg_ok and not (available["github"] or available["telegram"]):
        raise RuntimeError("Could not look up the Telegram announcement; nothing was published")
    if not bs_ok and not (available["github"] or available["bluesky"]):
        raise RuntimeError("Could not look up the Bluesky announcement; nothing was published")
    return found


def telegram(env, method, data, photo=None):
    token = env["TELEGRAM_BOT_TOKEN"]
    if photo is None:
        body = json.dumps(data).encode("utf-8")
        ctype = "application/json"
    else:
        boundary = "----" + uuid.uuid4().hex
        chunks = []
        for k, v in data.items():
            value = json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list, bool)) else str(v)
            chunks.append(
                f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{value}\r\n'.encode()
            )
        raw, mime, _, _ = photo
        ext = ".jpg" if mime == "image/jpeg" else ".png"
        chunks.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="photo"; filename="screenshot{ext}"\r\nContent-Type: {mime}\r\n\r\n'.encode()
            + raw + b"\r\n"
        )
        chunks.append(f"--{boundary}--\r\n".encode())
        body = b"".join(chunks)
        ctype = f"multipart/form-data; boundary={boundary}"
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/{method}", data=body,
        headers={"Content-Type": ctype}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            d = json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try:
            d = json.loads(e.read().decode("utf-8", "replace"))
            desc = str(d.get("description") or "request rejected")
        except Exception:
            desc = "request rejected"
        raise TelegramError(e.code, desc.replace(token, "***")) from None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
        raise RuntimeError(f"Telegram {method} failed ({type(e).__name__}); delivery may be uncertain") from None
    if not d.get("ok"):
        raise TelegramError(d.get("error_code"), str(d.get("description", "request rejected")).replace(token, "***"))
    return d["result"]


def prepare_image(path):
    path = Path(path)
    raw = path.read_bytes()
    try:
        from PIL import Image
    except ImportError:
        Image = None
    if Image:
        with Image.open(io.BytesIO(raw)) as im:
            im.load()
            width, height = im.size
            if im.format not in ("PNG", "JPEG"):
                raise ValueError("Screenshot must be a PNG or JPEG")
            mime = "image/png" if im.format == "PNG" else "image/jpeg"
            if len(raw) > 1_000_000 or width + height > 10000:
                copy = im.convert("RGB")
                copy.thumbnail((2000, 2000))
                for quality in (90, 80, 70, 60, 45):
                    out = io.BytesIO()
                    copy.save(out, "JPEG", quality=quality, optimize=True)
                    if out.tell() <= 1_000_000:
                        break
                raw, mime = out.getvalue(), "image/jpeg"
                width, height = copy.size
                if len(raw) > 1_000_000:
                    raise ValueError("Screenshot is too large for Bluesky")
        return raw, mime, width, height
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        width, height = struct.unpack(">II", raw[16:24])
        mime = "image/png"
    elif raw.startswith(b"\xff\xd8"):
        width = height = 0
        mime = "image/jpeg"
    else:
        raise ValueError("Screenshot must be a PNG or JPEG")
    if len(raw) > 1_000_000:
        raise ValueError("Screenshot exceeds 1 MB; install Pillow or reduce the image")
    return raw, mime, width, height


def length(text):
    return len(bluesky.html_to_text(text).encode("utf-16-le")) // 2


def esc(v):
    return html.escape(str(v).strip(), quote=False)


def section(icon, title, value):
    if not value:
        return ""
    if isinstance(value, list):
        body = "\n".join("• " + esc(x) for x in value if str(x).strip())
    else:
        body = esc(value)
    return f"{icon} <b>{title}</b>\n{body}"


def render(spec, announcement, reactions=False, photo_url=None):
    if spec.get("setup") is not None:
        return organised_review(spec, announcement, reactions, photo_url)
    name = spec["name"].strip()
    repo = spec["repo"].strip()
    if spec.get("body_html"):
        body = spec["body_html"].strip()
        # Remove a trailing hashtag-only line; the template supplies its own.
        body = re.sub(r"\n\s*(?:#\w+\s*)+$", "", body).strip()
    else:
        parts = [
            section("🧩", "What we tried", spec.get("problem")),
            section("🧪", "Test results", spec.get("test")),
            section("⚠️", "What didn't work", spec.get("limitations")),
            section("💰", "Cost and setup", spec.get("cost")),
            section("⚖️", "Founder review", spec.get("founder_verdict")),
            section("📌", "Verdict", spec.get("verdict")),
        ]
        body = "\n\n".join(p for p in parts if p)
        if not spec.get("test") or not spec.get("verdict"):
            raise ValueError("Review needs test results and a verdict")
    lines = [f"🧪 <b>{esc(name)}: hands-on review</b>"]
    tg = announcement.get("telegram") or {}
    if tg.get("message_id"):
        lines.append(f'↩️ <a href="{html.escape(tg["url"], quote=True)}">Original repo announcement</a>')
    lines.append(body)
    source = (spec.get("source_url") or "").strip()
    if source and key_for(source) != key_for(repo):
        if not source.startswith(("https://", "http://")):
            raise ValueError("source_url must be an http(s) URL")
        lines.append(f'🔎 <a href="{html.escape(source, quote=True)}">Where we found this tool</a>')
    question = (spec.get("question") or f"Have you tried {name}? Tell us in the comments what worked for you.").strip()
    prompt = "💬 " + esc(question)
    if reactions:
        prompt += "\n👍 React if you'd use it, or 🤔 if you're not sure."
    lines.append(prompt)
    lines.append("#AIAutomation #HandsOnReview")
    return with_repo_link("\n\n".join(lines), repo)


def repo_link(repo):
    repo = repo.strip()
    return f'🔗 <a href="{html.escape(repo, quote=True)}">{html.escape(repo.removeprefix("https://"), quote=False)}</a>'


def with_repo_link(text, repo, mode="HTML"):
    """Keep tool links in the message so channel comments remain available."""
    repo = repo.strip()
    mode = str(mode or "").upper()
    candidates = {repo.rstrip("/")}
    if repo.startswith("https://"):
        candidates.add(repo.removeprefix("https://").rstrip("/"))
    visible = text
    if mode == "HTML":
        # URLs inside code are not clickable.
        visible = html.unescape(re.sub(r"<(pre|code)\b[^>]*>.*?</\1>", "", text, flags=re.I | re.S))
    for candidate in sorted(candidates, key=len, reverse=True):
        pattern = r"(?<![\w./-])" + re.escape(candidate) + r"/?(?![\w/?#=&-]|\.[\w-])"
        if re.search(pattern, visible, flags=re.I):
            return text
    if mode == "HTML":
        link = repo_link(repo)
    elif mode == "MARKDOWNV2":
        target = repo.replace("\\", "\\\\").replace(")", "\\)")
        link = f"🔗 [Open tool]({target})"
    else:
        link = "🔗 " + repo
    parts = text.split("\n\n")
    if len(parts) >= 2 and re.fullmatch(r"(?:#\w+\s*)+", parts[-1]):
        index = len(parts) - 1
        if index > 0 and parts[index - 1].startswith("💬 "):
            index -= 1
        parts.insert(index, link)
        return "\n\n".join(parts)
    return text + "\n\n" + link


def reply(mid):
    return {"message_id": int(mid), "allow_sending_without_reply": False}


def bluesky_text(spec, review_url):
    custom = (spec.get("bluesky_text") or "").strip()
    if custom:
        text = custom.replace("{review_url}", review_url or f"https://t.me/{CHANNEL_USER}")
    else:
        verdict = spec.get("verdict") or bluesky.html_to_text(spec.get("body_html", ""))
        text = f"🧪 Tested {spec['name']}. {verdict}"
    target = review_url or f"https://t.me/{CHANNEL_USER}"
    # Always link to the actual Telegram review when available.
    text = re.sub(r"https://t\.me/AIAutomationPlaybook(?:/\d+)?(?!\w)", target, text)
    if target not in text:
        text = text.rstrip() + "\n" + target
    if custom:
        if len(bluesky.graphemes(text)) >= 300 or len(text.encode()) > 3000:
            raise ValueError("Bluesky text must be under 300 characters")
        return text
    if len(bluesky.graphemes(text)) > 280 or len(text.encode()) > 3000:
        before = text.rsplit(target, 1)[0].strip()
        text = bluesky.shorten(before, 278 - len(target) - 1).rstrip() + "\n" + target
        while len(text.encode()) > 3000:
            before = before[:-20]
            text = before + "\n" + target
    return text


def state_path(repo):
    slug = re.sub(r"[^a-z0-9._-]+", "_", key_for(repo))
    return STATE_DIR / (slug + ".json")


def already_published(repo):
    key = key_for(repo)
    for item in read_json(BASE / "tested_repos.json", []):
        if isinstance(item, dict) and key_for(item.get("repo", "")) == key and item.get("published"):
            return item
    return None


def record_tested(spec, state):
    path = BASE / "tested_repos.json"
    items = read_json(path, [])
    key = key_for(spec["repo"])
    item = next((x for x in items if isinstance(x, dict) and key_for(x.get("repo", "")) == key), None)
    if item is None:
        item = {"name": spec["name"], "repo": spec["repo"]}
        items.append(item)
    posts = item.setdefault("posts", {})
    for src, dst in (("tg_photo", "telegram_photo"), ("tg_review", "telegram_review"), ("bs_review", "bluesky")):
        if state.get(src):
            posts[dst] = state[src]["url"]
    item["tested"] = True
    item["published"] = bool(state.get("tg_review"))
    item["status"] = "tested_and_published" if item["published"] else item.get("status", "tested")
    item.setdefault("date", datetime.datetime.now().astimezone().date().isoformat())
    if spec.get("photo"):
        item["screenshot"] = spec["photo"]
    write_json(path, items)


def sync_review(spec, state):
    """Give the scheduled comment responder the published review as context."""
    if not gh_token():
        warn("GH_TOKEN is not set; review context was not synced for comment replies")
        return False
    key = key_for(spec["repo"])
    entry = {
        "repo_url": spec["repo"],
        "name": spec["name"],
        "telegram_photo": {"message_id": state["tg_photo"]["id"], "url": state["tg_photo"]["url"]} if state.get("tg_photo") else None,
        "telegram_review": {"message_id": state["tg_review"]["id"], "url": state["tg_review"]["url"]},
        "text": bluesky.html_to_text(state["rendered_review"]),
    }
    if spec.get("cost"):
        entry["cost"] = spec["cost"] if isinstance(spec["cost"], str) else "; ".join(map(str, spec["cost"]))
    for attempt in range(3):
        try:
            try:
                data, sha = github_get("published_reviews.json")
            except urllib.error.HTTPError as e:
                if e.code != 404:
                    raise
                data, sha = {}, None
            data[key] = entry
            payload = {
                "message": "Save published review context [skip ci]",
                "branch": "main",
                "content": base64.b64encode((json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode()).decode(),
            }
            if sha:
                payload["sha"] = sha
            req = urllib.request.Request(
                f"https://api.github.com/repos/{GH_REPO}/contents/published_reviews.json",
                data=json.dumps(payload).encode(), method="PUT",
                headers={"Authorization": "Bearer " + gh_token(), "Accept": "application/vnd.github+json",
                         "Content-Type": "application/json", "User-Agent": "AIAutomationPlaybook/1.0"})
            with urllib.request.urlopen(req, timeout=25):
                return True
        except Exception as e:
            if attempt == 2:
                warn(f"Review was published, but syncing comment context failed ({type(e).__name__})")
    return False


def verify_bluesky_parent(bs):
    if not bs or not bs.get("uri") or not bs.get("cid"):
        return None
    url = "https://public.api.bsky.app/xrpc/app.bsky.feed.getPosts?" + urllib.parse.urlencode({"uris": bs["uri"]})
    d = json.loads(get_bytes(url))
    posts = d.get("posts") or []
    if not posts:
        warn("Original Bluesky announcement is no longer available; posting the Bluesky review separately")
        return None
    p = posts[0]
    out = {"uri": p["uri"], "cid": p["cid"]}
    previous = (p.get("record") or {}).get("reply") or {}
    if previous.get("root"):
        out["root"] = previous["root"]
    return out



def validate_setup(spec):
    steps = spec.get("setup")
    if (not isinstance(steps, list) or not steps
            or any(not isinstance(x, str) or not x.strip() for x in steps)):
        raise ValueError("Review requires setup: a non-empty list of short, real setup steps from the test")
    return [x.strip() for x in steps]


COMMAND = re.compile(
    r"^(?:sudo\s+|git\s+|cd\s+|npm\s+|npx\s+|pnpm\s+|yarn\s+|bun\s+|pip3?\s+|"
    r"python3?\s+|uv\s+|cargo\s+|docker\s+|go\s+|brew\s+|apt(?:-get)?\s+|"
    r"curl\s+|wget\s+|make(?:\s|$)|node\s+|adb\s+|rustup\s+|\./)")


def setup_section(steps):
    lines = []
    for i, step in enumerate(steps, 1):
        step = re.sub(r"^(?:\d+[.)]|[-•])\s+", "", step.strip())
        parts = re.split(r"(`[^`\n]+`)", step)
        if len(parts) == 1 and COMMAND.match(step) and "\n" not in step:
            rendered = "<code>" + esc(step) + "</code>"
        else:
            rendered = "".join(
                "<code>" + esc(p[1:-1]) + "</code>" if len(p) > 1 and p.startswith("`") and p.endswith("`")
                else html.escape(p, quote=False)
                for p in parts)
        lines.append(f"{i}. {rendered}")
    return "⚙️ Setup\n" + "\n".join(lines)


def tg_url(mid):
    return f"https://t.me/{CHANNEL_USER}/{mid}"


def tg_link(label, url):
    return f'{label}: <a href="{html.escape(url, quote=True)}">{html.escape(url, quote=False)}</a>'


def announcement_url(announcement):
    tg = (announcement or {}).get("telegram") or {}
    if tg.get("message_id"):
        return tg.get("url") or tg_url(tg["message_id"])
    return None


def organised_review(spec, announcement, reactions=False, photo_url=None):
    name = spec["name"].strip()
    repo = spec["repo"].strip()
    links = [repo_link(repo)]
    if spec.get("body_html"):
        existing = f'<a href="{html.escape(repo, quote=True)}">'
        if existing in spec["body_html"]:
            links = []
    original = announcement_url(announcement)
    if original:
        links.append(tg_link("📦 Original repo post", original))
    if photo_url:
        links.append(tg_link("📸 Test screenshot", photo_url))
    if spec.get("body_html"):
        body = spec["body_html"].strip()
        body = re.sub(r"\n\s*(?:#\w+\s*)+$", "", body).strip()
        setup = setup_section(validate_setup(spec)) if spec.get("setup") else ""
        body = "\n\n".join(x for x in (setup, body) if x)
    else:
        if not spec.get("test") or not spec.get("verdict"):
            raise ValueError("Review needs test results and a verdict")
        parts = [
            section("🧩", "What we tried", spec.get("problem")),
            setup_section(validate_setup(spec)),
            section("🧪", "Test results", spec.get("test")),
            section("⚠️", "What didn't work", spec.get("limitations")),
            section("💰", "Cost", spec.get("cost")),
            section("⚖️", "Founder review", spec.get("founder_verdict")),
            section("📌", "Verdict", spec.get("verdict")),
        ]
        body = "\n\n".join(p for p in parts if p)
    lines = [f"🧪 <b>{esc(name)}: hands-on review</b>", "\n".join(links), body]
    source = (spec.get("source_url") or "").strip()
    if source and key_for(source) != key_for(repo):
        if not source.startswith(("https://", "http://")):
            raise ValueError("source_url must be an http(s) URL")
        lines.append(f'🔎 <a href="{html.escape(source, quote=True)}">Where we found this tool</a>')
    question = (spec.get("question") or f"Have you tried {name}? Tell us in the comments what worked for you.").strip()
    prompt = "💬 " + esc(question)
    if reactions:
        prompt += "\n👍 React if you'd use it, or 🤔 if you're not sure."
    lines.append(prompt)
    lines.append("#AIAutomation #HandsOnReview")
    return "\n\n".join(lines)


def organised_caption(spec, announcement, review_url=None):
    lines = [repo_link(spec["repo"])]
    original = announcement_url(announcement)
    if original:
        lines.append(tg_link("📦 Original repo post", original))
    if review_url:
        lines.append(tg_link("👇 Full review", review_url))
    caption = "📸 " + esc(spec.get("caption") or f"{spec['name']} during our hands-on test.")
    return caption + "\n\n" + "\n".join(lines)


def read_public_message(mid):
    url = f"https://t.me/{CHANNEL_USER}/{int(mid)}?embed=1&mode=tme&single=1"
    parser = ci.EntityParser(public=True, message_id=int(mid))
    parser.feed(get_bytes(url, {"Cache-Control": "no-cache"}).decode("utf-8"))
    parser.close()
    if not parser.found:
        raise RuntimeError(f"Could not read current Telegram message {mid}")
    return parser.result()


def announcement_content(announcement):
    tg = announcement["telegram"]
    mid = int(tg["message_id"])
    try:
        return read_public_message(mid), "live"
    except Exception as e:
        warn(f"Could not read live announcement {mid} ({type(e).__name__}); checking saved content")
    saved = tg.get("content")
    if not saved:
        try:
            mapping, _ = github_get("post_messages.json")
            for v in mapping.values():
                item = (v.get("telegram") or {}) if isinstance(v, dict) else {}
                if item.get("message_id") == mid and item.get("content"):
                    saved = item["content"]
                    break
        except Exception:
            pass
    if saved and isinstance(saved.get("text"), str):
        return saved, "saved"
    raise RuntimeError(f"Current content of announcement {mid} is unavailable; leaving it unchanged")


def content_edit(env, mid, content):
    payload = {"chat_id": env["TELEGRAM_CHANNEL"], "message_id": int(mid)}
    if content.get("kind") == "media":
        method = "editMessageCaption"
        payload.update(caption=content["text"], caption_entities=content.get("entities") or [])
    else:
        method = "editMessageText"
        payload.update(text=content["text"], entities=content.get("entities") or [])
    try:
        return telegram(env, method, payload)
    except TelegramError as e:
        if "message is not modified" in e.description.lower():
            return None
        raise


def edit_own_message(env, mid, rendered):
    data = {"chat_id": env["TELEGRAM_CHANNEL"], "message_id": int(mid),
            "caption": rendered, "parse_mode": "HTML"}
    try:
        telegram(env, "editMessageCaption", data)
    except TelegramError as e:
        if "message is not modified" not in e.description.lower():
            raise


def github_headers():
    h = {"Accept": "application/vnd.github+json", "User-Agent": "AIAutomationPlaybook/1.0"}
    if gh_token():
        h["Authorization"] = "Bearer " + gh_token()
    return h


def github_read_text(name, allow_missing=False):
    h = github_headers()
    url = f"https://api.github.com/repos/{GH_REPO}/contents/{name}?ref=main"
    try:
        d = json.loads(get_bytes(url, h))
    except urllib.error.HTTPError as e:
        if e.code == 404 and allow_missing:
            return "", None
        raise
    if d.get("encoding") == "base64" and d.get("content"):
        text = base64.b64decode(d["content"]).decode("utf-8")
    else:
        h["Accept"] = "application/vnd.github.raw+json"
        text = get_bytes(url, h).decode("utf-8")
    return text, d.get("sha")


def github_update(name, transform, message, allow_missing=False):
    """Read, transform and write with SHA checks; reapply changes after conflicts."""
    if not gh_token():
        raise RuntimeError("GH_TOKEN is not set")
    last = None
    for attempt in range(5):
        try:
            current, sha = github_read_text(name, allow_missing=allow_missing)
            updated = transform(current)
            if updated == current:
                return updated
            payload = {
                "message": message,
                "branch": "main",
                "content": base64.b64encode(updated.encode("utf-8")).decode("ascii"),
            }
            if sha:
                payload["sha"] = sha
            req = urllib.request.Request(
                f"https://api.github.com/repos/{GH_REPO}/contents/{name}",
                data=json.dumps(payload).encode("utf-8"), method="PUT",
                headers={**github_headers(), "Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=25):
                return updated
        except urllib.error.HTTPError as e:
            last = e
            if e.code not in (409, 422, 429, 500, 502, 503, 504):
                break
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last = e
        if attempt < 4:
            time.sleep(min(attempt + 1, 4))
    code = f" HTTP {last.code}" if isinstance(last, urllib.error.HTTPError) else ""
    raise RuntimeError(f"Could not update {name} on GitHub ({type(last).__name__}{code})")


def review_index_entries(spec, state):
    entries = []
    base = {"name": spec["name"], "repo": spec["repo"]}
    ann = (state.get("announcement") or {}).get("telegram") or {}
    if ann.get("message_id"):
        entries.append({**base, "name": state["announcement"].get("name") or spec["name"],
                        "id": ann["message_id"], "type": "Announcement"})
    if state.get("tg_photo"):
        entries.append({**base, "id": state["tg_photo"]["id"], "type": "Review photo"})
    if state.get("tg_review"):
        entries.append({**base, "id": state["tg_review"]["id"], "type": "Review text"})
    return entries


def mirror_index(text):
    path = BASE / "CHANNEL_INDEX.md"
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def sync_index(spec, state):
    entries = review_index_entries(spec, state)
    return github_update(
        ci.INDEX,
        lambda text: ci.add_posts(text, entries, setup=(spec["name"], state["tg_review"]["id"])
                                  if spec.get("setup") else None),
        "Update channel index with published review [skip ci]")


def sync_tested(spec):
    key = key_for(spec["repo"])
    local = read_json(BASE / "tested_repos.json", [])

    def transform(current):
        remote = json.loads(current) if current else []
        items = {key_for(x.get("repo") or x.get("repo_url")): x
                 for x in remote if isinstance(x, dict)}
        for x in local:
            if isinstance(x, dict) and key_for(x.get("repo") or x.get("repo_url")) == key:
                items[key] = ci.tested_entry(x)
        return json.dumps(list(items.values()), indent=2, ensure_ascii=False) + "\n"
    return github_update("tested_repos.json", transform,
                         "Save tested repository history [skip ci]", allow_missing=True)


def organise_published(spec, state, env, save):
    """Finish cross-links and indexing; retries never repost published messages."""
    errors = []
    done = state.setdefault("organisation", {})

    def step(name, action):
        if done.get(name):
            return
        try:
            action()
            done[name] = True
        except Exception as e:
            errors.append(f"{name}: {type(e).__name__}: {e}")
        save()

    def photo():
        rendered = organised_caption(spec, state.get("announcement") or {}, state["tg_review"]["url"])
        edit_own_message(env, state["tg_photo"]["id"], rendered)
        state["rendered_caption"] = rendered

    def announcement():
        current_ann = state.get("announcement") or {}
        tg = current_ann.get("telegram") or {}
        if not tg.get("message_id"):
            return
        current, _ = announcement_content(current_ann)
        updated = ci.add_review_link(current, spec["repo"], state["tg_review"]["url"])
        if updated["text"] != current["text"]:
            content_edit(env, tg["message_id"], updated)

    def index():
        mirror_index(sync_index(spec, state))

    def tested():
        sync_tested(spec)

    step("photo_linked", photo)
    step("announcement_linked", announcement)
    step("index_synced", index)
    step("tested_synced", tested)
    return errors


def with_photo_link(text, photo_url):
    if photo_url in text and "📸 Test screenshot:" in text:
        return text
    parts = text.split("\n\n")
    if len(parts) > 1 and parts[1].startswith("🔗 "):
        parts[1] += "\n" + tg_link("📸 Test screenshot", photo_url)
        return "\n\n".join(parts)
    return text + "\n\n" + tg_link("📸 Test screenshot", photo_url)


def review_preview_url(existing_review):
    return existing_review.get("url") or tg_url("<review message_id>")


def publish_review(spec, dry_run=False, no_bluesky=False, poll=False):
    import post
    spec = dict(spec)
    for field in ("name", "repo", "photo"):
        if not isinstance(spec.get(field), str) or not spec[field].strip():
            raise ValueError(f"Review requires {field}")
    if not spec["repo"].startswith(("https://", "http://")):
        raise ValueError("repo must be an http(s) URL")
    previous = read_json(state_path(spec["repo"]), {})
    # Preserve idempotent reruns of reviews published before the organised format.
    legacy_published = bool(previous.get("tg_review") and not previous.get("organised"))
    if dry_run or not legacy_published:
        validate_setup(spec)
    if key_for(spec["repo"]).startswith("github.com/"):
        parts = urllib.parse.urlsplit(spec["repo"].strip())
        repo_parts = [x for x in parts.path.split("/") if x]
        repo_name = repo_parts[1]
        if repo_name.lower().endswith(".git"):
            repo_name = repo_name[:-4]
        spec["repo"] = f"https://github.com/{repo_parts[0]}/{repo_name}"
    author_tags.validate(spec)
    env = post.load_env()
    image = prepare_image(spec["photo"])
    path = state_path(spec["repo"])

    if dry_run:
        return _publish(spec, env, image, path, read_json(path, {}), True, no_bluesky, poll)

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(STATE_DIR / ".lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = read_json(path, {})
        return _publish(spec, env, image, path, state, False, no_bluesky, poll)


def _publish(spec, env, image, path, state, dry_run, no_bluesky, poll):
    key = key_for(spec["repo"])
    if state and state.get("repo_key") != key:
        raise RuntimeError("Review state does not match this repository")
    if not state and already_published(spec["repo"]):
        print(f"SKIP_DUPLICATE: {spec['repo']} is already recorded in tested_repos.json")
        return read_json(path, {})

    announcement = state["announcement"] if "announcement" in state else find_announcement(spec["repo"])
    chat = env["TELEGRAM_CHANNEL"]
    reactions = False
    try:
        info = telegram(env, "getChat", {"chat_id": chat})
        reactions = bool(info.get("available_reactions"))
    except Exception as e:
        warn(f"Could not check channel reactions ({type(e).__name__})")

    organised = not state or bool(state.get("organised"))
    placeholder_photo = (state.get("tg_photo") or {}).get("url") or tg_url(999999)
    placeholder_review = (state.get("tg_review") or {}).get("url") or tg_url(999999)
    if organised:
        saved_photo = (state.get("tg_photo") or {}).get("url")
        text = state.get("rendered_review") or render(spec, announcement, reactions, saved_photo)
    else:
        text = state.get("rendered_review") or render(spec, announcement, reactions)
    if not state.get("tg_review"):
        text = with_repo_link(text, spec["repo"].strip())
        if state:
            state = dict(state)
            state["rendered_review"] = text
    if organised:
        caption = organised_caption(spec, announcement)
        check_caption = organised_caption(spec, announcement, placeholder_review)
        if length(check_caption) > 1024:
            raise ValueError("Telegram photo caption exceeds 1024 characters after adding links")
        check_text = text if saved_photo else render(spec, announcement, reactions, placeholder_photo)
        if state.get("rendered_review") and not saved_photo:
            check_text = with_photo_link(text, placeholder_photo)
        if length(check_text) > 4096:
            raise ValueError(f"Telegram review is too long ({length(check_text)}/4096)")
    else:
        caption = "📸 " + esc(spec.get("caption") or f"{spec['name']} during our hands-on test.")
        linked_caption = with_repo_link(caption, spec["repo"].strip())
        if length(linked_caption) <= 1024:
            caption = linked_caption
    if length(text) > 4096:
        raise ValueError(f"Telegram review is too long ({length(text)}/4096)")
    if length(caption) > 1024:
        raise ValueError("Telegram photo caption exceeds 1024 characters")

    tg = announcement.get("telegram") or {}
    original = tg.get("message_id")
    photo_payload = {"chat_id": chat, "caption": caption, "parse_mode": "HTML"}
    if original:
        photo_payload["reply_parameters"] = reply(original)

    do_bluesky = not no_bluesky
    if do_bluesky and not (env.get("BLUESKY_HANDLE") and env.get("BLUESKY_APP_PASSWORD")):
        warn("Bluesky credentials are missing; Bluesky will be skipped")
        do_bluesky = False

    parent = None
    if do_bluesky and not state.get("bs_review"):
        parent = verify_bluesky_parent(announcement.get("bluesky"))

    existing_review = state.get("tg_review") or {}
    expected_url = existing_review.get("url") or f"https://t.me/{CHANNEL_USER}/999999"
    authors = state.get("authors")
    need_authors = organised and (
        not authors or
        (do_bluesky and "bs_review" not in state and not authors.get("bluesky_checked")))
    if need_authors:
        try:
            found_authors = author_tags.find_authors(spec, bluesky_needed=do_bluesky and "bs_review" not in state)
        except Exception as e:
            warn(f"Author lookup failed ({type(e).__name__}); publishing without author tags")
            found_authors = {"bluesky": None, "x": None, "x_source": None}
        if authors:
            found_authors["x"] = authors.get("x") or found_authors.get("x")
            found_authors["x_source"] = authors.get("x_source") or found_authors.get("x_source")
        authors = dict(found_authors)
        authors["bluesky_checked"] = bool(do_bluesky)
    authors = dict(authors or {})
    if organised and spec.get("author_x"):
        authors["x"] = spec["author_x"]
        authors["x_source"] = "review JSON"
    author = authors.get("bluesky")
    preview_bs = (author_tags.tagged_text(spec, expected_url, author) if author
                  else bluesky_text(spec, expected_url)) if do_bluesky else ""
    x_path = author_tags.test_dir(spec) / "x-post.txt"

    poll_data = {
        "chat_id": chat,
        "question": f"Would you try {spec['name']}?"[:300],
        "options": [{"text": "👍 Yes"}, {"text": "🤔 Maybe"}, {"text": "👎 No"}],
        "is_anonymous": True,
    }

    if dry_run:
        photo_id = (state.get("tg_photo") or {}).get("id") or "<photo message_id>"
        review_reply = original or photo_id
        review_payload = {
            "chat_id": chat, "text": text, "parse_mode": "HTML",
            "link_preview_options": {"is_disabled": True},
            "reply_parameters": {"message_id": review_reply, "allow_sending_without_reply": False},
        }
        bsky = {"text": preview_bs, "image": spec["photo"]}
        if parent:
            bsky["reply"] = {"root": parent.get("root") or parent, "parent": {"uri": parent["uri"], "cid": parent["cid"]}}
        out = {
            "dry_run": True,
            "announcement_source": announcement.get("source"),
            "telegram_photo": photo_payload,
            "telegram_review": review_payload,
            "bluesky": bsky if do_bluesky else None,
        }
        if organised:
            preview_facets = author_tags.facets(preview_bs, author) if do_bluesky else []
            out["authors"] = authors
            if do_bluesky:
                out["bluesky"]["mentions"] = [
                    f for f in preview_facets
                    if any(x.get("$type") == "app.bsky.richtext.facet#mention" for x in f["features"])]
            out["x_post"] = {
                "path": str(x_path),
                "text": author_tags.x_text(spec, review_preview_url(existing_review), authors.get("x")),
            }
        if organised:
            review_preview = tg_url(existing_review["id"]) if existing_review.get("id") else tg_url("<review message_id>")
            photo_preview = tg_url(photo_id)
            review_payload["text"] = with_photo_link(text, photo_preview)
            out["after_publish"] = {
                "photo_caption": organised_caption(spec, announcement, review_preview),
                "review_text": review_payload["text"],
                "announcement_edit": {
                    "message_id": original,
                    "add_line": "🧪 Hands-on review: " + review_preview,
                } if original else None,
                "index": ci.INDEX,
            }
        if poll:
            out["poll"] = {**poll_data, "reply_parameters": {"message_id": original or photo_id}}
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return out

    if not state:
        state.update({"repo_key": key, "announcement": announcement, "rendered_review": text,
                              "rendered_caption": caption, "organised": True, "created_at": now()})
    if state.get("organised") and authors:
        state["authors"] = authors

    def save():
        write_json(path, state)

    def once(field, action):
        if field in state:
            return state[field]
        pending = state.setdefault("pending", {})
        if field in pending:
            raise RuntimeError(
                f"Previous {field} delivery is uncertain. Check the channel and {path} before retrying.")
        pending[field] = now()
        save()
        try:
            result = action()
        except TelegramError as e:
            # An explicit 4xx rejection means Telegram did not publish the message.
            if isinstance(e.code, int) and 400 <= e.code < 500:
                pending.pop(field, None)
                save()
            raise
        state[field] = result
        pending.pop(field, None)
        save()
        return result

    def tg_result(m):
        mid = m["message_id"]
        result = {"id": mid, "url": f"https://t.me/{CHANNEL_USER}/{mid}"}
        replied = m.get("reply_to_message") or {}
        if replied.get("message_id"):
            result["reply_to"] = replied["message_id"]
        return result

    def missing_reply(e):
        return e.code == 400 and "replied" in e.description.lower() and "not found" in e.description.lower()

    def send_photo():
        try:
            return tg_result(telegram(env, "sendPhoto", photo_payload, photo=image))
        except TelegramError as e:
            if original and missing_reply(e):
                warn("Original Telegram announcement was deleted; starting a new thread with the screenshot")
                photo_payload.pop("reply_parameters", None)
                state["announcement"] = {k: v for k, v in announcement.items() if k != "telegram"}
                state["rendered_review"] = render(spec, state["announcement"], reactions)
                if state.get("organised"):
                    state["rendered_caption"] = organised_caption(spec, state["announcement"])
                    photo_payload["caption"] = state["rendered_caption"]
                save()
                return tg_result(telegram(env, "sendPhoto", photo_payload, photo=image))
            raise

    once("tg_photo", send_photo)
    current = state["announcement"]
    current_original = (current.get("telegram") or {}).get("message_id")

    def send_review():
        if state.get("organised"):
            state["rendered_review"] = with_photo_link(state["rendered_review"], state["tg_photo"]["url"])
            save()
        payload = {
            "chat_id": chat,
            "text": state["rendered_review"],
            "parse_mode": "HTML",
            "link_preview_options": {"is_disabled": True},
            "reply_parameters": reply(current_original or state["tg_photo"]["id"]),
        }
        try:
            return tg_result(telegram(env, "sendMessage", payload))
        except TelegramError as e:
            if current_original and missing_reply(e):
                payload["reply_parameters"] = reply(state["tg_photo"]["id"])
                state["announcement"] = {k: v for k, v in current.items() if k != "telegram"}
                state["rendered_review"] = render(spec, state["announcement"], reactions,
                                                  state["tg_photo"]["url"] if state.get("organised") else None)
                payload["text"] = state["rendered_review"]
                save()
                return tg_result(telegram(env, "sendMessage", payload))
            raise

    once("tg_review", send_review)
    record_tested(spec, state)

    errors = []
    if do_bluesky and "bs_review" not in state:
        try:
            bs_text = (author_tags.tagged_text(spec, state["tg_review"]["url"], author) if author
                       else bluesky_text(spec, state["tg_review"]["url"]))
            if "bs_review" in state.get("pending", {}):
                raise RuntimeError(f"Previous Bluesky delivery is uncertain. Check {path}.")
            state.setdefault("pending", {})["bs_review"] = now()
            save()
            try:
                extra = {"facets": author_tags.facets(bs_text, author)} if author else {}
                result = bluesky.create_post(
                    env["BLUESKY_HANDLE"], env["BLUESKY_APP_PASSWORD"], bs_text,
                    reply=parent, image=image,
                    alt=spec.get("alt") or spec.get("caption") or f"Screenshot of {spec['name']} during our hands-on test.",
                    **extra)
            except Exception:
                # Keep the pending marker: the post may have been accepted before the error.
                raise
            state["bs_review"] = result
            state["pending"].pop("bs_review", None)
            save()
            record_tested(spec, state)
        except Exception as e:
            msg = str(e)
            password = env.get("BLUESKY_APP_PASSWORD")
            if password:
                msg = msg.replace(password, "***")
            errors.append(f"Bluesky: {type(e).__name__}: {msg}")

    if poll and "tg_poll" not in state:
        try:
            target = (state["announcement"].get("telegram") or {}).get("message_id") or state["tg_photo"]["id"]
            once("tg_poll", lambda: tg_result(telegram(env, "sendPoll", {**poll_data, "reply_parameters": reply(target)})))
        except Exception as e:
            errors.append(f"Poll: {type(e).__name__}: {e}")

    if not state.get("context_synced"):
        state["context_synced"] = sync_review(spec, state)
        save()

    if state.get("organised"):
        try:
            current_x = authors.get("x") or ""
            if not state.get("x_post") or state.get("x_author", "") != current_x:
                x_path.parent.mkdir(parents=True, exist_ok=True)
                x_path.write_text(author_tags.x_text(spec, state["tg_review"]["url"], current_x or None) + "\n",
                                  encoding="utf-8")
                state["x_post"] = str(x_path)
                state["x_author"] = current_x
                save()
        except Exception as e:
            errors.append(f"X text: {type(e).__name__}: {e}")
        errors.extend(organise_published(spec, state, env, save))

    print(json.dumps({k: state[k] for k in ("tg_photo", "tg_review", "bs_review", "tg_poll") if k in state},
                     indent=2, ensure_ascii=False))
    if errors:
        raise RuntimeError("Telegram review published; additional publishing failed: " + " | ".join(errors))
    return state


def cli(argv):
    import argparse
    p = argparse.ArgumentParser(prog="post.py --review", description=__doc__)
    p.add_argument("message_file")
    p.add_argument("source_url", nargs="?", default="")
    p.add_argument("--review", action="store_true")
    p.add_argument("--name", default="")
    p.add_argument("--photo", default="")
    p.add_argument("--caption", default="")
    p.add_argument("--bluesky-text", default="")
    p.add_argument("--no-bluesky", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--poll", action="store_true", help="Also publish a threaded reader poll")
    a = p.parse_args(argv)
    f = Path(a.message_file)
    if f.suffix.lower() == ".json":
        spec = json.loads(f.read_text(encoding="utf-8"))
    else:
        repo = a.source_url
        spec = {"repo": repo, "name": repo.rstrip("/").split("/")[-1], "body_html": f.read_text(encoding="utf-8")}
    for arg, field in ((a.name, "name"), (a.photo, "photo"), (a.caption, "caption"), (a.bluesky_text, "bluesky_text")):
        if arg:
            spec[field] = arg
    if a.source_url:
        spec["repo"] = a.source_url
    spec["_input_file"] = str(f.resolve())
    return publish_review(spec, dry_run=a.dry_run, no_bluesky=a.no_bluesky, poll=a.poll)
