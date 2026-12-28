"""Multi-stream acceptance fixtures.

Covers: one channel in 5 repositories, 5 distinct URLs on one canonical
channel, duplicate URLs across repositories merging attributions, regional
feeds kept separate, new URL added without deleting existing links,
broken-primary fallback ranking, channel offline only after all streams
repeatedly fail, pinned/manual preservation, and backward compatibility.
"""

from collections import Counter

from streams import (
    apply_health_to_streams,
    channel_availability,
    dedupe_streams,
    finalize_channel_streams,
    rank_streams,
    stream_fingerprint,
)

from conftest import NOW


def _raw(url, repo, **extra):
    base = {
        "url": url,
        "source_repository": repo,
        "source_name": repo,
        "source_url": f"https://github.com/{repo}",
    }
    base.update(extra)
    return base


REPO_A = "iptv-org/iptv"
REPO_B = "example-org/repo-b"
REPO_C = "example-org/repo-c"
REPO_D = "example-org/repo-d"
REPO_E = "example-org/repo-e"


def _five_repo_candidates():
    return [
        _raw("https://cdn-a.example.com/bbc/index.m3u8", REPO_A, quality="1080p", trust="fast"),
        _raw("https://cdn-b.example.com/bbc/live.m3u8", REPO_B, quality="720p", trust="official"),
        _raw("https://cdn-c.example.com/bbc/hls.m3u8", REPO_C, quality="720p", trust="community"),
        _raw("https://cdn-d.example.com/bbc/playlist.m3u8", REPO_D, quality="480p", trust="community"),
        _raw("https://cdn-e.example.com/bbc/master.m3u8", REPO_E, quality="576p", trust="community"),
    ]


def test_one_channel_five_repos_five_distinct_urls():
    streams = dedupe_streams(_five_repo_candidates(), channel_key="BBCNews.uk", now_iso=NOW)
    assert len(streams) == 5
    urls = {s["url"] for s in streams}
    assert len(urls) == 5
    repos = set()
    for stream in streams:
        repos.add(stream["source_repository"])
        assert stream["first_discovered"] == NOW
        assert stream["last_seen"] == NOW
        assert stream["protocol"] == "hls" if stream["url"].endswith(".m3u8") else True
    assert repos == {REPO_A, REPO_B, REPO_C, REPO_D, REPO_E}


def test_duplicate_url_across_repos_merges_attribution_not_record():
    candidates = _five_repo_candidates()
    candidates.append(_raw("https://cdn-a.example.com/bbc/index.m3u8", REPO_E, quality="1080p"))
    candidates.append(_raw("https://cdn-a.example.com/bbc/index.m3u8#frag", REPO_D))
    streams = dedupe_streams(candidates, channel_key="BBCNews.uk", now_iso=NOW)
    assert len(streams) == 5
    shared = next(s for s in streams if s["url"] == "https://cdn-a.example.com/bbc/index.m3u8")
    attributed = {src["source_repository"] for src in shared["sources"]}
    assert attributed == {REPO_A, REPO_E, REPO_D}


def test_stable_fingerprint_ignores_tracking_params_only():
    a = stream_fingerprint("https://cdn.example.com/live/index.m3u8?utm_source=x&session=keep")
    b = stream_fingerprint("https://cdn.example.com/live/index.m3u8?session=keep")
    assert a == b
    c = stream_fingerprint("https://cdn.example.com/live/index.m3u8?session=other")
    assert a != c


def test_regional_feeds_remain_separate_channels():
    uk = dedupe_streams(
        [_raw("https://cdn.example.com/bbc/uk.m3u8", REPO_A, region="UK", feed="UKHD")],
        channel_key="BBCNews.uk",
        now_iso=NOW,
    )
    asia = dedupe_streams(
        [_raw("https://cdn.example.com/bbc/asia.m3u8", REPO_A, region="Asia", feed="Asia")],
        channel_key="BBCNews.uk@Asia",
        now_iso=NOW,
    )
    assert uk[0]["url"] != asia[0]["url"]
    assert uk[0]["stream_id"] != asia[0]["stream_id"]


def test_new_url_added_without_deleting_existing_links():
    first_run = dedupe_streams(_five_repo_candidates()[:2], channel_key="BBCNews.uk", now_iso=NOW)
    previous = {s["url"]: s for s in first_run}
    second_run = dedupe_streams(
        _five_repo_candidates()[:3],
        channel_key="BBCNews.uk",
        now_iso="2026-12-29T03:17:00Z",
        previous_by_url=previous,
    )
    urls = {s["url"] for s in second_run}
    assert len(second_run) == 3
    for old_url in previous:
        assert old_url in urls
        retained = next(s for s in second_run if s["url"] == old_url)
        assert retained["first_discovered"] == NOW
        assert retained["last_seen"] == "2026-12-29T03:17:00Z"


def test_broken_primary_triggers_fallback_ranking():
    streams = dedupe_streams(_five_repo_candidates(), channel_key="BBCNews.uk", now_iso=NOW)
    health = {
        streams[0]["url"]: {
            "status": "broken",
            "checked_at": NOW,
            "failure_count": 1,
            "latency_ms": 9000,
        },
        streams[1]["url"]: {
            "status": "playable",
            "checked_at": NOW,
            "failure_count": 0,
            "latency_ms": 120,
        },
    }
    updated = apply_health_to_streams(streams, health, now_iso=NOW)
    ranked = rank_streams(updated)
    assert ranked[0]["url"] == streams[1]["url"]
    _ranked, preferred_id, availability = finalize_channel_streams(updated, now_iso=NOW, config={})
    assert preferred_id == streams[1]["stream_id"]
    assert availability["status"] == "available"


def test_one_working_and_four_failed_channel_available():
    streams = dedupe_streams(_five_repo_candidates(), channel_key="BBCNews.uk", now_iso=NOW)
    health = {}
    for i, stream in enumerate(streams):
        health[stream["url"]] = {
            "status": "playable" if i == 0 else "broken",
            "checked_at": NOW,
            "failure_count": 0 if i == 0 else 5,
        }
    updated = apply_health_to_streams(streams, health, now_iso=NOW)
    availability = channel_availability(updated, now=NOW and None)
    # channel_availability parses NOW strings through its own freshness logic.
    from datetime import datetime, timezone

    availability = channel_availability(
        updated, now=datetime(2026, 12, 28, 4, 0, tzinfo=timezone.utc)
    )
    assert availability["status"] == "available"
    assert availability["working_streams"] == 1


def test_channel_offline_only_when_all_repeatedly_fail():
    streams = dedupe_streams(_five_repo_candidates()[:3], channel_key="BBCNews.uk", now_iso=NOW)
    health = {
        s["url"]: {"status": "broken", "checked_at": NOW, "failure_count": 3}
        for s in streams
    }
    updated = apply_health_to_streams(streams, health, now_iso=NOW)
    from datetime import datetime, timezone

    availability = channel_availability(
        updated, now=datetime(2026, 12, 28, 4, 0, tzinfo=timezone.utc)
    )
    assert availability["status"] == "offline"

    # A single failure must not mark the channel offline.
    health_once = {
        s["url"]: {"status": "broken", "checked_at": NOW, "failure_count": 1}
        for s in streams
    }
    updated_once = apply_health_to_streams(streams, health_once, now_iso=NOW)
    availability_once = channel_availability(
        updated_once, now=datetime(2026, 12, 28, 4, 0, tzinfo=timezone.utc)
    )
    assert availability_once["status"] != "offline"


def test_all_unverified_channel_unverified():
    streams = dedupe_streams(_five_repo_candidates(), channel_key="BBCNews.uk", now_iso=NOW)
    availability = channel_availability(streams)
    assert availability["status"] == "unverified"


def test_pinned_stream_survives_cap():
    candidates = [_raw(f"https://cdn{i}.example.com/live{i}.m3u8", REPO_A, trust="community") for i in range(15)]
    candidates[14]["pinned"] = True
    candidates[14]["url"] = "https://pinned.example.com/keep.m3u8"
    streams = dedupe_streams(candidates, channel_key="ExampleTV.bd", now_iso=NOW, max_streams=12)
    assert len(streams) == 12
    assert any(s.get("pinned") for s in streams)
    assert any(s["url"] == "https://pinned.example.com/keep.m3u8" for s in streams)


def test_legacy_url_fallbacks_shape_migrates_to_streams():
    legacy_candidate_streams = [
        _raw("https://cdn.example.com/legacy/primary.m3u8", REPO_A),
        _raw("https://cdn.example.com/legacy/alt.m3u8", REPO_B),
    ]
    streams = dedupe_streams(legacy_candidate_streams, channel_key="LegacyTV.bd", now_iso=NOW)
    assert len(streams) == 2
    counts = Counter(s["source_repository"] for s in streams)
    assert counts[REPO_A] == 1 and counts[REPO_B] == 1
