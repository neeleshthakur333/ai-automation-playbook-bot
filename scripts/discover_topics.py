#!/usr/bin/env python3
"""Stage 1 discovery: trending AI automation topics from free sources only.

Runs the vendored last30days engine (skills/last30days) with keyless sources
(Hacker News, public Reddit), plus Reddit's public RSS feeds and, when the
Playbook bot supplies one, an X posts envelope fetched through Grok Bot's free
built-in X tools. No paid API keys and no browser cookies are ever used.

Output: discovery/topic_queue.json, a ranked list of candidate topics and
GitHub repos that are not in posted_urls.json yet. The file is rewritten only
when the candidate set changes, so scheduled runs stay quiet (credit-saver).

Usage:
  python3 scripts/discover_topics.py                 # write queue if changed
  python3 scripts/discover_topics.py --dry-run       # print only, write nothing
  python3 scripts/discover_topics.py --x-posts x.json # merge a host X envelope
"""
import argparse
import datetime as dt
import email.utils
import html
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / "skills" / "last30days" / "scripts" / "last30days.py"
QUEUE_FILE = ROOT / "discovery" / "topic_queue.json"
HISTORY_FILE = ROOT / "posted_urls.json"

TOPICS = [
    "AI automation",
    "AI agents open source",
    "workflow automation AI",
]
SUBREDDITS = ["AI_Agents", "automation", "LocalLLaMA", "n8n", "selfhosted"]
UA = "linux:ai-automation-playbook-discovery:v1.0 (free public feeds)"

# Only these environment variables reach the engine. Tokens that happen to be in
# the job environment (Telegram, Bluesky, GitHub) are never passed on.
ENGINE_ENV_ALLOW = ("PATH", "LANG", "LC_ALL", "TZ", "SSL_CERT_FILE", "SSL_CERT_DIR", "SYSTEMROOT")

GITHUB_RE = re.compile(r"https?://(?:www\.)?github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)", re.I)
NON_REPO_OWNERS = {"topics", "features", "orgs", "sponsors", "marketplace", "about", "trending", "collections"}


def log(msg):
    print(f"[discover] {msg}", file=sys.stderr)


def normalize_url(url):
    url = (url or "").strip()
    p = urllib.parse.urlsplit(url if "://" in url else "https://" + url)
    host = p.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    path = p.path.rstrip("/")
    if host == "github.com":
        parts = [x for x in path.split("/") if x]
        if len(parts) >= 2:
            repo = parts[1][:-4] if parts[1].lower().endswith(".git") else parts[1]
            return f"github.com/{parts[0].lower()}/{repo.lower()}"
    return host + path


def github_repo(url):
    m = GITHUB_RE.match(url or "")
    if not m:
        return None
    owner, repo = m.group(1), m.group(2)
    if owner.lower() in NON_REPO_OWNERS:
        return None
    if repo.lower().endswith(".git"):
        repo = repo[:-4]
    return f"https://github.com/{owner}/{repo}"


def load_posted():
    try:
        data = json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
        return {normalize_url(u) for u in data if isinstance(u, str)}
    except (OSError, ValueError):
        return set()


def fetch(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


# ---------------------------------------------------------------- last30days
def engine_env(home):
    env = {k: os.environ[k] for k in ENGINE_ENV_ALLOW if k in os.environ}
    env.update({
        "HOME": str(home),
        "LAST30DAYS_HOST": "grok-bot",
        "LAST30DAYS_ENGINE": "python",        # never download the native binary
        "LAST30DAYS_NO_STAR_PROMPT": "1",
        "FROM_BROWSER": "off",                # never read browser cookies
    })
    return env


def run_engine(topic, x_posts=None, days=30, timeout=180):
    """Return (results, source_status, error)."""
    if not ENGINE.exists():
        return [], {}, "last30days engine missing"
    with tempfile.TemporaryDirectory(prefix="l30-") as tmp:
        cmd = [
            sys.executable, str(ENGINE), "--research-only", topic,
            "--search", "reddit,hackernews", "--web-backend", "none",
            "--no-browser-cookies", "--quick", "--emit", "json",
            "--auto-resolve", "--days", str(days),
        ]
        env = engine_env(tmp)
        if x_posts:
            cmd += ["--x-posts", os.path.abspath(x_posts)]
            env["LAST30DAYS_X_HOST_LANE"] = "1"
        try:
            proc = subprocess.run(cmd, cwd=tmp, env=env, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            return [], {}, "timeout"
        if proc.returncode != 0:
            return [], {}, f"exit {proc.returncode}"
        try:
            data = json.loads(proc.stdout)
        except ValueError:
            return [], {}, "engine returned non-JSON output"
    results = data.get("results") if isinstance(data, dict) else None
    status = data.get("source_status") if isinstance(data, dict) else None
    return (results if isinstance(results, list) else []), (status if isinstance(status, dict) else {}), None


# ---------------------------------------------------------------- reddit RSS
ATOM = {"a": "http://www.w3.org/2005/Atom"}


def parse_reddit_rss(xml_bytes, subreddit):
    root = ET.fromstring(xml_bytes)
    items = []
    for entry in root.findall("a:entry", ATOM):
        title = (entry.findtext("a:title", default="", namespaces=ATOM) or "").strip()
        link = entry.find("a:link", ATOM)
        url = link.get("href") if link is not None else ""
        updated = entry.findtext("a:updated", default="", namespaces=ATOM) or entry.findtext("a:published", default="", namespaces=ATOM)
        content = html.unescape(entry.findtext("a:content", default="", namespaces=ATOM) or "")
        items.append({
            "source": "reddit",
            "title": title,
            "url": url,
            "published_at": (updated or "")[:10],
            "engagement": {},
            "summary": re.sub(r"<[^>]+>", " ", content)[:300],
            "subreddit": subreddit,
            "linked_repos": sorted({github_repo(u) for u in re.findall(r'href="([^"]+)"', content) if github_repo(u)}),
        })
    return items


def reddit_rss(subreddits=SUBREDDITS):
    items, errors = [], []
    for sub in subreddits:
        url = f"https://www.reddit.com/r/{sub}/top/.rss?t=week&limit=25"
        try:
            items += parse_reddit_rss(fetch(url), sub)
        except urllib.error.HTTPError as e:
            errors.append(f"HTTP {e.code}")
            if e.code in (403, 404, 429):
                break  # blocked for this network; don't hammer the rest
        except (urllib.error.URLError, TimeoutError, ET.ParseError, OSError) as e:
            errors.append(type(e).__name__)
            break
    if items:
        return items, "ok", None
    return [], "unreachable", (errors[0] if errors else "no items")


# ---------------------------------------------------------------- X envelope
def load_x_envelope(path):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("schema") != "last30days-x-posts/1":
        raise ValueError("X posts file is not a last30days-x-posts/1 envelope")
    posts = []
    for call in data.get("calls") or []:
        for p in (call or {}).get("posts") or []:
            if isinstance(p, dict) and p.get("id"):
                posts.append(p)
    return data.get("topic") or "", posts


# ---------------------------------------------------------------- queue
def engagement_score(eng):
    if not isinstance(eng, dict):
        return 0
    total = 0
    for k in ("points", "score", "likes", "comments", "replies", "reposts", "num_comments"):
        v = eng.get(k)
        if isinstance(v, (int, float)):
            total += v
    return int(total)


def build_queue(raw_items, posted, limit=40):
    merged = {}
    for it in raw_items:
        url = it.get("url") or it.get("candidate_id") or ""
        title = (it.get("title") or "").strip()
        if not title and not url:
            continue
        repos = set(it.get("linked_repos") or [])
        repo = github_repo(url)
        if repo:
            repos.add(repo)
        for m in GITHUB_RE.finditer(it.get("summary") or ""):
            r = github_repo(m.group(0))
            if r:
                repos.add(r)
        key = normalize_url(url) or title.lower()
        score = engagement_score(it.get("engagement"))
        if key in merged:
            merged[key]["sources"] = sorted(set(merged[key]["sources"]) | {it.get("source", "?")})
            merged[key]["score"] = max(merged[key]["score"], score)
            merged[key]["github_repos"] = sorted(set(merged[key]["github_repos"]) | repos)
            continue
        merged[key] = {
            "title": title[:200],
            "url": url,
            "sources": [it.get("source", "?")],
            "published_at": it.get("published_at") or "",
            "score": score,
            "github_repos": sorted(repos),
            "already_posted": normalize_url(url) in posted or any(normalize_url(r) in posted for r in repos),
        }
    items = [v for v in merged.values() if not v["already_posted"]]
    items.sort(key=lambda v: (bool(v["github_repos"]), v["score"]), reverse=True)
    for v in items:
        v.pop("already_posted", None)
    return items[:limit]


def fingerprint(queue):
    return sorted((q["url"] or q["title"]) for q in queue)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="print the queue, write nothing")
    ap.add_argument("--x-posts", help="optional last30days X envelope from Grok Bot's free X tools")
    ap.add_argument("--skip-engine", action="store_true", help="skip the last30days engine (RSS only)")
    ap.add_argument("--output", default=str(QUEUE_FILE))
    args = ap.parse_args(argv)

    posted = load_posted()
    raw, sources = [], {}

    x_posts_path = None
    if args.x_posts:
        try:
            topic, posts = load_x_envelope(args.x_posts)
            x_posts_path = os.path.abspath(args.x_posts)
            sources["x"] = {"status": "ok", "count": len(posts), "via": "host envelope"}
        except (OSError, ValueError) as e:
            sources["x"] = {"status": "error", "error": str(e)}
    else:
        sources["x"] = {"status": "skipped", "note": "no host X envelope supplied; X needs the Playbook bot's free X tools"}

    if not args.skip_engine:
        engine_counts = {}
        engine_errors = []
        for topic in TOPICS:
            results, status, err = run_engine(topic, x_posts=x_posts_path if topic == TOPICS[0] else None)
            if err:
                engine_errors.append(f"{topic}: {err}")
                continue
            for r in results:
                if isinstance(r, dict):
                    raw.append(r)
                    engine_counts[r.get("source", "?")] = engine_counts.get(r.get("source", "?"), 0) + 1
            for src, st in status.items():
                prev = sources.get(f"last30days:{src}", {}).get("status")
                if prev != "ok":
                    sources[f"last30days:{src}"] = {"status": st}
        for src, n in engine_counts.items():
            sources.setdefault(f"last30days:{src}", {"status": "ok"})["count"] = n
        if engine_errors:
            sources["last30days"] = {"status": "error", "errors": engine_errors}

    rss_items, rss_status, rss_err = reddit_rss()
    raw += rss_items
    sources["reddit_rss"] = {"status": rss_status, "count": len(rss_items)}
    if rss_err:
        sources["reddit_rss"]["error"] = rss_err

    queue = build_queue(raw, posted)
    out = {
        "generated_at": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "sources": sources,
        "candidates": queue,
    }

    for name, info in sources.items():
        log(f"{name}: {info.get('status')} ({info.get('count', 0)} items)" + (f" - {info.get('error')}" if info.get("error") else ""))
    log(f"{len(queue)} unposted candidates")

    if args.dry_run:
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0

    path = Path(args.output)
    old = None
    if path.exists():
        try:
            old = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            old = None
    if isinstance(old, dict) and fingerprint(old.get("candidates") or []) == fingerprint(queue) \
            and {k: v.get("status") for k, v in (old.get("sources") or {}).items()} == {k: v.get("status") for k, v in sources.items()}:
        log("topic queue unchanged; not rewriting")
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(out, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)
    log(f"wrote {path.relative_to(ROOT) if path.is_relative_to(ROOT) else path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
