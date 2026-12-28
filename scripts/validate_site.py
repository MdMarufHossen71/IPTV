#!/usr/bin/env python3
"""Validate the generated catalog, playlists, EPG and local site files.

Used by every GitHub Actions workflow before committing or deploying data:
if validation fails, nothing is published. Exit code 0 = valid.

Checks include JSON/schema sanity, unique channel ids, one canonical
record per channel with a streams[] array, policy compliance of every
published URL (no tokens/panels/raw IPs/pay-TV), playlist synchronization
(standard = one preferred entry per channel; all-streams = every stream,
no duplicate URLs), EPG well-formedness, and that local files referenced
by the HTML actually exist.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from policy import check_url, is_blocked_channel, load_policy  # noqa: E402
from streams import stream_fingerprint  # noqa: E402


def _read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def validate_catalog(root: Path, policy: dict) -> list[str]:
    errors: list[str] = []
    channels_path = root / "channels.json"
    if not channels_path.exists():
        return [f"Missing {channels_path}"]
    try:
        channels = _read_json(channels_path)
    except (OSError, ValueError) as exc:
        return [f"channels.json is not valid JSON: {exc}"]
    if not isinstance(channels, list) or not channels:
        return ["channels.json must be a non-empty array"]

    seen_ids: set[str] = set()
    seen_stream_urls: dict[str, str] = {}
    for index, channel in enumerate(channels):
        label = channel.get("id") or f"index {index}"
        if not isinstance(channel, dict):
            errors.append(f"channels[{index}] is not an object")
            continue
        channel_id = str(channel.get("id") or "")
        if not channel_id:
            errors.append(f"channels[{index}] has no id")
        elif channel_id in seen_ids:
            errors.append(f"Duplicate channel id: {channel_id}")
        seen_ids.add(channel_id)

        if not str(channel.get("name") or "").strip():
            errors.append(f"{label}: missing name")
        streams = channel.get("streams")
        if not isinstance(streams, list) or not streams:
            errors.append(f"{label}: missing/empty streams[] (schema v3 required)")
            streams = []
        url = str(channel.get("url") or "")
        if not url:
            errors.append(f"{label}: missing backward-compatible url")
        stream_urls = []
        fingerprints = set()
        for stream in streams:
            if not isinstance(stream, dict):
                errors.append(f"{label}: stream entry is not an object")
                continue
            stream_url = str(stream.get("url") or "")
            stream_urls.append(stream_url)
            fingerprint = stream_fingerprint(stream_url) if stream_url else ""
            if fingerprint in fingerprints:
                errors.append(f"{label}: duplicate stream fingerprint for {stream_url[:80]}")
            fingerprints.add(fingerprint)
            decision = check_url(stream_url, policy)
            if not decision.allowed:
                errors.append(f"{label}: stream URL rejected by policy ({decision.code}): {stream_url[:120]}")
            elif urlsplit(stream_url).scheme.lower() != "https":
                errors.append(f"{label}: non-HTTPS stream URL published: {stream_url[:120]}")
            if stream_url in seen_stream_urls:
                errors.append(
                    f"Stream URL belongs to two channels: {stream_url[:100]} "
                    f"({seen_stream_urls[stream_url]} and {label})"
                )
            seen_stream_urls[stream_url] = label
            if not str(stream.get("stream_id") or ""):
                errors.append(f"{label}: stream without stream_id: {stream_url[:80]}")

        preferred_id = str(channel.get("preferred_stream_id") or "")
        if streams and preferred_id:
            preferred = [s for s in streams if str(s.get("stream_id")) == preferred_id]
            if not preferred:
                errors.append(f"{label}: preferred_stream_id does not match any stream")
            elif url and preferred[0].get("url") != url:
                errors.append(f"{label}: url does not equal the preferred stream URL")
        fallbacks = list(channel.get("fallback_urls") or [])
        expected_fallbacks = [u for u in stream_urls if u != url]
        if fallbacks != expected_fallbacks:
            errors.append(f"{label}: fallback_urls is out of sync with streams[]")

        blocked, code, reason = is_blocked_channel(
            {
                "id": channel_id,
                "name": channel.get("name", ""),
                "tvg_id": channel.get("tvg_id", ""),
                "upstream_id": channel.get("upstream_id", ""),
                "alt_names": channel.get("alt_names") or [],
            },
            policy,
        )
        if blocked:
            errors.append(f"{label}: channel blocked by policy ({code}): {reason}")

        logo = str(channel.get("logo") or "")
        if logo and not logo.startswith("https://"):
            errors.append(f"{label}: logo is not HTTPS: {logo[:100]}")

    return errors


def _playlist_entries(path: Path) -> list[tuple[str, str]]:
    entries: list[tuple[str, str]] = []
    pending_name = ""
    pending_id = ""
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped.startswith("#EXTINF"):
            match = re.search(r'tvg-id="([^"]*)"', stripped)
            pending_id = match.group(1) if match else ""
            pending_name = stripped.split(",", 1)[1] if "," in stripped else ""
        elif stripped.startswith("http"):
            entries.append((pending_id, stripped))
            pending_name = ""
            pending_id = ""
    return entries


def validate_playlists(root: Path, channels: list) -> list[str]:
    errors: list[str] = []
    standard_path = root / "playlist.m3u"
    all_path = root / "playlist-all.m3u"
    for path, label in ((standard_path, "playlist.m3u"), (all_path, "playlist-all.m3u")):
        if not path.exists():
            errors.append(f"Missing {label}")
    if errors:
        return errors

    standard = _playlist_entries(standard_path)
    if len(standard) != len(channels):
        errors.append(f"playlist.m3u has {len(standard)} entries, expected {len(channels)} (one per channel)")
    standard_urls = [url for _id, url in standard]
    if len(standard_urls) != len(set(standard_urls)):
        errors.append("playlist.m3u contains duplicate URLs")
    expected_standard = {str(c.get("url")) for c in channels if isinstance(c, dict)}
    if set(standard_urls) != expected_standard:
        errors.append("playlist.m3u URLs do not match the preferred stream of each channel")

    all_entries = _playlist_entries(all_path)
    all_urls = [url for _id, url in all_entries]
    if len(all_urls) != len(set(all_urls)):
        errors.append("playlist-all.m3u contains duplicate URLs")
    expected_all = {
        str(s.get("url"))
        for c in channels
        if isinstance(c, dict)
        for s in (c.get("streams") or [])
        if isinstance(s, dict) and s.get("url")
    }
    if set(all_urls) != expected_all:
        errors.append(
            f"playlist-all.m3u has {len(all_urls)} URLs, expected {len(expected_all)} distinct catalog streams"
        )
    return errors


def validate_epg(root: Path) -> list[str]:
    errors: list[str] = []
    xml_path = root / "epg.xml"
    json_path = root / "data" / "epg.json"
    if xml_path.exists():
        try:
            tree = ET.parse(str(xml_path))
            if tree.getroot().tag != "tv":
                errors.append("epg.xml root element is not <tv>")
        except ET.ParseError as exc:
            errors.append(f"epg.xml is not well-formed XML: {exc}")
    if json_path.exists():
        try:
            doc = _read_json(json_path)
            channels = doc.get("channels") if isinstance(doc, dict) else None
            if not isinstance(channels, dict):
                errors.append("data/epg.json has no channels object")
        except (OSError, ValueError) as exc:
            errors.append(f"data/epg.json is not valid JSON: {exc}")
    return errors


def validate_local_references(root: Path) -> list[str]:
    errors: list[str] = []
    ref_re = re.compile(r'(?:src|href)="([^"]+)"')
    checked: set[str] = set()
    for html_name in ("index.html", "player.html", "404.html"):
        html_path = root / html_name
        if not html_path.exists():
            errors.append(f"Missing {html_name}")
            continue
        text = html_path.read_text(encoding="utf-8")
        for ref in ref_re.findall(text):
            if ref.startswith(("http://", "https://", "#", "mailto:", "data:")) or ref == "":
                continue
            target = ref.split("#", 1)[0].split("?", 1)[0]
            if not target or target in checked:
                continue
            checked.add(target)
            if not (root / target).exists():
                errors.append(f"{html_name} references missing local file: {target}")
    for required in ("sw.js", "assets/manifest.webmanifest", "assets/icons/icon-192.png", "assets/icons/icon-512.png"):
        if not (root / required).exists():
            errors.append(f"Missing required PWA file: {required}")
    manifest_path = root / "assets" / "manifest.webmanifest"
    if manifest_path.exists():
        try:
            _read_json(manifest_path)
        except (OSError, ValueError) as exc:
            errors.append(f"Manifest is not valid JSON: {exc}")
    return errors


def validate_site(root: Path | str = ROOT) -> list[str]:
    root = Path(root)
    policy = load_policy(root / "data" / "policy.json")
    errors = validate_catalog(root, policy)
    channels: list = []
    channels_path = root / "channels.json"
    if channels_path.exists():
        try:
            loaded = _read_json(channels_path)
            if isinstance(loaded, list):
                channels = loaded
        except (OSError, ValueError):
            pass
    if channels:
        errors.extend(validate_playlists(root, channels))
    errors.extend(validate_epg(root))
    errors.extend(validate_local_references(root))
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate catalog, playlists, EPG and local references")
    parser.add_argument("--root", default=str(ROOT))
    args = parser.parse_args(argv)
    errors = validate_site(Path(args.root))
    if errors:
        print(f"Validation FAILED with {len(errors)} error(s):")
        for error in errors[:80]:
            print(f"  - {error}")
        if len(errors) > 80:
            print(f"  … and {len(errors) - 80} more")
        return 1
    print("Validation passed: catalog schema, stream policy, playlists, EPG and local references are consistent.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
