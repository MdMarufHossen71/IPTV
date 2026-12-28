import gzip
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

from build_epg import base_channel_id, parse_guide_stream, render_epg_xml

GUIDE = """<?xml version="1.0" encoding="UTF-8"?>
<tv>
  <channel id="BBCNews.uk@NorthAmerica"><display-name>BBC News</display-name></channel>
  <channel id="Other.us@SD"><display-name>Other</display-name></channel>
  <programme start="20261228030000 +0000" stop="20261228040000 +0000" channel="BBCNews.uk@NorthAmerica">
    <title>Morning Bulletin</title><desc>News at nine.</desc><category>News</category>
  </programme>
  <programme start="20261228030000 +0000" stop="20261228040000 +0000" channel="Other.us@SD">
    <title>Unrelated</title>
  </programme>
  <programme start="20260101000000 +0000" stop="20260101010000 +0000" channel="BBCNews.uk@NorthAmerica">
    <title>Old programme outside window</title>
  </programme>
</tv>
"""


def _window():
    return (
        datetime(2026, 12, 27, 0, 0, tzinfo=timezone.utc),
        datetime(2026, 12, 30, 0, 0, tzinfo=timezone.utc),
    )


def test_base_channel_id_strips_feed():
    assert base_channel_id("BBCNews.uk@NorthAmerica") == "BBCNews.uk"
    assert base_channel_id("CGTN.cn@SD") == "CGTN.cn"


def test_parse_filters_to_catalog_and_window():
    start, end = _window()
    wanted = {"BBCNews.uk": {"name": "BBC News", "logo": ""}}
    parsed = parse_guide_stream(GUIDE.encode(), wanted=wanted, window_start=start, window_end=end)
    assert list(parsed["programmes"].keys()) == ["BBCNews.uk"]
    programmes = parsed["programmes"]["BBCNews.uk"]
    assert len(programmes) == 1
    assert programmes[0]["title"] == "Morning Bulletin"
    assert programmes[0]["start"] == "2026-12-28T03:00:00Z"


def test_parse_gzipped_guide():
    start, end = _window()
    wanted = {"BBCNews.uk": {"name": "BBC News", "logo": ""}}
    raw = gzip.compress(GUIDE.encode())
    parsed = parse_guide_stream(raw, wanted=wanted, window_start=start, window_end=end)
    assert len(parsed["programmes"]["BBCNews.uk"]) == 1


def test_rendered_xml_is_well_formed():
    wanted = {"BBCNews.uk": {"name": "BBC News", "logo": "https://example.com/bbc.png"}}
    programmes = {
        "BBCNews.uk": [
            {
                "start": "2026-12-28T03:00:00Z",
                "end": "2026-12-28T04:00:00Z",
                "title": "Morning & Bulletin",
                "desc": "News <daily>.",
                "category": "News",
            }
        ]
    }
    text = render_epg_xml(wanted, programmes, "2026-12-28T00:00:00Z")
    root = ET.fromstring(text)
    assert root.tag == "tv"
    programme = root.find("programme")
    assert programme.get("channel") == "BBCNews.uk"
    assert programme.find("title").text == "Morning & Bulletin"
