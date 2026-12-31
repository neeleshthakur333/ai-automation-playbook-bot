#!/usr/bin/env python3
"""Shared channel index, duplicate history and Telegram entity helpers."""
import argparse
import html
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
from html.parser import HTMLParser
from pathlib import Path

INDEX = "docs/CHANNEL_INDEX.md"
CHANNEL = "https://t.me/AIAutomationPlaybook"
HEADER = "| ID | Type | Tool | Linked IDs |\n|---|---|---|---|\n"


def u16(s):
    return len(s.encode("utf-16-le")) // 2


def key_for(url):
    url = str(url or "").strip()
    if not url:
        return ""
    if "://" not in url:
        url = "https://" + url
    p = urllib.parse.urlsplit(url)
    host = p.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    parts = [x for x in p.path.split("/") if x]
    if host == "github.com" and len(parts) >= 2:
        repo = parts[1]
        if repo.lower().endswith(".git"):
            repo = repo[:-4]
        return f"github.com/{parts[0]}/{repo}".lower()
    return host + p.path.rstrip("/")


def history_keys(name, data):
    """Extract repository keys from any of the publisher history files."""
    found = set()

    def add(value):
        if isinstance(value, str) and value.strip():
            found.add(key_for(value))

    if name == "posted_urls.json":
        if not isinstance(data, list):
            raise RuntimeError("posted_urls.json must be a JSON list")
        for x in data:
            add(x)
    elif name in ("post_messages.json", "published_reviews.json"):
        if not isinstance(data, dict):
            raise RuntimeError(f"{name} must be a JSON object")
        for k, v in data.items():
            add(k)
            if isinstance(v, dict):
                add(v.get("repo_url") or v.get("repo"))
    elif name == "tested_repos.json":
        if isinstance(data, dict):
            data = data.get("repos", list(data.values()))
        if not isinstance(data, list):
            raise RuntimeError("tested_repos.json must be a JSON list")
        for x in data:
            if isinstance(x, str):
                add(x)
            elif isinstance(x, dict):
                posts = x.get("posts") or {}
                if x.get("published") or (isinstance(posts, dict) and (
                        posts.get("telegram_review") or posts.get("telegram_photo"))):
                    add(x.get("repo") or x.get("repo_url"))
    else:
        raise ValueError(name)
    found.discard("")
    return found


ROW = re.compile(r"^\| \[(\d+)\]\(https://t\.me/AIAutomationPlaybook/\d+\) \| (.*?) \| (.*?) \| (.*?) \|\s*$")


def parse_rows(text):
    rows = {}
    for line in text.splitlines():
        m = ROW.match(line)
        if m:
            mid = int(m.group(1))
            rows[mid] = {
                "type": m.group(2),
                "tool": m.group(3),
                "links": [int(x) for x in re.findall(r"https://t\.me/AIAutomationPlaybook/(\d+)", m.group(4))],
            }
    return rows


def row_key(row):
    m = re.search(r"\]\((https?://[^\s)]+)\)", row.get("tool", ""))
    return key_for(m.group(1)) if m else ""


def index_keys(text):
    return {k for r in parse_rows(text).values()
            if r["type"] in ("Announcement", "Review photo", "Review text")
            for k in [row_key(r)] if k}


def post_link(mid):
    return f"[{mid}]({CHANNEL}/{mid})"


def md_name(name):
    name = re.sub(r"\s+", " ", str(name)).strip()
    return name.replace("\\", "\\\\").replace("|", "&#124;").replace("[", "\\[").replace("]", "\\]")


def safe_url(url):
    return str(url).strip().replace(" ", "%20").replace("(", "%28").replace(")", "%29").replace("|", "%7C")


def render_row(mid, row):
    links = ", ".join(post_link(x) for x in sorted(set(row["links"])) if x != mid) or "—"
    return f"| {post_link(mid)} | {row['type']} | {row['tool']} | {links} |"


def write_rows(text, rows):
    """Rewrite the main table while retaining unrelated text."""
    if not text.strip():
        text = ("# AI Automation Playbook channel index\n\n"
                f"Posts in [@AIAutomationPlaybook]({CHANNEL}). Start with a tool's announcement, "
                "then read its review for the setup steps and test results.\n\n" + HEADER)
    lines = text.splitlines()
    positions = [i for i, line in enumerate(lines) if ROW.match(line)]
    old = parse_rows(text)
    if old == rows and positions:
        return text
    result = []
    if positions:
        first = positions[0]
        existing_order = list(old)
        order = existing_order + [mid for mid in rows if mid not in old]
        for i, line in enumerate(lines):
            if i == first:
                for mid in order:
                    row = rows[mid]
                    if mid in old and old[mid] == row:
                        original = next(lines[j] for j in positions if int(ROW.match(lines[j]).group(1)) == mid)
                        result.append(original)
                    else:
                        result.append(render_row(mid, row))
            elif i not in positions:
                result.append(line)
    else:
        result = lines
        sep = next((i for i in range(len(lines) - 1)
                    if lines[i].startswith("| ID |") and lines[i + 1].startswith("|---")), None)
        if sep is not None:
            result[sep + 2:sep + 2] = [render_row(mid, rows[mid]) for mid in rows]
        else:
            result.extend([""] + HEADER.strip().splitlines())
            result.extend(render_row(mid, rows[mid]) for mid in rows)
    out = "\n".join(result).rstrip() + "\n"
    if rows:
        out = re.sub(r"^Posts 1[–-]\d+ in ", f"Posts 1–{max(rows)} in ", out, flags=re.M)
    return out


def add_setup(text, name, review_id):
    if re.search(r"setup steps are in review \[" + str(review_id) + r"\]\(", text):
        return text
    line = f"- {md_name(name)}: setup steps are in review {post_link(review_id)}."
    lines = text.rstrip().splitlines()
    try:
        start = lines.index("## Setup steps in reviews")
    except ValueError:
        return text.rstrip() + "\n\n## Setup steps in reviews\n\n" + line + "\n"
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
    bullets = [i for i in range(start + 1, end) if lines[i].startswith("- ")]
    pos = bullets[-1] + 1 if bullets else end
    if bullets:
        lines.insert(pos, line)
    else:
        lines[pos:pos] = ["", line, ""]
    return "\n".join(lines).rstrip() + "\n"


def add_posts(text, entries, setup=None):
    """Idempotently add posts and connect every post belonging to this group."""
    rows = parse_rows(text)
    group = []
    for e in entries:
        if not e or not e.get("id"):
            continue
        mid = int(e["id"])
        group.append(mid)
        if mid in rows:
            existing = row_key(rows[mid])
            if existing and existing != key_for(e["repo"]):
                raise RuntimeError(f"Channel index message {mid} belongs to another repository")
        else:
            rows[mid] = {
                "type": e["type"],
                "tool": f"[{md_name(e['name'])}]({safe_url(e['repo'])})",
                "links": [],
            }
    for mid in group:
        rows[mid]["links"] = sorted((set(rows[mid]["links"]) | set(group)) - {mid})
    out = write_rows(text, rows)
    if setup:
        out = add_setup(out, setup[0], int(setup[1]))
    return out


def announcement_entries(repo, name, mid):
    return [{"id": int(mid), "type": "Announcement", "name": name, "repo": repo}]


def merge_indexes(base, ours, theirs):
    b, o, t = parse_rows(base), parse_rows(ours), parse_rows(theirs)
    merged = {k: dict(v, links=list(v["links"])) for k, v in t.items()}
    for mid, row in o.items():
        if mid not in merged:
            if mid not in b:
                merged[mid] = row
            continue
        if row_key(merged[mid]) and row_key(row) and row_key(merged[mid]) != row_key(row):
            raise RuntimeError(f"Conflicting channel index entries for message {mid}")
        merged[mid]["links"] = sorted(set(merged[mid]["links"]) | set(row["links"]))
        if mid in b and row["type"] != b[mid]["type"]:
            merged[mid]["type"] = row["type"]
        if mid in b and row["tool"] != b[mid]["tool"]:
            merged[mid]["tool"] = row["tool"]
    out = write_rows(theirs or ours, merged)
    base_lines = set(base.splitlines())
    for line in ours.splitlines():
        if line in base_lines:
            continue
        m = re.match(r"- (.*): setup steps are in review \[(\d+)\]\(", line)
        if m:
            out = add_setup(out, m.group(1), int(m.group(2)))
    return out


class EntityParser(HTMLParser):
    """Convert Telegram HTML or public Telegram preview HTML into text and entities."""
    TAGS = {
        "b": "bold", "strong": "bold", "i": "italic", "em": "italic",
        "u": "underline", "ins": "underline", "s": "strikethrough",
        "strike": "strikethrough", "del": "strikethrough", "code": "code",
        "pre": "pre", "blockquote": "blockquote", "tg-spoiler": "spoiler",
    }
    VOID = {"br", "img", "hr", "input", "meta", "link"}

    def __init__(self, public=False, message_id=None):
        super().__init__(convert_charrefs=True)
        self.public = public
        self.message_id = message_id
        self.text = ""
        self.entities = []
        self.stack = []
        self.div_depth = 0
        self.message_depth = None
        self.text_depth = None
        self.found = not public
        self.kind = "text"
        self.finished = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        classes = (a.get("class") or "").split()
        if self.public:
            if tag == "div":
                self.div_depth += 1
                post = a.get("data-post") or ""
                if post.lower() == f"AIAutomationPlaybook/{self.message_id}".lower():
                    self.message_depth = self.div_depth
                if (self.message_depth is not None and not self.found
                        and "tgme_widget_message_text" in classes
                        and not getattr(self, "in_reply", 0)):
                    self.found = True
                    self.text_depth = self.div_depth
                    self.div_text_start = True
                    return
            if self.message_depth is not None:
                if tag == "a" and "tgme_widget_message_reply" in classes:
                    self.in_reply = 1
                if any(c in classes for c in (
                        "tgme_widget_message_photo_wrap", "tgme_widget_message_video_player",
                        "tgme_widget_message_document", "tgme_widget_message_voice",
                        "tgme_widget_message_animation")):
                    if self.text_depth is None or not self.finished:
                        self.kind = "media"
            if self.text_depth is None or self.finished:
                return
        if tag == "br":
            self.text += "\n"
            return
        if tag in self.VOID:
            return
        parent_emoji = any(x[0] == "emoji" for x in self.stack)
        ent = None
        kind = tag
        if self.public and tag == "i" and "emoji" in classes:
            kind = "emoji"
        elif parent_emoji:
            pass
        elif tag == "a":
            href = a.get("href") or ""
            if href.startswith(("https://", "http://", "tg://", "mailto:")):
                ent = {"type": "text_link", "url": href}
        elif tag == "tg-emoji" or (tag == "i" and a.get("data-emoji-id")):
            eid = a.get("emoji-id") or a.get("data-emoji-id")
            if eid:
                ent = {"type": "custom_emoji", "custom_emoji_id": eid}
        elif tag == "span" and "tg-spoiler" in classes or "tgme_widget_message_spoiler" in classes:
            ent = {"type": "spoiler"}
        elif tag in self.TAGS:
            ent = {"type": self.TAGS[tag]}
            if tag == "blockquote" and ("expandable" in a or "expandable" in classes
                                        or "collapsed" in classes):
                ent["type"] = "expandable_blockquote"
            if self.public and tag == "blockquote":
                if "tgme_widget_message_blockquote_collapsed" in classes:
                    ent["type"] = "expandable_blockquote"
        if ent is not None:
            ent["offset"] = u16(self.text)
        self.stack.append((kind, tag, ent))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in self.VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if self.public:
            active = self.text_depth is not None and not self.finished
            if tag == "a":
                self.in_reply = 0
            if tag == "div":
                if self.text_depth == self.div_depth and not self.finished:
                    self.finished = True
                if self.message_depth == self.div_depth:
                    self.message_depth = None
                self.div_depth -= 1
                return
            if not active:
                return
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][1] == tag:
                _, _, ent = self.stack.pop(i)
                if ent is not None:
                    ent["length"] = u16(self.text) - ent["offset"]
                    if ent["length"] > 0:
                        self.entities.append(ent)
                break

    def handle_data(self, data):
        if self.public and (self.text_depth is None or self.finished):
            return
        self.text += data

    def result(self):
        text = self.text
        ents = sorted(self.entities, key=lambda e: (e["offset"], -e["length"]))
        if not self.public:
            # Telegram strips leading and trailing whitespace from sent messages.
            stripped_left = len(text) - len(text.lstrip())
            if stripped_left or text != text.rstrip():
                shift = u16(text[:stripped_left])
                text = text.strip()
                end = u16(text)
                cleaned = []
                for e in ents:
                    start = max(0, e["offset"] - shift)
                    stop = min(end, e["offset"] + e["length"] - shift)
                    if stop > start:
                        cleaned.append(dict(e, offset=start, length=stop - start))
                ents = cleaned
        else:
            # Public pages render automatically detected hashtags as ordinary anchors.
            code = [e for e in ents if e["type"] in ("code", "pre")]
            for m in re.finditer(r"(?<![\w#])#[\w]+", text):
                start, length = u16(text[:m.start()]), u16(m.group())
                if any(e["offset"] < start + length and start < e["offset"] + e["length"]
                       for e in code + [x for x in ents if x["type"] == "text_link"]):
                    continue
                ents.append({"type": "hashtag", "offset": start, "length": length})
            ents.sort(key=lambda e: (e["offset"], -e["length"]))
        return {"text": text, "entities": ents, "kind": self.kind}


def from_html(text):
    p = EntityParser()
    p.feed(text)
    p.close()
    return p.result()


def slice16(text, start, end=None):
    raw = text.encode("utf-16-le")
    return (raw[start * 2:] if end is None else raw[start * 2:end * 2]).decode("utf-16-le")


def segment_matches_repo(content, repo):
    text = content["text"]
    key = key_for(repo)
    entities = list(content.get("entities") or [])

    def dedicated(e):
        before = slice16(text, 0, e["offset"]).rsplit("\n", 1)[-1]
        return before.strip() in ("🔗",)

    entities.sort(key=lambda e: not dedicated(e))
    for e in entities:
        start, end = e["offset"], e["offset"] + e["length"]
        if e["type"] == "text_link" and key_for(e.get("url")) == key:
            return start, end
        if e["type"] == "url" and key_for(slice16(text, start, end)) == key:
            return start, end
    return None


def add_review_link(content, repo, review_url, include_repo=True):
    """Insert the review link, shifting existing UTF-16 entities without losing them."""
    text = content["text"]
    entities = [dict(e) for e in content.get("entities") or []]
    for e in entities:
        if e["type"] == "text_link" and e.get("url") == review_url:
            return {"text": text, "entities": entities, "kind": content.get("kind", "text")}

    match = segment_matches_repo(content, repo)
    addition = ""
    link_parts = []

    if match:
        end = match[1]
        tail = slice16(text, end)
        nl = tail.find("\n")
        pos = len(text.encode("utf-16-le")) // 2 if nl < 0 else end + u16(tail[:nl])
    else:
        # Put links before the comment prompt or the final hashtags.
        m = re.search(r"\n\n(?:💬 |(?:#[\w]+\s*)+$)", text)
        pos = u16(text[:m.start()]) if m else u16(text)

    offset_prefix = "\n\n"
    suffix = ""
    if match:
        following = slice16(text, pos)
        if following.startswith("\n") and not following.startswith("\n\n"):
            # GitHub link is in a group of single-line links.
            offset_prefix = "\n"
    elif text and pos == u16(text) and not text:
        offset_prefix = ""

    if not text:
        offset_prefix = ""

    if not match and include_repo and repo:
        label = repo.removeprefix("https://")
        addition += offset_prefix + "🔗 "
        link_parts.append((u16(addition), u16(label), repo))
        addition += label

    addition += offset_prefix + "🧪 Hands-on review: "
    link_parts.append((u16(addition), u16(review_url), review_url))
    addition += review_url + suffix

    delta = u16(addition)
    shifted = []
    for e in entities:
        start, stop = e["offset"], e["offset"] + e["length"]
        if start >= pos:
            e["offset"] = start + delta
        elif stop > pos:
            # Do not stretch existing formatting over the newly inserted paragraph.
            e["length"] = pos - start
            remainder = dict(e, offset=pos + delta, length=stop - pos)
            shifted.append(remainder)
        if e["length"] > 0:
            shifted.append(e)
    for start, length, url in link_parts:
        shifted.append({"type": "text_link", "offset": pos + start, "length": length, "url": url})
    shifted.sort(key=lambda e: (e["offset"], -e["length"]))
    new = slice16(text, 0, pos) + addition + slice16(text, pos)
    kind = content.get("kind", "text")
    limit = 1024 if kind == "media" else 4096
    if u16(new) > limit:
        raise ValueError(f"Original announcement would exceed Telegram's {limit}-character limit")
    return {"text": new, "entities": shifted, "kind": kind}


def tested_entry(item):
    """Public subset of the local test log, used by Actions to prevent duplicates."""
    out = {k: item[k] for k in ("name", "repo", "tested", "published", "status", "date") if k in item}
    if isinstance(item.get("posts"), dict):
        out["posts"] = {k: v for k, v in item["posts"].items()
                        if k in ("telegram_photo", "telegram_review", "bluesky")}
    return out


MISSING = object()


def three_way(base, ours, theirs):
    if ours == base:
        return theirs
    if theirs == base or ours == theirs:
        return ours
    if (isinstance(ours, dict) or ours is MISSING) and isinstance(theirs, dict):
        if ours is MISSING:
            return theirs
        b = base if isinstance(base, dict) else {}
        result = dict(theirs)
        for k in set(b) | set(ours):
            value = three_way(b.get(k, MISSING), ours.get(k, MISSING), theirs.get(k, MISSING))
            if value is MISSING:
                result.pop(k, None)
            else:
                result[k] = value
        return result
    if isinstance(ours, list) and isinstance(theirs, list):
        result = [x for x in theirs if not (isinstance(base, list) and x in base and x not in ours)]
        for x in ours:
            if x not in result and not (isinstance(base, list) and x in base):
                result.append(x)
        return result
    return ours


def tested_dict(items):
    return {key_for(x.get("repo") or x.get("repo_url")): x
            for x in items or [] if isinstance(x, dict)}


def merge_content(name, base, ours, theirs):
    if ours == base:
        return theirs
    if theirs == base or ours == theirs:
        return ours
    if name == INDEX:
        return merge_indexes(base, ours, theirs)
    if name.endswith(".json"):
        try:
            b = json.loads(base) if base else MISSING
            o = json.loads(ours) if ours else MISSING
            t = json.loads(theirs) if theirs else MISSING
        except ValueError:
            return ours
        if name == "tested_repos.json":
            merged = three_way(tested_dict([] if b is MISSING else b),
                               tested_dict([] if o is MISSING else o),
                               tested_dict([] if t is MISSING else t))
            return json.dumps(list(merged.values()), indent=2, ensure_ascii=False) + "\n"
        if name in ("posted_urls.json", "post_messages.json", "published_reviews.json", "posted_slots.json"):
            merged = three_way(b, o, t)
            return json.dumps(merged, indent=2, ensure_ascii=False) + "\n"
        if name == "discovery/topic_queue.json":
            return ours
    raise RuntimeError(f"Cannot merge concurrent changes to {name}")


def git(*args, check=True):
    p = subprocess.run(["git", *args], text=True, capture_output=True)
    if check and p.returncode:
        raise RuntimeError(f"git {args[0]} failed: {p.stderr.strip()}")
    return p


def blob(ref, name):
    p = git("show", f"{ref}:{name}", check=False)
    return p.stdout if p.returncode == 0 else ""


def repair_index(root=Path(".")):
    """Restore missing index rows from saved publication history."""
    path = root / INDEX
    text = path.read_text(encoding="utf-8") if path.exists() else ""

    def load(name):
        p = root / name
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}

    announcements = load("post_messages.json")
    reviews = load("published_reviews.json")
    entries = []
    by_key = {}
    for k, v in announcements.items():
        tg = v.get("telegram") or {}
        if tg.get("message_id"):
            repo = v.get("repo_url") or "https://" + k
            e = {"id": int(tg["message_id"]), "type": "Announcement",
                 "name": v.get("name") or repo, "repo": repo}
            by_key.setdefault(key_for(k), []).append(e)
            entries.append(e)
    for k, v in reviews.items():
        repo = v.get("repo_url") or "https://" + k
        for field, kind in (("telegram_photo", "Review photo"), ("telegram_review", "Review text")):
            msg = v.get(field) or {}
            if msg.get("message_id"):
                e = {"id": int(msg["message_id"]), "type": kind,
                     "name": v.get("name") or repo, "repo": repo}
                by_key.setdefault(key_for(k), []).append(e)
    for k, group in by_key.items():
        rows = parse_rows(text)
        missing = [e for e in group if e["id"] not in rows]
        if not missing:
            continue
        # Keep an existing tool name when adding related posts.
        existing = next((rows[e["id"]] for e in group if e["id"] in rows), None)
        text = add_posts(text, group)
        review = reviews.get(k) or next((v for rk, v in reviews.items() if key_for(rk) == k), {})
        if review and "⚙️ Setup\n" in (review.get("text") or ""):
            rid = (review.get("telegram_review") or {}).get("message_id")
            if rid:
                text = add_setup(text, review.get("name") or k.split("/")[-1], rid)
    if text:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return text


def persist(branch="main"):
    files = ["posted_urls.json", "posted_slots.json", "post_messages.json",
             "discovery/topic_queue.json", INDEX, "tested_repos.json"]
    try:
        repair_index()
    except Exception as e:
        print(f"::warning::Could not repair channel index ({type(e).__name__}: {e})", file=sys.stderr)
    for f in files:
        if Path(f).exists():
            git("add", "--", f)
    if git("diff", "--cached", "--quiet", check=False).returncode == 0:
        print("post history unchanged")
        return 0
    git("commit", "-m", "Update posted_urls.json [skip ci]")
    local = git("rev-parse", "HEAD").stdout.strip()
    base = git("rev-parse", "HEAD^").stdout.strip()
    changed = git("diff", "--name-only", base, local).stdout.splitlines()
    for attempt in range(1, 6):
        try:
            git("fetch", "origin", branch)
            remote = git("rev-parse", "FETCH_HEAD").stdout.strip()
            merged = {f: merge_content(f, blob(base, f), blob(local, f), blob(remote, f))
                      for f in changed}
            git("reset", "--hard", remote)
            for f, content in merged.items():
                Path(f).parent.mkdir(parents=True, exist_ok=True)
                Path(f).write_text(content, encoding="utf-8")
                git("add", "--", f)
            try:
                repair_index()
                if Path(INDEX).exists():
                    git("add", "--", INDEX)
            except Exception as e:
                print(f"::warning::Could not repair channel index ({type(e).__name__}: {e})", file=sys.stderr)
            if git("diff", "--cached", "--quiet", check=False).returncode == 0:
                return 0
            git("commit", "-m", "Update posted_urls.json [skip ci]")
            git("push", "origin", f"HEAD:refs/heads/{branch}")
            return 0
        except RuntimeError as e:
            print(f"Saving history failed (attempt {attempt} of 5): {e}", file=sys.stderr)
            if attempt < 5:
                time.sleep(attempt * 3)
    return 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--persist", action="store_true", required=True)
    parser.add_argument("--branch", default="main")
    args = parser.parse_args()
    sys.exit(persist(args.branch or "main"))
