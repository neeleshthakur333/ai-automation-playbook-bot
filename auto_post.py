#!/usr/bin/env python3
"""
Standalone auto-poster for @AIAutomationPlaybook on GitHub Actions.
Fetches AI automation repos from GitHub API, deduplicates via posted_urls.json,
and posts plain-English updates via Telegram Bot API, with optional Bluesky cross-posting.

Usage:
  python3 auto_post.py            # publish one post
  python3 auto_post.py --dry-run  # preview only; no posts and no history changes
"""
import argparse
import datetime
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import bluesky
import channel_index as ci

LAST_TELEGRAM = {}

sys.path.insert(0, str(Path(__file__).resolve().parent / "scripts"))
import claim_check  # Stage 5 quality gate (content-research-and-sourcing)

HIST_FILE = Path("posted_urls.json")

SEARCHES = [
    ("ai agent automation OR workflow stars:>300", "updated"),
    ("topic:ai-agents stars:>300 archived:false fork:false", "stars"),
    ("topic:workflow-automation stars:>300 archived:false fork:false", "stars"),
    ("topic:ai-automation stars:>300 archived:false fork:false", "stars"),
]


def warn(message):
    message = str(message).replace("\n", " ")
    print(f"::warning::{message}" if os.environ.get("GITHUB_ACTIONS") else f"WARNING: {message}", file=sys.stderr)


def normalize_url(url):
    """Treat equivalent GitHub repository URLs as the same source."""
    url = (url or "").strip()
    if url and "://" not in url:
        url = "https://" + url
    p = urllib.parse.urlsplit(url)
    host = p.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    path = p.path.rstrip("/")
    if host == "github.com":
        parts = [part for part in path.split("/") if part]
        if len(parts) >= 2:
            repo = parts[1]
            if repo.lower().endswith(".git"):
                repo = repo[:-4]
            return f"github.com/{parts[0].lower()}/{repo.lower()}"
    query = urllib.parse.urlencode([
        (k, v) for k, v in urllib.parse.parse_qsl(p.query, keep_blank_values=True)
        if not k.lower().startswith("utm_")
    ])
    return host + path + (("?" + query) if query else "")


def load_history():
    # Fail closed: treating missing or corrupt history as empty would repost old items.
    if not HIST_FILE.exists():
        raise RuntimeError("posted_urls.json is missing; refusing to post without history")
    history = json.loads(HIST_FILE.read_text(encoding="utf-8"))
    if not isinstance(history, list) or not all(isinstance(x, str) for x in history):
        raise RuntimeError("posted_urls.json must be a JSON list of URLs")
    return history


def save_history(urls):
    tmp = HIST_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(urls, indent=2) + "\n", encoding="utf-8")
    tmp.replace(HIST_FILE)


def mapping_file():
    return HIST_FILE.with_name("post_messages.json")


def load_mapping():
    path = mapping_file()
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not all(isinstance(v, dict) for v in data.values()):
        raise RuntimeError("post_messages.json must be a JSON object")
    return data


def save_mapping(data):
    path = mapping_file()
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def search_repos(query, sort):
    url = "https://api.github.com/search/repositories?" + urllib.parse.urlencode({
        "q": query, "sort": sort, "order": "desc", "per_page": 100,
    })
    headers = {
        "User-Agent": "AIAutomationPlaybook/1.0",
        "Accept": "application/vnd.github+json",
    }
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    for attempt in range(3):
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            items = data.get("items")
            if not isinstance(items, list):
                raise RuntimeError("GitHub search returned an unexpected response")
            return items
        except urllib.error.HTTPError as e:
            if e.code in (500, 502, 503, 504) and attempt < 2:
                time.sleep(2 ** (attempt + 1))
                continue
            raise RuntimeError(f"GitHub search failed with HTTP {e.code}") from None
        except (urllib.error.URLError, TimeoutError) as e:
            if attempt < 2:
                time.sleep(2 ** (attempt + 1))
                continue
            raise RuntimeError(f"GitHub search failed: {type(e).__name__}") from None
    return []


def clean_description(desc):
    desc = html.unescape(desc or "")
    desc = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r"\1", desc)
    desc = re.sub(r"<br\s*/?>", " ", desc, flags=re.I)
    desc = re.sub(r"</?(?:b|strong|i|em|code|p|a|div|span)(?:\s[^>]*)?>", "", desc, flags=re.I)
    desc = re.sub(r"\*\*(.+?)\*\*|__(.+?)__", lambda m: m.group(1) or m.group(2), desc)
    desc = re.sub(r"`([^`]+)`", r"\1", desc)
    desc = desc.translate(str.maketrans({"“": '"', "”": '"', "‘": "'", "’": "'"}))
    desc = "".join(c for c in desc if c in "\n\t" or ord(c) >= 32)
    return re.sub(r"\s+", " ", desc).strip()


def candidate(repo, seen):
    if not isinstance(repo, dict):
        return None
    if repo.get("archived") or repo.get("fork") or repo.get("disabled") or repo.get("private"):
        return None
    name = repo.get("full_name")
    url = repo.get("html_url")
    if not isinstance(name, str) or not isinstance(url, str):
        return None
    p = urllib.parse.urlsplit(url)
    if p.scheme != "https" or p.netloc.lower() != "github.com":
        return None
    parts = [x for x in p.path.split("/") if x]
    if len(parts) != 2:
        return None
    clean_url = f"https://github.com/{parts[0]}/{parts[1]}"
    if normalize_url(clean_url) in seen:
        return None
    stars = repo.get("stargazers_count")
    if not isinstance(stars, int) or stars <= 300:
        return None
    raw_desc = repo.get("description")
    if not isinstance(raw_desc, str):
        return None
    desc = clean_description(raw_desc)
    if len(desc) < 25:
        return None
    # The channel publishes in English. Skip descriptions dominated by other scripts.
    letters = [c for c in desc if c.isalpha()]
    if letters:
        latin = sum(1 for c in letters if "LATIN" in bluesky.unicodedata.name(c, ""))
        if latin / len(letters) < 0.6:
            return None
    return clean_url, name, stars, desc


def repo_details(repo):
    repo = repo or {}
    lic = repo.get("license") or {}
    spdx = lic.get("spdx_id") if isinstance(lic, dict) else None
    return {
        "language": repo.get("language") if isinstance(repo.get("language"), str) else None,
        "license": spdx if isinstance(spdx, str) and spdx and spdx != "NOASSERTION" else None,
    }


def build_telegram_text(repo_url, name, stars, desc, details=None):
    desc = bluesky.shorten(desc, 1000)
    details = details or {}
    meta = [f"⭐ {stars:,} stars"]
    if details.get("language"):
        meta.append("💻 " + html.escape(details["language"]))
    if details.get("license"):
        meta.append("📄 " + html.escape(details["license"]))
    return (
        f"📦 <b>{html.escape(name)}</b>\n\n"
        f"{html.escape(desc)}\n\n"
        + " · ".join(meta) + "\n\n"
        f'🔗 <a href="{html.escape(repo_url, quote=True)}">{html.escape(repo_url.removeprefix("https://"))}</a>\n\n'
        "💬 Have you used this tool? Tell us in the comments.\n\n"
        "#AIAutomation #OpenSource"
    )


def build_bluesky_announcement(repo_url, name, stars, desc):
    head = f"📦 {name} · ⭐ {stars:,}\n\n"
    tail = f"\n\n{repo_url}"
    budget = bluesky.MAX_CHARS - len(bluesky.graphemes(head + tail))
    if budget < 20:
        return bluesky.build_bluesky_text(build_telegram_text(repo_url, name, stars, desc))
    result = head + bluesky.shorten(desc, budget) + tail
    while len(result.encode("utf-8")) > bluesky.HARD_BYTES and budget > 0:
        budget -= 10
        result = head + bluesky.shorten(desc, max(0, budget)) + tail
    return result


def send_telegram(text: str, repo_url: str = ""):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not set")
    channel = (os.environ.get("TELEGRAM_CHANNEL") or os.environ.get("TELEGRAM_CHANNEL_ID") or "@AIAutomationPlaybook").strip()
    if len(bluesky.html_to_text(text).encode("utf-16-le")) // 2 > 4096:
        raise RuntimeError("Telegram message exceeds 4096 characters")
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    body = {
        "chat_id": channel,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": False,
    }
    # Inline keyboards hide the comment button on channel posts. Use text links.
    if repo_url:
        link = f'<a href="{html.escape(repo_url, quote=True)}">'
        if link not in text and repo_url not in html.unescape(text):
            display = html.escape(repo_url.removeprefix("https://"))
            text += f"\n\n🔗 {link}{display}</a>"
            if len(bluesky.html_to_text(text).encode("utf-16-le")) // 2 > 4096:
                raise RuntimeError("Telegram message exceeds 4096 characters")
            body["text"] = text
    payload = json.dumps(body).encode("utf-8")

    for attempt in range(2):
        req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            try:
                data = json.loads(e.read().decode("utf-8", "replace"))
            except (ValueError, OSError):
                data = {}
            if not isinstance(data, dict):
                data = {}
            retry_after = (data.get("parameters") or {}).get("retry_after")
            # Retry only an explicit rate-limit rejection. A timeout may have posted already.
            if e.code == 429 and attempt == 0 and isinstance(retry_after, (int, float)) and 0 <= retry_after <= 60:
                time.sleep(retry_after + 1)
                continue
            detail = str(data.get("description") or "request rejected").replace(token, "***")
            raise RuntimeError(f"Telegram HTTP {e.code}: {detail}") from None
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
            raise RuntimeError(
                f"Telegram request failed ({type(e).__name__}); not retrying because delivery is uncertain"
            ) from None
        if not isinstance(data, dict) or not data.get("ok"):
            detail = str(data.get("description") if isinstance(data, dict) else "invalid response").replace(token, "***")
            raise RuntimeError(f"Telegram API error: {detail}")
        result = data.get("result") or {}
        LAST_TELEGRAM.clear()
        LAST_TELEGRAM.update(result)
        return result.get("message_id")
    raise RuntimeError("Telegram request failed")


def cross_post_bluesky(text: str, teaser: str = ""):
    handle = os.environ.get("BLUESKY_HANDLE", "").strip()
    password = os.environ.get("BLUESKY_APP_PASSWORD", "").strip()
    if not handle or not password:
        if handle or password:
            warn("BLUESKY_SKIPPED: only one of BLUESKY_HANDLE and BLUESKY_APP_PASSWORD is set")
        else:
            print("BLUESKY_SKIPPED: BLUESKY_HANDLE / BLUESKY_APP_PASSWORD secrets not set")
        return None
    created = {}
    try:
        teaser = teaser or bluesky.build_bluesky_text(text)
        url = bluesky.post_to_bluesky(handle, password, teaser, on_created=created.update)
        print(f"BLUESKY_POSTED_OK {url}")
        return created or {"url": url}
    except Exception as e:  # non-fatal
        msg = str(e).replace(password, "***")
        warn(f"BLUESKY_ERROR (non-fatal): {type(e).__name__}: {msg}")
        return None


def _softening_edits(plain, rep):
    """Return (before, after) pairs that turn plain into rep["text"]."""
    edits = []
    current = plain
    for c in rep["claims"]:
        if c.get("action") != "softened":
            continue
        if c["status"] == "mismatch" and c.get("soften_from"):
            before, after = c["soften_from"], c["soften_to"]
            if current.count(before) == 1:
                current = current.replace(before, after, 1)
                edits.append((before, after))
        elif c["status"] == "hype":
            m = re.search(c["soften_regex"], current, flags=re.I)
            if m:
                repl = c["soften_to"]
                after = repl[:1].upper() + repl[1:] if m.group(0)[:1].isupper() else repl
                edits.append((m.group(0), after))
                current = current[:m.start()] + after + current[m.end():]
    return edits


def quality_gate(text, teaser, repo_url, repo=None):
    """Check the announcement against its primary source before publishing.

    Returns the (possibly softened) texts, or None when the post must be blocked
    so the caller moves on to the next candidate.
    """
    plain = bluesky.html_to_text(text)
    # The search result is itself GitHub API data fetched moments ago, so it is
    # the primary source; this also keeps offline tests off the network.
    known = {repo["full_name"]: repo} if isinstance(repo, dict) and isinstance(repo.get("full_name"), str) else None
    tg = claim_check.check(plain, [repo_url], known_repos=known)
    bs = claim_check.check(teaser, [repo_url], known_repos=known)
    for label, rep in (("Telegram", tg), ("Bluesky", bs)):
        for c in rep["claims"]:
            if c["status"] != "verified":
                warn(f"CLAIM_CHECK {label}: {c['status']}: {c['claim']}" + (f" -> {c.get('action')}" if c.get("action") else ""))
    if tg["verdict"] == "block" or bs["verdict"] == "block":
        warn(f"CLAIM_CHECK blocked {repo_url}; trying the next candidate")
        return None
    if tg["verdict"] == "softened":
        fixed = text
        for before, after in _softening_edits(plain, tg):
            esc_before = html.escape(before, quote=False)
            if fixed.count(esc_before) != 1:
                fixed = None
                break
            fixed = fixed.replace(esc_before, html.escape(after, quote=False), 1)
        if fixed is None or bluesky.html_to_text(fixed) != tg["text"]:
            warn(f"CLAIM_CHECK could not apply softening safely to {repo_url}; trying the next candidate")
            return None
        text = fixed
    if bs["verdict"] == "softened":
        teaser = bs["text"]
    print(f"CLAIM_CHECK {repo_url}: telegram={tg['verdict']} bluesky={bs['verdict']}")
    return text, teaser


DUPLICATE_FILES = ("posted_urls.json", "post_messages.json", "tested_repos.json", "published_reviews.json")


def duplicates_from(name, content):
    if name == ci.INDEX:
        return ci.index_keys(content)
    if name == "post_messages.json":
        data = json.loads(content)
        if not isinstance(data, dict) or not all(isinstance(v, dict) for v in data.values()):
            raise RuntimeError("post_messages.json must be a JSON object")
        return ci.history_keys(name, data)
    return ci.history_keys(name, json.loads(content))


def duplicate_history(root):
    seen = set()
    for name in (*DUPLICATE_FILES, ci.INDEX):
        path = Path(root) / name
        if not path.exists():
            if name == "posted_urls.json":
                raise RuntimeError("posted_urls.json is missing; refusing to post without history")
            continue
        try:
            seen.update(duplicates_from(name, path.read_text(encoding="utf-8")))
        except (ValueError, RuntimeError, OSError) as e:
            if name == "post_messages.json":
                # Compatibility with older damaged mapping files; Actions fails closed below.
                if os.environ.get("AAPB_REFRESH_HISTORY") == "true":
                    raise RuntimeError("post_messages.json is unreadable; refusing to risk a duplicate") from None
                continue
            raise RuntimeError(f"Could not read {name}; refusing to risk a duplicate ({type(e).__name__})") from None
    return seen


def remote_duplicates():
    """Read current main so a review published during this run is not announced again."""
    repo = os.environ.get("GITHUB_REPOSITORY") or "neeleshthakur333/ai-automation-playbook-bot"
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or ""
    headers = {"Accept": "application/vnd.github.raw+json", "User-Agent": "AIAutomationPlaybook/1.0"}
    if token:
        headers["Authorization"] = "Bearer " + token
    seen = set()
    for name in (*DUPLICATE_FILES, ci.INDEX):
        req = urllib.request.Request(f"https://api.github.com/repos/{repo}/contents/{name}?ref=main", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                content = resp.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"Could not check remote {name} (HTTP {e.code}); nothing was posted") from None
        seen.update(duplicates_from(name, content))
    return seen


def ensure_announcement_link(text, repo_url):
    """Require an explicit clickable repository link, separate from plain description text."""
    pattern = r'<a\s+href="([^"]+)"[^>]*>.*?</a>'
    for m in re.finditer(pattern, text, flags=re.I | re.S):
        if ci.key_for(html.unescape(m.group(1))) == ci.key_for(repo_url):
            return text
    link = '🔗 <a href="' + html.escape(repo_url, quote=True) + '">' + html.escape(repo_url.removeprefix("https://")) + '</a>'
    parts = text.split("\n\n")
    pos = len(parts)
    for i, part in enumerate(parts):
        if part.startswith("💬 ") or re.fullmatch(r"(?:#\w+\s*)+", part):
            pos = i
            break
    parts.insert(pos, link)
    return "\n\n".join(parts)


def record_index(repo_url, name, msg_id):
    if not msg_id:
        raise RuntimeError("Telegram did not return a message id; channel index was not updated")
    path = HIST_FILE.parent / ci.INDEX
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    updated = ci.add_posts(text, ci.announcement_entries(repo_url, name, msg_id))
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(updated, encoding="utf-8")
    tmp.replace(path)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Preview the next post without publishing or saving history")
    args = parser.parse_args(argv)

    history = load_history()
    seen = {normalize_url(u) for u in history}
    try:
        mapping = load_mapping()
    except (ValueError, RuntimeError, OSError) as e:
        warn(f"Could not read post_messages.json; leaving it unchanged ({type(e).__name__})")
        mapping = None
    seen.update(duplicate_history(HIST_FILE.parent))
    if os.environ.get("AAPB_REFRESH_HISTORY") == "true" and not args.dry_run:
        seen.update(remote_duplicates())
    if not args.dry_run and not os.environ.get("TELEGRAM_BOT_TOKEN", "").strip():
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not set")

    successful_searches = 0
    for index, (query, sort) in enumerate(SEARCHES):
        if index:
            print(f"Trying fallback GitHub search: {query}")
        try:
            repos = search_repos(query, sort)
        except (RuntimeError, ValueError) as e:
            warn(str(e))
            continue
        successful_searches += 1
        for repo in repos:
            picked = candidate(repo, seen)
            if not picked:
                continue
            repo_url, name, stars, desc = picked
            details = repo_details(repo)
            text = build_telegram_text(repo_url, name, stars, desc, details)
            # Build both versions before publishing so formatting errors cannot split a post.
            teaser = build_bluesky_announcement(repo_url, name, stars, desc)
            gate = quality_gate(text, teaser, repo_url, repo)
            if gate is None:
                continue
            text, teaser = gate
            text = ensure_announcement_link(text, repo_url)
            # Leave room for the review link that will be added after the hands-on test.
            if ci.u16(bluesky.html_to_text(text)) > 3900:
                warn(f"Announcement for {repo_url} leaves insufficient room for a review link; skipping")
                continue
            if args.dry_run:
                print("DRY RUN - nothing will be published\n")
                print(text)
                print("\n--- Bluesky ---\n")
                print(teaser)
                return
            if os.environ.get("AAPB_REFRESH_HISTORY") == "true":
                latest = remote_duplicates()
                if ci.key_for(repo_url) in latest:
                    seen.update(latest)
                    print(f"SKIP_DUPLICATE: {repo_url}")
                    continue
            LAST_TELEGRAM.clear()
            msg_id = send_telegram(text, repo_url)
            history.append(repo_url)
            save_history(history)
            print(f"Posted {name} as message_id={msg_id}")
            key = normalize_url(repo_url)
            try:
                record_index(repo_url, name, msg_id)
            except (OSError, RuntimeError, ValueError) as e:
                warn(f"Announcement published; channel index update failed ({type(e).__name__}: {e})")
            if mapping is not None:
                mapping[key] = {
                    "repo_url": repo_url,
                    "name": name,
                    "description": desc,
                    **details,
                    "posted_at": datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z"),
                    "telegram": {
                        "message_id": msg_id,
                        "url": f"https://t.me/AIAutomationPlaybook/{msg_id}",
                        "content": (
                            {"text": LAST_TELEGRAM["text"], "entities": LAST_TELEGRAM.get("entities", []), "kind": "text"}
                            if msg_id and LAST_TELEGRAM.get("message_id") == msg_id and isinstance(LAST_TELEGRAM.get("text"), str)
                            else ci.from_html(text)
                        ),
                    },
                }
                try:
                    save_mapping(mapping)
                except OSError as e:
                    warn(f"Could not save Telegram message mapping ({type(e).__name__})")
            bs = cross_post_bluesky(text, teaser)
            if bs and mapping is not None:
                mapping[key]["bluesky"] = bs
                try:
                    save_mapping(mapping)
                except OSError as e:
                    warn(f"Could not save Bluesky message mapping ({type(e).__name__})")
            return

    if not successful_searches:
        raise RuntimeError("All GitHub searches failed; nothing was posted")
    warn("No new repos to post this run.")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        message = str(exc)
        for key in ("TELEGRAM_BOT_TOKEN", "BLUESKY_APP_PASSWORD", "GITHUB_TOKEN"):
            value = os.environ.get(key, "")
            if value:
                message = message.replace(value, "***")
        print(f"ERROR: {type(exc).__name__}: {message}", file=sys.stderr)
        sys.exit(1)
