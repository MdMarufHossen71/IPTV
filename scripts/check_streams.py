#!/usr/bin/env python3
"""Independent per-stream health checker.

For every stream URL in channels.json this checker, with verified TLS and
bounded concurrency/timeouts:

* resolves DNS,
* opens the URL following a limited number of redirects,
* records the HTTP status and latency,
* validates HLS playlists (#EXTM3U) and, when a media/variant segment is
  listed, probes that segment with a tiny ranged request,
* classifies the distinct outcomes reachable / hls-valid / playable /
  geo-restricted / unsupported / unverified / broken.

HTTP 200 alone is never reported as playable. "playable" here means the
playlist (or media) and at least one referenced segment were reachable; it
does not decode video, and the verification_level field says exactly what
was tested.

Outputs (stable, machine-readable):
    reports/stream-status.json   per-stream + per-channel results
    reports/stream-status.csv    flat spreadsheet view
    reports/health-report.json   aggregate monitoring report

By default the checker also folds results back into channels.json
(per-stream status/latency/failure_count/last_checked) and regenerates both
playlists, so the published preferred stream can change after repeated
failures -- but a channel is only marked offline when *all* eligible
streams have repeatedly failed (see scripts/streams.py).

Usage:
    python scripts/check_streams.py [--limit N] [--concurrency N]
                                    [--timeout S] [--no-update-channels]
Backward compatible: a bare integer positional argument limits channels.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import socket
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from streams import (  # noqa: E402
    HEALTH_BROKEN,
    HEALTH_GEO_RESTRICTED,
    HEALTH_HLS_VALID,
    HEALTH_PLAYABLE,
    HEALTH_REACHABLE,
    HEALTH_UNSUPPORTED,
    HEALTH_UNVERIFIED,
    WORKING_HEALTH,
    apply_health_to_streams,
    finalize_channel_streams,
    load_maintenance_config,
)

CHECKER_VERSION = "2.0.0"
USER_AGENT = "IPTV-StreamChecker/2.0 (+https://github.com/MdMarufHossen71/IPTV)"
MAX_BODY_BYTES = 256 * 1024
SEGMENT_PROBE_BYTES = 4096

_GEO_HINTS = (
    "geo",
    "region",
    "your country",
    "not available in",
    "blocked in",
    "outside",
    "territory",
)


def utc_now_iso() -> str:
    override = os.environ.get("IPTV_GENERATED_AT", "").strip()
    if override:
        return override
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class _CountingRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, max_redirects: int) -> None:
        super().__init__()
        self.max_redirects = max_redirects
        self.count = 0

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        self.count += 1
        if self.count > self.max_redirects:
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _hints_geo(text: str) -> bool:
    lowered = (text or "").lower()
    return any(hint in lowered for hint in _GEO_HINTS)


def parse_hls_playlist(text: str) -> dict:
    """Classify playlist text: master/media/invalid + first segment URL."""
    if not text:
        return {"kind": "empty", "is_hls": False, "first_segment": ""}
    stripped = text.lstrip("\ufeff \t\r\n")
    if not stripped.startswith("#EXTM3U"):
        return {"kind": "not_hls", "is_hls": False, "first_segment": ""}
    first_segment = ""
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        first_segment = line
        break
    kind = "master" if "#EXT-X-STREAM-INF" in text else "media"
    return {"kind": kind, "is_hls": True, "first_segment": first_segment}


def _read_limited(response, limit: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while total < limit:
        chunk = response.read(min(64 * 1024, limit - total))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    return b"".join(chunks)


def _fetch(url: str, *, timeout: float, max_redirects: int, ranged: bool = False):
    """Fetch with verified TLS. Returns (status, headers, body, final_url, redirects)."""
    handler = _CountingRedirectHandler(max_redirects)
    opener = urllib.request.build_opener(handler, urllib.request.HTTPSHandler(context=ssl.create_default_context()))
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/vnd.apple.mpegurl, application/x-mpegURL, video/*, */*",
        "Accept-Encoding": "identity",
    }
    if ranged:
        headers["Range"] = f"bytes=0-{SEGMENT_PROBE_BYTES - 1}"
    request = urllib.request.Request(url, headers=headers)
    with opener.open(request, timeout=timeout) as response:
        body = _read_limited(response, MAX_BODY_BYTES if not ranged else SEGMENT_PROBE_BYTES)
        status = int(getattr(response, "status", 200) or 200)
        final_url = response.geturl()
        return status, dict(response.headers.items()), body, final_url, handler.count


def check_stream_url(
    url: str,
    *,
    timeout: float = 10.0,
    max_redirects: int = 5,
    is_hls_hint: bool | None = None,
    probe_segment: bool = True,
) -> dict:
    """Check one URL and return a classified health entry (no IO side effects)."""
    started = time.monotonic()
    entry: dict = {
        "url": url,
        "status": HEALTH_UNVERIFIED,
        "verification_level": "none",
        "latency_ms": None,
        "http_status": None,
        "error_class": "",
        "detail": "",
        "hls_valid": False,
        "segment_checked": False,
        "redirects": 0,
        "final_host": "",
        "dns_ok": False,
        "tls_ok": False,
    }
    if not url or not isinstance(url, str):
        entry.update(status=HEALTH_BROKEN, error_class="invalid_url", detail="Empty URL")
        return entry

    parsed = urllib.parse.urlsplit(url)
    host = parsed.hostname or ""
    if parsed.scheme not in ("http", "https") or not host:
        entry.update(status=HEALTH_UNSUPPORTED, error_class="unsupported_scheme", detail=f"Scheme: {parsed.scheme or '(none)'}")
        return entry

    # DNS first, so DNS failures are distinguishable from HTTP failures.
    try:
        socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), proto=socket.IPPROTO_TCP)
        entry["dns_ok"] = True
    except (socket.gaierror, UnicodeError) as exc:
        entry.update(
            status=HEALTH_BROKEN,
            error_class="dns_failure",
            detail=f"DNS lookup failed for {host}: {exc}",
            latency_ms=int((time.monotonic() - started) * 1000),
        )
        return entry
    except OSError as exc:
        entry.update(
            status=HEALTH_BROKEN,
            error_class="dns_failure",
            detail=str(exc),
            latency_ms=int((time.monotonic() - started) * 1000),
        )
        return entry

    try:
        status, headers, body, final_url, redirects = _fetch(
            url, timeout=timeout, max_redirects=max_redirects
        )
    except ssl.SSLCertVerificationError as exc:  # certificate verify failure
        entry.update(
            status=HEALTH_BROKEN,
            error_class="tls_certificate",
            detail=f"TLS certificate verification failed: {exc}",
            latency_ms=int((time.monotonic() - started) * 1000),
        )
        return entry
    except ssl.SSLError as exc:
        entry.update(
            status=HEALTH_BROKEN,
            error_class="tls_failure",
            detail=f"TLS error: {exc}",
            latency_ms=int((time.monotonic() - started) * 1000),
        )
        return entry
    except urllib.error.HTTPError as exc:
        latency = int((time.monotonic() - started) * 1000)
        try:
            body_text = exc.read(8192).decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            body_text = ""
        entry["http_status"] = int(exc.code)
        entry["latency_ms"] = latency
        entry["final_host"] = host
        if exc.code == 403 and _hints_geo(body_text):
            entry.update(status=HEALTH_GEO_RESTRICTED, error_class="geo_restricted", detail=f"HTTP 403 with region hint: {body_text.strip()[:160]}")
        elif exc.code == 403:
            entry.update(status=HEALTH_UNSUPPORTED, error_class="http_forbidden", detail="HTTP 403 (hotlink/authorization protection or geo policy)")
        elif exc.code in (401, 407):
            entry.update(status=HEALTH_UNSUPPORTED, error_class="http_auth_required", detail=f"HTTP {exc.code} requires credentials; not published as playable")
        elif 400 <= exc.code < 500:
            entry.update(status=HEALTH_BROKEN, error_class=f"http_{exc.code}", detail=f"HTTP {exc.code}")
        else:
            entry.update(status=HEALTH_BROKEN, error_class=f"http_{exc.code}", detail=f"HTTP {exc.code}")
        return entry
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        latency = int((time.monotonic() - started) * 1000)
        if isinstance(reason, TimeoutError) or "timed out" in str(reason).lower():
            entry.update(status=HEALTH_BROKEN, error_class="timeout", detail=f"Timed out after {timeout}s", latency_ms=latency)
        elif isinstance(reason, ConnectionRefusedError) or "refused" in str(reason).lower():
            entry.update(status=HEALTH_BROKEN, error_class="connection_refused", detail=str(reason), latency_ms=latency)
        elif isinstance(reason, ssl.SSLError):
            entry.update(status=HEALTH_BROKEN, error_class="tls_failure", detail=str(reason), latency_ms=latency)
        else:
            entry.update(status=HEALTH_BROKEN, error_class="connection_error", detail=str(reason)[:200], latency_ms=latency)
        return entry
    except (TimeoutError, socket.timeout) as exc:
        entry.update(
            status=HEALTH_BROKEN,
            error_class="timeout",
            detail=f"Timed out after {timeout}s: {exc}",
            latency_ms=int((time.monotonic() - started) * 1000),
        )
        return entry
    except OSError as exc:
        entry.update(
            status=HEALTH_BROKEN,
            error_class="connection_error",
            detail=str(exc)[:200],
            latency_ms=int((time.monotonic() - started) * 1000),
        )
        return entry

    latency = int((time.monotonic() - started) * 1000)
    entry["latency_ms"] = latency
    entry["http_status"] = status
    entry["redirects"] = redirects
    if parsed.scheme == "https":
        entry["tls_ok"] = True
    try:
        entry["final_host"] = urllib.parse.urlsplit(final_url).hostname or host
    except ValueError:
        entry["final_host"] = host

    if redirects > max_redirects:
        entry.update(status=HEALTH_BROKEN, error_class="too_many_redirects", detail=f"Exceeded {max_redirects} redirects")
        return entry

    if not (200 <= status < 400):
        entry.update(status=HEALTH_BROKEN, error_class=f"http_{status}", detail=f"HTTP {status}")
        return entry

    looks_hls = is_hls_hint if is_hls_hint is not None else (".m3u8" in url.lower())
    text = body.decode("utf-8", errors="replace") if body else ""
    playlist = parse_hls_playlist(text)
    content_type = str(headers.get("Content-Type") or headers.get("content-type") or "").lower()

    if playlist["is_hls"]:
        entry["hls_valid"] = True
        entry["status"] = HEALTH_HLS_VALID
        entry["verification_level"] = "hls-playlist"
        entry["detail"] = f"HLS {playlist['kind']} playlist reachable (HTTP {status})"
        segment_ref = playlist.get("first_segment") or ""
        if probe_segment and segment_ref:
            segment_url = urllib.parse.urljoin(final_url, segment_ref)
            entry["segment_checked"] = True
            try:
                seg_status, _seg_headers, seg_body, _seg_final, _seg_redir = _fetch(
                    segment_url, timeout=timeout, max_redirects=max_redirects, ranged=True
                )
            except Exception as exc:  # noqa: BLE001 - segment failure keeps hls-valid, not playable
                entry["detail"] = f"HLS playlist OK; media segment probe failed ({type(exc).__name__})"
                return entry
            if 200 <= seg_status < 400 and seg_body:
                entry["status"] = HEALTH_PLAYABLE
                entry["verification_level"] = "hls-playlist+segment"
                entry["detail"] = (
                    f"HLS {playlist['kind']} playlist and a media segment were reachable "
                    f"(HTTP {status}/{seg_status}); video decoding was not tested"
                )
            else:
                entry["detail"] = f"HLS playlist OK; media segment returned HTTP {seg_status}"
        return entry

    if looks_hls:
        entry.update(
            status=HEALTH_UNSUPPORTED,
            error_class="unexpected_content",
            detail=f"Expected an HLS playlist but received content-type '{content_type or 'unknown'}' without #EXTM3U",
        )
        entry["verification_level"] = "http"
        return entry

    # Direct (non-HLS) media URL.
    if body:
        entry.update(
            status=HEALTH_REACHABLE,
            verification_level="http",
            detail=f"HTTP {status} with {len(body)} bytes received; not an HLS playlist",
        )
    else:
        entry.update(
            status=HEALTH_REACHABLE,
            verification_level="http-headers",
            detail=f"HTTP {status} with empty body",
        )
    return entry


def _load_previous_failures(path: Path) -> dict[str, int]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    failures: dict[str, int] = {}
    streams = data.get("streams") if isinstance(data, dict) else None
    if isinstance(streams, dict):
        for url, entry in streams.items():
            if isinstance(entry, dict):
                if entry.get("status") == HEALTH_BROKEN and isinstance(entry.get("failure_count"), int):
                    failures[str(url)] = int(entry["failure_count"])
                elif entry.get("stream_id"):
                    failures[str(entry["stream_id"])] = int(entry.get("failure_count") or 0)
    return failures


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
        handle.write("\n")


def run_checks(
    channels: list[dict],
    *,
    concurrency: int = 12,
    timeout: float = 10.0,
    max_redirects: int = 5,
    previous_failures: dict[str, int] | None = None,
    checked_at: str | None = None,
    progress=None,
) -> dict:
    """Check every stream of every channel. Returns the status report dict."""
    checked_at = checked_at or utc_now_iso()
    previous_failures = previous_failures or {}
    tasks: list[tuple[str, dict, dict]] = []
    for channel in channels:
        channel_id = str(channel.get("id") or "")
        streams = channel.get("streams")
        if not (isinstance(streams, list) and streams):
            streams = [
                {"url": channel.get("url"), "stream_id": "", "protocol": channel.get("format", "")},
                *[{"url": u, "stream_id": ""} for u in (channel.get("fallback_urls") or [])],
            ]
        for stream in streams:
            if isinstance(stream, dict) and stream.get("url"):
                tasks.append((channel_id, stream, channel))

    results_by_url: dict[str, dict] = {}
    completed = 0

    def _check(task):
        _channel_id, stream, _channel = task
        url = str(stream["url"])
        is_hls_hint = (str(stream.get("protocol") or "") == "hls") or (".m3u8" in url.lower())
        entry = check_stream_url(url, timeout=timeout, max_redirects=max_redirects, is_hls_hint=is_hls_hint)
        entry["stream_id"] = str(stream.get("stream_id") or "")
        entry["channel_id"] = str(_channel.get("id") or "")
        entry["checked_at"] = checked_at
        entry["last_checked"] = checked_at
        prev_failures = previous_failures.get(url)
        if prev_failures is None and entry["stream_id"]:
            prev_failures = previous_failures.get(entry["stream_id"])
        if entry["status"] == HEALTH_BROKEN:
            entry["failure_count"] = int(prev_failures or 0) + 1
        elif entry["status"] in WORKING_HEALTH:
            entry["failure_count"] = 0
        else:
            entry["failure_count"] = int(prev_failures or 0) if prev_failures is not None else int(stream.get("failure_count") or 0)
        entry["is_hls"] = bool(is_hls_hint)
        return entry

    if tasks:
        workers = max(1, min(concurrency, len(tasks)))
        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = {executor.submit(_check, task): task for task in tasks}
            for future in as_completed(futures):
                entry = future.result()
                results_by_url[entry["url"]] = entry
                completed += 1
                if progress:
                    progress(completed, len(tasks), entry)

    config = load_maintenance_config(ROOT / "data" / "maintenance.json")
    channel_summaries: dict[str, dict] = {}
    for channel in channels:
        channel_id = str(channel.get("id") or "")
        streams = channel.get("streams") or []
        if not (isinstance(streams, list) and streams):
            streams = [{"url": channel.get("url")}, *[{"url": u} for u in (channel.get("fallback_urls") or [])]]
        health_for = {}
        for stream in streams:
            if isinstance(stream, dict) and stream.get("url") in results_by_url:
                found = results_by_url[str(stream["url"])]
                health_for[str(stream["url"])] = found
                if stream.get("stream_id"):
                    health_for[str(stream["stream_id"])] = found
        updated = apply_health_to_streams(
            [s for s in streams if isinstance(s, dict) and s.get("url")],
            health_for,
            now_iso=checked_at,
        )
        _ranked, _preferred, availability = finalize_channel_streams(updated, now_iso=checked_at, config=config)
        channel_summaries[channel_id] = {
            "status": availability.get("status", HEALTH_UNVERIFIED),
            "checked_at": checked_at,
            "streams": [
                {
                    "stream_id": s.get("stream_id", ""),
                    "url": s.get("url", ""),
                    "status": s.get("status", HEALTH_UNVERIFIED),
                    "latency_ms": s.get("latency_ms"),
                    "failure_count": s.get("failure_count", 0),
                    "error_class": s.get("error_class", ""),
                }
                for s in updated
            ],
        }

    status_counts: dict[str, int] = {}
    error_counts: dict[str, int] = {}
    latencies: list[int] = []
    for entry in results_by_url.values():
        status_counts[entry["status"]] = status_counts.get(entry["status"], 0) + 1
        if entry.get("error_class"):
            error_counts[entry["error_class"]] = error_counts.get(entry["error_class"], 0) + 1
        if isinstance(entry.get("latency_ms"), (int, float)):
            latencies.append(int(entry["latency_ms"]))

    availability_counts: dict[str, int] = {}
    for summary in channel_summaries.values():
        availability_counts[summary["status"]] = availability_counts.get(summary["status"], 0) + 1

    return {
        "schema_version": 1,
        "checker_version": CHECKER_VERSION,
        "generated_at": checked_at,
        "channels_checked": len(channels),
        "streams_checked": len(results_by_url),
        "status_counts": status_counts,
        "channel_availability_counts": availability_counts,
        "error_class_counts": error_counts,
        "latency_ms": {
            "min": min(latencies) if latencies else None,
            "max": max(latencies) if latencies else None,
            "avg": round(sum(latencies) / len(latencies)) if latencies else None,
        },
        "streams": {url: entry for url, entry in sorted(results_by_url.items())},
        "channels": channel_summaries,
    }


def update_channels_file(channels_path: Path, checked_at: str) -> int:
    """Fold the latest stream-status.json into channels.json + playlists."""
    from parse_m3u import generate_all_streams_m3u, generate_m3u

    status_path = ROOT / "reports" / "stream-status.json"
    report = _read_json(status_path, None)
    if not isinstance(report, dict):
        return 0
    health_for: dict[str, dict] = {}
    streams_map = report.get("streams")
    if isinstance(streams_map, dict):
        for url, entry in streams_map.items():
            if isinstance(entry, dict):
                health_for[str(url)] = entry
                if entry.get("stream_id"):
                    health_for[str(entry["stream_id"])] = entry
    channels = _read_json(channels_path, [])
    if not isinstance(channels, list):
        return 0
    config = load_maintenance_config(ROOT / "data" / "maintenance.json")
    for channel in channels:
        if not isinstance(channel, dict):
            continue
        streams = channel.get("streams") or []
        if not (isinstance(streams, list) and streams):
            continue
        channel["streams"] = apply_health_to_streams(streams, health_for, now_iso=checked_at)
        _ranked, preferred_id, availability = finalize_channel_streams(
            channel["streams"], now_iso=checked_at, config=config
        )
        channel["streams"] = _ranked
        channel["preferred_stream_id"] = preferred_id
        if _ranked:
            channel["url"] = _ranked[0]["url"]
            channel["fallback_urls"] = [s["url"] for s in _ranked[1:]]
        channel["channel_availability"] = availability
        channel["status"] = {"available": "live", "offline": "offline", "degraded": "degraded"}.get(
            availability.get("status"), "unverified"
        )
    _write_json(channels_path, channels)
    playlist = generate_m3u(channels, epg_url=os.environ.get("IPTV_PUBLIC_BASE_URL","https://iptv.pages.dev/").rstrip("/")+"/epg.xml")
    (ROOT / "playlist.m3u").write_text(playlist, encoding="utf-8", newline="\n")
    all_playlist = generate_all_streams_m3u(
        channels, epg_url=os.environ.get("IPTV_PUBLIC_BASE_URL","https://iptv.pages.dev/").rstrip("/")+"/epg.xml"
    )
    (ROOT / "playlist-all.m3u").write_text(all_playlist, encoding="utf-8", newline="\n")
    return len(channels)


def write_reports(report: dict, *, channels_path: Path | None = None) -> None:
    reports_dir = ROOT / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    _write_json(reports_dir / "stream-status.json", report)

    csv_path = reports_dir / "stream-status.csv"
    with csv_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            [
                "channel_id",
                "stream_id",
                "url",
                "status",
                "verification_level",
                "http_status",
                "latency_ms",
                "error_class",
                "failure_count",
                "hls_valid",
                "segment_checked",
                "redirects",
                "checked_at",
                "detail",
            ]
        )
        for entry in report.get("streams", {}).values():
            writer.writerow(
                [
                    entry.get("channel_id", ""),
                    entry.get("stream_id", ""),
                    entry.get("url", ""),
                    entry.get("status", ""),
                    entry.get("verification_level", ""),
                    entry.get("http_status", ""),
                    entry.get("latency_ms", ""),
                    entry.get("error_class", ""),
                    entry.get("failure_count", ""),
                    entry.get("hls_valid", ""),
                    entry.get("segment_checked", ""),
                    entry.get("redirects", ""),
                    entry.get("checked_at", ""),
                    str(entry.get("detail", ""))[:200],
                ]
            )

    health_report = {
        "schema_version": 1,
        "generated_at": report.get("generated_at"),
        "checker_version": CHECKER_VERSION,
        "note": (
            "playable = HLS playlist (or media response) plus at least one referenced "
            "segment reachable; video decoding is not tested. hls_valid = playlist "
            "valid but segment probe failed/not applicable. reachable = HTTP response "
            "without playable media validation."
        ),
        "channels_checked": report.get("channels_checked"),
        "streams_checked": report.get("streams_checked"),
        "status_counts": report.get("status_counts"),
        "channel_availability_counts": report.get("channel_availability_counts"),
        "error_class_counts": report.get("error_class_counts"),
        "latency_ms": report.get("latency_ms"),
        "report_files": ["reports/stream-status.json", "reports/stream-status.csv"],
    }
    _write_json(reports_dir / "health-report.json", health_report)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check every catalog stream independently")
    parser.add_argument("limit_pos", nargs="?", type=int, default=None, help="Legacy positional channel limit")
    parser.add_argument("--limit", type=int, default=None, help="Only check the first N channels")
    parser.add_argument("--concurrency", type=int, default=None)
    parser.add_argument("--timeout", type=float, default=None)
    parser.add_argument("--channels", default=str(ROOT / "channels.json"))
    parser.add_argument("--no-update-channels", action="store_true", help="Do not fold results into channels.json/playlists")
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args(argv)

    config = load_maintenance_config(ROOT / "data" / "maintenance.json")
    concurrency = args.concurrency or int(config.get("health_concurrency") or 12)
    timeout = args.timeout or float(config.get("health_timeout_seconds") or 10)
    max_redirects = int(config.get("health_max_redirects") or 5)

    channels_path = Path(args.channels)
    if not channels_path.exists():
        print(f"channels file not found: {channels_path}", file=sys.stderr)
        return 1
    channels = _read_json(channels_path, [])
    if not isinstance(channels, list) or not channels:
        print("No channels found.", file=sys.stderr)
        return 1

    limit = args.limit if args.limit is not None else args.limit_pos
    if limit is not None:
        channels = channels[: max(1, limit)]

    checked_at = utc_now_iso()
    previous_failures = _load_previous_failures(ROOT / "reports" / "stream-status.json")

    def _progress(done, total, entry):
        if not args.quiet and (done % 25 == 0 or done == total):
            print(f"[{done}/{total}] {entry.get('status')} {entry.get('url', '')[:70]}")

    if not args.quiet:
        print(f"Checking streams of {len(channels)} channel(s) with concurrency={concurrency}, timeout={timeout}s ...")
    started = time.monotonic()
    report = run_checks(
        channels,
        concurrency=concurrency,
        timeout=timeout,
        max_redirects=max_redirects,
        previous_failures=previous_failures,
        checked_at=checked_at,
        progress=None if args.quiet else _progress,
    )
    elapsed = time.monotonic() - started
    write_reports(report)
    if not args.no_update_channels and Path(args.channels) == ROOT / "channels.json":
        update_channels_file(channels_path, checked_at)

    if not args.quiet:
        print("---")
        print(f"Channels checked: {report['channels_checked']}")
        print(f"Streams checked: {report['streams_checked']}")
        print(f"Stream statuses: {json.dumps(report['status_counts'], sort_keys=True)}")
        print(f"Channel availability: {json.dumps(report['channel_availability_counts'], sort_keys=True)}")
        print(f"Error classes: {json.dumps(report['error_class_counts'], sort_keys=True)}")
        print(f"Elapsed: {elapsed:.1f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
