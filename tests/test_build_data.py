"""Catalog-build unit tests: policy processing, history retention and
extra-playlist-source merging (no network, no upstream fixtures needed).
"""

from collections import Counter

from build_data import _merge_extra_playlist_candidates, _process_candidate
from policy import load_policy

from conftest import NOW


def _candidate(**overrides):
    candidate = {
        "id": "",
        "name": "Example TV",
        "alt_names": [],
        "logo": "",
        "url": "https://cdn.example.com/example/index.m3u8",
        "fallback_urls": ["https://cdn2.example.com/example/index.m3u8"],
        "all_streams": [
            {
                "url": "https://cdn.example.com/example/index.m3u8",
                "feed": "SD",
                "quality": "720p",
                "trust": "community",
                "source_repository": "iptv-org/iptv",
                "source_name": "iptv-org/iptv",
                "source_url": "https://github.com/iptv-org/iptv",
            },
            {
                "url": "https://cdn2.example.com/example/index.m3u8",
                "feed": "SD",
                "quality": "480p",
                "trust": "community",
                "source_repository": "iptv-org/iptv",
                "source_name": "iptv-org/iptv",
                "source_url": "https://github.com/iptv-org/iptv",
            },
        ],
        "category": "General",
        "categories": ["General"],
        "country": "BD",
        "languages": ["Bengali"],
        "language_codes": ["ben"],
        "language": "Bengali",
        "tvg_id": "ExampleTV.bd",
        "upstream_id": "ExampleTV.bd",
        "quality": "720p",
        "official_website": "",
        "manual": False,
        "priority": 50,
        "source": "iptv-org",
        "source_credit": "iptv-org/iptv",
        "source_url": "https://github.com/iptv-org/iptv",
        "provenance": [
            {
                "source": "iptv-org",
                "source_credit": "iptv-org/iptv",
                "source_url": "https://github.com/iptv-org/iptv",
                "role": "stream",
                "url": "https://cdn.example.com/example/index.m3u8",
            }
        ],
    }
    candidate.update(overrides)
    return candidate


def _process(candidate, **kwargs):
    review = []
    counts = Counter()
    result = _process_candidate(
        candidate,
        policy=load_policy(),
        upstream_blocklist={},
        review=review,
        counts=counts,
        generated_at=NOW,
        config={"max_streams_per_channel": 12, "stream_retention_days": 30},
        **kwargs,
    )
    return result, review, counts


def test_process_builds_streams_and_backward_compatible_fields():
    channel, _review, _counts = _process(_candidate())
    assert channel is not None
    assert len(channel["streams"]) == 2
    assert channel["url"] == channel["streams"][0]["url"]
    assert channel["fallback_urls"] == [channel["streams"][1]["url"]]
    assert channel["preferred_stream_id"] == channel["streams"][0]["stream_id"]
    assert channel["channel_availability"]["total_streams"] == 2
    assert channel["alternate_names"] == channel["alt_names"]
    assert channel["source_provenance"] == channel["provenance"]
    assert channel["country"] == "BD"


def test_process_rejects_tokenized_and_secret_urls():
    candidate = _candidate(
        all_streams=[
            {
                "url": "https://cdn.example.com/live/index.m3u8?token=SECRET",
                "source_repository": "iptv-org/iptv",
                "source_name": "iptv-org/iptv",
                "source_url": "https://github.com/iptv-org/iptv",
            }
        ],
        url="https://cdn.example.com/live/index.m3u8?token=SECRET",
        fallback_urls=[],
    )
    channel, review, counts = _process(candidate)
    assert channel is None
    assert counts["urls_rejected"] >= 1
    assert all("SECRET" not in str(item.get("url") or "") for item in review)


def test_process_preserves_first_discovered_from_previous_run():
    previous = {
        "https://cdn.example.com/example/index.m3u8": {
            "url": "https://cdn.example.com/example/index.m3u8",
            "first_discovered": "2026-01-01T00:00:00Z",
            "last_seen": "2026-12-27T03:17:00Z",
            "status": "hls_valid",
            "failure_count": 0,
        }
    }
    channel, _review, _counts = _process(_candidate(), previous_by_url=previous)
    retained = next(s for s in channel["streams"] if s["url"] == "https://cdn.example.com/example/index.m3u8")
    assert retained["first_discovered"] == "2026-01-01T00:00:00Z"
    assert retained["last_seen"] == NOW


def test_process_retains_stale_previous_stream_within_retention():
    previous_channel = {
        "exampletv.bd": [
            {
                "url": "https://old.example.com/example/index.m3u8",
                "first_discovered": "2026-12-01T00:00:00Z",
                "last_seen": "2026-12-27T03:17:00Z",
                "status": "reachable",
                "failure_count": 1,
                "pinned": False,
            }
        ]
    }
    channel, _review, counts = _process(_candidate(), previous_channel_streams=previous_channel)
    urls = [s["url"] for s in channel["streams"]]
    assert "https://old.example.com/example/index.m3u8" in urls
    stale = next(s for s in channel["streams"] if s["url"].startswith("https://old.example.com"))
    assert stale["stale"] is True
    assert counts["streams_retained_stale"] == 1


def test_manual_candidate_streams_are_pinned():
    candidate = _candidate(manual=True, source="manual")
    channel, _review, _counts = _process(candidate)
    assert channel is not None
    assert all(s.get("pinned") for s in channel["streams"])


def test_extra_playlist_streams_attach_to_canonical_and_unmatched_queued():
    canonical = _candidate()
    pool = [canonical]
    review = []
    counts = Counter()
    extras = [
        {
            "name": "Example TV",
            "tvg_id": "ExampleTV.bd",
            "upstream_id": "ExampleTV.bd",
            "country": "BD",
            "url": "https://playlist.example.com/example/index.m3u8",
            "fallback_urls": [],
            "provenance": [],
        },
        {
            "name": "Unknown Regional TV",
            "tvg_id": "UnknownTV.bd",
            "upstream_id": "UnknownTV.bd",
            "country": "BD",
            "url": "https://playlist.example.com/unknown/index.m3u8",
            "fallback_urls": [],
            "provenance": [],
        },
        {
            "name": "Example TV",
            "tvg_id": "",
            "upstream_id": "",
            "country": "US",
            "url": "https://playlist.example.com/us-namesake/index.m3u8",
            "fallback_urls": [],
            "provenance": [],
        },
    ]
    _merge_extra_playlist_candidates(pool, extras, policy=load_policy(), review=review, counts=counts)
    attached_urls = [item["url"] for item in canonical.get("all_streams") or []]
    assert "https://playlist.example.com/example/index.m3u8" in attached_urls
    # The US namesake shares only the name (different country) -> review, not merged.
    assert "https://playlist.example.com/us-namesake/index.m3u8" not in attached_urls
    kinds = [item["kind"] for item in review]
    assert kinds.count("discovered_unmatched") == 2
    assert counts["extra_source_streams_added"] == 1


def test_gb_country_normalizes_to_reference_code():
    from normalize_channels import normalize_country

    assert normalize_country("GB") == "UK"
    assert normalize_country("United Kingdom") == "UK"
