"""Timestamp frames using FFmpeg and a bounded, loopback-only CDN range relay.

The relay uses curl's Chrome TLS stack because some Bilibili CDNs reject FFmpeg's
TLS client. Seeking remains random-access; no full-video download is required.
"""

from __future__ import annotations

import math
import os
import secrets
import shutil
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from curl_cffi import requests

from .api import APIError
from .auth import DEFAULT_HEADERS

MAX_BYTES = 64 * 1024 * 1024
MAX_SECONDS = 50


def media_url(url: str) -> bool:
    u = urlsplit(url)
    host = u.hostname or ""
    return (
        u.scheme == "https"
        and u.port in (None, 443)
        and not u.username
        and not u.password
        and any(host.endswith("." + domain) for domain in ("bilivideo.com", "bilivideo.cn", "hdslb.com"))
    )


class RangeRelay:
    def __init__(self, url: str, max_bytes=MAX_BYTES, seconds=MAX_SECONDS):
        if not media_url(url):
            raise APIError("Unsupported Bilibili video CDN host")
        self.url, self.max_bytes = url, max_bytes
        self.deadline = time.monotonic() + seconds
        self.bytes = 0
        self.lock = threading.Lock()
        self.path = "/" + secrets.token_hex(16)
        relay = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_):
                pass

            def do_GET(self):
                if self.path != relay.path:
                    self.send_error(404)
                    return
                started = False
                try:
                    with requests.Session(impersonate="chrome", headers=DEFAULT_HEADERS) as client:
                        headers = {"Range": self.headers.get("Range", "bytes=0-")}
                        response = client.get(
                            relay.url, headers=headers, timeout=15, stream=True, allow_redirects=False
                        )
                        try:
                            if response.status_code not in (200, 206) or time.monotonic() > relay.deadline:
                                self.send_error(502)
                                return
                            self.send_response(response.status_code)
                            for key in ("Content-Length", "Content-Range", "Accept-Ranges", "Content-Type"):
                                if value := response.headers.get(key):
                                    self.send_header(key, value)
                            self.send_header("Connection", "close")
                            self.end_headers()
                            started = True
                            for chunk in response.iter_content():
                                with relay.lock:
                                    relay.bytes += len(chunk)
                                    if relay.bytes > relay.max_bytes or time.monotonic() > relay.deadline:
                                        break
                                self.wfile.write(chunk)
                        finally:
                            response.close()
                except requests.exceptions.RequestException, OSError:
                    if not started:
                        self.send_error(502)
                finally:
                    self.close_connection = True

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return f"http://127.0.0.1:{self.server.server_port}{self.path}"

    def __exit__(self, *_):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


def extract_frame(url: str, timestamp: float, max_width: int = 1280) -> bytes:
    if not math.isfinite(timestamp) or timestamp < 0 or not 320 <= max_width <= 1920:
        raise APIError("Invalid frame timestamp or width")
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        from imageio_ffmpeg import get_ffmpeg_exe

        try:
            ffmpeg = get_ffmpeg_exe()
        except RuntimeError:
            raise APIError("Frame extraction requires FFmpeg on the server") from None
    with RangeRelay(url) as local:
        command = [
            ffmpeg,
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-threads",
            "2",
            "-protocol_whitelist",
            "http,tcp",
            "-rw_timeout",
            "15000000",
            "-f",
            "mov",
            "-ss",
            str(timestamp),
            "-i",
            local,
            "-frames:v",
            "1",
            "-an",
            "-vf",
            f"scale=w='min({max_width},iw)':h=-2",
            "-threads",
            "2",
            "-q:v",
            "3",
            "-f",
            "image2pipe",
            "-vcodec",
            "mjpeg",
            "pipe:1",
        ]
        # FFmpeg only contacts the relay; service-wide proxy settings must not capture loopback.
        env = {k: v for k, v in os.environ.items() if k.lower() not in {"http_proxy", "https_proxy", "all_proxy"}}
        try:
            result = subprocess.run(command, capture_output=True, timeout=MAX_SECONDS, env=env)
        except subprocess.TimeoutExpired:
            raise APIError("Frame extraction timed out; try a lower resolution or another moment") from None
    if result.returncode or not result.stdout.startswith(b"\xff\xd8"):
        raise APIError("Could not decode the requested frame from Bilibili")
    if len(result.stdout) > 4 * 1024 * 1024:
        raise APIError("Frame exceeds the image size limit")
    return result.stdout
