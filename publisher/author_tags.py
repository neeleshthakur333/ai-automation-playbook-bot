#!/usr/bin/env python3
"""Find verified tool-author accounts and prepare tagged social posts."""
import base64
import re
import sys
import urllib.parse
from pathlib import Path

import bluesky

TOOL_TESTS = Path("/workspace/tool-tests")
BSKY_URL = re.compile(
    r"(?:https?://)?(?:www\.)?bsky\.app/profile/(did:(?:plc|web):[A-Za-z0-9._:%-]+|[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?)",
    re.I)
HANDLE = re.compile(r"(?=.{3,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,62}", re.I)
X_HANDLE = re.compile(r"[A-Za-z0-9_]{1,15}")
GENERIC_DOMAINS = {
    "github.com", "github.io", "gitlab.com", "linktr.ee", "x.com", "twitter.com",
    "youtube.com", "medium.com", "substack.com", "bsky.app", "bsky.social",
    "linkedin.com", "huggingface.co", "npmjs.com", "readthedocs.io",
}


def warn(message):
    print("WARNING: " + message, file=sys.stderr)


def normalise_bluesky(value):
    if not isinstance(value, str):
        raise ValueError("author_bluesky must be a Bluesky handle or profile URL")
    value = value.strip()
    m = BSKY_URL.fullmatch(value.rstrip("/"))
    if m:
        value = m.group(1)
    value = value.removeprefix("@")
    if value.startswith(("did:plc:", "did:web:")):
        return value
    value = value.lower()
    if not HANDLE.fullmatch(value):
        raise ValueError("Invalid Bluesky handle; use a full handle such as author.bsky.social")
    return value


def normalise_x(value):
    if not isinstance(value, str):
        raise ValueError("author_x must be an X handle or profile URL")
    value = value.strip()
    m = re.fullmatch(r"(?:https?://)?(?:www\.)?(?:x\.com|twitter\.com)/@?([A-Za-z0-9_]{1,15})/?", value, re.I)
    if m:
        value = m.group(1)
    value = value.removeprefix("@")
    if not X_HANDLE.fullmatch(value) or value.lower() in {"home", "intent", "share", "search", "i", "hashtag"}:
        raise ValueError("Invalid X handle")
    return value


def validate(spec):
    for field, fn in (("author_bluesky", normalise_bluesky), ("author_x", normalise_x)):
        if field in spec and spec[field] not in (None, ""):
            spec[field] = fn(spec[field])


def bsky_links(text):
    out = []
    for m in BSKY_URL.finditer(text or ""):
        try:
            h = normalise_bluesky(m.group(1).rstrip("."))
        except ValueError:
            continue
        if h not in out:
            out.append(h)
    return out


def domain(value):
    value = (value or "").strip()
    if not value:
        return ""
    if "://" not in value:
        value = "https://" + value
    try:
        host = (urllib.parse.urlsplit(value).hostname or "").lower()
    except ValueError:
        return ""
    return host.removeprefix("www.")


def fetch_json(url, github=False):
    import review_thread as rt
    import json
    headers = {"Accept": "application/json"}
    if github:
        headers["Accept"] = "application/vnd.github+json"
        if rt.gh_token():
            headers["Authorization"] = "Bearer " + rt.gh_token()
    return json.loads(rt.get_bytes(url, headers, timeout=12))


def optional(url, github=False):
    try:
        return fetch_json(url, github)
    except Exception as e:
        code = getattr(e, "code", None)
        if code != 404:
            warn(f"Author lookup failed for {urllib.parse.urlsplit(url).netloc} ({type(e).__name__})")
        return None


def actor(profile, source):
    if not isinstance(profile, dict):
        return None
    did, handle = profile.get("did"), profile.get("handle")
    if not isinstance(did, str) or not did.startswith("did:") or not isinstance(handle, str):
        return None
    if handle == "handle.invalid" or not HANDLE.fullmatch(handle):
        return None
    return {"handle": handle.lower(), "did": did, "source": source}


def profile(handle):
    return optional("https://public.api.bsky.app/xrpc/app.bsky.actor.getProfile?" +
                    urllib.parse.urlencode({"actor": handle}))


def backlink(p, owner, repo_name):
    text = " ".join(str(p.get(k) or "") for k in ("description", "displayName"))
    # A GitHub link to the owner itself or to this repository is corroborating evidence.
    for m in re.finditer(r"(?<![\w.-])(?:https?://)?(?:www\.)?github\.com/([A-Za-z0-9-]+)(?:/([A-Za-z0-9_.-]+))?", text, re.I):
        if m.group(1).lower() != owner.lower():
            continue
        linked_repo = (m.group(2) or "").rstrip(".").lower()
        if linked_repo.endswith(".git"):
            linked_repo = linked_repo[:-4]
        if not linked_repo or linked_repo == repo_name.lower():
            return True
    return False


def github_owner_data(repo):
    key_url = urllib.parse.urlsplit(repo)
    parts = [x for x in key_url.path.split("/") if x]
    if key_url.netloc.lower().removeprefix("www.") != "github.com" or len(parts) < 2:
        return None
    return parts[0], parts[1]


def github_x(user, social):
    found = {}
    values = []
    if isinstance(user, dict) and user.get("twitter_username"):
        values.append(user["twitter_username"])
    if isinstance(social, list):
        for item in social:
            if isinstance(item, dict) and item.get("provider") == "twitter":
                values.append(item.get("url") or "")
    for v in values:
        try:
            h = normalise_x(v)
            found[h.lower()] = h
        except ValueError:
            pass
    return next(iter(found.values())) if len(found) == 1 else None


def find_authors(spec, bluesky_needed=True):
    result = {"bluesky": None, "x": None, "x_source": None}
    if spec.get("author_x"):
        result.update(x=normalise_x(spec["author_x"]), x_source="review JSON")
    manual = spec.get("author_bluesky")
    owner_data = github_owner_data(spec["repo"])

    if bluesky_needed and manual:
        p = profile(normalise_bluesky(manual))
        result["bluesky"] = actor(p, "review JSON")
        if not result["bluesky"]:
            warn("Could not verify the supplied Bluesky author; publishing without a Bluesky tag")

    user, social = None, None
    need_bsky = bluesky_needed and not manual
    need_x = not result["x"]
    if owner_data and (need_bsky or need_x):
        owner, name = owner_data
        gh = "https://api.github.com"
        ou = urllib.parse.quote(owner, safe="")
        user = optional(f"{gh}/users/{ou}", True)
        social = optional(f"{gh}/users/{ou}/social_accounts", True)
        if need_x:
            x = github_x(user, social)
            if x:
                result.update(x=x, x_source="GitHub owner profile")

    if not need_bsky or not owner_data:
        return result

    owner, name = owner_data
    user = user if isinstance(user, dict) else {}
    profile_text = "\n".join(str(user.get(k) or "") for k in ("blog", "bio"))
    if isinstance(social, list):
        profile_text += "\n" + "\n".join(
            str(item.get("url") or "") for item in social if isinstance(item, dict))
    direct = bsky_links(profile_text)
    if direct:
        resolved = {}
        for h in direct[:5]:
            a = actor(profile(h), "GitHub owner profile")
            if a:
                resolved[a["did"]] = a
        if len(resolved) == 1:
            result["bluesky"] = next(iter(resolved.values()))
        elif len(resolved) > 1:
            warn("Several Bluesky accounts are listed on the GitHub profile; not tagging any account")
        return result

    site = domain(user.get("blog"))
    if site in GENERIC_DOMAINS or any(site.endswith("." + d) for d in ("github.io", "bsky.social")):
        site = ""

    cache = {}

    def get(h):
        if h not in cache:
            cache[h] = profile(h)
        return cache[h]

    def corroborated(p):
        if not isinstance(p, dict):
            return False
        h = str(p.get("handle") or "").lower()
        return backlink(p, owner, name) or bool(site and h == site)

    readme = optional(
        f"https://api.github.com/repos/{urllib.parse.quote(owner, safe='')}/{urllib.parse.quote(name, safe='')}/readme",
        True)
    readme_text = ""
    if isinstance(readme, dict) and readme.get("encoding") == "base64":
        try:
            readme_text = base64.b64decode(readme.get("content") or "").decode("utf-8", "replace")
        except ValueError:
            pass

    readme_candidates = {}
    follow_candidates = {}
    for h in bsky_links(readme_text)[:8]:
        p = get(h)
        a = actor(p, "repository README")
        if not a:
            continue
        if corroborated(p):
            readme_candidates[a["did"]] = a
    # README statements such as "Follow us on Bluesky: <link>" are first-party links.
    for line in readme_text.splitlines():
        if not re.search(r"\b(?:follow us|follow me|find us|find me|we are on|we're on|our bluesky|my bluesky|official bluesky)\b", line, re.I):
            continue
        if re.search(r"\b(?:based on|fork(?:ed)? (?:of|from)|credits?|thanks|inspired by|built with)\b", line, re.I):
            continue
        for h in bsky_links(line):
            a = actor(get(h), "repository README")
            if a:
                follow_candidates[a["did"]] = a

    confirmed = {**follow_candidates, **readme_candidates}
    if len(confirmed) == 1:
        result["bluesky"] = next(iter(confirmed.values()))
        return result
    if len(confirmed) > 1:
        warn("Several Bluesky accounts match the README; not tagging any account")
        return result

    queries = [owner]
    real_name = str(user.get("name") or "").strip()
    if real_name and real_name.lower() != owner.lower():
        queries.append(real_name)
    found = {}
    for q in queries:
        data = optional("https://public.api.bsky.app/xrpc/app.bsky.actor.searchActors?" +
                        urllib.parse.urlencode({"q": q, "limit": 10}))
        actors = data.get("actors", []) if isinstance(data, dict) else []
        for item in actors[:10]:
            a = actor(item, "Bluesky search with matching GitHub or website")
            if not a:
                continue
            # Search results may omit descriptions, so read the full profile.
            p = item if corroborated(item) else get(a["did"])
            if corroborated(p):
                verified = actor(p, "Bluesky search with matching GitHub or website")
                if verified:
                    found[verified["did"]] = verified
    if len(found) == 1:
        result["bluesky"] = next(iter(found.values()))
    elif len(found) > 1:
        warn("Several Bluesky search results match this author; not tagging any account")
    return result


def tagged_text(spec, review_url, author):
    import review_thread as rt
    text = rt.bluesky_text(spec, review_url)
    if not author:
        return text
    mention = "@" + author["handle"]
    existing = re.search(r"(?<![\w@./-])" + re.escape(mention) + r"(?![\w-]|\.[\w-])", text, re.I)
    if existing:
        return text

    target = review_url or "https://t.me/AIAutomationPlaybook"
    tag_line = "Author: " + mention

    def append(body):
        return body.rstrip() + "\n" + tag_line

    def fits(t):
        limit = 299 if spec.get("bluesky_text") else 280
        return len(bluesky.graphemes(t)) <= limit and len(t.encode("utf-8")) <= 3000

    result = append(text)
    if fits(result):
        return result
    if spec.get("bluesky_text"):
        warn("Custom Bluesky text is too long to add the author tag; publishing without a tag")
        return text
    tail = "\n" + target + "\n" + tag_line
    head = text.rsplit(target, 1)[0].strip()
    budget = 280 - len(bluesky.graphemes(tail))
    if budget < 10:
        return text
    result = bluesky.shorten(head, budget).rstrip() + tail
    while not fits(result) and budget > 3:
        budget -= 3
        result = bluesky.shorten(head, budget).rstrip() + tail
    return result if fits(result) else text


def facets(text, author):
    result = bluesky.build_facets(text)
    if not author:
        return result
    mention = "@" + author["handle"]
    for m in re.finditer(r"(?<![\w@./-])" + re.escape(mention) + r"(?![\w-]|\.[\w-])", text, re.I):
        start = len(text[:m.start()].encode("utf-8"))
        end = len(text[:m.end()].encode("utf-8"))
        if any(f["index"]["byteStart"] < end and start < f["index"]["byteEnd"] for f in result):
            continue
        result.append({
            "index": {"byteStart": start, "byteEnd": end},
            "features": [{"$type": "app.bsky.richtext.facet#mention", "did": author["did"]}],
        })
    return sorted(result, key=lambda f: f["index"]["byteStart"])


def test_dir(spec):
    candidates = [spec.get("_input_file"), spec.get("photo")]
    root = TOOL_TESTS.resolve()
    for c in candidates:
        if not c:
            continue
        try:
            rel = Path(c).resolve().relative_to(root)
        except ValueError:
            continue
        if len(rel.parts) >= 2:
            return TOOL_TESTS / rel.parts[0]
    slug = re.sub(r"[^a-z0-9._-]+", "-", spec["repo"].rstrip("/").split("/")[-1].lower()).strip("-")
    return TOOL_TESTS / (slug or "tool")


def x_weight(text):
    # X counts every URL as 23 characters; some Unicode characters count as two.
    total = 0
    for part in re.split(r"(https?://\S+)", text):
        if re.fullmatch(r"https?://\S+", part):
            total += 23
        else:
            for c in part:
                n = ord(c)
                total += 1 if (n <= 0x10FF or 0x2000 <= n <= 0x200D or
                               0x2010 <= n <= 0x201F or 0x2032 <= n <= 0x2037) else 2
    return total


def x_text(spec, review_url, x_handle=None):
    verdict = spec.get("verdict") or spec.get("caption") or "We tested this tool hands-on."
    body = f"Tested {spec['name']}. {bluesky.html_to_text(str(verdict))}".strip()
    body = re.sub(r"\s+", " ", body)
    tail = ("\nAuthor: @" + normalise_x(x_handle) if x_handle else "") + "\n" + review_url
    result = body + tail
    if x_weight(result) > 280:
        chars = list(bluesky.graphemes(body))
        while chars and x_weight("".join(chars).rstrip() + "..." + tail) > 280:
            chars.pop()
        cut = "".join(chars).rstrip()
        if " " in cut:
            cut = cut.rsplit(" ", 1)[0].rstrip()
        result = cut + "..." + tail
    return result
