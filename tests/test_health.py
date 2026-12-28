import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from check_streams import check_stream_url, parse_hls_playlist

MASTER = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=800000\nlow/index.m3u8\n"
MEDIA = "#EXTM3U\n#EXTINF:6.0,\n../seg1.ts\n#EXT-X-ENDLIST\n"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # silence test output
        pass

    def do_GET(self):
        routes = {
            "/master.m3u8": (200, MASTER.encode(), "application/vnd.apple.mpegurl"),
            "/low/index.m3u8": (200, MEDIA.encode(), "application/vnd.apple.mpegurl"),
            "/seg1.ts": (206, b"\x47\x40" + b"x" * 100, "video/mp2t"),
            "/plain.ts": (200, b"\x47\x40" + b"y" * 100, "video/mp2t"),
            "/html": (200, b"<html>hello</html>", "text/html"),
            "/geo.m3u8": (403, b"Geo-restricted: not available in your region", "text/plain"),
            "/forbidden.m3u8": (403, b"Forbidden", "text/plain"),
        }
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/master.m3u8")
            self.end_headers()
            return
        status, body, content_type = routes.get(self.path, (404, b"missing", "text/plain"))
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture(scope="module")
def server():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()


def test_parse_hls_playlist_classification():
    assert parse_hls_playlist(MASTER)["kind"] == "master"
    assert parse_hls_playlist(MEDIA)["first_segment"] == "../seg1.ts"
    assert parse_hls_playlist("<html>")["is_hls"] is False


def test_master_playlist_with_segment_is_playable(server):
    entry = check_stream_url(server + "/master.m3u8", timeout=5)
    assert entry["status"] == "playable"
    assert entry["hls_valid"] is True
    assert entry["verification_level"] == "hls-playlist+segment"
    assert entry["dns_ok"] is True


def test_media_playlist_is_playable(server):
    entry = check_stream_url(server + "/low/index.m3u8", timeout=5)
    assert entry["status"] == "playable"


def test_direct_media_is_reachable_not_playable(server):
    entry = check_stream_url(server + "/plain.ts", timeout=5, is_hls_hint=False)
    assert entry["status"] == "reachable"


def test_html_on_m3u8_url_is_unsupported(server):
    entry = check_stream_url(server + "/html", timeout=5, is_hls_hint=True)
    assert entry["status"] == "unsupported"


def test_geo_restricted_detection(server):
    entry = check_stream_url(server + "/geo.m3u8", timeout=5)
    assert entry["status"] == "geo_restricted"


def test_plain_403_is_unsupported(server):
    entry = check_stream_url(server + "/forbidden.m3u8", timeout=5)
    assert entry["status"] == "unsupported"


def test_404_is_broken(server):
    entry = check_stream_url(server + "/missing.m3u8", timeout=5)
    assert entry["status"] == "broken"


def test_redirect_followed(server):
    entry = check_stream_url(server + "/redirect", timeout=5)
    assert entry["redirects"] >= 1
    assert entry["hls_valid"] is True


def test_dns_failure_classified():
    entry = check_stream_url("https://nonexistent-host-iptv-test.invalid/live.m3u8", timeout=5)
    assert entry["status"] == "broken"
    assert entry["error_class"] == "dns_failure"
