#!/usr/bin/env python3
"""Build the normalized IPTV catalog, playlist and audit reports.

The pipeline combines locally curated manual entries with a curated selection
of iptv-org channels. Every stream URL is checked against the project policy
(no tokenized/signed links, private panels, raw IPs, DRM or pay-TV channels),
deduplicated, enriched with metadata and written out in a stable schema.

Usage:
    python scripts/build_data.py [--offline] [--refresh] [--cache-dir DIR]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from normalize_channels import (  # noqa: E402
    choose_primary_category,
    clean_display_name,
    country_display_name,
    infer_quality,
    language_code_to_name,
    make_channel_id,
    normalize_categories,
    normalize_category,
    normalize_country,
    normalize_languages,
    normalize_name,
    normalize_url,
    slugify,
    stream_format,
    url_dedupe_key,
)
from parse_m3u import generate_all_streams_m3u, generate_m3u, parse_extinf  # noqa: E402
from policy import (  # noqa: E402
    check_url,
    classify_stream_trust,
    is_blocked_channel,
    load_policy,
    sanitize_url,
)
from sources.base import Fetcher  # noqa: E402
from sources.iptv_org import (  # noqa: E402
    API_CREDIT,
    API_URL,
    SOURCE_CREDIT,
    SOURCE_URL,
    IptvOrgCatalogAdapter,
    IptvOrgMetadata,
    IptvOrgStreamsAdapter,
)
from sources.manual_source import ManualSourceError, load_manual_channels  # noqa: E402
from streams import (  # noqa: E402
    apply_health_to_streams,
    dedupe_streams,
    finalize_channel_streams,
    load_maintenance_config,
    rank_streams,
    stream_fingerprint,
)

SCHEMA_VERSION = 3
import os as _os
_PROJECT = _os.environ.get("CLOUDFLARE_PAGES_PROJECT_NAME", "iptv").strip() or "iptv"
_DEFAULT_BASE = f"https://{_PROJECT}.pages.dev/"
PAGES_BASE_URL = _os.environ.get("IPTV_PUBLIC_BASE_URL", _DEFAULT_BASE).strip()
if not PAGES_BASE_URL.endswith("/"):
    PAGES_BASE_URL += "/"
EPG_URL = PAGES_BASE_URL + "epg.xml"

# Backward-compatible view: url = preferred stream, fallback_urls = the rest
# (in ranked order). The canonical store is the streams[] array.
MAX_FALLBACKS = 11
MAX_REVIEW_ITEMS = 400

LIVE_HEALTH_STATUSES = {"playable", "hls_valid", "reachable"}
DEGRADED_HEALTH_STATUSES = {"geo_restricted", "unsupported", "unverified"}


def utc_now_iso() -> str:
    # CI sets IPTV_GENERATED_AT (rounded to the hour) so a second run with
    # unchanged upstream data produces byte-identical output and no commit.
    override = os.environ.get("IPTV_GENERATED_AT", "").strip()
    if override:
        return override
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def read_json(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
        handle.write("\n")


def _clean_text(value: Any, max_length: int = 160) -> str:
    text = re.sub(r"[\r\n\t]+", " ", str(value or ""))
    text = re.sub(r"\s+", " ", text).strip()
    return text[:max_length]


def _normalize_logo(value: Any) -> str:
    url = str(value or "").strip()
    if not url:
        return ""
    try:
        parts = urlsplit(url)
    except ValueError:
        return ""
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return ""
    # Mixed content is blocked on GitHub Pages, so only keep HTTPS logos.
    if parts.scheme != "https":
        return ""
    return url


def _normalize_website(value: Any) -> str:
    url = str(value or "").strip()
    try:
        parts = urlsplit(url)
    except ValueError:
        return ""
    if parts.scheme in ("http", "https") and parts.hostname:
        return url
    return ""


def _load_health_map(path: Path) -> dict[str, dict]:
    """Load per-stream health keyed by both URL and stream_id.

    Supports the current stream-status format ({streams: {url: entry}}) and
    the legacy channel-level format ({channels: {id: entry}}) so old reports
    still merge instead of being discarded.
    """
    data = read_json(path, None)
    if not isinstance(data, dict):
        return {}
    result: dict[str, dict] = {}
    streams = data.get("streams")
    if isinstance(streams, dict):
        for key, entry in streams.items():
            if not isinstance(entry, dict):
                continue
            normalized = dict(entry)
            normalized.setdefault("checked_at", normalized.get("last_checked") or data.get("generated_at") or "")
            result[str(key)] = normalized
            if entry.get("url"):
                result[str(entry["url"])] = normalized
            if entry.get("stream_id"):
                result[str(entry["stream_id"])] = normalized
        return result
    channels = data.get("channels")
    if isinstance(channels, dict):
        for channel_id, entry in channels.items():
            if not isinstance(entry, dict):
                continue
            health: dict[str, Any] = {
                "status": str(entry.get("status") or "unverified"),
                "checked_at": entry.get("checked_at") or data.get("generated_at") or "",
            }
            if isinstance(entry.get("latency_ms"), (int, float)):
                health["latency_ms"] = int(entry["latency_ms"])
            if entry.get("error_class"):
                health["error_class"] = str(entry["error_class"])
            if entry.get("active_url"):
                result[str(entry["active_url"])] = health
            result[f"channel:{channel_id}"] = health
    return result


def _load_status_map(path: Path) -> dict[str, dict]:
    return _load_health_map(path)


def _channel_status_from_health(health: dict | None) -> str:
    if not health:
        return "unverified"
    status = str(health.get("status") or "unverified")
    if status in LIVE_HEALTH_STATUSES:
        return "live"
    if status == "broken":
        return "offline"
    if status in DEGRADED_HEALTH_STATUSES:
        return "degraded"
    return "unverified"


def _availability_to_channel_status(availability: dict | None) -> str:
    status = str((availability or {}).get("status") or "unverified")
    return {"available": "live", "offline": "offline", "degraded": "degraded"}.get(status, "unverified")


def _load_previous_streams(channels_path: Path, generated_at: str) -> dict[str, dict]:
    """Index previously published streams by URL for history preservation.

    Understands schema v3 (streams[]) and legacy v1/v2 (url + fallback_urls),
    so migrating catalogs keep first_discovered/failure history instead of
    resetting every timestamp on upgrade.
    """
    data = read_json(channels_path, None)
    by_url: dict[str, dict] = {}
    if not isinstance(data, list):
        return by_url
    for channel in data:
        if not isinstance(channel, dict):
            continue
        streams = channel.get("streams")
        if isinstance(streams, list) and streams:
            for stream in streams:
                if isinstance(stream, dict) and stream.get("url"):
                    by_url[str(stream["url"])] = dict(stream)
                    by_url.setdefault(stream_fingerprint(str(stream["url"])), dict(stream))
            continue
        legacy_urls = [channel.get("url"), *(channel.get("fallback_urls") or [])]
        for url in legacy_urls:
            if url:
                by_url.setdefault(
                    str(url),
                    {
                        "url": str(url),
                        "first_discovered": generated_at,
                        "last_seen": generated_at,
                        "status": "unverified",
                        "failure_count": 0,
                    },
                )
    return by_url


def _sync_stream_fields(channel: dict, *, generated_at: str, config: dict) -> None:
    """Re-rank streams and refresh backward-compatible + availability fields."""
    streams = list(channel.get("streams") or [])
    if not streams:
        return
    ranked, preferred_id, availability = finalize_channel_streams(
        streams, now_iso=generated_at, config=config
    )
    channel["streams"] = ranked
    channel["preferred_stream_id"] = preferred_id
    preferred = next((s for s in ranked if s.get("stream_id") == preferred_id), ranked[0])
    channel["url"] = preferred["url"]
    channel["fallback_urls"] = [s["url"] for s in ranked if s.get("stream_id") != preferred_id]
    channel["quality"] = preferred.get("quality") or channel.get("quality") or ""
    channel["format"] = stream_format(preferred["url"])
    channel["stream_trust"] = preferred.get("trust") or channel.get("stream_trust") or ""
    channel["channel_availability"] = availability
    channel["alternate_names"] = list(channel.get("alt_names") or [])
    channel["source_provenance"] = list(channel.get("provenance") or [])
    channel["status"] = _availability_to_channel_status(availability)
    checked_values = [s.get("last_checked") for s in ranked if s.get("last_checked")]
    channel["health"] = {
        "status": availability.get("status", "unverified"),
        "checked_at": max(checked_values) if checked_values else "",
        "working_streams": availability.get("working_streams", 0),
        "total_streams": availability.get("total_streams", len(ranked)),
    }


def _priority_for(channel: dict) -> int:
    priority = int(channel.get("priority") or 50)
    if channel.get("country") == "BD":
        priority = max(priority, 90)
    if channel.get("manual"):
        priority = max(priority, 100)
    return priority


def _merge_unique(*lists: Any) -> list[str]:
    result: list[str] = []
    for items in lists:
        if not items:
            continue
        if isinstance(items, str):
            items = [items]
        for item in items:
            text = _clean_text(item)
            if text and text not in result:
                result.append(text)
    return result


def _build_language_fields(candidate: dict) -> tuple[list[str], list[str]]:
    languages = candidate.get("languages") or []
    codes = candidate.get("language_codes") or []
    if isinstance(languages, str):
        languages = [languages]
    if isinstance(codes, str):
        codes = [codes]
    normalized_names: list[str] = []
    normalized_codes: list[str] = []
    for name in languages:
        if not name:
            continue
        names, resolved_codes = normalize_languages([name])
        for item in names:
            if item not in normalized_names:
                normalized_names.append(item)
        for item in resolved_codes:
            if item not in normalized_codes:
                normalized_codes.append(item)
    if not normalized_names and candidate.get("language"):
        names, resolved_codes = normalize_languages([candidate["language"]])
        normalized_names.extend(names)
        normalized_codes.extend(resolved_codes)
    for code in codes:
        if not code:
            continue
        code_str = str(code).strip().lower()
        if code_str not in normalized_codes:
            normalized_codes.append(code_str)
        name = language_code_to_name(code_str)
        if name and name not in normalized_names:
            normalized_names.append(name)
    return normalized_names, normalized_codes


def _normalize_stream_trust(candidate: dict, url: str, policy: dict) -> str:
    prior = candidate.get("stream_trust")
    if prior in ("official", "fast", "community"):
        return prior
    return classify_stream_trust(url, candidate.get("official_website") or None, policy)


def _sanitize_provenance(
    provenance: Any,
    allowed_urls: set[str],
    allowed_url_keys: set[str],
) -> list[dict]:
    result: list[dict] = []
    seen: set[str] = set()
    for item in provenance or []:
        if not isinstance(item, dict):
            continue
        entry: dict[str, Any] = {}
        for key in ("source", "source_credit", "source_url", "role", "original_name", "feed", "trust"):
            value = item.get(key)
            if value:
                entry[key] = _clean_text(value, 400)
        url = item.get("url")
        if url:
            if str(url) not in allowed_urls and url_dedupe_key(str(url)) not in allowed_url_keys:
                # Never copy rejected/removed URLs (tokens, credentials) into
                # the published catalog provenance.
                continue
            entry["url"] = str(url)
        if not entry:
            continue
        fingerprint = json.dumps(entry, sort_keys=True, ensure_ascii=False)
        if fingerprint in seen:
            continue
        seen.add(fingerprint)
        result.append(entry)
    return result


def _process_candidate(
    candidate: dict,
    *,
    policy: dict,
    upstream_blocklist: dict[str, str],
    review: list[dict],
    counts: Counter,
    previous_by_url: dict[str, dict] | None = None,
    previous_channel_streams: dict[str, list[dict]] | None = None,
    health_map: dict[str, dict] | None = None,
    config: dict | None = None,
    generated_at: str = "",
) -> dict | None:
    """Validate/normalize one candidate. Returns None when rejected."""
    raw_name = _clean_text(candidate.get("name"))
    channel_id_hint = _clean_text(candidate.get("id") or candidate.get("upstream_id") or candidate.get("tvg_id") or raw_name)
    blocked, code, reason = is_blocked_channel(
        {
            "id": candidate.get("id", ""),
            "name": raw_name,
            "tvg_id": candidate.get("tvg_id", ""),
            "upstream_id": candidate.get("upstream_id", ""),
            "alt_names": candidate.get("alt_names") or [],
        },
        policy,
        upstream_blocklist,
    )
    if blocked:
        counts["channels_blocked"] += 1
        review.append(
            {
                "kind": "channel_blocked",
                "id": channel_id_hint,
                "name": raw_name,
                "code": code,
                "reason": reason,
                "source": candidate.get("source") or "",
            }
        )
        return None

    config = config or {}
    if not generated_at:
        generated_at = utc_now_iso()
    manual = bool(candidate.get("manual"))
    source_hint = str(candidate.get("source") or ("manual" if manual else "iptv-org"))
    # Gather every discovered stream candidate (multi-source): the adapter
    # supplies all_streams; manual/legacy candidates fall back to url+fallbacks.
    raw_stream_candidates: list[dict] = []
    all_streams = candidate.get("all_streams") or candidate.get("selected_streams") or []
    if isinstance(all_streams, list) and all_streams:
        for item in all_streams:
            if isinstance(item, dict) and item.get("url"):
                raw_stream_candidates.append(
                    {
                        "url": item["url"],
                        "feed": item.get("feed") or item.get("feed_id") or "",
                        "feed_id": item.get("feed_id") or item.get("feed") or "",
                        "quality": item.get("quality") or "",
                        "labels": item.get("labels") or [],
                        "trust": item.get("trust") or "",
                        "languages": item.get("languages") or [],
                        "region": item.get("region") or item.get("feed") or "",
                        "source_repository": item.get("source_repository") or source_hint,
                        "source_name": item.get("source_name") or source_hint,
                        "source_url": item.get("source_url") or candidate.get("source_url") or "",
                        "pinned": bool(item.get("pinned")) or manual,
                    }
                )
    if not raw_stream_candidates:
        for fallback_url in [candidate.get("url"), *(candidate.get("fallback_urls") or [])]:
            if fallback_url:
                raw_stream_candidates.append(
                    {
                        "url": fallback_url,
                        "feed": candidate.get("feed_id") or "",
                        "feed_id": candidate.get("feed_id") or "",
                        "quality": candidate.get("quality") or "",
                        "labels": [],
                        "trust": candidate.get("stream_trust") or "",
                        "languages": candidate.get("languages") or [],
                        "source_repository": source_hint,
                        "source_name": source_hint,
                        "source_url": candidate.get("source_url") or "",
                        "pinned": manual,
                    }
                )

    allowed_raw: list[dict] = []
    allowed_urls: list[str] = []
    rejected_urls: list[tuple[str, str, str]] = []
    seen_keys: set[str] = set()
    for raw in raw_stream_candidates:
        raw_url = raw.get("url")
        if not raw_url:
            continue
        url = str(raw_url).strip()
        decision = check_url(url, policy)
        if decision.allowed and urlsplit(url).scheme.lower() != "https":
            decision.allowed = False
            decision.code = "insecure_http"
            decision.reason = "Only HTTPS streams are published on the HTTPS website"
        if not decision.allowed:
            rejected_urls.append((url, decision.code, decision.reason))
            continue
        key = url_dedupe_key(url)
        normalized = normalize_url(url)
        entry = dict(raw)
        entry["url"] = normalized
        if not entry.get("trust"):
            entry["trust"] = classify_stream_trust(normalized, candidate.get("official_website") or None, policy)
        if key in seen_keys:
            counts["urls_deduped"] += 1
            # Preserve the extra repository attribution on the kept record.
            for kept in allowed_raw:
                if url_dedupe_key(kept["url"]) == key:
                    kept.setdefault("extra_sources", []).append(
                        {
                            "source_repository": entry.get("source_repository") or "",
                            "source_name": entry.get("source_name") or "",
                            "source_url": entry.get("source_url") or "",
                        }
                    )
                    break
            continue
        seen_keys.add(key)
        allowed_raw.append(entry)
        allowed_urls.append(normalized)

    for url, code, reason in rejected_urls:
        counts["urls_rejected"] += 1
        review.append(
            {
                "kind": "url_rejected",
                "id": channel_id_hint,
                "name": raw_name,
                "url": sanitize_url(url),
                "code": code,
                "reason": reason,
                "source": candidate.get("source") or "",
            }
        )

    if not allowed_urls:
        counts["channels_rejected"] += 1
        if not any(item["kind"] == "channel_rejected" and item.get("id") == channel_id_hint for item in review):
            review.append(
                {
                    "kind": "channel_rejected",
                    "id": channel_id_hint,
                    "name": raw_name,
                    "code": "no_allowed_stream",
                    "reason": "No policy-compliant HTTPS stream URL remains for this channel",
                    "source": candidate.get("source") or "",
                }
            )
        return None

    urls = allowed_urls
    # Build the canonical one-to-many stream records. Deduplication is by
    # stable URL fingerprint; the same URL seen in several repositories
    # keeps every attribution in its sources[] list.
    channel_key = _clean_text(candidate.get("tvg_id") or candidate.get("upstream_id") or candidate.get("id") or channel_id_hint, 96)
    max_streams = int(config.get("max_streams_per_channel") or 12)
    stream_records = dedupe_streams(
        allowed_raw,
        channel_key=channel_key,
        now_iso=generated_at,
        previous_by_url=previous_by_url or {},
        max_streams=max_streams,
    )
    for raw in allowed_raw:
        extras = raw.get("extra_sources") or []
        if not extras:
            continue
        target = next((s for s in stream_records if s["url"] == raw["url"]), None)
        if target is None:
            continue
        existing_sources = list(target.get("sources") or [])
        seen_sources = {
            (s.get("source_repository"), s.get("source_name"), s.get("source_url"))
            for s in existing_sources
            if isinstance(s, dict)
        }
        for extra in extras:
            key = (extra.get("source_repository"), extra.get("source_name"), extra.get("source_url"))
            if key not in seen_sources and any(key):
                existing_sources.append(extra)
                seen_sources.add(key)
        target["sources"] = existing_sources
    if len(stream_records) < len(allowed_urls):
        counts["urls_over_limit"] += len(allowed_urls) - len(stream_records)
    if health_map:
        stream_records = apply_health_to_streams(stream_records, health_map, now_iso=generated_at)

    # Retention: streams seen in the previous published catalog but not
    # rediscovered this run are kept as stale (never silently destroyed),
    # unless they are pinned manual streams or older than the retention
    # window. Pinned streams are always kept active.
    if previous_channel_streams:
        current_urls = {s["url"] for s in stream_records}
        previous_lists: list[dict] = []
        for lookup_key in {
            str(candidate.get("tvg_id") or "").lower(),
            str(candidate.get("upstream_id") or "").lower(),
            str(candidate.get("id") or "").lower(),
            normalize_name(raw_name),
        }:
            if lookup_key and lookup_key in previous_channel_streams:
                previous_lists = previous_channel_streams[lookup_key]
                break
        retention_days = int(config.get("stream_retention_days") or 30)
        for previous in previous_lists:
            prev_url = str(previous.get("url") or "")
            if not prev_url or prev_url in current_urls:
                continue
            decision = check_url(prev_url, policy)
            if not decision.allowed or urlsplit(prev_url).scheme.lower() != "https":
                counts["urls_rejected"] += 1
                continue
            last_seen = _clean_text(previous.get("last_seen") or previous.get("first_discovered") or "")
            expired = False
            try:
                seen_dt = datetime.fromisoformat(last_seen.replace("Z", "+00:00")) if last_seen else None
                now_dt = datetime.fromisoformat(generated_at.replace("Z", "+00:00"))
                if seen_dt is not None and (now_dt - seen_dt).days > retention_days and not previous.get("pinned"):
                    expired = True
            except ValueError:
                expired = False
            if expired:
                counts["streams_expired"] += 1
                continue
            stale = dict(previous)
            for field, default in (
                ("quality", ""),
                ("resolution", ""),
                ("language", ""),
                ("languages", []),
                ("region", ""),
                ("feed_id", ""),
                ("protocol", stream_format(prev_url)),
                ("priority", 0),
                ("trust", "unknown"),
                ("labels", []),
                ("status", "unverified"),
                ("verification_level", "none"),
                ("latency_ms", None),
                ("last_checked", None),
                ("last_successful_check", None),
                ("failure_count", 0),
                ("pinned", False),
                ("sources", []),
                ("source_repository", ""),
                ("source_name", ""),
                ("source_url", ""),
            ):
                stale.setdefault(field, default)
            stale["stale"] = not bool(previous.get("pinned"))
            stale.setdefault("stream_id", f"{channel_key}::{stream_fingerprint(prev_url)}")
            stream_records.append(stale)
            counts["streams_retained_stale"] += 1

    name = clean_display_name(raw_name) or raw_name
    alt_names = []
    own_norm = normalize_name(name)
    for alt in candidate.get("alt_names") or []:
        cleaned = clean_display_name(alt)
        if cleaned and normalize_name(cleaned) != own_norm and cleaned not in alt_names:
            alt_names.append(cleaned)

    categories = normalize_categories(candidate.get("categories") or [])
    override_category = candidate.get("category")
    if override_category:
        mapped = normalize_category(override_category)
        if mapped and mapped not in categories:
            categories.insert(0, mapped)
        category = mapped or choose_primary_category(categories, None, name)
    elif categories:
        category = choose_primary_category(categories, None, name)
    else:
        category = "General"
        categories = [category]
    if category not in categories:
        categories.insert(0, category)

    languages, language_codes = _build_language_fields(candidate)
    country = normalize_country(candidate.get("country"))
    if not country and candidate.get("country"):
        # Preserve unknown but plausible ISO-like codes only; otherwise drop.
        country = None
    url = urls[0]
    quality = candidate.get("quality") or infer_quality(url, None, name)
    source = str(candidate.get("source") or ("manual" if candidate.get("manual") else "iptv-org"))
    source_credit = _clean_text(candidate.get("source_credit") or (SOURCE_CREDIT if source == "iptv-org" else "Curated by IPTV"))
    source_url = _normalize_website(candidate.get("source_url")) or (SOURCE_URL if source == "iptv-org" else PAGES_BASE_URL)
    allowed_set = set(urls)
    allowed_key_set = {url_dedupe_key(u) for u in urls}
    provenance = _sanitize_provenance(candidate.get("provenance"), allowed_set, allowed_key_set)
    if not provenance and source == "iptv-org":
        provenance = [
            {
                "source": "iptv-org",
                "source_credit": SOURCE_CREDIT,
                "source_url": SOURCE_URL,
                "role": "stream",
                "url": url,
            }
        ]
    credits = []
    for item in provenance:
        credit = item.get("source_credit")
        if credit and credit not in credits:
            credits.append(credit)
    if source_credit not in credits:
        credits.insert(0, source_credit)
    # Keep the published provenance list compact: streams[] already carries
    # the full per-stream source attributions, so the channel-level list
    # keeps one metadata entry plus the first few stream entries.
    trimmed_provenance: list[dict] = []
    stream_entries_kept = 0
    for item in provenance:
        if item.get("role") == "stream":
            if stream_entries_kept >= 3:
                continue
            stream_entries_kept += 1
        trimmed_provenance.append(item)
    provenance = trimmed_provenance

    result = {
        "schema_version": SCHEMA_VERSION,
        "id": _clean_text(candidate.get("id"), 64),
        "name": name,
        "alt_names": alt_names[:8],
        "alternate_names": alt_names[:8],
        "logo": _normalize_logo(candidate.get("logo")),
        "url": url,
        "fallback_urls": urls[1:],
        "streams": stream_records,
        "preferred_stream_id": "",
        "channel_availability": {"status": "unverified", "total_streams": len(stream_records)},
        "category": category,
        "categories": categories,
        "country": country or "",
        "country_name": country_display_name(country) if country else "",
        "languages": languages,
        "language_codes": language_codes,
        "language": languages[0] if languages else "",
        "quality": quality or "",
        "format": stream_format(url),
        "tvg_id": _clean_text(candidate.get("tvg_id") or candidate.get("upstream_id") or "", 96),
        "feed_id": _clean_text(candidate.get("feed_id"), 64),
        "upstream_id": _clean_text(candidate.get("upstream_id"), 96),
        "official_website": _normalize_website(candidate.get("official_website")),
        "stream_trust": _normalize_stream_trust(candidate, url, policy),
        "is_radio": bool(candidate.get("is_radio")),
        "priority": _priority_for({**candidate, "country": country or "", "manual": bool(candidate.get("manual"))}),
        "status": "unverified",
        "health": None,
        "source": source,
        "source_credit": source_credit,
        "source_url": source_url,
        "sources": credits,
        "provenance": provenance,
        "_manual": bool(candidate.get("manual")),
    }
    # Also alias provenance under the multi-stream name used by the spec.
    result["source_provenance"] = provenance
    _sync_stream_fields(result, generated_at=generated_at, config=config)
    return result


def _merge_channel_records(primary: dict, duplicate: dict, review: list[dict], counts: Counter) -> dict:
    """Merge a duplicate candidate into the higher-priority channel."""
    merged = dict(primary)
    merged["alt_names"] = _merge_unique(primary.get("alt_names"), [duplicate.get("name")], duplicate.get("alt_names"))
    own_norm = normalize_name(merged["name"])
    merged["alt_names"] = [n for n in merged["alt_names"] if normalize_name(n) != own_norm][:8]

    # Merge stream arrays one-to-many: every genuinely different URL from the
    # duplicate record is preserved (subject only to the per-channel cap),
    # and identical URLs merge their repository attributions.
    combined_streams: list[dict] = []
    seen_fps: dict[str, dict] = {}
    for source_channel in (primary, duplicate):
        raw_candidates = source_channel.get("streams") or []
        if raw_candidates:
            iterable = raw_candidates
        else:
            iterable = [
                {"url": u}
                for u in [source_channel.get("url"), *(source_channel.get("fallback_urls") or [])]
                if u
            ]
        for item in iterable:
            if not isinstance(item, dict) or not item.get("url"):
                continue
            fingerprint = stream_fingerprint(str(item["url"]))
            if fingerprint in seen_fps:
                kept = seen_fps[fingerprint]
                sources = list(kept.get("sources") or [])
                known = {
                    (s.get("source_repository"), s.get("source_name"), s.get("source_url"))
                    for s in sources
                    if isinstance(s, dict)
                }
                for extra in item.get("sources") or []:
                    key = (
                        extra.get("source_repository"),
                        extra.get("source_name"),
                        extra.get("source_url"),
                    )
                    if key not in known and any(key):
                        sources.append(extra)
                        known.add(key)
                kept["sources"] = sources
                if item.get("pinned"):
                    kept["pinned"] = True
                continue
            record = dict(item)
            seen_fps[fingerprint] = record
            combined_streams.append(record)
            counts["fallbacks_merged_from_duplicates"] += 1
    merged["streams"] = combined_streams
    _sync_stream_fields(merged, generated_at=utc_now_iso(), config={})

    merged["categories"] = _merge_unique(primary.get("categories"), duplicate.get("categories"))
    merged["alt_names"] = _merge_unique(merged.get("alt_names"))[:8]
    languages = _merge_unique(primary.get("languages"), duplicate.get("languages"))
    codes = _merge_unique(primary.get("language_codes"), duplicate.get("language_codes"))
    merged["languages"] = languages
    merged["language_codes"] = codes
    merged["language"] = languages[0] if languages else ""
    merged["logo"] = primary.get("logo") or duplicate.get("logo") or ""
    merged["official_website"] = primary.get("official_website") or duplicate.get("official_website") or ""
    merged["quality"] = primary.get("quality") or duplicate.get("quality") or ""
    merged["priority"] = max(int(primary.get("priority") or 0), int(duplicate.get("priority") or 0))

    allowed = {merged["url"], *(merged.get("fallback_urls") or [])}
    provenance = list(primary.get("provenance") or [])
    fingerprints = {json.dumps(p, sort_keys=True, ensure_ascii=False) for p in provenance}
    for item in duplicate.get("provenance") or []:
        if item.get("url") and item["url"] not in allowed:
            continue
        fp = json.dumps(item, sort_keys=True, ensure_ascii=False)
        if fp not in fingerprints:
            fingerprints.add(fp)
            provenance.append(item)
    merged["provenance"] = provenance
    merged["source_provenance"] = provenance
    merged["alternate_names"] = list(merged.get("alt_names") or [])
    merged["sources"] = _merge_unique(primary.get("sources"), duplicate.get("sources"))
    merged["_manual"] = bool(primary.get("_manual") or duplicate.get("_manual"))

    counts["channels_deduped"] += 1
    review.append(
        {
            "kind": "duplicate_channel_merged",
            "id": duplicate.get("id") or duplicate.get("tvg_id") or duplicate.get("name"),
            "name": duplicate.get("name"),
            "merged_into": primary.get("id") or primary.get("tvg_id") or primary.get("name"),
            "code": "duplicate_channel",
            "reason": "Duplicate channel merged; fallback sources preserved",
            "source": duplicate.get("source") or "",
        }
    )
    return merged


def _assign_ids_and_dedupe(
    processed: list[dict],
    *,
    legacy: list[dict],
    review: list[dict],
    counts: Counter,
) -> list[dict]:
    # Highest priority first so manual entries keep precedence.
    ordered = sorted(
        processed,
        key=lambda c: (-int(c.get("priority") or 0), -len(c.get("url") or ""), normalize_name(c.get("name") or "")),
    )

    legacy_by_tvg: dict[str, dict] = {}
    legacy_by_name: dict[str, dict] = {}
    legacy_by_url: dict[str, dict] = {}
    for item in legacy:
        if not isinstance(item, dict):
            continue
        legacy_id = _clean_text(item.get("id"))
        if not legacy_id:
            continue
        tvg = _clean_text(item.get("tvg_id") or item.get("upstream_id"))
        if tvg:
            legacy_by_tvg.setdefault(tvg.lower(), item)
        legacy_by_name.setdefault(normalize_name(item.get("name") or legacy_id), item)
        for entry_url in [item.get("url"), *(item.get("fallback_urls") or [])]:
            if entry_url:
                legacy_by_url.setdefault(url_dedupe_key(str(entry_url)), item)

    merged_channels: list[dict] = []
    by_tvg: dict[str, int] = {}
    by_name: dict[str, int] = {}

    def _lookup_index(tvg_key: str, name_key: str) -> int | None:
        if tvg_key and tvg_key in by_tvg:
            return by_tvg[tvg_key]
        if name_key and name_key in by_name:
            return by_name[name_key]
        return None

    def _register(channel: dict, index: int) -> None:
        tvg_key = str(channel.get("tvg_id") or channel.get("upstream_id") or "").lower()
        if tvg_key:
            by_tvg.setdefault(tvg_key, index)
        norm_name = normalize_name(channel.get("name") or "")
        if norm_name:
            country_key = str(channel.get("country") or "")
            # Prefer country-specific matches, but also expose a global name key
            # for entries without a country so duplicates still merge.
            by_name.setdefault(f"{country_key}:{norm_name}", index)
            if not country_key:
                by_name.setdefault(f"*:{norm_name}", index)

    for channel in ordered:
        tvg_key = str(channel.get("tvg_id") or channel.get("upstream_id") or "").lower()
        norm_name = normalize_name(channel.get("name") or "")
        country_key = str(channel.get("country") or "")
        name_key = f"{country_key}:{norm_name}" if norm_name else ""
        index = _lookup_index(tvg_key, name_key)
        if index is None and norm_name:
            # Fall back to a country-agnostic name match when one side lacks a country.
            index = by_name.get(f"*:{norm_name}")
            if index is not None and merged_channels[index].get("country") and country_key:
                index = None
        if index is not None and norm_name and country_key:
            existing_norm = normalize_name(merged_channels[index].get("name") or "")
            existing_country = str(merged_channels[index].get("country") or "")
            if existing_country and existing_country != country_key and not tvg_key:
                index = None
        if index is not None:
            merged_channels[index] = _merge_channel_records(merged_channels[index], channel, review, counts)
            _register(merged_channels[index], index)
            continue
        merged_channels.append(channel)
        _register(channel, len(merged_channels) - 1)

    channels = merged_channels

    used_ids: set[str] = set()
    used_primary_urls: dict[str, str] = {}

    final: list[dict] = []
    for channel in channels:
        channel_name = channel.get("name") or ""
        legacy_match = None
        tvg = str(channel.get("tvg_id") or channel.get("upstream_id") or "").lower()
        if tvg and tvg in legacy_by_tvg:
            legacy_match = legacy_by_tvg[tvg]
        if legacy_match is None:
            legacy_match = legacy_by_url.get(url_dedupe_key(channel.get("url") or ""))
        if legacy_match is None:
            legacy_match = legacy_by_name.get(normalize_name(channel_name))

        channel_id = _clean_text(channel.get("id"), 64)
        if not channel_id and legacy_match and legacy_match.get("id"):
            legacy_candidate = slugify(str(legacy_match["id"]), 64)
            if legacy_candidate and legacy_candidate not in used_ids:
                channel_id = legacy_candidate
        if not channel_id or channel_id in used_ids:
            channel_id = make_channel_id(channel_name, channel.get("country") or None, used_ids)
        used_ids.add(channel_id)

        primary_key = url_dedupe_key(channel.get("url") or "")
        if primary_key in used_primary_urls:
            owner = used_primary_urls[primary_key]
            counts["channels_rejected_duplicate_url"] += 1
            review.append(
                {
                    "kind": "channel_rejected",
                    "id": channel_id,
                    "name": channel_name,
                    "code": "duplicate_stream_url",
                    "reason": f"Primary stream URL already belongs to channel '{owner}'",
                    "source": channel.get("source") or "",
                }
            )
            continue
        used_primary_urls[primary_key] = channel_id

        # Ensure fallbacks do not reuse URLs owned by other channels.
        fallback_urls: list[str] = []
        for fallback in channel.get("fallback_urls") or []:
            fkey = url_dedupe_key(fallback)
            if fkey in used_primary_urls and used_primary_urls[fkey] != channel_id:
                continue
            if fkey == primary_key:
                continue
            if fallback not in fallback_urls:
                fallback_urls.append(fallback)

        channel["id"] = channel_id
        channel["fallback_urls"] = fallback_urls[:MAX_FALLBACKS]
        final.append(channel)

    # Remove fallbacks that duplicate a primary URL of any later channel,
    # keeping streams[] in sync with the backward-compatible fields.
    all_primary = {url_dedupe_key(c["url"]): c["id"] for c in final}
    for channel in final:
        cleaned = []
        for fallback in channel.get("fallback_urls") or []:
            fkey = url_dedupe_key(fallback)
            owner = all_primary.get(fkey)
            if owner and owner != channel["id"]:
                counts["fallback_urls_dropped_duplicate"] += 1
                continue
            cleaned.append(fallback)
        channel["fallback_urls"] = cleaned
        allowed_urls = {channel["url"], *cleaned}
        channel["streams"] = [
            s for s in (channel.get("streams") or []) if s.get("url") in allowed_urls
        ]
        _sync_stream_fields(channel, generated_at=utc_now_iso(), config={})

    final.sort(key=lambda c: (-int(c.get("priority") or 0), normalize_name(c.get("name") or ""), c["id"]))
    return final


def _audit_legacy(
    legacy: list[dict],
    final: list[dict],
    *,
    policy: dict,
    upstream_blocklist: dict[str, str],
) -> dict:
    final_ids = {c["id"] for c in final}
    final_url_keys = {
        url_dedupe_key(u)
        for c in final
        for u in [c.get("url"), *(c.get("fallback_urls") or []), *[s.get("url") for s in (c.get("streams") or []) if isinstance(s, dict)]]
        if u
    }
    final_names: dict[str, str] = {}
    for channel in final:
        names = [channel.get("name"), *(channel.get("alt_names") or [])]
        for name in names:
            norm = normalize_name(name or "")
            if norm:
                final_names.setdefault(norm, channel["id"])

    entries: list[dict] = []
    summary: Counter = Counter()
    for item in legacy:
        if not isinstance(item, dict):
            continue
        legacy_id = str(item.get("id") or "")
        name = str(item.get("name") or legacy_id)
        urls = [u for u in [item.get("url"), *(item.get("fallback_urls") or [])] if u]
        blocked, block_code, block_reason = is_blocked_channel(
            {
                "id": legacy_id,
                "name": name,
                "tvg_id": item.get("tvg_id") or "",
                "upstream_id": item.get("upstream_id") or "",
            },
            policy,
            upstream_blocklist,
        )
        decisions = [check_url(str(u), policy) for u in urls]
        allowed_https = [
            u
            for u, d in zip(urls, decisions)
            if d.allowed and urlsplit(str(u)).scheme.lower() == "https"
        ]

        status = "not_selected"
        code = "not_selected"
        reason = "Not part of the curated catalog"
        mapped_to = None
        if legacy_id in final_ids:
            status, code, reason = "retained", "manual_entry", "Preserved as a curated manual channel"
            mapped_to = legacy_id
        elif any(url_dedupe_key(u) in final_url_keys for u in urls):
            status, code, reason = "retained", "url_matched", "Stream URL preserved in the curated catalog"
        elif normalize_name(name) in final_names:
            mapped_to = final_names[normalize_name(name)]
            status, code, reason = "replaced", "catalog_match", f"Re-aggregated via curated source as '{mapped_to}'"
        elif blocked:
            status, code, reason = "quarantined", block_code or "channel_blocked", block_reason
        elif not allowed_https:
            first_code = next((d.code for d in decisions if not d.allowed), "insecure_http" if urls else "no_url")
            status = "quarantined"
            code = first_code
            if first_code == "insecure_http":
                reason = "Only plain HTTP streams were available; not usable on the HTTPS site"
            else:
                reason = next((d.reason for d in decisions if not d.allowed), "No policy-compliant HTTPS stream")
        else:
            status, code, reason = "not_selected", "not_in_curation", "Policy-compliant, but superseded by the curated channel selection"

        summary[status] += 1
        entries.append(
            {
                "id": legacy_id,
                "name": name,
                "status": status,
                "code": code,
                "reason": reason,
                "mapped_to": mapped_to,
                "source_credit": item.get("source_credit") or "",
                "urls_checked": len(urls),
                "urls_rejected": sum(1 for d in decisions if not d.allowed),
                "sample_rejected_url": next(
                    (sanitize_url(str(u)) for u, d in zip(urls, decisions) if not d.allowed),
                    "",
                ),
            }
        )
    return {
        "summary": dict(summary),
        "total": len(entries),
        "entries": entries,
    }


def _source_summary(final: list[dict], generated_at: str) -> list[dict]:
    counts: Counter = Counter()
    for channel in final:
        for credit in channel.get("sources") or []:
            counts[credit] += 1
    known = {
        SOURCE_CREDIT: {
            "name": SOURCE_CREDIT,
            "url": SOURCE_URL,
            "license": "Unlicense",
            "role": "Public IPTV stream URLs",
        },
        API_CREDIT: {
            "name": API_CREDIT,
            "url": API_URL,
            "license": "Unlicense",
            "role": "Channel metadata, logos, categories, languages and blocklist",
        },
        "Curated by IPTV (official BTV stream)": {
            "name": "BTV official live streams",
            "url": "https://www.btvlive.gov.bd/",
            "license": "Public broadcaster website",
            "role": "Manually curated official BTV National / BTV World streams",
        },
        "Curated by IPTV": {
            "name": "IPTV manual curation",
            "url": "https://github.com/MdMarufHossen71/IPTV",
            "license": "MIT",
            "role": "Manual channel entries and overrides",
        },
    }
    rows: list[dict] = []
    for credit, count in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])):
        meta = known.get(
            credit,
            {
                "name": credit,
                "url": "",
                "license": "See provenance",
                "role": "Attributed source",
            },
        )
        rows.append({**meta, "channels": count})
    return rows


def _merge_extra_playlist_candidates(
    canonical_pool: list[dict],
    extra_candidates: list[dict],
    *,
    policy: dict,
    review: list[dict],
    counts: Counter,
) -> None:
    """Attach streams from an independent playlist source to canonical channels.

    Matching order: exact tvg-id/upstream-id, then normalized name restricted
    to the same country when both sides declare one. Name-only matches across
    different countries are treated as uncertain and queued for review.
    """
    by_tvg: dict[str, dict] = {}
    by_name_country: dict[tuple[str, str], dict] = {}
    for candidate in canonical_pool:
        for key_field in ("tvg_id", "upstream_id"):
            key = str(candidate.get(key_field) or "").lower()
            if key:
                by_tvg.setdefault(key, candidate)
        country_key = str(candidate.get("country") or "")
        norm = normalize_name(candidate.get("name") or "")
        if norm:
            by_name_country.setdefault((country_key, norm), candidate)

    for extra in extra_candidates:
        extra_urls = [extra.get("url"), *(extra.get("fallback_urls") or [])]
        policy_ok_urls = []
        for url in extra_urls:
            if not url:
                continue
            decision = check_url(str(url), policy)
            if decision.allowed and urlsplit(str(url)).scheme.lower() == "https":
                policy_ok_urls.append(str(url))
        if not policy_ok_urls:
            counts["extra_source_entries_policy_rejected"] += 1
            continue

        match = None
        for key_field in ("tvg_id", "upstream_id"):
            key = str(extra.get(key_field) or "").lower()
            if key and key in by_tvg:
                match = by_tvg[key]
                break
        if match is None:
            norm = normalize_name(extra.get("name") or "")
            extra_country = str(extra.get("country") or "")
            candidate_match = by_name_country.get((extra_country, norm))
            if candidate_match is None and not extra_country:
                candidate_match = by_name_country.get(("", norm))
            if candidate_match is not None:
                match = candidate_match

        if match is None:
            counts["discovered_unmatched"] += 1
            review.append(
                {
                    "kind": "discovered_unmatched",
                    "id": extra.get("tvg_id") or extra.get("upstream_id") or extra.get("name") or "",
                    "name": extra.get("name") or "",
                    "url": sanitize_url(policy_ok_urls[0]),
                    "code": "no_reliable_match",
                    "reason": "Valid stream(s) found in the BD country playlist with no canonical catalog channel; queued for curation review",
                    "source": extra.get("source_credit") or "iptv-org country playlist",
                }
            )
            continue

        # Attach as additional stream candidates (policy re-checked later).
        existing_urls = {
            str(item.get("url"))
            for item in (match.get("all_streams") or [])
            if isinstance(item, dict)
        }
        if not match.get("all_streams"):
            synthesized = []
            for url in [match.get("url"), *(match.get("fallback_urls") or [])]:
                if url:
                    synthesized.append(
                        {
                            "url": url,
                            "feed": match.get("feed_id") or "",
                            "feed_id": match.get("feed_id") or "",
                            "quality": match.get("quality") or "",
                            "trust": match.get("stream_trust") or "",
                            "source_repository": match.get("source") or "",
                            "source_name": match.get("source") or "",
                            "source_url": match.get("source_url") or "",
                            "pinned": bool(match.get("manual")),
                        }
                    )
            match["all_streams"] = synthesized
            existing_urls = {str(item["url"]) for item in synthesized}
        for url in policy_ok_urls:
            if url not in existing_urls:
                match["all_streams"].append(
                    {
                        "url": url,
                        "feed": extra.get("feed_id") or "",
                        "feed_id": extra.get("feed_id") or "",
                        "quality": extra.get("quality") or "",
                        "trust": extra.get("stream_trust") or "",
                        "source_repository": "iptv-org/iptv (BD playlist)",
                        "source_name": "iptv-org/iptv (BD playlist)",
                        "source_url": SOURCE_URL,
                    }
                )
                existing_urls.add(url)
                counts["extra_source_streams_added"] += 1
        provenance = match.setdefault("provenance", [])
        for item in extra.get("provenance") or []:
            if isinstance(item, dict) and item not in provenance:
                provenance.append(item)


def build_catalog(
    root: Path | str = ROOT,
    *,
    offline: bool = False,
    refresh: bool = False,
    cache_dir: Path | str | None = None,
    policy_path: Path | str | None = None,
    write: bool = True,
) -> dict:
    """Run the full catalog build. Returns a summary dictionary."""
    root = Path(root)
    cache_path = Path(cache_dir) if cache_dir else root / ".cache"
    data_dir = root / "data"
    reports_dir = root / "reports"
    policy = load_policy(policy_path or data_dir / "policy.json")
    generated_at = utc_now_iso()
    review: list[dict] = []
    counts: Counter = Counter()

    manual_path = data_dir / "manual_channels.json"
    selection_path = data_dir / "curated_channels.json"
    legacy_path = data_dir / "legacy_channels.json"

    try:
        manual_entries = load_manual_channels(manual_path)
    except ManualSourceError as exc:
        raise RuntimeError(f"Failed to load manual channels: {exc}") from exc

    selection_doc = read_json(selection_path, {})
    if isinstance(selection_doc, list):
        selection = selection_doc
    elif isinstance(selection_doc, dict) and isinstance(selection_doc.get("channels"), list):
        selection = selection_doc["channels"]
    else:
        raise RuntimeError(f"Invalid curated channel selection: {selection_path}")
    if selection and all(isinstance(item, dict) for item in selection) and not any("id" in item for item in selection):
        raise RuntimeError("Curated channel selection entries must contain an 'id' field")

    fetcher = Fetcher(cache_path, refresh=refresh, offline=offline)
    metadata = IptvOrgMetadata.from_api(fetcher)
    warnings = list(fetcher.warnings)

    # Enrich manual entries with metadata (fills logo/country/languages/etc.
    # while preserving explicit manual overrides).
    enriched_manual = []
    for entry in manual_entries:
        try:
            enriched_manual.append(metadata.enrich_candidate(entry))
        except Exception as exc:  # noqa: BLE001 - keep manual entry usable even if enrichment fails
            warnings.append(f"Manual enrichment failed for {entry.get('id') or entry.get('name')}: {exc}")
            enriched_manual.append(entry)

    catalog_adapter = IptvOrgCatalogAdapter(metadata, selection, policy)
    curated_candidates, unresolved = catalog_adapter.build()
    warnings.extend(catalog_adapter.warnings)

    # Multi-source discovery: also ingest the iptv-org Bangladesh country
    # playlist as an independent source. Its streams are attached to
    # existing canonical channels (matched by tvg-id, then guarded
    # name+country); valid entries without a reliable match are recorded
    # in the review queue instead of silently creating duplicate channels.
    try:
        playlist_adapter = IptvOrgStreamsAdapter(fetcher, metadata, countries=["bd"])
        extra_candidates = playlist_adapter.load()
        warnings.extend(playlist_adapter.warnings)
    except Exception as exc:  # noqa: BLE001 - extra source must never break the build
        warnings.append(f"Extra playlist source failed (continuing without it): {exc}")
        extra_candidates = []
    canonical_pool = [*enriched_manual, *curated_candidates]
    _merge_extra_playlist_candidates(
        canonical_pool, extra_candidates, policy=policy, review=review, counts=counts
    )
    for item in unresolved:
        counts["curated_unresolved"] += 1
        review.append(
            {
                "kind": "curated_channel_unresolved",
                "id": item.get("id") or "",
                "name": item.get("name") or "",
                "code": item.get("reason") or "no_allowed_stream",
                "reason": item.get("message") or "No allowed stream found",
                "source": "curated-selection",
            }
        )

    config = load_maintenance_config(data_dir / "maintenance.json")
    previous_by_url = _load_previous_streams(root / "channels.json", generated_at)
    previous_channel_streams: dict[str, list[dict]] = {}
    previous_doc = read_json(root / "channels.json", None)
    if isinstance(previous_doc, list):
        for prev_channel in previous_doc:
            if not isinstance(prev_channel, dict):
                continue
            prev_streams = prev_channel.get("streams")
            if not (isinstance(prev_streams, list) and prev_streams):
                prev_streams = [
                    {
                        "url": u,
                        "first_discovered": generated_at,
                        "last_seen": generated_at,
                        "status": "unverified",
                        "failure_count": 0,
                    }
                    for u in [prev_channel.get("url"), *(prev_channel.get("fallback_urls") or [])]
                    if u
                ]
            for lookup_key in {
                str(prev_channel.get("tvg_id") or "").lower(),
                str(prev_channel.get("upstream_id") or "").lower(),
                str(prev_channel.get("id") or "").lower(),
                normalize_name(prev_channel.get("name") or ""),
            }:
                if lookup_key:
                    previous_channel_streams[lookup_key] = list(prev_streams)

    status_path = root / "reports" / "stream-status.json"
    if not status_path.exists():
        status_path = data_dir / "status.json"
    health_map = _load_health_map(status_path)

    processed: list[dict] = []
    for candidate in [*enriched_manual, *curated_candidates]:
        normalized = _process_candidate(
            candidate,
            policy=policy,
            upstream_blocklist=metadata.blocklist,
            review=review,
            counts=counts,
            previous_by_url=previous_by_url,
            previous_channel_streams=previous_channel_streams,
            health_map=health_map,
            config=config,
            generated_at=generated_at,
        )
        if normalized:
            processed.append(normalized)

    legacy_doc = read_json(legacy_path, [])
    legacy = legacy_doc if isinstance(legacy_doc, list) else []
    final = _assign_ids_and_dedupe(processed, legacy=legacy, review=review, counts=counts)

    # Per-stream health was folded into streams[] during processing; refresh
    # derived fields once more after ID assignment/deduplication.
    for channel in final:
        _sync_stream_fields(channel, generated_at=generated_at, config=config)
        counts["streams_total"] += len(channel.get("streams") or [])

    # Strip internal keys and make provenance dicts stable.
    for channel in final:
        channel.pop("_manual", None)

    legacy_audit = _audit_legacy(legacy, final, policy=policy, upstream_blocklist=metadata.blocklist)
    for entry in legacy_audit["entries"]:
        if entry["status"] == "quarantined":
            review.append(
                {
                    "kind": "legacy_channel_quarantined",
                    "id": entry["id"],
                    "name": entry["name"],
                    "url": entry["sample_rejected_url"],
                    "code": entry["code"],
                    "reason": entry["reason"],
                    "source": entry.get("source_credit") or "legacy",
                }
            )

    # De-duplicate review entries and cap size.
    seen_review: set[str] = set()
    deduped_review: list[dict] = []
    for item in review:
        fp = json.dumps(item, sort_keys=True, ensure_ascii=False)
        if fp in seen_review:
            continue
        seen_review.add(fp)
        deduped_review.append(item)
    if len(deduped_review) > MAX_REVIEW_ITEMS:
        deduped_review = deduped_review[:MAX_REVIEW_ITEMS]

    sources = _source_summary(final, generated_at)
    country_counts = Counter(c["country"] for c in final if c.get("country"))
    category_counts = Counter(c["category"] for c in final if c.get("category"))
    language_counts = Counter(lang for c in final for lang in c.get("languages") or [])
    health_counts = Counter(
        (c.get("channel_availability") or {}).get("status", "unverified") for c in final
    )
    stream_status_counts = Counter(
        str(s.get("status") or "unverified")
        for c in final
        for s in (c.get("streams") or [])
    )
    total_streams = sum(len(c.get("streams") or []) for c in final)

    catalog_meta = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": generated_at,
        "pages_url": PAGES_BASE_URL,
        "timezone": "Asia/Dhaka",
        "channel_count": len(final),
        "bd_channel_count": sum(1 for c in final if c.get("country") == "BD"),
        "country_count": len(country_counts),
        "category_count": len(category_counts),
        "language_count": len(language_counts),
        "counts_by_country": dict(country_counts.most_common()),
        "counts_by_category": dict(category_counts.most_common()),
        "counts_by_language": dict(language_counts.most_common()),
        "health_counts": dict(health_counts),
        "stream_status_counts": dict(stream_status_counts),
        "total_streams": total_streams,
        "last_sync_at": generated_at,
        "playlists": {
            "standard": "playlist.m3u",
            "all_streams": "playlist-all.m3u",
        },
        "sources": [
            {
                "name": item["name"],
                "url": item["url"],
                "license": item["license"],
                "role": item["role"],
                "channels": item["channels"],
            }
            for item in sources
        ],
        "epg": {
            "url": "epg.xml",
            "json": "data/epg.json",
            "timezone": "Asia/Dhaka",
        },
    }
    build_report = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": generated_at,
        "manual_inputs": len(manual_entries),
        "curated_inputs": len(selection),
        "curated_unresolved": len(unresolved),
        "final_channels": len(final),
        "bd_channels": catalog_meta["bd_channel_count"],
        "countries": catalog_meta["country_count"],
        "categories": catalog_meta["category_count"],
        "languages": catalog_meta["language_count"],
        "counts": dict(counts),
        "review_queue_size": len(deduped_review),
        "legacy_audit_summary": legacy_audit["summary"],
        "warnings": warnings[:30],
    }

    if write:
        write_json(root / "channels.json", final)
        playlist = generate_m3u(final, epg_url=EPG_URL)
        (root / "playlist.m3u").write_text(playlist, encoding="utf-8", newline="\n")
        all_streams_playlist = generate_all_streams_m3u(final, epg_url=EPG_URL)
        (root / "playlist-all.m3u").write_text(
            all_streams_playlist, encoding="utf-8", newline="\n"
        )
        write_json(data_dir / "catalog.json", catalog_meta)
        write_json(data_dir / "review-queue.json", {
            "schema_version": SCHEMA_VERSION,
            "generated_at": generated_at,
            "note": "Rejected, quarantined and deduplicated items. URLs are redacted (query values and token-like path segments removed).",
            "count": len(deduped_review),
            "items": deduped_review,
        })
        write_json(data_dir / "sources.json", {
            "generated_at": generated_at,
            "note": "Sources that actually contributed to the published catalog. Research-only projects are documented in SOURCES.md.",
            "sources": sources,
        })
        write_json(reports_dir / "build-report.json", build_report)
        write_json(reports_dir / "legacy-audit.json", {
            "generated_at": generated_at,
            **legacy_audit,
        })

    return {
        "channels": final,
        "catalog": catalog_meta,
        "report": build_report,
        "review": deduped_review,
        "legacy_audit": legacy_audit,
        "warnings": warnings,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build the normalized IPTV catalog and playlist")
    parser.add_argument("--offline", action="store_true", help="Use only cached upstream responses")
    parser.add_argument("--refresh", action="store_true", help="Ignore the HTTP cache TTL and refetch upstream data")
    parser.add_argument("--cache-dir", default=None, help="Directory for upstream HTTP cache")
    parser.add_argument("--policy", default=None, help="Path to policy JSON")
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args(argv)

    try:
        result = build_catalog(
            offline=args.offline,
            refresh=args.refresh,
            cache_dir=args.cache_dir,
            policy_path=args.policy,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[error] Build failed: {exc}", file=sys.stderr)
        return 1

    if not args.quiet:
        report = result["report"]
        print(f"Catalog built: {report['final_channels']} channels ({report['bd_channels']} BD) across "
              f"{report['countries']} countries / {report['categories']} categories / {report['languages']} languages")
        print(f"Manual inputs: {report['manual_inputs']}, curated inputs: {report['curated_inputs']}, "
              f"unresolved: {report['curated_unresolved']}")
        print(f"Counts: {json.dumps(report['counts'], sort_keys=True)}")
        print(f"Legacy audit: {json.dumps(report['legacy_audit_summary'], sort_keys=True)}")
        print(f"Review queue items: {report['review_queue_size']}")
        for warning in result["warnings"][:10]:
            print(f"[warn] {warning}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
