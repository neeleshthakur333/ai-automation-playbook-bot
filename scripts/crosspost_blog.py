#!/usr/bin/env python3
"""Turn published Telegram reviews into Dev.to and Hashnode articles.

Standard library only. See docs/CROSSPOST_BLOG.md for usage.
"""
import argparse
import contextlib
import fcntl
import json
import os
import re
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CHANNEL = "https://t.me/AIAutomationPlaybook"
DEVTO = "https://dev.to/api/articles"
HASHNODE = "https://gql-beta.hashnode.com"
FENCE = chr(96) * 3
TICK = chr(96)

# These two early Telegram reviews have no separate verdict section.
LEGACY_VERDICTS = {
    CHANNEL + "/11": "Use Sim's prebuilt production images. They ran our plain order workflow after the development server ran out of memory. We haven't tested Sim with AI agents or third-party integrations.",
    CHANNEL + "/13": "MobileRun worked for direct CLI commands on a real Android phone, as long as Portal's accessibility service was enabled. We haven't tested natural-language tasks with an AI model.",
}

SECTIONS = {
    "what we tried": "intro",
    "intro": "intro",
    "introduction": "intro",
    "overview": "intro",
    "about": "intro",
    "setup": "setup",
    "setup steps": "setup",
    "installation": "setup",
    "how we set it up": "setup",
    "test results": "results",
    "results": "results",
    "what happened when we ran it": "results",
    "limits": "limits",
    "limitations": "limits",
    "what didn't work": "limits",
    "honest caveats": "limits",
    "caveats": "limits",
    "cost": "cost",
    "cost and setup": "cost",
    "founder review": "founder",
    "verdict": "verdict",
    "conclusion": "verdict",
}


class PublishError(Exception):
    def __init__(self, message, uncertain=False):
        super().__init__(message)
        self.uncertain = uncertain


def clean_url(url):
    p = urllib.parse.urlsplit(url.strip())
    query = [(k, v) for k, v in urllib.parse.parse_qsl(p.query, keep_blank_values=True)
             if not k.lower().startswith("utm_") and k.lower() not in ("fbclid", "gclid")]
    return urllib.parse.urlunsplit((p.scheme, p.netloc, p.path, urllib.parse.urlencode(query), p.fragment))


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def request(method, url, payload=None, headers=None):
    h = {"User-Agent": "AIAutomationPlaybook-crosspost/1.0", "Accept": "application/json"}
    h.update(headers or {})
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    try:
        opener = urllib.request.build_opener(NoRedirect)
        with opener.open(req, timeout=30) as response:
            body = response.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        # Do not echo response bodies: they could contain sensitive request data.
        uncertain = method == "POST" and (e.code >= 500 or e.code == 408)
        raise PublishError(f"HTTP {e.code} from {urllib.parse.urlsplit(url).netloc}", uncertain) from None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise PublishError(f"Network error contacting {urllib.parse.urlsplit(url).netloc}: {type(e).__name__}",
                           method == "POST") from None
    return body


def request_json(method, url, payload=None, headers=None):
    body = request(method, url, payload, headers)
    try:
        return json.loads(body)
    except ValueError:
        raise PublishError("Service returned invalid JSON", method == "POST") from None


class TelegramHTML(HTMLParser):
    """Extract a public Telegram message, or convert stored review HTML."""
    def __init__(self, whole=False):
        super().__init__(convert_charrefs=True)
        self.whole = whole
        self.depth = 1 if whole else 0
        self.out = []
        self.links = []
        self.pre = False
        self.found = whole

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if not self.depth:
            if tag == "div" and "tgme_widget_message_text" in (a.get("class") or "").split():
                self.depth = 1
                self.found = True
            return
        if tag == "div":
            self.depth += 1
        if tag == "br":
            self.out.append("\n")
        elif tag == "pre":
            self.pre = True
            self.out.append("\n" + FENCE + "\n")
        elif tag == "code" and not self.pre:
            self.out.append(TICK)
        elif tag == "a":
            self.links.append((a.get("href") or "", len(self.out)))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if not self.depth:
            return
        if tag == "div":
            self.depth -= 1
            if not self.depth:
                return
        if tag == "pre":
            self.pre = False
            self.out.append("\n" + FENCE + "\n")
        elif tag == "code" and not self.pre:
            self.out.append(TICK)
        elif tag == "a" and self.links:
            href, start = self.links.pop()
            label = "".join(self.out[start:])
            del self.out[start:]
            if href.startswith("?q="):
                self.out.append(label)
            elif href.startswith(("https://", "http://")) and label.strip() != href:
                if label.strip().startswith(TICK) or href.startswith("https://t.me/AIAutomationPlaybook?q="):
                    self.out.append(label)
                else:
                    self.out.append(f"[{label}]({clean_url(href)})")
            else:
                self.out.append(label)

    def handle_data(self, data):
        if self.depth:
            self.out.append(data)

    def result(self):
        return "".join(self.out).strip()


def fetch_telegram(url):
    p = TelegramHTML()
    p.feed(request("GET", url + "?embed=1&mode=tme&single=1", headers={"Accept": "text/html"}))
    if not p.found or not p.result():
        raise ValueError(f"Could not read public Telegram review {url}")
    return p.result()


def read_json(path, default=None):
    path = Path(path)
    if not path.exists() and default is not None:
        return default
    with path.open(encoding="utf-8") as f:
        return json.load(f)


def entries(data):
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        if isinstance(data.get("reviews"), (list, dict)):
            return entries(data["reviews"])
        if any(k in data for k in ("name", "repo", "repo_url", "telegram_review", "posts")):
            return [data]
        return entries(list(data.values()))
    raise ValueError("Review input must be a JSON object or list")


def link(value):
    if isinstance(value, dict):
        return value.get("url") or ""
    return value if isinstance(value, str) else ""


def telegram_link(r):
    posts = r.get("posts") or {}
    url = (link(r.get("telegram_review")) or link(posts.get("telegram_review"))
           or link(r.get("telegram_review_url")) or link(r.get("canonical_url")))
    url = clean_url(url) if url else ""
    m = re.fullmatch(r"https://t\.me/(?:s/)?AIAutomationPlaybook/(\d+)/?", url, re.I)
    return f"{CHANNEL}/{m.group(1)}" if m else ""


def repo_link(r):
    return link(r.get("repo")) or link(r.get("repo_url"))


def identity(r):
    repo = repo_link(r)
    if repo:
        p = urllib.parse.urlsplit(repo if "://" in repo else "https://" + repo)
        path = p.path.strip("/").lower()
        if path.endswith(".git"):
            path = path[:-4]
        return p.netloc.lower().removeprefix("www.") + "/" + path
    return telegram_link(r)


def merge(base, extra):
    out = dict(base)
    for k, v in extra.items():
        if v is not None and v != "" and v != [] and v != {}:
            if k == "posts" and isinstance(v, dict) and isinstance(out.get(k), dict):
                out[k] = dict(out[k], **v)
            else:
                out[k] = v
    return out


def load_reviews(root=ROOT, input_path=None, review_path=None):
    root = Path(root)
    merged = {}

    def add(records):
        for r in records:
            key = identity(r)
            if key:
                merged[key] = merge(merged.get(key, {}), r)

    add(entries(read_json(root / "published_reviews.json", {})))
    add(entries(read_json(root / "tested_repos.json", [])))
    if input_path or review_path:
        selected = entries(read_json(review_path or input_path))
        if review_path:
            return [merge(merged.get(identity(r), {}), {k: v for k, v in r.items() if v is not None})
                    for r in selected]
        result = []
        for r in selected:
            base = merged.get(identity(r), {})
            combined = merge(base, r)
            # A local test log's display name is nicer than owner/repo.
            result.append(combined)
        return result
    return list(merged.values())


def slugify(name):
    name = name.split("/")[-1] if re.fullmatch(r"[\w.-]+/[\w.-]+", name) else name
    name = re.sub(r"\s*\(.*?\)", "", name)
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "review"


def is_published(r):
    if r.get("published") is False or r.get("tested") is False:
        return False
    status = r.get("status")
    if status and status not in ("tested_and_published", "published"):
        return False
    return bool(telegram_link(r))


EMOJI = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\uFE0F\u200D]")


def heading(line):
    s = line.strip()
    clean = EMOJI.sub("", s).strip()
    clean = re.sub(r"^#{1,6}\s*", "", clean).replace("**", "").strip()
    clean = clean.replace("’", "'")
    key = clean.rstrip(":").strip().lower()
    if key in SECTIONS:
        return SECTIONS[key], ""
    if key.startswith("what happened when we ran it"):
        return "results", ""
    return None, ""


def strip_emoji(text):
    parts = re.split("(" + FENCE + r"[\s\S]*?" + FENCE + "|" + TICK + r"[^" + TICK + r"\n]+" + TICK + ")", text)
    for i in range(0, len(parts), 2):
        s = parts[i].translate(str.maketrans({"’": "'", "‘": "'", "“": '"', "”": '"'}))
        s = EMOJI.sub("", s)
        s = re.sub(r"https?://[^\s<>)\]]+", lambda m: clean_url(m.group(0)), s)
        parts[i] = s
    return "".join(parts)


def tidy(text):
    text = text or ""
    lines = []
    in_code = False
    for raw in text.splitlines():
        line = raw.rstrip()
        if line.strip().startswith(FENCE):
            in_code = not in_code
            lines.append(line)
            continue
        if not in_code:
            line = line.lstrip()
            line = re.sub(r"^[•▪]\s*", "- ", line)
            if re.fullmatch(r"(?:#\w+\s*)+", line):
                continue
        lines.append(line)
    out = "\n".join(lines)
    # Markdown needs a blank line before a list that follows a paragraph.
    fixed = []
    in_code = False
    def item(s):
        return bool(re.match(r"(?:- |\d+[.)] )", s))
    for line in out.splitlines():
        if line.strip().startswith(FENCE):
            in_code = not in_code
        if not in_code and fixed and fixed[-1] and item(line) and not item(fixed[-1]):
            fixed.append("")
        fixed.append(line)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(fixed)).strip()


def parse_text(text, repo=""):
    text = re.sub(r"\[(#\w+)\]\(\?q=[^)]*\)", r"\1", text)
    sections = {k: [] for k in ("intro", "setup", "results", "limits", "cost", "founder", "verdict")}
    current = "intro"
    in_code = False
    for line in text.splitlines():
        s = line.strip()
        if s.startswith(FENCE):
            in_code = not in_code
        if not in_code:
            section, _ = heading(line)
            if section:
                current = section
                continue
            bare = EMOJI.sub("", s).strip().replace("**", "")
            if current == "intro" and re.match(r"^#*\s*.+: hands-on review$", bare, re.I):
                continue
            if re.match(r"^(?:Original repo post|Original repo announcement|Test screenshot)\b", bare, re.I):
                continue
            if s.startswith("💬") or s.startswith("👍 React"):
                current = "footer"
                continue
            if repo and bare in (repo, re.sub(r"^https?://", "", repo)):
                continue
            if repo and re.fullmatch(r"\[([^\]]+)\]\(" + re.escape(repo) + r"\)", bare):
                continue
            if current in ("setup", "results", "limits"):
                m = re.match(r"^(Founder and C-suite verdict|Verdict):\s*(.*)", bare, re.I)
                if m:
                    current = "verdict"
                    line = m.group(2)
                    if line:
                        line = line[0].upper() + line[1:]
        if current != "footer":
            sections[current].append(line)
    return {k: "\n".join(v).strip() for k, v in sections.items()}


def as_text(value, numbered=False):
    if value is None:
        return ""
    if isinstance(value, list):
        result = []
        for i, x in enumerate(value, 1):
            x = str(x).strip()
            x = re.sub(r"^(?:\d+[.)]|[-•])\s+", "", x)
            result.append(f"{i}. {x}" if numbered else f"- {x}")
        return "\n".join(result)
    return str(value).strip()


def article_from_sections(r, sections):
    return all(str(sections.get(k) or "").strip() for k in ("intro", "setup", "results", "verdict"))


def build_article(r, offline=False, fetch=fetch_telegram):
    if not is_published(r):
        raise ValueError(f"{r.get('name', 'Review')} is not a published Telegram review")
    canonical = telegram_link(r)
    repo = repo_link(r)
    name = str(r.get("name") or repo.split("/")[-1]).strip()
    if re.fullmatch(r"[\w.-]+/[\w.-]+", name):
        name = name.split("/")[-1]
    source_titles = []
    original_fetch = fetch

    def capturing_fetch(url):
        text = original_fetch(url)
        source_titles.append(text)
        return text

    fetch = capturing_fetch
    source_titles.append(str(r.get("html") or r.get("text") or ""))

    structured = {
        "intro": as_text(r.get("intro") or r.get("problem")),
        "setup": as_text(r.get("setup"), numbered=True),
        "results": as_text(r.get("test") or r.get("test_results") or r.get("results")),
        "limits": as_text(r.get("limitations")),
        "cost": as_text(r.get("cost")),
        "founder": "",
        "verdict": as_text(r.get("verdict")),
    }

    def parsed(text):
        if re.search(r"<(?:br\s*/?|b|a|code|div|pre)\b", text, re.I):
            p = TelegramHTML(whole=True)
            p.feed(text)
            text = p.result()
        return parse_text(text, repo)

    if article_from_sections(r, structured):
        sections = structured
    else:
        stored = r.get("html") or r.get("text") or ""
        sections = None
        if not offline:
            try:
                sections = parsed(fetch(canonical))
            except (PublishError, ValueError, OSError) as e:
                if not stored:
                    raise ValueError(f"{name}: {e}") from None
                print(f"Warning: {name}: could not read Telegram; using saved review text.", file=sys.stderr)
        if sections is None:
            if not stored:
                raise ValueError(f"{name}: no saved review text available offline")
            sections = parsed(stored)
        # Edited public review is authoritative; explicit structured overrides win.
        for k in structured:
            explicit = {
                "intro": r.get("intro"),
                "setup": r.get("setup"),
                "results": r.get("test") or r.get("test_results"),
                "limits": None,
                "cost": None,
                "founder": None,
                "verdict": r.get("verdict"),
            }[k]
            if explicit:
                sections[k] = structured[k]

    if not sections.get("verdict") and canonical in LEGACY_VERDICTS:
        sections["verdict"] = LEGACY_VERDICTS[canonical]

    missing = [k for k in ("intro", "setup", "results", "verdict") if not sections.get(k)]
    if missing:
        raise ValueError(f"{name}: missing {', '.join(missing)}; refusing to make an incomplete article")

    # Some reviews describe the installation itself after the numbered setup list.
    setup_parts = re.split(r"\n\s*\n", sections["setup"], maxsplit=1)
    setup_notes = ""
    if len(setup_parts) == 2 and re.match(r"\d+[.)] ", setup_parts[0].strip()):
        sections["setup"], setup_notes = setup_parts

    for source in source_titles:
        first = re.split(r"\n|<br\s*/?>", source, maxsplit=1)[0]
        first = re.sub(r"<[^>]+>", "", first)
        m = re.match(r"^\s*(.+?): hands-on review\s*$", EMOJI.sub("", first), re.I)
        if m and "/" in str(r.get("name", "")):
            name = m.group(1).strip()

    name = re.sub(r"\s*\(formerly [^)]*\)$", "", name, flags=re.I)
    intro = sections["intro"]
    intro = re.sub(r"^Following up on our earlier (.+?) post(?: \([^)]*\))?, we ", r"In this review, we ", intro)
    intro = re.sub(r"\bappeared on GitHub today\b", "had just appeared on GitHub", intro)
    intro = intro.replace("We posted about MobileRun, formerly DroidRun, yesterday. Today we tried it",
                          "We tried MobileRun, formerly DroidRun,")
    intro = re.sub(r"^We posted about ([^.]+?) yesterday(?: \([^)]*\))?\. Today we tried it",
                   lambda m: "We tried " + m.group(1), intro)
    if repo:
        label = re.sub(r"^https?://(?:www\.)?", "", repo)
        intro += f"\n\nThe source code is on [{label}]({clean_url(repo)})." if "github.com/" in label else f"\n\nSource: [{label}]({clean_url(repo)})."

    title = f"{name}: hands-on review and setup"
    results = []
    if setup_notes:
        results.append(setup_notes)
        results.append(sections["results"])
    else:
        results.append(sections["results"])
    for key, label in (("limits", "Limits"), ("cost", "Cost")):
        if sections.get(key):
            results.append(f"### {label}\n\n{sections[key]}")
    verdict = sections["verdict"]
    verdict = re.sub(r"^Founder and C-suite verdict:\s*", "", verdict)

    blocks = [
        f"# {title}",
        intro,
        "## Setup\n\n" + sections["setup"],
        "## Test results\n\n" + "\n\n".join(results),
        "## Verdict\n\n" + verdict,
        f"Originally published on Telegram: [{name} review]({canonical}).",
        f"More hands-on tests of open-source AI tools are on [AI Automation Playbook]({CHANNEL}).",
    ]
    markdown = strip_emoji("\n\n".join(tidy(b) for b in blocks))
    markdown = re.sub(r" and took the screenshot above", " and took a screenshot", markdown)
    markdown = re.sub(r"\s*\(screenshot (?:above|below)\)", "", markdown)
    markdown = re.sub(r"^(- |## ) +", r"\1", markdown, flags=re.M)
    return {
        "id": identity(r),
        "slug": slugify(name),
        "title": title,
        "markdown": markdown.strip() + "\n",
        "canonical_url": canonical,
        "tags": ["ai", "automation", "opensource", "devtools"],
    }


def body_without_title(article):
    return article["markdown"].split("\n", 1)[1].lstrip("\n")


def publish_devto(article, env, draft=False):
    payload = {"article": {
        "title": article["title"],
        "body_markdown": body_without_title(article),
        "published": not draft,
        "canonical_url": article["canonical_url"],
        "tags": article["tags"],
    }}
    data = request_json("POST", DEVTO, payload, {"api-key": env["DEVTO_API_KEY"]})
    if not isinstance(data, dict) or not data.get("id"):
        raise PublishError("Dev.to did not return an article ID", True)
    return {"id": str(data["id"]), "url": data.get("url") or ""}


HASHNODE_MUTATION = """mutation PublishPost($input: PublishPostInput!) {
  publishPost(input: $input) { post { id slug url } }
}"""


def publish_hashnode(article, env, draft=False):
    inp = {
        "title": article["title"],
        "contentMarkdown": body_without_title(article),
        "publicationId": env["HASHNODE_PUBLICATION_ID"],
        "originalArticleURL": article["canonical_url"],
        "tags": [
            {"slug": "ai", "name": "AI"},
            {"slug": "automation", "name": "Automation"},
            {"slug": "opensource", "name": "Open Source"},
        ],
    }
    mutation = "PublishPost"
    field = "publishPost"
    query = HASHNODE_MUTATION
    if draft:
        mutation, field = "CreateDraft", "createDraft"
        query = """mutation CreateDraft($input: CreateDraftInput!) {
  createDraft(input: $input) { draft { id } }
}"""
    data = request_json("POST", HASHNODE, {"query": query, "variables": {"input": inp}},
                        {"Authorization": "Bearer " + env["HASHNODE_TOKEN"]})
    result = None
    if isinstance(data, dict):
        node = ((data.get("data") or {}).get(field) or {})
        result = node.get("draft" if draft else "post")
    if not result or not result.get("id"):
        errors = data.get("errors") if isinstance(data, dict) else None
        if errors:
            codes = [str((e.get("extensions") or {}).get("code") or "GRAPHQL_ERROR") for e in errors if isinstance(e, dict)]
            forbidden = "FORBIDDEN" in codes or "UNAUTHENTICATED" in codes
            detail = " (Hashnode API requires a Pro publication)" if "FORBIDDEN" in codes else ""
            raise PublishError("Hashnode GraphQL error: " + ", ".join(codes) + detail, uncertain=not forbidden)
        raise PublishError("Hashnode did not return a post ID", True)
    return {"id": str(result["id"]), "url": result.get("url") or ""}


def find_devto(article, env):
    """Catch an existing remote article if local state was lost."""
    for page in range(1, 21):
        query = urllib.parse.urlencode({"page": page, "per_page": 100})
        data = request_json("GET", DEVTO + "/me/all?" + query, headers={"api-key": env["DEVTO_API_KEY"]})
        if not isinstance(data, list):
            raise PublishError("Dev.to returned an invalid article list")
        for item in data:
            if item.get("canonical_url") and clean_url(item["canonical_url"]) == article["canonical_url"]:
                return {"id": str(item["id"]), "url": item.get("url") or "",
                        "status": "published" if item.get("published", True) else "draft"}
        if len(data) < 100:
            return None
    raise PublishError("Too many Dev.to articles to check for duplicates")


def save_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="." + path.name, dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


@contextlib.contextmanager
def state_lock(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Another cross-post process is running") from None
        yield
    finally:
        os.close(fd)


REQUIRED = {
    "devto": ("DEVTO_API_KEY",),
    "hashnode": ("HASHNODE_TOKEN", "HASHNODE_PUBLICATION_ID"),
}


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def matches(r, only):
    if not only:
        return True
    names = {str(r.get("name", "")).lower(), slugify(str(r.get("name", ""))), identity(r),
             repo_link(r).rstrip("/").split("/")[-1].lower()}
    name = str(r.get("name", ""))
    if "/" in name:
        names.add(slugify(name.split("/")[-1]))
    # MobileRun's display name has a parenthetical old name.
    return any(o.lower() in names or slugify(o) in names for o in only)


def run(args, env=None, root=ROOT):
    if env is None:
        env = dict(os.environ)
        key_file = os.path.expanduser("~/.config/aapb/devto_api_key")
        if not env.get("DEVTO_API_KEY") and os.path.exists(key_file):
            env["DEVTO_API_KEY"] = open(key_file).read().strip()
    reviews = load_reviews(root, args.input, args.review)
    reviews = [r for r in reviews if matches(r, args.only)]
    if not reviews:
        print("No matching reviews.", file=sys.stderr)
        return 1
    state_path = Path(args.state) if args.state else Path(root) / "crossposts.json"
    platforms = args.platform or ["devto", "hashnode"]
    lock = contextlib.nullcontext() if args.dry_run else state_lock(state_path)
    with lock:
        state = read_json(state_path, {"articles": {}})
        if not isinstance(state, dict) or not isinstance(state.get("articles"), dict):
            raise ValueError(f"Invalid state file: {state_path}")
        return process(args, env, reviews, state, state_path, platforms)


def process(args, env, reviews, state, state_path, platforms):
    errors = 0
    written = 0
    attempts = 0
    published_count = 0
    available = []
    for platform in platforms:
        missing = [k for k in REQUIRED[platform] if not env.get(k)]
        if platform == "hashnode" and not args.enable_hashnode_pro:
            print("Hashnode: live API publishing disabled because it requires Hashnode Pro. "
                  "The free option is to paste the generated Markdown into Hashnode's editor.", file=sys.stderr)
            if args.platform and not args.dry_run:
                errors += 1
            continue
        if missing:
            print(f"{platform}: missing {', '.join(missing)}; skipping live publishing.", file=sys.stderr)
            if args.platform and not args.dry_run:
                errors += 1
            continue
        available.append(platform)

    if not args.dry_run and not available:
        print("No publishing platform is ready. Nothing was published.", file=sys.stderr)
        return 2

    for r in reviews:
        if not is_published(r):
            print(f"Skipping unpublished review: {r.get('name', 'unknown')}", file=sys.stderr)
            continue
        key = identity(r)
        record = state["articles"].get(key, {})
        if not args.dry_run:
            pending = [p for p in available if p not in record]
            if not pending:
                print(f"Already recorded: {r.get('name')}")
                for p in available:
                    if record[p].get("status") not in ("published", "draft"):
                        print(f"{p}: previous result is {record[p].get('status')}. Check {p} before clearing this entry in {state_path}.",
                              file=sys.stderr)
                        errors += 1
                continue
        if not args.dry_run and args.limit and attempts >= args.limit:
            break
        try:
            article = build_article(r, offline=args.offline)
        except ValueError as e:
            print(f"Error: {e}", file=sys.stderr)
            errors += 1
            continue

        if args.dry_run:
            if args.output_dir:
                out = Path(args.output_dir)
                out.mkdir(parents=True, exist_ok=True)
                path = out / (article["slug"] + ".md")
                path.write_text(article["markdown"], encoding="utf-8")
                print(f"Dry run: wrote {path}")
            else:
                print(article["markdown"])
            written += 1
            continue

        tried = False
        for platform in list(available):
            if platform not in available:
                continue
            previous = record.get(platform)
            if previous:
                status = previous.get("status")
                print(f"{platform}: {article['slug']} already recorded ({status}); skipping.")
                if status not in ("published", "draft"):
                    print(f"Check {platform} for a possible post before clearing this entry in {state_path}.",
                          file=sys.stderr)
                    errors += 1
                continue
            try:
                if platform == "devto":
                    existing = find_devto(article, env)
                    if existing:
                        record = state["articles"].setdefault(key, {})
                        record[platform] = dict(existing, recorded_at=now(), canonical_url=article["canonical_url"])
                        save_json(state_path, state)
                        print(f"devto: found existing article for {article['slug']}; recorded it.")
                        continue
            except PublishError as e:
                print(f"{platform}: duplicate check failed for {article['slug']}: {e}", file=sys.stderr)
                errors += 1
                continue

            tried = True
            record = state["articles"].setdefault(key, {})
            record[platform] = {"status": "pending", "recorded_at": now(),
                                "canonical_url": article["canonical_url"]}
            save_json(state_path, state)
            try:
                fn = publish_devto if platform == "devto" else publish_hashnode
                result = fn(article, env, draft=args.draft)
            except PublishError as e:
                errors += 1
                if e.uncertain:
                    record[platform]["status"] = "uncertain"
                else:
                    del record[platform]
                    if not record:
                        del state["articles"][key]
                        record = {}
                save_json(state_path, state)
                print(f"{platform}: failed to publish {article['slug']}: {e}", file=sys.stderr)
                # Stop sending to this platform during this run after an error.
                available.remove(platform)
                if not available:
                    return 1
                continue
            record[platform] = dict(result, status="draft" if args.draft else "published",
                                    recorded_at=now(), canonical_url=article["canonical_url"])
            save_json(state_path, state)
            published_count += 1
            print(f"{platform}: {'drafted' if args.draft else 'published'} {article['slug']} {result['url']}".rstrip())
        if tried:
            attempts += 1
    if errors:
        return 1
    if args.dry_run and not written:
        return 1
    return 0


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    source = p.add_mutually_exclusive_group()
    source.add_argument("--input", help="tested_repos.json or another list/dict of reviews")
    source.add_argument("--review", help="one review JSON file")
    p.add_argument("--only", action="append", help="select a tool by name or slug; repeatable")
    p.add_argument("--platform", action="append", choices=["devto", "hashnode"], help="repeatable; default both")
    p.add_argument("--dry-run", action="store_true", help="generate articles without publishing or changing state")
    p.add_argument("--output-dir", help="write dry-run Markdown files to this directory")
    p.add_argument("--offline", action="store_true", help="use saved review JSON instead of reading current Telegram posts")
    p.add_argument("--draft", action="store_true", help="create unpublished drafts on the blogging platforms")
    p.add_argument("--state", help="state file; default: crossposts.json in the repository root")
    p.add_argument("--limit", type=int, default=1,
                   help="maximum reviews to publish per live run (default 1; 0 means unlimited)")
    p.add_argument("--enable-hashnode-pro", action="store_true",
                   help="enable Hashnode API only if the publication already has an approved Pro plan")
    return p


def main(argv=None):
    p = parser()
    args = p.parse_args(argv)
    if args.output_dir and not args.dry_run:
        p.error("--output-dir requires --dry-run")
    if args.limit < 0:
        p.error("--limit must be zero or greater")
    if args.platform:
        args.platform = list(dict.fromkeys(args.platform))
    try:
        return run(args)
    except (OSError, ValueError, RuntimeError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
