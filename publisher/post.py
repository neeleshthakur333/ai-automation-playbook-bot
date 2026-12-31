#!/usr/bin/env python3
"""Post a formatted HTML message to @AIAutomationPlaybook with URL deduplication.

When BLUESKY_HANDLE and BLUESKY_APP_PASSWORD are set in .env, the same post is
cross-posted to Bluesky as a short teaser linking to https://t.me/AIAutomationPlaybook.
A Bluesky failure is non-fatal and never breaks Telegram posting.

Usage:
  post.py <review.json> --review [--dry-run] [--poll] [--no-bluesky]
  post.py <message_file> [source_url] [--bluesky-text "..."] [--no-bluesky]
  post.py [<message_file>] --bluesky-only [--bluesky-text "..."] [source_url]
"""
import argparse
import json
import sys
import urllib.request
from pathlib import Path

BASE = Path("/workspace/telegram-ai-channel")
ENV_PATH = BASE / ".env"
HIST_PATH = BASE / "posted_urls.json"
sys.path.insert(0, str(BASE))
import bluesky  # noqa: E402


def load_env():
    env = {}
    for line in ENV_PATH.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def load_history():
    if HIST_PATH.exists():
        return json.loads(HIST_PATH.read_text())
    return []


def save_history(items):
    HIST_PATH.write_text(json.dumps(items, indent=2))


def post_message(text: str, source_url: str = "", reply_to=None, markup=None):
    env = load_env()
    token = env["TELEGRAM_BOT_TOKEN"]
    chat_id = env["TELEGRAM_CHANNEL"]
    history = load_history()
    if source_url and source_url in history:
        print(f"SKIP_DUPLICATE: {source_url}")
        return False

    import review_thread
    announcement = review_thread.find_announcement(source_url) if source_url else {}
    if not reply_to and source_url:
        reply_to = (announcement.get("telegram") or {}).get("message_id")
    # Keep channel comments available by putting links in the text.
    links = []
    if source_url and source_url.startswith(("https://", "http://")):
        links.append(source_url)
    if markup:
        for row in markup.get("inline_keyboard", []):
            for button in row:
                if button.get("url"):
                    links.append(button["url"])
    for link in links:
        text = review_thread.with_repo_link(text, link)
    if review_thread.length(text) > 4096:
        raise ValueError("Telegram message exceeds 4096 characters")
    body = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": False,
    }
    if reply_to:
        body["reply_parameters"] = review_thread.reply(reply_to)
    result = review_thread.telegram(env, "sendMessage", body)
    msg_id = result["message_id"]
    if source_url:
        history.append(source_url)
        save_history(history)
    print(f"POSTED_OK message_id={msg_id} chat={chat_id}")
    LAST_MESSAGE_ID[0] = msg_id
    return True


LAST_MESSAGE_ID = [None]


def cross_post_bluesky(env, source_text: str, override: str = "", required: bool = False, source_url: str = "") -> bool:
    """Post a teaser to Bluesky. Returns True on success. Never raises unless required."""
    handle = env.get("BLUESKY_HANDLE", "")
    password = env.get("BLUESKY_APP_PASSWORD", "")
    if not handle or not password:
        print("BLUESKY_SKIPPED: BLUESKY_HANDLE / BLUESKY_APP_PASSWORD not set")
        return False
    try:
        text = bluesky.build_bluesky_text(source_text, override)
        parent = None
        if source_url:
            import review_thread
            announcement = review_thread.find_announcement(source_url)
            parent = review_thread.verify_bluesky_parent(announcement.get("bluesky"))
        if parent:
            url = bluesky.post_to_bluesky(handle, password, text, reply=parent)
        else:
            url = bluesky.post_to_bluesky(handle, password, text)
        print(f"BLUESKY_POSTED_OK {url}")
        return True
    except Exception as e:  # non-fatal for Telegram
        msg = str(e)
        if password:
            msg = msg.replace(password, "***")
        print(f"BLUESKY_ERROR (non-fatal): {type(e).__name__}: {msg}", file=sys.stderr)
        if required:
            sys.exit(1)
        return False


def parse_args(argv):
    p = argparse.ArgumentParser(description="Post to Telegram and cross-post to Bluesky.")
    p.add_argument("message_file", nargs="?")
    p.add_argument("source_url", nargs="?")
    p.add_argument("--bluesky-text", default="", help="Override the auto-generated Bluesky teaser")
    p.add_argument("--dry-run", action="store_true", help="Preview without publishing")
    p.add_argument("--setup", action="append", default=[], help="Real setup step; repeat for each step")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--bluesky-only", action="store_true", help="Post only to Bluesky, skip Telegram")
    g.add_argument("--no-bluesky", action="store_true", help="Post only to Telegram, skip Bluesky")
    return p.parse_args(argv)


def format_legacy(text, source_url, setup=None):
    import review_thread
    if not source_url:
        return text
    announcement = review_thread.find_announcement(source_url)
    name = review_thread.key_for(source_url).split("/")[-1]
    spec = {"name": name, "repo": source_url, "body_html": text}
    if setup is not None:
        spec["setup"] = review_thread.validate_setup({"setup": setup})
    result = review_thread.render(spec, announcement)
    if review_thread.length(result) > 4096:
        raise ValueError("Telegram review is too long after adding the review template")
    return result


def organise_legacy(env, mid, src, setup=None):
    """Index and cross-link messages sent through the older command-line mode."""
    import review_thread as rt
    errors = []
    entries = []
    if src:
        name = rt.key_for(src).split("/")[-1]
        try:
            announcement = rt.find_announcement(src)
            ann = announcement.get("telegram") or {}
            if ann.get("message_id"):
                entries.append({"id": ann["message_id"], "type": "Announcement",
                                "name": announcement.get("name") or name, "repo": src})
                content, _ = rt.announcement_content(announcement)
                updated = rt.ci.add_review_link(content, src, rt.tg_url(mid))
                if updated["text"] != content["text"]:
                    rt.content_edit(env, ann["message_id"], updated)
        except Exception as e:
            errors.append(f"announcement edit: {type(e).__name__}: {e}")
        entries.append({"id": mid, "type": "Review text", "name": name, "repo": src})

    def transform(index):
        if entries:
            return rt.ci.add_posts(index, entries, setup=(entries[-1]["name"], mid) if setup else None)
        rows = rt.ci.parse_rows(index)
        rows.setdefault(int(mid), {"type": "Other", "tool": "—", "links": []})
        return rt.ci.write_rows(index, rows)

    try:
        rt.mirror_index(rt.github_update(rt.ci.INDEX, transform, "Update channel index [skip ci]"))
    except Exception as e:
        errors.append(f"index: {type(e).__name__}: {e}")
    if errors:
        raise RuntimeError("Telegram message published; organising it failed: " + " | ".join(errors))


if __name__ == "__main__":
    if "--review" in sys.argv[1:]:
        import review_thread
        review_thread.cli(sys.argv[1:])
        sys.exit(0)
    args = parse_args(sys.argv[1:])
    if not args.message_file and not (args.bluesky_only and args.bluesky_text):
        print("Usage: post.py <message_file> [source_url] [--bluesky-text TEXT] [--bluesky-only | --no-bluesky]", file=sys.stderr)
        sys.exit(2)
    # Allow "post.py --bluesky-only --bluesky-text ..." with no file; a URL given as the
    # first positional then lands in message_file.
    msg_file, src = args.message_file, args.source_url or ""
    if msg_file and msg_file.startswith(("http://", "https://")) and not Path(msg_file).exists():
        src, msg_file = msg_file, None
    msg_text = Path(msg_file).read_text() if msg_file else ""
    legacy_setup = None
    if src and not args.bluesky_only:
        import review_thread
        try:
            legacy_setup = review_thread.validate_setup({"setup": args.setup})
        except ValueError as e:
            print(f"ERROR: {e}. Use --review with a setup list, or repeat --setup for each step.", file=sys.stderr)
            sys.exit(2)
    env = load_env()

    if args.dry_run:
        import review_thread
        announcement = review_thread.find_announcement(src) if src else {}
        print(json.dumps({
            "dry_run": True,
            "text": bluesky.build_bluesky_text(msg_text, args.bluesky_text) if args.bluesky_only else format_legacy(msg_text, src, legacy_setup),
            "telegram_reply_to": (announcement.get("telegram") or {}).get("message_id"),
            "bluesky_reply_to": announcement.get("bluesky"),
        }, indent=2, ensure_ascii=False))
        sys.exit(0)

    if args.bluesky_only:
        if src and src in load_history():
            print(f"NOTE: {src} already in Telegram history; posting to Bluesky anyway (--bluesky-only)")
        cross_post_bluesky(env, msg_text, args.bluesky_text, required=True, source_url=src)
        sys.exit(0)

    formatted = format_legacy(msg_text, src, legacy_setup)
    posted = post_message(formatted, src)
    if posted:
        organise_legacy(env, LAST_MESSAGE_ID[0], src, legacy_setup)
    if posted and not args.no_bluesky:
        cross_post_bluesky(env, msg_text, args.bluesky_text, source_url=src)
