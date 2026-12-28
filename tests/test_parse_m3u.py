from parse_m3u import generate_all_streams_m3u, generate_m3u, parse_m3u

PLAYLIST = """#EXTM3U x-tvg-url="https://example.com/epg.xml"
#EXTINF:-1 tvg-id="BBCNews.uk" tvg-name="BBC News" tvg-logo="https://example.com/bbc.png" tvg-country="UK" tvg-language="English" group-title="News",BBC News
https://example.com/bbc/index.m3u8
#EXTINF:-1 tvg-id="ExampleTV.bd" group-title="Entertainment",Example TV (720p)
https://example.com/example/index.m3u8
"""


def test_parse_entries_and_attributes():
    result = parse_m3u(PLAYLIST)
    assert not result.errors
    assert len(result.entries) == 2
    first = result.entries[0]
    assert first.tvg_id == "BBCNews.uk"
    assert first.name == "BBC News"
    assert first.tvg_logo == "https://example.com/bbc.png"
    assert first.group == "News"


def test_missing_header_is_error_but_entries_parsed():
    result = parse_m3u("#EXTINF:-1,No Header\nhttps://example.com/x.m3u8\n")
    assert any(issue.code == "missing_header" for issue in result.errors)
    assert len(result.entries) == 1


def test_invalid_url_skipped_with_error():
    result = parse_m3u("#EXTM3U\n#EXTINF:-1,Bad\nftp://example.com/x\n#EXTINF:-1,Good\nhttps://example.com/good.m3u8\n")
    assert len(result.entries) == 1
    assert any(issue.code == "invalid_url" for issue in result.errors)


def _channels():
    return [
        {
            "id": "bbc-news",
            "name": "BBC News",
            "tvg_id": "BBCNews.uk",
            "logo": "https://example.com/bbc.png",
            "country": "UK",
            "language": "English",
            "category": "News",
            "url": "https://example.com/bbc/primary.m3u8",
            "fallback_urls": ["https://example.com/bbc/alt.m3u8"],
            "streams": [
                {"url": "https://example.com/bbc/primary.m3u8", "quality": "1080p", "source_name": "repo-a"},
                {"url": "https://example.com/bbc/alt.m3u8", "quality": "720p", "source_name": "repo-b"},
            ],
        },
        {
            "id": "solo",
            "name": "Solo TV",
            "tvg_id": "SoloTV.bd",
            "logo": "",
            "country": "BD",
            "language": "Bengali",
            "category": "General",
            "url": "https://example.com/solo/index.m3u8",
            "fallback_urls": [],
            "streams": [{"url": "https://example.com/solo/index.m3u8", "quality": "", "source_name": "repo-a"}],
        },
    ]


def test_standard_playlist_one_entry_per_channel():
    text = generate_m3u(_channels(), epg_url="https://example.com/epg.xml")
    assert text.count("#EXTINF") == 2
    assert 'x-tvg-url="https://example.com/epg.xml"' in text
    assert 'tvg-id="BBCNews.uk"' in text


def test_all_streams_playlist_has_every_distinct_stream():
    text = generate_all_streams_m3u(_channels())
    assert text.count("#EXTINF") == 3
    urls = [line for line in text.splitlines() if line.startswith("http")]
    assert len(urls) == len(set(urls)) == 3
    # Suffix distinguishes alternate variants of the same channel.
    assert "BBC News (1080p" in text or "BBC News (" in text


def test_all_streams_legacy_fallback_shape_still_works():
    channels = [{k: v for k, v in _channels()[0].items() if k != "streams"}]
    text = generate_all_streams_m3u(channels)
    assert text.count("#EXTINF") == 2
