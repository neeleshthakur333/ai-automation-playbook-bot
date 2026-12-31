"""Automatic threading for older review publishers that reuse publish_brijr_review."""
import copy
import html
import json
import re
import sys
from email.parser import BytesParser
from email.policy import default

import review_thread as rt

_photos = {}


def take_markup(data):
    """Remove a keyboard and return its URL destinations."""
    markup = data.pop("reply_markup", None)
    if isinstance(markup, str):
        markup = json.loads(markup)
    if not isinstance(markup, dict):
        return []
    return [button["url"] for row in markup.get("inline_keyboard", [])
            for button in row if button.get("url")]


def add_links(text, links, mode):
    for link in links:
        text = rt.with_repo_link(text, link, mode)
    return text


def multipart_without_markup(data, boundary, fields, repo=None):
    """Remove keyboards while preserving binary photo data."""
    marker = ("--" + boundary).encode()
    parts = []
    for part in data.split(marker):
        header = part.partition(b"\r\n\r\n")[0]
        if b'name="reply_markup"' in header:
            continue
        parts.append(part)
    links = ([repo] if repo else []) + take_markup({"reply_markup": fields.get("reply_markup")})
    if not links:
        return marker.join(parts)
    caption = fields.get("caption", "")
    mode = str(fields.get("parse_mode") or "").upper()
    linked = add_links(caption, links, mode)
    plain = rt.bluesky.html_to_text(linked) if mode == "HTML" else linked
    if len(plain.encode("utf-16-le")) // 2 > 1024 or linked == caption:
        return marker.join(parts)
    for i, part in enumerate(parts):
        header, sep, _ = part.partition(b"\r\n\r\n")
        if sep and b'name="caption"' in header:
            parts[i] = header + sep + linked.encode("utf-8") + b"\r\n"
            return marker.join(parts)
    result = marker.join(parts)
    close = marker + b"--\r\n"
    if not result.endswith(close):
        raise RuntimeError("Could not add a link to multipart photo")
    addition = marker + b'\r\nContent-Disposition: form-data; name="caption"\r\n\r\n'
    return result[:-len(close)] + addition + linked.encode("utf-8") + b"\r\n" + close


def current():
    main = sys.modules.get("__main__")
    if main is None:
        return None
    g = vars(main)
    review = g.get("review")
    repo = g.get("REPO") or g.get("repo_url")
    if not isinstance(repo, str) or not repo.startswith("http"):
        repo = ""
        for source in (review, g.get("bs")):
            if isinstance(source, str):
                m = re.search(r"https?://(?:www\.)?github\.com/[\w.-]+/[\w.-]+", source)
                if m:
                    repo = m.group(0).rstrip(".")
                    break
    if not repo or not isinstance(review, str):
        return None
    return repo, review, g


def is_channel(chat):
    return str(chat) in ("@AIAutomationPlaybook", "-1005739046468")


def announcement(repo):
    return rt.find_announcement(repo)


def target(repo, ann, g):
    original = (ann.get("telegram") or {}).get("message_id")
    if original:
        return original
    key = rt.key_for(repo)
    if key in _photos:
        return _photos[key]
    state = g.get("state") or {}
    photo = state.get("tg_photo") if isinstance(state, dict) else None
    return (photo or {}).get("id")


def parse_parts(data, headers):
    ctype = next((v for k, v in (headers or {}).items() if k.lower() == "content-type"), "")
    if not isinstance(data, bytes) or "multipart/form-data" not in ctype:
        return None
    boundary = ctype.split("boundary=", 1)[-1].strip().strip('"')
    parsed = BytesParser(policy=default).parsebytes(
        b"Content-Type: " + ctype.encode() + b"\r\nMIME-Version: 1.0\r\n\r\n" + data)
    fields = {}
    for part in parsed.iter_parts():
        name = part.get_param("name", header="content-disposition")
        if name and not part.get_filename():
            fields[name] = part.get_payload(decode=True).decode("utf-8", "replace")
    return boundary, fields


def prepare(url, data, headers):
    """Return possibly modified request data and context for after the request."""
    if "api.telegram.org/" not in url:
        return data, None
    method = url.rsplit("/", 1)[-1]
    if method not in ("sendPhoto", "sendMessage"):
        return data, None
    ctx = current()
    if not ctx:
        # Older publishers can also send channel messages outside the review flow.
        if isinstance(data, dict):
            if is_channel(data.get("chat_id", "")) and "reply_markup" in data:
                data = dict(data)
                links = take_markup(data)
                field = "caption" if method == "sendPhoto" else "text"
                data[field] = add_links(data.get(field, ""), links, data.get("parse_mode", ""))
        else:
            parts = parse_parts(data, headers)
            if parts and is_channel(parts[1].get("chat_id", "")) and "reply_markup" in parts[1]:
                data = multipart_without_markup(data, parts[0], parts[1])
        return data, None
    repo, review, g = ctx
    if method == "sendMessage":
        if not isinstance(data, dict):
            return data, None
        # Leave unrelated messages, such as welcome posts, unchanged.
        if data.get("text") != review:
            return data, None
    if isinstance(data, dict) and str(data.get("chat_id", "")) not in ("", "@AIAutomationPlaybook", "-1005739046468"):
        return data, None

    ann = announcement(repo)
    reply_to = target(repo, ann, g)
    key = rt.key_for(repo)

    if method == "sendPhoto":
        parts = parse_parts(data, headers)
        if parts:
            boundary, fields = parts
            data = multipart_without_markup(data, boundary, fields, repo)
            if "reply_parameters" not in fields and "reply_to_message_id" not in fields and reply_to:
                close = f"--{boundary}--\r\n".encode()
                if not data.endswith(close):
                    raise RuntimeError("Could not add threading to multipart photo")
                additions = {"reply_parameters": rt.reply(reply_to)}
                extra = b"".join(
                    f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{json.dumps(v, ensure_ascii=False)}\r\n'.encode()
                    for k, v in additions.items())
                data = data[:-len(close)] + extra + close
        elif isinstance(data, dict):
            data = dict(data)
            links = [repo] + take_markup(data)
            mode = str(data.get("parse_mode") or "").upper()
            linked = add_links(data.get("caption", ""), links, mode)
            plain = rt.bluesky.html_to_text(linked) if mode == "HTML" else linked
            if len(plain.encode("utf-16-le")) // 2 <= 1024:
                data["caption"] = linked
            if reply_to and "reply_parameters" not in data and "reply_to_message_id" not in data:
                data["reply_parameters"] = rt.reply(reply_to)
        return data, {"method": method, "key": key}

    data = dict(data)
    extra_links = take_markup(data)
    if reply_to and "reply_parameters" not in data and "reply_to_message_id" not in data:
        data["reply_parameters"] = rt.reply(reply_to)
    mode = str(data.get("parse_mode") or "").upper()
    if mode == "HTML":
        body = review
    elif mode in ("MARKDOWN", "MARKDOWNV2"):
        # Preserve older Markdown messages rather than changing their interpretation.
        body = None
    else:
        body = html.escape(review, quote=False)
    if body is not None:
        name = repo.rstrip("/").split("/")[-1]
        formatted = rt.render({"name": name, "repo": repo, "body_html": body}, ann)
        if rt.length(formatted) > 4096:
            raise ValueError("Telegram review is too long after adding the review template; use post.py --review")
        data["text"] = formatted
        data["parse_mode"] = "HTML"
    if body is None:
        data["text"] = add_links(data["text"], [repo] + extra_links, mode)
    else:
        data["text"] = add_links(data["text"], extra_links, "HTML")
    if body is not None and rt.length(data["text"]) > 4096:
        raise ValueError("Telegram review is too long after adding links")
    return data, {"method": method, "key": key, "repo": repo, "text": data["text"], "html": data.get("parse_mode") == "HTML"}


def complete(ctx, result):
    if not ctx or not isinstance(result, dict) or not result.get("ok"):
        return
    mid = (result.get("result") or {}).get("message_id")
    if not mid:
        return
    if ctx["method"] == "sendPhoto":
        _photos[ctx["key"]] = mid
        return
    try:
        import bluesky
        current_ctx = current()
        photo_id = _photos.get(ctx["key"])
        if not photo_id and current_ctx:
            photo_id = ((current_ctx[2].get("state") or {}).get("tg_photo") or {}).get("id")
        repo = ctx["repo"]
        state = {"tg_review": {"id": mid, "url": f"https://t.me/AIAutomationPlaybook/{mid}"},
                 "rendered_review": ctx["text"] if ctx["html"] else html.escape(ctx["text"])}
        if photo_id:
            state["tg_photo"] = {"id": photo_id, "url": f"https://t.me/AIAutomationPlaybook/{photo_id}"}
        rt.sync_review({"repo": repo, "name": repo.rstrip("/").split("/")[-1]}, state)
    except Exception as e:
        rt.warn(f"Could not sync older publisher's review context ({type(e).__name__})")


def bluesky_data(method, data):
    if method != "com.atproto.repo.createRecord" or not isinstance(data, dict):
        return data
    if data.get("collection") != "app.bsky.feed.post":
        return data
    ctx = current()
    if not ctx:
        return data
    repo, _, g = ctx
    record = data.get("record") or {}
    if record.get("reply") or record.get("text") != g.get("bs"):
        return data
    parent = rt.verify_bluesky_parent(announcement(repo).get("bluesky"))
    if not parent:
        return data
    out = copy.deepcopy(data)
    ref = {"uri": parent["uri"], "cid": parent["cid"]}
    out["record"]["reply"] = {"root": parent.get("root") or ref, "parent": ref}
    return out
