"""Multi-stream model: fingerprints, deduplication, ranking and availability.

One canonical channel owns many independently tracked streams. This module is
the single place that decides:

* how a stream URL is fingerprinted for deduplication (meaningful query
  parameters are kept, tracking parameters dropped, fragments removed);
* which record wins when the same URL is discovered in several repositories
  (all attributions are preserved in ``sources``);
* how streams are ranked for playback/preferred selection (verified health,
  trust, configured priority, quality, latency);
* how channel-level availability is derived from per-stream health with a
  configurable repeated-failure threshold and freshness window.

It is deliberately free of network/file IO so it can be unit-tested with
fixtures that simulate several upstream repositories at once.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

from normalize_channels import infer_quality, is_hls_url, normalize_url, url_dedupe_key

HEALTH_PLAYABLE = "playable"
HEALTH_HLS_VALID = "hls_valid"
HEALTH_REACHABLE = "reachable"
HEALTH_GEO_RESTRICTED = "geo_restricted"
HEALTH_UNSUPPORTED = "unsupported"
HEALTH_UNVERIFIED = "unverified"
HEALTH_BROKEN = "broken"

WORKING_HEALTH = {HEALTH_PLAYABLE, HEALTH_HLS_VALID, HEALTH_REACHABLE}
DEGRADED_HEALTH = {HEALTH_GEO_RESTRICTED, HEALTH_UNSUPPORTED}

TRUST_RANK = {"official": 30, "fast": 20, "community": 5, "unknown": 0}
QUALITY_RANK = {"4K": 50, "1080p": 40, "720p": 30, "576p": 20, "480p": 10, "360p": 5, "SD": 3}

DEFAULT_MAINTENANCE = {
    "offline_failure_threshold": 3,
    "health_freshness_hours": 72,
    "max_streams_per_channel": 12,
    "stream_retention_days": 30,
    "remove_stale_after_runs": 5,
}


def load_maintenance_config(path=None) -> dict:
    config = dict(DEFAULT_MAINTENANCE)
    if path:
        try:
            data = json.loads(path.read_text(encoding="utf-8")) if hasattr(path, "read_text") else json.loads(open(path, encoding="utf-8").read())
            if isinstance(data, dict):
                config.update(data)
        except (OSError, ValueError):
            pass
    return config


def stream_fingerprint(url: str) -> str:
    """Stable fingerprint of a normalized stream URL (keeps query semantics)."""
    key = url_dedupe_key(url) or normalize_url(url)
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def make_stream_id(channel_key: str, url: str) -> str:
    return f"{channel_key}::{stream_fingerprint(url)}" if channel_key else stream_fingerprint(url)


def _parse_time(value: Any) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def is_health_fresh(entry: dict | None, *, now: datetime | None = None, freshness_hours: int = 72) -> bool:
    if not entry:
        return False
    checked = _parse_time(entry.get("last_checked") or entry.get("checked_at"))
    if checked is None:
        return False
    reference = now or datetime.now(timezone.utc)
    age_hours = (reference - checked).total_seconds() / 3600
    return 0 <= age_hours <= freshness_hours


def effective_stream_status(entry: dict | None, *, now: datetime | None = None, freshness_hours: int = 72) -> str:
    """Status used for decisions: stale results degrade to unverified."""
    if not entry:
        return HEALTH_UNVERIFIED
    status = str(entry.get("status") or HEALTH_UNVERIFIED)
    if status == HEALTH_UNVERIFIED:
        return status
    if not is_health_fresh(entry, now=now, freshness_hours=freshness_hours):
        return HEALTH_UNVERIFIED
    return status


def stream_score(stream: dict, *, now: datetime | None = None, freshness_hours: int = 72) -> int:
    """Rank streams for automatic selection (higher is better)."""
    status = effective_stream_status(stream, now=now, freshness_hours=freshness_hours)
    score = 0
    if status == HEALTH_PLAYABLE:
        score += 400
    elif status == HEALTH_HLS_VALID:
        score += 300
    elif status == HEALTH_REACHABLE:
        score += 150
    elif status == HEALTH_UNVERIFIED:
        score += 50
    elif status in DEGRADED_HEALTH:
        score -= 50
    elif status == HEALTH_BROKEN:
        score -= 200

    # Previous success keeps a stream preferred across transient failures.
    if stream.get("last_successful_check"):
        score += 20

    score += TRUST_RANK.get(str(stream.get("trust") or "unknown"), 0)

    configured = stream.get("priority")
    if isinstance(configured, (int, float)):
        score += int(configured)
    else:
        score += int(stream.get("configured_priority") or 0)

    quality = str(stream.get("quality") or "")
    # Unverified quality claims must not outrank verified health (handled
    # above, which dominates); quality only breaks ties within a health tier.
    score += QUALITY_RANK.get(quality, 0)

    latency = stream.get("latency_ms")
    if isinstance(latency, (int, float)) and latency >= 0:
        # Faster is better, bounded bonus so latency never overrides health.
        score += max(0, 20 - int(latency) // 250)

    labels = stream.get("labels") or []
    if any("geo-blocked" in str(label).lower() for label in labels):
        score -= 25

    failures = stream.get("failure_count")
    if isinstance(failures, int):
        score -= min(failures, 5) * 5
    return score


def rank_streams(streams: list[dict], *, now: datetime | None = None, freshness_hours: int = 72) -> list[dict]:
    return sorted(
        streams,
        key=lambda s: (-stream_score(s, now=now, freshness_hours=freshness_hours), str(s.get("url") or "")),
    )


def channel_availability(
    streams: list[dict],
    *,
    now: datetime | None = None,
    freshness_hours: int = 72,
    offline_failure_threshold: int = 3,
) -> dict:
    """Derive channel-level availability from independent stream health.

    * any working stream -> available (even if others fail)
    * every eligible stream repeatedly broken (>= threshold) -> offline
    * any degraded (geo/unsupported) and nothing working -> degraded
    * otherwise (unverified / stale / mixed single failures) -> unverified
    """
    if not streams:
        return {"status": HEALTH_UNVERIFIED, "working_streams": 0, "total_streams": 0}
    working = 0
    degraded = 0
    repeatedly_broken = 0
    unverified = 0
    for stream in streams:
        status = effective_stream_status(stream, now=now, freshness_hours=freshness_hours)
        if status in WORKING_HEALTH:
            working += 1
        elif status in DEGRADED_HEALTH:
            degraded += 1
        elif status == HEALTH_BROKEN:
            failures = stream.get("failure_count")
            if not isinstance(failures, int) or failures < offline_failure_threshold:
                failures = offline_failure_threshold if not isinstance(failures, int) else failures
                # A single fresh broken result without a failure history is
                # treated as one failure, not threshold failures.
                if stream.get("failure_count") is None and stream.get("last_checked"):
                    failures = 1
            if failures >= offline_failure_threshold:
                repeatedly_broken += 1
            else:
                unverified += 1
        else:
            unverified += 1

    if working:
        status = "available"
    elif repeatedly_broken == len(streams):
        status = "offline"
    elif degraded and not unverified:
        status = "degraded"
    elif degraded and working == 0 and repeatedly_broken and repeatedly_broken < len(streams):
        status = "degraded" if degraded >= unverified else HEALTH_UNVERIFIED
    else:
        status = HEALTH_UNVERIFIED

    return {
        "status": status,
        "working_streams": working,
        "degraded_streams": degraded,
        "repeatedly_broken_streams": repeatedly_broken,
        "unverified_streams": unverified,
        "total_streams": len(streams),
        "freshness_hours": freshness_hours,
        "offline_failure_threshold": offline_failure_threshold,
    }


def _source_attribution(source: dict) -> dict:
    return {
        "source_repository": str(source.get("source_repository") or source.get("repository") or ""),
        "source_name": str(source.get("source_name") or source.get("source") or ""),
        "source_url": str(source.get("source_url") or source.get("url") or ""),
    }


def build_stream_record(
    raw: dict,
    *,
    channel_key: str,
    now_iso: str,
    previous: dict | None = None,
) -> dict:
    """Build one canonical stream record, preserving discovery history."""
    url = normalize_url(str(raw.get("url") or ""))
    source = _source_attribution(raw)
    previous = previous or {}
    quality = raw.get("quality") or previous.get("quality") or infer_quality(url, raw.get("declared_quality"))
    languages = raw.get("languages") or previous.get("languages") or []
    if isinstance(languages, str):
        languages = [languages]
    record = {
        "stream_id": str(previous.get("stream_id") or make_stream_id(channel_key, url)),
        "url": url,
        "source_repository": source["source_repository"] or str(previous.get("source_repository") or ""),
        "source_name": source["source_name"] or str(previous.get("source_name") or previous.get("source") or ""),
        "source_url": source["source_url"] or str(previous.get("source_url") or ""),
        "quality": quality or "",
        "resolution": raw.get("resolution") or previous.get("resolution") or "",
        "language": str(raw.get("language") or previous.get("language") or (languages[0] if languages else "")),
        "languages": list(languages),
        "region": str(raw.get("region") or raw.get("feed") or previous.get("region") or previous.get("feed_id") or ""),
        "feed_id": str(raw.get("feed_id") or raw.get("feed") or previous.get("feed_id") or ""),
        "protocol": "hls" if is_hls_url(url) else "direct",
        "priority": raw.get("priority") if isinstance(raw.get("priority"), (int, float)) else previous.get("priority", 0),
        "configured_priority": raw.get("configured_priority") or 0,
        "trust": str(raw.get("trust") or previous.get("trust") or "unknown"),
        "labels": list(raw.get("labels") or previous.get("labels") or []),
        "status": str(previous.get("status") or HEALTH_UNVERIFIED),
        "verification_level": str(previous.get("verification_level") or "none"),
        "latency_ms": previous.get("latency_ms"),
        "last_checked": previous.get("last_checked"),
        "last_successful_check": previous.get("last_successful_check"),
        "failure_count": int(previous.get("failure_count") or 0) if isinstance(previous.get("failure_count"), int) else 0,
        "first_discovered": str(previous.get("first_discovered") or now_iso),
        "last_seen": now_iso,
        "pinned": bool(raw.get("pinned") or previous.get("pinned")),
        "stale": False,
        "sources": list(previous.get("sources") or []),
    }
    # Host kept for display/debug; never credentials (URLs are policy-checked).
    try:
        record["host"] = (urlsplit(url).hostname or "")
    except ValueError:
        record["host"] = ""
    return record


def merge_stream_sources(existing: dict, incoming: dict) -> dict:
    """Merge attributions when the same URL appears in multiple repositories."""
    merged = dict(existing)
    sources = list(merged.get("sources") or [])
    known = {(s.get("source_repository"), s.get("source_name"), s.get("source_url")) for s in sources if isinstance(s, dict)}
    attribution = _source_attribution(incoming)
    key = (attribution["source_repository"], attribution["source_name"], attribution["source_url"])
    if key not in known and any(key):
        sources.append(attribution)
    merged["sources"] = sources
    merged["last_seen"] = incoming.get("last_seen") or merged.get("last_seen")
    if incoming.get("pinned"):
        merged["pinned"] = True
    if not merged.get("first_discovered") or (incoming.get("first_discovered") and incoming["first_discovered"] < merged["first_discovered"]):
        merged["first_discovered"] = incoming.get("first_discovered") or merged.get("first_discovered")
    # Fill empty descriptive fields only; never overwrite a working URL's
    # verified quality/status with an unverified claim from another source.
    for field in ("quality", "resolution", "language", "region", "feed_id"):
        if not merged.get(field) and incoming.get(field):
            merged[field] = incoming[field]
    if str(incoming.get("trust") or "") in TRUST_RANK and TRUST_RANK[str(incoming["trust"])] > TRUST_RANK.get(str(merged.get("trust") or "unknown"), 0):
        merged["trust"] = incoming["trust"]
    labels = _merge_str_lists(merged.get("labels"), incoming.get("labels"))
    merged["labels"] = labels
    return merged


def _merge_str_lists(*values: Any) -> list[str]:
    result: list[str] = []
    for value in values:
        if not value:
            continue
        items = [value] if isinstance(value, str) else list(value)
        for item in items:
            text = str(item)
            if text and text not in result:
                result.append(text)
    return result


def dedupe_streams(raw_streams: list[dict], *, channel_key: str, now_iso: str, previous_by_url: dict[str, dict] | None = None, max_streams: int | None = 12) -> list[dict]:
    """Deduplicate gathered stream candidates by fingerprint.

    Genuinely different URLs (different host/path/query semantics) are kept.
    The same URL found in several repositories becomes one record whose
    ``sources`` list preserves every attribution.
    """
    previous_by_url = previous_by_url or {}
    by_fingerprint: dict[str, dict] = {}
    order: list[str] = []
    for raw in raw_streams:
        url = normalize_url(str(raw.get("url") or ""))
        if not url:
            continue
        fingerprint = stream_fingerprint(url)
        previous = previous_by_url.get(url) or previous_by_url.get(fingerprint)
        built = build_stream_record(raw, channel_key=channel_key, now_iso=now_iso, previous=previous)
        attribution = _source_attribution(raw)
        if not built.get("sources") and any(attribution.values()):
            built["sources"] = [attribution]
        if fingerprint in by_fingerprint:
            by_fingerprint[fingerprint] = merge_stream_sources(by_fingerprint[fingerprint], built)
        else:
            by_fingerprint[fingerprint] = built
            order.append(fingerprint)

    ranked = rank_streams(list(by_fingerprint.values()))
    if max_streams is not None and len(ranked) > max_streams:
        # Pinned/manual streams are never dropped by the cap.
        pinned = [s for s in ranked if s.get("pinned")]
        rest = [s for s in ranked if not s.get("pinned")]
        ranked = pinned + rest[: max(0, max_streams - len(pinned))]
    return ranked


def apply_health_to_streams(streams: list[dict], health_by_url: dict[str, dict], *, now_iso: str) -> list[dict]:
    """Fold per-URL health results into stream records (non-destructive)."""
    updated: list[dict] = []
    for stream in streams:
        entry = health_by_url.get(stream["url"]) or health_by_url.get(stream.get("stream_id") or "")
        record = dict(stream)
        if entry:
            status = str(entry.get("status") or HEALTH_UNVERIFIED)
            record["status"] = status
            record["verification_level"] = str(entry.get("verification_level") or record.get("verification_level") or "none")
            record["last_checked"] = str(entry.get("checked_at") or entry.get("last_checked") or now_iso)
            if isinstance(entry.get("latency_ms"), (int, float)):
                record["latency_ms"] = int(entry["latency_ms"])
            if entry.get("error_class"):
                record["error_class"] = str(entry["error_class"])
            else:
                record.pop("error_class", None)
            if status in WORKING_HEALTH:
                record["last_successful_check"] = record["last_checked"]
                record["failure_count"] = 0
            elif status == HEALTH_BROKEN:
                previous_failures = stream.get("failure_count") if isinstance(stream.get("failure_count"), int) else  friendly_failure_count(stream, entry)
                record["failure_count"] = int(entry.get("failure_count") or (previous_failures + 1))
            elif status in DEGRADED_HEALTH:
                record["failure_count"] = int(stream.get("failure_count") or 0)
        updated.append(record)
    return updated


def friendly_failure_count(stream: dict, entry: dict) -> int:
    value = stream.get("failure_count")
    return int(value) if isinstance(value, int) else 0


def finalize_channel_streams(streams: list[dict], *, now_iso: str, config: dict | None = None) -> tuple[list[dict], str, dict]:
    config = config or DEFAULT_MAINTENANCE
    ranked = rank_streams(streams, freshness_hours=int(config.get("health_freshness_hours") or 72))
    availability = channel_availability(
        ranked,
        freshness_hours=int(config.get("health_freshness_hours") or 72),
        offline_failure_threshold=int(config.get("offline_failure_threshold") or 3),
    )
    preferred_id = ranked[0]["stream_id"] if ranked else ""
    return ranked, preferred_id, availability
