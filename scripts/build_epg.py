#!/usr/bin/env python3
"""Build compact EPG data filtered to the published catalog.

Upstream XMLTV guides are large; only programmes whose channel base id
(the part before ``@feed``) matches a catalog ``tvg-id`` are kept. Output:

    data/epg.json       compact JSON for the website TV Guide
    epg.xml             filtered XMLTV for IPTV apps
    reports/epg-report.json  run report (sources, matches, timings)

If no guide data matches a channel (currently true for Bangladeshi
channels, for which no public guide source is published), the guide UI
honestly shows "No programme data available" instead of inventing a
schedule.

Usage:
    python scripts/build_epg.py [--offline] [--refresh]
                                [--ahead-hours 48] [--behind-hours 12]
"""

from __future__ import annotations

import argparse
import gzip
import io
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from sources.base import Fetcher  # noqa: E402

SCHEMA_VERSION = 1
TIMEZONE = "Asia/Dhaka"
MAX_PROGRAMMES_PER_CHANNEL = 240


def utc_now_iso() -> str:
    override = os.environ.get("IPTV_GENERATED_AT", "").strip()
    if override:
        return override
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
        handle.write("\n")


_XTV_TIME_RE = re.compile(
    r"^(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})(?:\s*([+-])(\d{2})(\d{2}))?"
)


def parse_xmltv_time(value: str) -> datetime | None:
    if not value:
        return None
    match = _XTV_TIME_RE.match(value.strip())
    if not match:
        return None
    year, month, day, hour, minute, second = (int(match.group(i)) for i in range(1, 7))
    sign, off_h, off_m = match.group(7), match.group(8), match.group(9)
    try:
        if sign:
            offset = timedelta(hours=int(off_h), minutes=int(off_m))
            if sign == "-":
                offset = -offset
            tz = timezone(offset)
        else:
            tz = timezone.utc
        return datetime(year, month, day, hour, minute, second, tzinfo=tz).astimezone(timezone.utc)
    except ValueError:
        return None


def format_xmltv_time(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y%m%d%H%M%S +0000")


def iso_z(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def base_channel_id(guide_id: str) -> str:
    return (guide_id or "").split("@", 1)[0].strip()


def _elem_text(elem, tag: str) -> str:
    child = elem.find(tag)
    if child is None or child.text is None:
        return ""
    return " ".join(child.text.split()).strip()


def parse_guide_stream(
    raw: bytes,
    *,
    wanted: dict[str, dict],
    window_start: datetime,
    window_end: datetime,
) -> dict:
    """Stream-parse one (possibly gzipped) XMLTV document.

    ``wanted`` maps base channel id -> catalog info {name, logo}.
    Returns programmes keyed by base id plus guide channel display names.
    """
    buffer = io.BytesIO(raw)
    stream = buffer
    if raw[:2] == b"\x1f\x8b":
        stream = gzip.GzipFile(fileobj=buffer)
    programmes: dict[str, list[dict]] = {}
    guide_names: dict[str, str] = {}
    seen: set[tuple[str, str, str]] = set()
    total_programmes = 0
    stream.seek(0) if hasattr(stream, "seek") else None
    try:
        context = ET.iterparse(stream, events=("end",))
        for _event, elem in context:
            tag = elem.tag.rsplit("}", 1)[-1]
            if tag == "channel":
                guide_id = elem.get("id") or ""
                base = base_channel_id(guide_id)
                if base in wanted:
                    display = _elem_text(elem, "display-name")
                    if display and base not in guide_names:
                        guide_names[base] = display
                elem.clear()
            elif tag == "programme":
                total_programmes += 1
                base = base_channel_id(elem.get("channel") or "")
                if base in wanted:
                    start = parse_xmltv_time(elem.get("start") or "")
                    stop = parse_xmltv_time(elem.get("stop") or "")
                    if start and stop and window_start <= stop and start <= window_end:
                        title = _elem_text(elem, "title")
                        key = (base, iso_z(start), title)
                        if key not in seen:
                            seen.add(key)
                            programmes.setdefault(base, []).append(
                                {
                                    "start": iso_z(start),
                                    "end": iso_z(stop),
                                    "title": title,
                                    "desc": _elem_text(elem, "desc")[:400],
                                    "category": _elem_text(elem, "category")[:80],
                                }
                            )
                elem.clear()
    except ET.ParseError:
        # Re-raise with context: a corrupt guide must not silently produce
        # an empty EPG that overwrites good data.
        raise
    for base in programmes:
        programmes[base].sort(key=lambda p: (p["start"], p["title"]))
        programmes[base] = programmes[base][:MAX_PROGRAMMES_PER_CHANNEL]
    return {
        "programmes": programmes,
        "guide_names": guide_names,
        "total_programmes_seen": total_programmes,
    }


def _xml_escape(value: str) -> str:
    return (
        str(value or "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


def render_epg_xml(channels_meta: dict[str, dict], programmes: dict[str, list[dict]], generated_at: str) -> str:
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<!-- Generated {generated_at} by IPTV (scripts/build_epg.py). Filtered to catalog channels only. -->',
        '<tv generator-info-name="IPTV" generator-info-url="https://github.com/MdMarufHossen71/IPTV">',
    ]
    for base in sorted(programmes):
        meta = channels_meta.get(base, {})
        name = meta.get("name") or base
        lines.append(f'  <channel id="{_xml_escape(base)}">')
        lines.append(f"    <display-name>{_xml_escape(name)}</display-name>")
        icon = meta.get("logo") or ""
        if icon.startswith(("http://", "https://")):
            lines.append(f'    <icon src="{_xml_escape(icon)}"/>')
        lines.append("  </channel>")
    for base in sorted(programmes):
        for programme in programmes[base]:
            start = format_xmltv_time(datetime.fromisoformat(programme["start"].replace("Z", "+00:00")))
            stop = format_xmltv_time(datetime.fromisoformat(programme["end"].replace("Z", "+00:00")))
            lines.append(
                f'  <programme start="{start}" stop="{stop}" channel="{_xml_escape(base)}">'
            )
            lines.append(f"    <title>{_xml_escape(programme['title'])}</title>")
            if programme.get("desc"):
                lines.append(f"    <desc>{_xml_escape(programme['desc'])}</desc>")
            if programme.get("category"):
                lines.append(f"    <category>{_xml_escape(programme['category'])}</category>")
            lines.append("  </programme>")
    lines.append("</tv>")
    return "\n".join(lines) + "\n"


def build_epg(
    root: Path | str = ROOT,
    *,
    offline: bool = False,
    refresh: bool = False,
    ahead_hours: int = 48,
    behind_hours: int = 12,
    cache_dir: Path | str | None = None,
) -> dict:
    root = Path(root)
    generated_at = utc_now_iso()
    started = time.monotonic()
    now = datetime.now(timezone.utc)
    window_start = now - timedelta(hours=behind_hours)
    window_end = now + timedelta(hours=ahead_hours)

    catalog = read_json(root / "channels.json", [])
    if not isinstance(catalog, list):
        raise RuntimeError("channels.json must be a JSON array")
    wanted: dict[str, dict] = {}
    for channel in catalog:
        if not isinstance(channel, dict):
            continue
        tvg_id = str(channel.get("tvg_id") or channel.get("upstream_id") or "").strip()
        if tvg_id:
            wanted[tvg_id] = {
                "name": str(channel.get("name") or tvg_id),
                "logo": str(channel.get("logo") or ""),
                "id": str(channel.get("id") or ""),
            }

    config = read_json(root / "data" / "epg-sources.json", {"sources": []})
    sources = [s for s in config.get("sources", []) if isinstance(s, dict) and s.get("enabled", True) and s.get("url")]
    fetcher = Fetcher(cache_dir or (root / ".cache"), refresh=refresh, offline=offline, cache_ttl=4 * 3600)

    merged_programmes: dict[str, list[dict]] = {}
    guide_names: dict[str, str] = {}
    source_reports: list[dict] = []
    seen_keys: set[tuple[str, str, str]] = set()

    for source in sources:
        url = str(source["url"])
        name = str(source.get("name") or urlsplit(url).hostname or "source")
        report = {
            "name": name,
            "url": url,
            "status": "failed",
            "bytes": 0,
            "channels_seen": 0,
            "programmes_seen": 0,
            "matched_channels": 0,
            "error": "",
        }
        try:
            result = fetcher.get(url, max_bytes=64 * 1024 * 1024, cache_ttl=4 * 3600)
            report["bytes"] = len(result.body)
            report["from_cache"] = bool(result.from_cache)
            parsed = parse_guide_stream(
                result.body,
                wanted=wanted,
                window_start=window_start,
                window_end=window_end,
            )
            report["programmes_seen"] = parsed["total_programmes_seen"]
            report["matched_channels"] = len(parsed["programmes"])
            for base, programmes in parsed["programmes"].items():
                bucket = merged_programmes.setdefault(base, [])
                for programme in programmes:
                    key = (base, programme["start"], programme["title"])
                    if key not in seen_keys:
                        seen_keys.add(key)
                        bucket.append(programme)
            guide_names.update(parsed["guide_names"])
            report["status"] = "ok"
        except Exception as exc:  # noqa: BLE001 - one bad source must not abort others
            report["error"] = f"{type(exc).__name__}: {exc}"[:300]
            source_reports.append(report)
            continue
        source_reports.append(report)

    for base in merged_programmes:
        merged_programmes[base].sort(key=lambda p: (p["start"], p["title"]))
        merged_programmes[base] = merged_programmes[base][:MAX_PROGRAMMES_PER_CHANNEL]

    ok_sources = [s for s in source_reports if s["status"] == "ok"]
    if sources and not ok_sources:
        raise RuntimeError(
            "All EPG sources failed; refusing to overwrite existing EPG data: "
            + "; ".join(f"{s['name']}: {s['error']}" for s in source_reports)
        )

    epg_channels: dict[str, dict] = {}
    for base in sorted(merged_programmes):
        meta = wanted.get(base, {})
        epg_channels[base] = {
            "id": meta.get("id", ""),
            "name": meta.get("name") or guide_names.get(base) or base,
            "logo": meta.get("logo", ""),
            "programmes": merged_programmes[base],
        }

    epg_doc = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": generated_at,
        "timezone": TIMEZONE,
        "window": {"start": iso_z(window_start), "end": iso_z(window_end)},
        "source_count": len(ok_sources),
        "channel_count": len(epg_channels),
        "programme_count": sum(len(v) for v in merged_programmes.values()),
        "catalog_channel_count": len(wanted),
        "channels": epg_channels,
    }
    report_doc = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": generated_at,
        "timezone": TIMEZONE,
        "elapsed_seconds": round(time.monotonic() - started, 1),
        "sources": source_reports,
        "matched_channels": len(epg_channels),
        "catalog_channels": len(wanted),
        "programme_count": epg_doc["programme_count"],
        "note": "Channels without a matching upstream guide entry have no EPG data; the UI shows them as unavailable.",
    }

    (root / "data").mkdir(parents=True, exist_ok=True)
    write_json(root / "data" / "epg.json", epg_doc)
    (root / "epg.xml").write_text(
        render_epg_xml(wanted, merged_programmes, generated_at), encoding="utf-8", newline="\n"
    )
    write_json(root / "reports" / "epg-report.json", report_doc)
    return report_doc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build compact EPG filtered to catalog channels")
    parser.add_argument("--offline", action="store_true", help="Use cached guide responses only")
    parser.add_argument("--refresh", action="store_true", help="Ignore cache TTL")
    parser.add_argument("--ahead-hours", type=int, default=48)
    parser.add_argument("--behind-hours", type=int, default=12)
    parser.add_argument("--cache-dir", default=None)
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args(argv)
    try:
        report = build_epg(
            offline=args.offline,
            refresh=args.refresh,
            ahead_hours=args.ahead_hours,
            behind_hours=args.behind_hours,
            cache_dir=args.cache_dir,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[error] EPG build failed: {exc}", file=sys.stderr)
        return 1
    if not args.quiet:
        print(
            f"EPG built: {report['matched_channels']}/{report['catalog_channels']} channels matched, "
            f"{report['programme_count']} programmes in {report['elapsed_seconds']}s"
        )
        for source in report["sources"]:
            print(f"  [{source['status']}] {source['name']}: {source.get('error') or str(source['bytes']) + ' bytes'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
