#!/usr/bin/env python3
"""Decide whether a workflow run should publish the next channel post.

GitHub's scheduler can start `schedule` events hours late and can drop some of
them. The workflow therefore polls through the day, and this gate keeps posting
aligned to three America/Toronto slots:

  10:17, 15:17, 20:17

Rules for scheduled runs:
  * at most one post per slot
  * a missed slot may be filled only until the next slot begins
  * scheduled posts stay at least MIN_GAP apart, so delayed runs cannot burst
  * dry-run never writes slot state

Manual workflow_dispatch still publishes immediately. A successful manual post
fills the current slot so the scheduler does not publish a duplicate later.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/Toronto")
SLOT_TIMES = ((10, 17), (15, 17), (20, 17))
MIN_GAP = timedelta(hours=3)
KEEP_SLOTS = 30
STATE_FILE = Path("posted_slots.json")
HIST_FILE = Path("posted_urls.json")


def now_toronto(now=None):
    if now is None:
        return datetime.now(TZ)
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    return now.astimezone(TZ)


def slot_id(slot_dt):
    local = slot_dt.astimezone(TZ)
    return local.strftime("%Y-%m-%dT%H:%M")


def iter_slots(around):
    local = now_toronto(around)
    start = (local - timedelta(days=1)).date()
    for day_offset in range(0, 3):
        day = start + timedelta(days=day_offset)
        for hour, minute in SLOT_TIMES:
            yield datetime(day.year, day.month, day.day, hour, minute, tzinfo=TZ)


def current_slot(now):
    local = now_toronto(now)
    past = [slot for slot in iter_slots(local) if slot <= local]
    if not past:
        raise RuntimeError("no posting slot found at or before the current time")
    return max(past)


def next_slot_after(slot_dt):
    future = [slot for slot in iter_slots(slot_dt) if slot > slot_dt]
    if not future:
        raise RuntimeError("no following posting slot found")
    return min(future)


def parse_timestamp(value):
    if not value:
        return None
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def empty_state():
    return {"slots": [], "last_posted_at": None}


def load_state(path=STATE_FILE):
    if not path.exists():
        return empty_state()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"{path} is unreadable; refusing to post without slot state") from exc
    if not isinstance(data, dict):
        raise RuntimeError(f"{path} must be a JSON object")
    slots = data.get("slots", [])
    if not isinstance(slots, list) or not all(isinstance(item, str) for item in slots):
        raise RuntimeError(f"{path} slots must be a list of slot ids")
    last_posted_at = data.get("last_posted_at")
    if last_posted_at is not None and not isinstance(last_posted_at, str):
        raise RuntimeError(f"{path} last_posted_at must be a timestamp string or null")
    if last_posted_at:
        parse_timestamp(last_posted_at)
    return {"slots": slots, "last_posted_at": last_posted_at}


def save_state(state, path=STATE_FILE):
    slots = list(dict.fromkeys(state.get("slots") or []))[-KEEP_SLOTS:]
    payload = {"slots": slots, "last_posted_at": state.get("last_posted_at")}
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def history_commit_time(hist_file=HIST_FILE):
    """Use the last posted_urls.json commit as a first-run fallback timestamp."""
    try:
        output = subprocess.check_output(
            ["git", "log", "-1", "--format=%cI", "--", str(hist_file)],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
    except (OSError, subprocess.CalledProcessError):
        return None
    return parse_timestamp(output) if output else None


def repository_is_shallow():
    try:
        output = subprocess.check_output(
            ["git", "rev-parse", "--is-shallow-repository"],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
    except (OSError, subprocess.CalledProcessError):
        return False
    return output == "true"


def github_history_time(hist_file=HIST_FILE):
    '''Look up the latest history commit when the checkout does not contain it.'''
    repository = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if not repository:
        return None
    params = {"path": Path(hist_file).as_posix(), "per_page": "1"}
    ref = os.environ.get("GITHUB_SHA", "").strip()
    if ref:
        params["sha"] = ref
    api = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
    url = f"{api}/repos/{repository}/commits?{urllib.parse.urlencode(params)}"
    headers = {
        "User-Agent": "AIAutomationPlaybook-schedule-gate",
        "Accept": "application/vnd.github+json",
    }
    token = (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=20) as resp:
            commits = json.loads(resp.read().decode("utf-8"))
        if not isinstance(commits, list) or not commits:
            return None
        commit = commits[0]["commit"]
        value = (commit.get("committer") or {}).get("date") or (commit.get("author") or {}).get("date")
        return parse_timestamp(value)
    except (OSError, urllib.error.URLError, ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
        print(f"WARNING: could not read post history from GitHub ({type(exc).__name__})", file=sys.stderr)
        return None


def has_no_previous_posts(hist_file=HIST_FILE):
    try:
        return json.loads(Path(hist_file).read_text(encoding="utf-8")) == []
    except (OSError, ValueError):
        return False


def last_posted_at(state, hist_file=HIST_FILE):
    stamped = parse_timestamp(state.get("last_posted_at"))
    committed = history_commit_time(hist_file)
    remote = None
    if repository_is_shallow():
        # A shallow boundary may hide the history or attribute every file to
        # the boundary commit, even when that commit did not change the file.
        remote = github_history_time(hist_file)
        if remote is not None:
            committed = None
    elif committed is None:
        remote = github_history_time(hist_file)
    times = [stamp for stamp in (stamped, committed, remote) if stamp is not None]
    return max(times) if times else None


def slot_filled(state, slot_dt, posted_at):
    ident = slot_id(slot_dt)
    if ident in state.get("slots", []):
        return True
    if posted_at is None:
        return False
    posted_local = posted_at.astimezone(TZ)
    return slot_dt <= posted_local < next_slot_after(slot_dt)


def decide(now=None, event="schedule", dry_run=False, state=None, posted_at=None):
    """Return the gate decision for one workflow run."""
    local = now_toronto(now)
    slot = current_slot(local)
    ident = slot_id(slot)
    result = {
        "should_post": False,
        "record_slot": False,
        "slot_id": ident,
        "reason": "",
        "now": local.isoformat(),
    }

    if dry_run:
        result.update(should_post=True, record_slot=False, reason="dry-run preview")
        return result

    if event == "workflow_dispatch":
        result.update(
            should_post=True,
            record_slot=True,
            reason="manual dispatch publishes immediately",
        )
        return result

    if state is None:
        state = load_state()
    if posted_at is None:
        posted_at = last_posted_at(state)
        if posted_at is None and not has_no_previous_posts(HIST_FILE):
            result["reason"] = (
                "last post time is unknown; skipping scheduled post to prevent a burst"
            )
            return result

    if slot_filled(state, slot, posted_at):
        result["reason"] = f"slot {ident} already filled"
        return result

    if posted_at is not None:
        elapsed = local - posted_at.astimezone(TZ)
        if elapsed < MIN_GAP:
            result["reason"] = (
                f"last post was {int(elapsed.total_seconds() // 60)} minutes ago; "
                f"waiting {int(MIN_GAP.total_seconds() // 3600)} hours between scheduled posts"
            )
            return result

    result.update(should_post=True, record_slot=True, reason=f"slot {ident} is open")
    return result


def record_slot(slot, posted_at=None, path=STATE_FILE):
    state = load_state(path)
    ident = slot if isinstance(slot, str) else slot_id(slot)
    if ident not in state["slots"]:
        state["slots"].append(ident)
    stamp = now_toronto(posted_at).isoformat()
    state["last_posted_at"] = stamp
    save_state(state, path)
    return state


def write_github_output(decision):
    output_path = os.environ.get("GITHUB_OUTPUT")
    lines = [
        f"should_post={'true' if decision['should_post'] else 'false'}",
        f"record_slot={'true' if decision['record_slot'] else 'false'}",
        f"slot_id={decision['slot_id']}",
        f"reason={decision['reason']}",
    ]
    if output_path:
        with open(output_path, "a", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
    print(json.dumps(decision, indent=2))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    decide_parser = sub.add_parser("decide", help="Decide whether this run should post")
    decide_parser.add_argument("--event", default=os.environ.get("GITHUB_EVENT_NAME", "schedule"))
    decide_parser.add_argument("--dry-run", default="false")
    decide_parser.add_argument("--now", default="", help="Override current time (ISO-8601) for tests")

    record_parser = sub.add_parser("record", help="Record a filled slot after a successful post")
    record_parser.add_argument("--slot-id", required=True)
    record_parser.add_argument("--now", default="", help="Override post time (ISO-8601) for tests")

    args = parser.parse_args(argv)
    if args.command == "decide":
        dry_run = str(args.dry_run).strip().lower() in {"1", "true", "yes"}
        now = parse_timestamp(args.now) if args.now else None
        decision = decide(now=now, event=args.event, dry_run=dry_run)
        write_github_output(decision)
        return 0

    now = parse_timestamp(args.now) if args.now else None
    record_slot(args.slot_id, posted_at=now)
    print(f"Recorded slot {args.slot_id}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(1)
