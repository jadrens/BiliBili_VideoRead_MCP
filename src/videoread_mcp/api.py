"""Bounded library API for embedding VideoRead without its MCP 1 server.

Upstream metadata, comment and protobuf parsers are reused. Credentials are explicit,
only official hosts are fetched, and API failures never masquerade as empty results.
"""

from __future__ import annotations

import re
from urllib.parse import parse_qs, urljoin, urlsplit

from curl_cffi import requests

from . import auth, comments, danmaku, extractor, wbi

API = "https://api.bilibili.com"
SUBTITLE_HOSTS = {"aisubtitle.hdslb.com", "i0.hdslb.com", "i1.hdslb.com", "i2.hdslb.com"}
PAGE_HOSTS = {"bilibili.com", "www.bilibili.com", "m.bilibili.com"}


class APIError(ValueError):
    pass


def allowed_url(url: str, hosts: set[str]) -> bool:
    u = urlsplit(url)
    return u.scheme == "https" and u.hostname in hosts and u.port in (None, 443) and not u.username and not u.password


class Client:
    def __init__(self, cookie: str = ""):
        self.cookie = cookie
        self.session = requests.Session(impersonate="chrome", headers=auth.DEFAULT_HEADERS)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.session.close()

    def get(self, url: str, *, params=None, headers=None, max_bytes: int = 4 * 1024 * 1024):
        if not allowed_url(url, {"api.bilibili.com", "b23.tv"} | PAGE_HOSTS | SUBTITLE_HOSTS):
            raise APIError("Only official Bilibili API, page and subtitle hosts are accepted")
        request_headers = dict(headers or {})
        # Never forward account cookies to short links, web pages or subtitle CDNs.
        request_headers = {k: v for k, v in request_headers.items() if k.lower() != "cookie"}
        if urlsplit(url).hostname == "api.bilibili.com" and self.cookie:
            request_headers["Cookie"] = self.cookie
        try:
            # A separate cookie jar per request prevents received cookies crossing host boundaries.
            self.session.cookies.clear()
            response = self.session.get(
                url, params=params, headers=request_headers, timeout=25, allow_redirects=False, stream=True
            )
            try:
                if response.status_code >= 400:
                    raise APIError(f"Bilibili request failed (HTTP {response.status_code})")
                chunks, size = [], 0
                for chunk in response.iter_content():
                    size += len(chunk)
                    if size > max_bytes:
                        raise APIError("Bilibili response exceeds the size limit")
                    chunks.append(chunk)
                response.content = b"".join(chunks)
                return response
            finally:
                response.close()
        except APIError:
            raise
        except requests.exceptions.RequestException:
            raise APIError("Bilibili network request failed; retry later") from None

    def json(self, path: str, params: dict):
        response = self.get(API + path, params=params)
        try:
            body = response.json()
        except ValueError:
            raise APIError("Bilibili returned an invalid API response") from None
        code = body.get("code")
        if code != 0:
            if code == -101:
                raise APIError("Bilibili login required or expired; run main-wrapper --login bilibili")
            if code == 12002:
                raise APIError("This video's comment section is closed")
            raise APIError(f"Bilibili API returned code {code}; access may be restricted or rate limited")
        return body.get("data") or {}


def resolve_video(client: Client, raw: str, page: int | None = None):
    raw = raw.strip()
    if len(raw) > 2048:
        raise APIError("Video link is too long")
    if re.fullmatch(r"BV[0-9A-Za-z]{10}", raw):
        identity = {"bvid": raw}
    elif re.fullmatch(r"(?:av)?[0-9]+", raw):
        identity = {"aid": int(raw.removeprefix("av"))}
    else:
        if raw.startswith(("www.bilibili.com/", "bilibili.com/", "b23.tv/")):
            raw = "https://" + raw
        for _ in range(4):
            if not allowed_url(raw, PAGE_HOSTS | {"b23.tv"}):
                raise APIError("Use a Bilibili video URL, b23.tv short link, BV ID or av ID")
            u = urlsplit(raw)
            if u.hostname != "b23.tv":
                break
            response = client.get(raw)
            if response.status_code not in (301, 302, 303, 307, 308):
                raise APIError("Bilibili short link did not redirect to a video")
            raw = urljoin(raw, response.headers.get("Location", ""))
        else:
            raise APIError("Too many short-link redirects")
        u = urlsplit(raw)
        match = re.fullmatch(r"/video/(BV[0-9A-Za-z]{10}|av[0-9]+)/?", u.path)
        if not match:
            raise APIError("Only ordinary Bilibili video links are supported")
        page = page if page is not None else int(parse_qs(u.query).get("p", [1])[0])
        identity = {"bvid": match[1]} if match[1].startswith("BV") else {"aid": int(match[1][2:])}
    view = client.json("/x/web-interface/view", identity)
    pages = extractor._parse_pages(view)
    page = 1 if page is None else page
    if not 1 <= page <= len(pages):
        raise APIError(f"Part must be between 1 and {len(pages)}")
    part = pages[page - 1]
    url = f"https://www.bilibili.com/video/{view['bvid']}/?p={page}"
    return view, part, extractor.build_meta(view, url)


def comment_page(client: Client, aid: int, sort="hot", page=1, page_size=20, include_replies=False):
    if sort not in comments._SORT_MAP or page < 1 or not 1 <= page_size <= 20:
        raise APIError("Invalid comment sort, page or page_size")
    data = client.json(
        "/x/v2/reply", {"type": 1, "oid": aid, "sort": comments._SORT_MAP[sort], "ps": page_size, "pn": page}
    )
    # Preserve the upstream order. A hot/pinned list must not contaminate newest-first results.
    roots = data.get("replies") or []
    total = (data.get("page") or {}).get("count", 0)
    items = [{"rpid": item.get("rpid"), **comments._parse_item(item, include_replies)} for item in roots]
    return {
        "comments": items,
        "page": page,
        "page_size": page_size,
        "total": total,
        "next_page": page + 1 if roots and page * page_size < total else None,
        "replies_complete": False if include_replies else None,
    }


def caption_track(client: Client, view: dict, part: dict, language: str | None = None):
    params = wbi.sign_wbi({"bvid": view["bvid"], "cid": part["cid"]}, client, auth.DEFAULT_HEADERS)
    data = client.json("/x/player/wbi/v2", params)
    if data.get("need_login_subtitle"):
        raise APIError("Captions require Bilibili login; run main-wrapper --login bilibili")
    tracks = (data.get("subtitle") or {}).get("subtitles") or []
    available = [{"language": s.get("lan"), "title": s.get("lan_doc")} for s in tracks]
    choices = (
        [s for s in tracks if s.get("lan") == language]
        if language
        else sorted(tracks, key=lambda s: extractor._LANG_PRIORITY.get(s.get("lan", ""), 99))
    )
    if not choices:
        return {
            "status": "language_unavailable" if tracks else "unavailable",
            "available_tracks": available,
            "language": None,
            "ai_generated": False,
            "segments": [],
        }
    chosen = choices[0]
    url = urljoin("https://www.bilibili.com/", chosen.get("subtitle_url", ""))
    if not allowed_url(url, SUBTITLE_HOSTS):
        raise APIError("Bilibili returned an unsupported subtitle host")
    body = client.get(url, max_bytes=2 * 1024 * 1024).json()
    items = [
        {"start": float(s["from"]), "end": float(s["to"]), "text": s["content"]}
        for s in body.get("body", [])
        if s.get("content")
    ]
    return {
        "status": "available",
        "available_tracks": available,
        "language": chosen.get("lan"),
        "ai_generated": chosen.get("lan", "").startswith("ai-"),
        "segments": items,
    }


def danmaku_segment(client: Client, aid: int, cid: int, segment_index: int, limit: int):
    if segment_index < 1 or not 1 <= limit <= 2000:
        raise APIError("Invalid danmaku segment or limit")
    response = client.get(
        API + "/x/v2/dm/web/seg.so", params={"type": 1, "oid": cid, "pid": aid, "segment_index": segment_index}
    )
    if response.status_code == 304:
        return {"items": [], "total_in_segment": 0, "sampled": False}
    try:
        parsed = danmaku._parse_dm_seg(response.content)
    except ValueError, IndexError, TypeError:
        raise APIError("Bilibili returned an invalid danmaku response") from None
    items = sorted(
        ({"time": i["time"], "content": i["content"]} for i in parsed if i["pool"] in (0, 1)), key=lambda i: i["time"]
    )
    return {"items": danmaku._sample(items, limit), "total_in_segment": len(items), "sampled": len(items) > limit}
