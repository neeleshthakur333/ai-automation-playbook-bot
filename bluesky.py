"""Bluesky (AT Protocol) cross-posting helpers. Stdlib only."""
import datetime
import html
import json
import re
import urllib.error
import urllib.request

PDS = "https://bsky.social"
TELEGRAM_LINK = "https://t.me/AIAutomationPlaybook"
MAX_CHARS = 280  # Bluesky hard limit is 300 graphemes; stay under 280


def _post_json(url, payload, token=None, timeout=20):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        # Body may carry an error name/message; it never contains our credentials.
        body = e.read().decode("utf-8", "replace")[:300]
        raise RuntimeError(f"Bluesky HTTP {e.code} from {url.rsplit('/', 1)[-1]}: {body}") from None


def html_to_text(s: str) -> str:
    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.I)
    s = re.sub(r"</p>", "\n", s, flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    return html.unescape(s).strip()


def _shorten(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    cut = text[: max(limit - 3, 0)]
    # Prefer ending on a sentence or word boundary.
    for sep in (". ", "! ", "? ", "\n"):
        i = cut.rfind(sep)
        if i >= limit * 0.5:
            return cut[: i + 1].rstrip()
    i = cut.rfind(" ")
    if i > 0:
        cut = cut[:i]
    return cut.rstrip(" ,;:-") + "..."


def build_bluesky_text(source_text: str = "", override: str = "") -> str:
    """Build a <=280 char teaser that ends with the Telegram link."""
    body = (override.strip() if override else html_to_text(source_text))
    # Drop trailing hashtag-only lines and collapse extra blank lines.
    lines = [ln.rstrip() for ln in body.splitlines()]
    while lines and (not lines[-1].strip() or re.fullmatch(r"(#\w+\s*)+", lines[-1].strip())):
        lines.pop()
    body = "\n".join(lines).strip()
    body = re.sub(r"\n{3,}", "\n\n", body)

    if TELEGRAM_LINK in body:
        if len(body) <= MAX_CHARS:
            return body
        # Keep the link: shorten the part before it.
        before, _, after = body.partition(TELEGRAM_LINK)
        tail = TELEGRAM_LINK + after
        return _shorten(before.rstrip(), MAX_CHARS - len(tail) - 1).rstrip() + " " + tail if len(tail) < MAX_CHARS - 10 else TELEGRAM_LINK
    suffix = "\n\n" + TELEGRAM_LINK
    body = _shorten(body, MAX_CHARS - len(suffix))
    return (body + suffix) if body else TELEGRAM_LINK


def build_facets(text: str):
    """Link facets for every URL in text, using UTF-8 byte offsets."""
    facets = []
    encoded = text.encode("utf-8")
    for m in re.finditer(r"https?://[^\s<>\"]+", text):
        url = m.group(0).rstrip(".,;:!?)")
        start = len(text[: m.start()].encode("utf-8"))
        end = start + len(url.encode("utf-8"))
        assert encoded[start:end].decode("utf-8") == url
        facets.append({
            "index": {"byteStart": start, "byteEnd": end},
            "features": [{"$type": "app.bsky.richtext.facet#link", "uri": url}],
        })
    return facets


def post_to_bluesky(handle: str, app_password: str, text: str) -> str:
    """Create one Bluesky post. Returns the public https://bsky.app/... URL."""
    session = _post_json(f"{PDS}/xrpc/com.atproto.server.createSession",
                         {"identifier": handle, "password": app_password})
    jwt, did = session["accessJwt"], session["did"]
    record = {
        "$type": "app.bsky.feed.post",
        "text": text,
        "facets": build_facets(text),
        "langs": ["en"],
        "createdAt": datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    res = _post_json(f"{PDS}/xrpc/com.atproto.repo.createRecord",
                     {"repo": did, "collection": "app.bsky.feed.post", "record": record}, token=jwt)
    rkey = res["uri"].rsplit("/", 1)[-1]
    return f"https://bsky.app/profile/{handle}/post/{rkey}"
