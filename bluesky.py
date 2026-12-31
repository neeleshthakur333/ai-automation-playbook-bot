"""Bluesky (AT Protocol) cross-posting helpers. Stdlib only."""
import datetime
import html
import json
import re
import unicodedata
import urllib.error
import urllib.request

PDS = "https://bsky.social"
TELEGRAM_LINK = "https://t.me/AIAutomationPlaybook"
MAX_CHARS = 280  # Bluesky hard limit is 300 graphemes and 3000 UTF-8 bytes
HARD_GRAPHEMES = 300
HARD_BYTES = 3000


def _post_json(url, payload, token=None, timeout=20):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")[:300]
        raise RuntimeError(f"Bluesky HTTP {e.code} from {url.rsplit('/', 1)[-1]}: {body}") from None


def html_to_text(s: str) -> str:
    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.I)
    s = re.sub(r"</p>", "\n", s, flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    return html.unescape(s).strip()


def graphemes(text: str) -> list[str]:
    """Group common extended grapheme clusters without third-party dependencies."""
    clusters = []
    regional_count = 0
    for c in text:
        cp = ord(c)
        regional = 0x1F1E6 <= cp <= 0x1F1FF
        extend = (
            unicodedata.category(c) in ("Mn", "Mc", "Me")
            or cp == 0x200D
            or 0x1F3FB <= cp <= 0x1F3FF
            or 0xE0020 <= cp <= 0xE007F
            or 0xFE00 <= cp <= 0xFE0F
        )
        joined = bool(clusters) and clusters[-1].endswith("\u200d")
        flag_pair = regional and regional_count % 2 == 1
        crlf = bool(clusters) and clusters[-1].endswith("\r") and c == "\n"
        if clusters and (extend or joined or flag_pair or crlf):
            clusters[-1] += c
        else:
            clusters.append(c)
        regional_count = regional_count + 1 if regional else 0
    return clusters


def _shorten(text: str, limit: int) -> str:
    parts = graphemes(text)
    if len(parts) <= limit:
        return text
    if limit <= 0:
        return ""
    if limit <= 3:
        return "." * limit
    cut = "".join(parts[: limit - 3])
    # Prefer ending on a sentence or word boundary.
    for sep in (". ", "! ", "? ", "\n"):
        i = cut.rfind(sep)
        if i >= 0 and len(graphemes(cut[: i + 1])) >= limit * 0.5:
            return cut[: i + 1].rstrip()
    i = cut.rfind(" ")
    if i > 0:
        cut = cut[:i]
    return cut.rstrip(" ,;:-") + "..."


shorten = _shorten


def build_bluesky_text(source_text: str = "", override: str = "") -> str:
    """Build a <=280 grapheme teaser containing the Telegram link."""
    body = (override.strip() if override else html_to_text(source_text))
    lines = [ln.rstrip() for ln in body.splitlines()]
    while lines and (not lines[-1].strip() or re.fullmatch(r"(#\w+\s*)+", lines[-1].strip())):
        lines.pop()
    body = "\n".join(lines).strip()
    body = re.sub(r"\n{3,}", "\n\n", body)

    def fits(s):
        return len(graphemes(s)) <= MAX_CHARS and len(s.encode("utf-8")) <= HARD_BYTES

    if TELEGRAM_LINK in body:
        if fits(body):
            return body
        before, _, after = body.partition(TELEGRAM_LINK)
        tail = TELEGRAM_LINK + after
        if len(graphemes(tail)) >= MAX_CHARS - 10 or len(tail.encode("utf-8")) > 1000:
            tail = TELEGRAM_LINK
        result = _shorten(before.rstrip(), MAX_CHARS - len(graphemes(tail)) - 1).rstrip()
        result = (result + " " + tail).strip()
    else:
        suffix = "\n\n" + TELEGRAM_LINK
        result = _shorten(body, MAX_CHARS - len(suffix))
        result = (result + suffix) if result else TELEGRAM_LINK

    # A few graphemes with many combining marks can still exceed the byte limit.
    if not fits(result):
        suffix = "\n\n" + TELEGRAM_LINK
        prefix = body.split(TELEGRAM_LINK, 1)[0]
        kept = []
        budget = HARD_BYTES - len((suffix + "...").encode("utf-8"))
        for g in graphemes(prefix)[: MAX_CHARS - len(suffix) - 3]:
            size = len(g.encode("utf-8"))
            if size > budget:
                break
            kept.append(g)
            budget -= size
        result = "".join(kept).rstrip() + "..." + suffix
    return result


def build_facets(text: str):
    """Link facets for full URLs and bare GitHub links, using UTF-8 byte offsets."""
    facets = []
    encoded = text.encode("utf-8")
    pattern = r"""https?://[^\s<>"]+|(?<![\w./@-])github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+"""
    for m in re.finditer(pattern, text):
        url = m.group(0)
        while url:
            if url[-1] in ".,;:!?":
                url = url[:-1]
            elif url[-1] == ")" and url.count(")") > url.count("("):
                url = url[:-1]
            else:
                break
        if not url:
            continue
        start = len(text[: m.start()].encode("utf-8"))
        end = start + len(url.encode("utf-8"))
        assert encoded[start:end].decode("utf-8") == url
        uri = url if url.startswith(("http://", "https://")) else "https://" + url
        facets.append({
            "index": {"byteStart": start, "byteEnd": end},
            "features": [{"$type": "app.bsky.richtext.facet#link", "uri": uri}],
        })
    return facets


def create_post(handle: str, app_password: str, text: str, reply=None, image=None, alt="", facets=None) -> dict:
    """Create a Bluesky post and return uri, cid and public url."""
    if len(graphemes(text)) > HARD_GRAPHEMES or len(text.encode("utf-8")) > HARD_BYTES:
        raise ValueError("Bluesky post exceeds 300 graphemes or 3000 UTF-8 bytes")
    session = _post_json(f"{PDS}/xrpc/com.atproto.server.createSession",
                         {"identifier": handle, "password": app_password})
    jwt, did = session["accessJwt"], session["did"]
    record = {
        "$type": "app.bsky.feed.post",
        "text": text,
        "facets": build_facets(text) if facets is None else facets,
        "langs": ["en"],
        "createdAt": datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    if reply:
        ref = {"uri": reply["uri"], "cid": reply["cid"]}
        root = reply.get("root") or ref
        record["reply"] = {"root": {"uri": root["uri"], "cid": root["cid"]}, "parent": ref}
    if image:
        data, mime, width, height = image
        req = urllib.request.Request(
            f"{PDS}/xrpc/com.atproto.repo.uploadBlob", data=data,
            headers={"Authorization": f"Bearer {jwt}", "Content-Type": mime}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=40) as resp:
                blob = json.loads(resp.read().decode("utf-8"))["blob"]
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"Bluesky image upload failed with HTTP {e.code}") from None
        img = {"image": blob, "alt": alt}
        if width and height:
            img["aspectRatio"] = {"width": width, "height": height}
        record["embed"] = {"$type": "app.bsky.embed.images", "images": [img]}
    res = _post_json(f"{PDS}/xrpc/com.atproto.repo.createRecord",
                     {"repo": did, "collection": "app.bsky.feed.post", "record": record}, token=jwt)
    rkey = res["uri"].rsplit("/", 1)[-1]
    return {"uri": res["uri"], "cid": res["cid"],
            "url": f"https://bsky.app/profile/{handle}/post/{rkey}"}


def post_to_bluesky(handle: str, app_password: str, text: str, reply=None, on_created=None) -> str:
    """Create one Bluesky post. Returns the public https://bsky.app/... URL."""
    res = create_post(handle, app_password, text, reply=reply)
    if on_created:
        on_created(res)
    return res["url"]
