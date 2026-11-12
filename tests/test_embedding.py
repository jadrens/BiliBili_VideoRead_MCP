from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from videoread_mcp.api import APIError, Client, allowed_url, caption_track, comment_page, resolve_video
from videoread_mcp.frame import media_url


def test_official_hosts_only():
    hosts = {"api.bilibili.com"}
    for url in [
        "http://api.bilibili.com/x",
        "https://api.bilibili.com.evil.test/x",
        "https://user@api.bilibili.com/x",
        "https://api.bilibili.com:8080/x",
    ]:
        assert not allowed_url(url, hosts)
    assert allowed_url("https://api.bilibili.com/x", hosts)
    assert media_url("https://upos-sz-mirrorcos.bilivideo.com/video.m4s?token=secret")
    assert not media_url("https://bilivideo.com.evil.test/video.m4s")
    assert not media_url("http://127.0.0.1/video")


def test_comments_preserve_time_order_and_second_page():
    c = Mock()
    c.json.return_value = {
        "page": {"count": 21},
        "hots": [{"rpid": 99}],
        "replies": [{"rpid": 2, "member": {}, "content": {"message": "new"}}],
    }
    result = comment_page(c, 1, sort="time", page_size=20)
    assert [x["rpid"] for x in result["comments"]] == [2]
    assert result["next_page"] == 2
    assert c.json.call_args.args[1]["sort"] == 0


def test_shortlink_cannot_redirect_to_localhost():
    c = Mock()
    c.get.return_value = SimpleNamespace(status_code=302, headers={"Location": "http://127.0.0.1/private"})
    with pytest.raises(APIError, match="Use a Bilibili"):
        resolve_video(c, "https://b23.tv/abc")
    c.json.assert_not_called()


def test_multipart_url_and_av_id():
    c = Mock()
    c.json.return_value = {"bvid": "BV1y8Eu6EExD", "pages": [{"cid": 1, "duration": 10}, {"cid": 2, "duration": 20}]}
    _, part, _ = resolve_video(c, "https://www.bilibili.com/video/BV1y8Eu6EExD/?p=2")
    assert part["cid"] == 2
    resolve_video(c, "av123", page=1)
    assert c.json.call_args.args[1] == {"aid": 123}


def test_caption_ai_label_and_cookie_does_not_reach_cdn(monkeypatch):
    monkeypatch.setattr("videoread_mcp.api.wbi.sign_wbi", lambda params, *args: params)
    c = Mock()
    c.json.return_value = {
        "subtitle": {
            "subtitles": [{"lan": "ai-zh", "lan_doc": "中文", "subtitle_url": "//aisubtitle.hdslb.com/subtitle.json"}]
        }
    }
    c.get.return_value.json.return_value = {"body": [{"from": 1, "to": 2, "content": "test"}]}
    result = caption_track(c, {"bvid": "BV1y8Eu6EExD"}, {"cid": 1})
    assert result["ai_generated"] and result["segments"][0]["start"] == 1
    assert "headers" not in c.get.call_args.kwargs
    c.json.return_value = {"need_login_subtitle": True}
    with pytest.raises(APIError, match="login"):
        caption_track(c, {"bvid": "BV1y8Eu6EExD"}, {"cid": 1})


def test_client_strips_cdn_cookie_and_blocks_redirects(monkeypatch):
    response = Mock(status_code=200)
    response.iter_content.return_value = iter([b"{}"])
    with Client("SESSDATA=secret") as c:
        monkeypatch.setattr(c.session, "get", Mock(return_value=response))
        c.get("https://aisubtitle.hdslb.com/file.json", headers={"Cookie": "SESSDATA=secret"})
        args = c.session.get.call_args.kwargs
        assert not any(k.lower() == "cookie" for k in args["headers"])
        assert args["allow_redirects"] is False
        response.iter_content.return_value = iter([b"12345"])
        with pytest.raises(APIError, match="size limit"):
            c.get("https://api.bilibili.com/x", max_bytes=2)


def test_frame_decoder_limits_and_redacts_stream_url(monkeypatch):
    from contextlib import nullcontext

    from videoread_mcp import frame

    calls = []
    monkeypatch.setattr(frame, "RangeRelay", lambda url: nullcontext("http://127.0.0.1:1/video"))
    monkeypatch.setattr(frame.shutil, "which", lambda name: "/usr/bin/ffmpeg")

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return SimpleNamespace(returncode=1, stdout=b"", stderr=b"https://cdn.bilivideo.com/?signed=secret")

    monkeypatch.setattr(frame.subprocess, "run", run)
    with pytest.raises(APIError) as error:
        frame.extract_frame("https://cdn.bilivideo.com/file?secret=private", 30)
    assert "secret" not in str(error.value) and "private" not in str(error.value)
    command, kwargs = calls[0]
    assert command[command.index("-ss") + 1] == "30"
    assert command[command.index("-protocol_whitelist") + 1] == "http,tcp"
    assert kwargs["timeout"] == 50
    assert not any(k.lower() in {"http_proxy", "https_proxy", "all_proxy"} for k in kwargs["env"])


def test_range_relay_forwards_seek_and_releases_socket(monkeypatch):
    import urllib.error
    import urllib.request

    from videoread_mcp import frame

    response = Mock(status_code=206, headers={"Content-Length": "4", "Content-Range": "bytes 100-103/200"})
    response.iter_content.return_value = iter([b"data"])
    session = Mock()
    session.get.return_value = response
    session.__enter__ = Mock(return_value=session)
    session.__exit__ = Mock(return_value=None)
    monkeypatch.setattr(frame.requests, "Session", Mock(return_value=session))
    relay = frame.RangeRelay("https://cdn.bilivideo.com/video?private=signature")
    with relay as local:
        request = urllib.request.Request(local, headers={"Range": "bytes=100-103"})
        with urllib.request.urlopen(request, timeout=2) as result:
            assert result.status == 206 and result.read() == b"data"
        assert session.get.call_args.kwargs["headers"]["Range"] == "bytes=100-103"
        assert relay.bytes == 4
    assert not relay.thread.is_alive()


def test_caption_rejects_external_subtitle_host(monkeypatch):
    monkeypatch.setattr("videoread_mcp.api.wbi.sign_wbi", lambda params, *args: params)
    c = Mock()
    c.json.return_value = {"subtitle": {"subtitles": [{"lan": "zh", "subtitle_url": "https://evil.test/sub.json"}]}}
    with pytest.raises(APIError, match="subtitle host"):
        caption_track(c, {"bvid": "BV1y8Eu6EExD"}, {"cid": 1})
    c.get.assert_not_called()


@pytest.mark.parametrize("payload", [b"\x80" * 11, b"\x0a\x10abc", b"\x00", b"\x09abc"])
def test_danmaku_parser_rejects_malformed_lengths(payload):
    from videoread_mcp.danmaku import _parse_fields

    with pytest.raises(ValueError):
        _parse_fields(payload)
