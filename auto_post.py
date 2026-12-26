#!/usr/bin/env python3
"""
Standalone $0/month auto-poster for @AIAutomationPlaybook on GitHub Actions.
Fetches live trending AI automation repos from GitHub API, deduplicates via posted_urls.json,
and posts clean, human-style English updates via Telegram Bot API.
If the optional BLUESKY_HANDLE and BLUESKY_APP_PASSWORD secrets are set, each Telegram post
is also cross-posted to Bluesky as a short teaser linking to the Telegram channel.
A Bluesky failure is non-fatal and never breaks Telegram posting.
"""
import html
import json
import os
import sys
import urllib.request
from pathlib import Path

import bluesky

HIST_FILE = Path("posted_urls.json")
BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
CHANNEL = (os.environ.get("TELEGRAM_CHANNEL") or os.environ.get("TELEGRAM_CHANNEL_ID") or "@AIAutomationPlaybook").strip()


def load_history():
    if HIST_FILE.exists():
        return json.loads(HIST_FILE.read_text())
    return []


def save_history(urls):
    HIST_FILE.write_text(json.dumps(urls, indent=2) + "\n")


def fetch_repos():
    url = (
        "https://api.github.com/search/repositories"
        "?q=ai+agent+automation+OR+workflow+stars:>300&sort=updated&order=desc&per_page=25"
    )
    req = urllib.request.Request(url, headers={"User-Agent": "AIAutomationPlaybook/1.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8")).get("items", [])


def send_telegram(text: str):
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    payload = json.dumps({
        "chat_id": CHANNEL,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": False,
    }).encode("utf-8")
    req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if not data.get("ok"):
        raise RuntimeError(f"Telegram API error: {data}")
    return data["result"]["message_id"]


def cross_post_bluesky(text: str):
    handle = os.environ.get("BLUESKY_HANDLE", "").strip()
    password = os.environ.get("BLUESKY_APP_PASSWORD", "").strip()
    if not handle or not password:
        print("BLUESKY_SKIPPED: BLUESKY_HANDLE / BLUESKY_APP_PASSWORD secrets not set")
        return
    try:
        teaser = bluesky.build_bluesky_text(text)
        url = bluesky.post_to_bluesky(handle, password, teaser)
        print(f"BLUESKY_POSTED_OK {url}")
    except Exception as e:  # non-fatal
        msg = str(e).replace(password, "***")
        print(f"BLUESKY_ERROR (non-fatal): {type(e).__name__}: {msg}", file=sys.stderr)


def main():
    history = load_history()
    repos = fetch_repos()
    for repo in repos:
        repo_url = repo["html_url"].split("?")[0]
        if repo_url in history:
            continue
        desc = (repo.get("description") or "").strip()
        if len(desc) < 25:
            continue
        name = html.escape(repo["full_name"])
        stars = f"{repo['stargazers_count']:,}"
        safe_desc = html.escape(desc)
        text = (
            f"<b>{name} ({stars} GitHub stars)</b>\n\n"
            f"{safe_desc}\n\n"
            f"Worth a look if you build internal workflows or client automations and want open-source code you control yourself.\n\n"
            f'<a href="{repo_url}">{repo_url.replace("https://", "")}</a>\n\n'
            f"#AIAutomation #OpenSource"
        )
        msg_id = send_telegram(text)
        history.append(repo_url)
        save_history(history)
        print(f"Posted {repo['full_name']} as message_id={msg_id}")
        cross_post_bluesky(text)
        return
    print("No new repos to post this run.")


if __name__ == "__main__":
    main()
