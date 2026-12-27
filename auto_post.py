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


def build_telegram_text(repo_url, name, stars, desc):
    desc = bluesky.shorten(desc, 1000)
    return (
        f"<b>{html.escape(name)} ({stars:,} GitHub stars)</b>\n\n"
        f"{html.escape(desc)}\n\n"
        f'<a href="{html.escape(repo_url, quote=True)}">{html.escape(repo_url.removeprefix("https://"))}</a>\n\n'
        "#AIAutomation #OpenSource"
    )


def send_telegram(text: str):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not set")
    channel = (os.environ.get("TELEGRAM_CHANNEL") or os.environ.get("TELEGRAM_CHANNEL_ID") or "@AIAutomationPlaybook").strip()
    if len(bluesky.html_to_text(text).encode("utf-16-le")) // 2 > 4096:
        raise RuntimeError("Telegram message exceeds 4096 characters")
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = json.dumps({
        "chat_id": channel,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": False,
    }).encode("utf-8")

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
        return result.get("message_id")
    raise RuntimeError("Telegram request failed")


def cross_post_bluesky(text: str):
    handle = os.environ.get("BLUESKY_HANDLE", "").strip()
    password = os.environ.get("BLUESKY_APP_PASSWORD", "").strip()
    if not handle or not password:
        if handle or password:
            warn("BLUESKY_SKIPPED: only one of BLUESKY_HANDLE and BLUESKY_APP_PASSWORD is set")
        else:
            print("BLUESKY_SKIPPED: BLUESKY_HANDLE / BLUESKY_APP_PASSWORD secrets not set")
        return
    try:
        teaser = bluesky.build_bluesky_text(text)
        url = bluesky.post_to_bluesky(handle, password, teaser)
        print(f"BLUESKY_POSTED_OK {url}")
    except Exception as e:  # non-fatal
        msg = str(e).replace(password, "***")
        warn(f"BLUESKY_ERROR (non-fatal): {type(e).__name__}: {msg}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Preview the next post without publishing or saving history")
    args = parser.parse_args(argv)

    history = load_history()
    seen = {normalize_url(u) for u in history}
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
            text = build_telegram_text(repo_url, name, stars, desc)
            # Build both versions before publishing so formatting errors cannot split a post.
            teaser = bluesky.build_bluesky_text(text)
            if args.dry_run:
                print("DRY RUN - nothing will be published\n")
                print(text)
                print("\n--- Bluesky ---\n")
                print(teaser)
                return
            msg_id = send_telegram(text)
            history.append(repo_url)
            save_history(history)
            print(f"Posted {name} as message_id={msg_id}")
            cross_post_bluesky(text)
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
