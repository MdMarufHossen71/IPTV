"""Strict, dependency-free M3U/M3U8 parser and generator."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit

MAX_PLAYLIST_BYTES = 5 * 1024 * 1024
MAX_PLAYLIST_ENTRIES = 10000


class M3UParseError(ValueError):
    """Raised for unrecoverable playlist errors."""


@dataclass
class M3UEntry:
    name: str
    url: str
    attributes: dict[str, str] = field(default_factory=dict)
    group: str = ""
    duration: str = "-1"
    line_number: int = 0

    @property
    def tvg_id(self) -> str:
        return self.attributes.get("tvg-id", "")

    @property
    def tvg_name(self) -> str:
        return self.attributes.get("tvg-name", "") or self.name

    @property
    def tvg_logo(self) -> str:
        return self.attributes.get("tvg-logo", "")

    @property
    def tvg_country(self) -> str:
        return self.attributes.get("tvg-country", "")

    @property
    def tvg_language(self) -> str:
        return self.attributes.get("tvg-language", "")


@dataclass
class ParseIssue:
    line: int
    code: str
    message: str

    def as_dict(self) -> dict:
        return {"line": self.line, "code": self.code, "message": self.message}


@dataclass
class ParseResult:
    entries: list[M3UEntry] = field(default_factory=list)
    errors: list[ParseIssue] = field(default_factory=list)
    warnings: list[ParseIssue] = field(default_factory=list)
    has_header: bool = False


_ATTR_RE = re.compile(r'([A-Za-z0-9_-]+)\s*=\s*"((?:[^"\\]|\\.)*)"|([A-Za-z0-9_-]+)\s*=\s*([^\s,]+)')


def _split_extinf_info(info: str) -> tuple[str, str]:
    """Split `<duration> <attrs>,<display name>` respecting quoted commas."""
    in_quotes = False
    escaped = False
    comma_idx = -1
    for idx, ch in enumerate(info):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_quotes:
            escaped = True
            continue
        if ch == '"':
            in_quotes = not in_quotes
            continue
        if ch == "," and not in_quotes:
            comma_idx = idx
            break
    if comma_idx == -1:
        return info.strip(), ""
    return info[:comma_idx].strip(), info[comma_idx + 1 :].strip()


def parse_extinf(line: str) -> dict | None:
    """Parse an #EXTINF line into duration, attributes and display name."""
    stripped = line.strip()
    if not stripped.upper().startswith("#EXTINF"):
        return None
    body = stripped[len("#EXTINF") :].lstrip(":").strip()
    meta, display_name = _split_extinf_info(body)
    duration = ""
    attrs: dict[str, str] = {}
    if meta:
        tokens = meta.split(None, 1)
        if tokens and re.match(r"^-?\d+(?:\.\d+)?$", tokens[0]):
            duration = tokens[0]
            meta = tokens[1] if len(tokens) > 1 else ""
        for match in _ATTR_RE.finditer(meta):
            if match.group(1):
                key = match.group(1).lower()
                value = match.group(2).replace('\\"', '"').replace("\\\\", "\\")
            else:
                key = match.group(3).lower()
                value = match.group(4)
            attrs[key] = value.strip()
    return {
        "duration": duration or "-1",
        "attributes": attrs,
        "name": display_name.strip(),
    }


def _valid_http_url(url: str) -> bool:
    if not isinstance(url, str) or not url or any(c.isspace() for c in url):
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme.lower() in ("http", "https") and bool(parts.hostname)


def parse_m3u(
    text: str,
    *,
    max_entries: int = MAX_PLAYLIST_ENTRIES,
    max_bytes: int = MAX_PLAYLIST_BYTES,
) -> ParseResult:
    """Parse an M3U/M3U8 playlist into entries while collecting issues."""
    result = ParseResult()
    if not isinstance(text, str):
        result.errors.append(ParseIssue(0, "invalid_input", "Playlist content must be text"))
        return result
    if len(text.encode("utf-8", errors="replace")) > max_bytes:
        raise M3UParseError("Playlist exceeds the maximum allowed size")

    text = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")

    pending: dict | None = None
    pending_line = 0
    group = ""
    first_content_seen = False

    for line_no, raw_line in enumerate(lines, start=1):
        line = raw_line.strip()
        if not line:
            continue

        if not first_content_seen:
            first_content_seen = True
            if line.upper().startswith("#EXTM3U"):
                result.has_header = True
                continue
            result.errors.append(
                ParseIssue(line_no, "missing_header", "Playlist should start with #EXTM3U")
            )

        upper = line.upper()
        if upper.startswith("#EXTM3U"):
            result.has_header = True
            continue
        if upper.startswith("#EXTINF"):
            if pending is not None:
                result.errors.append(
                    ParseIssue(pending_line, "missing_url", "EXTINF entry has no URL")
                )
            parsed = parse_extinf(line)
            if not parsed:
                result.errors.append(ParseIssue(line_no, "invalid_extinf", "Malformed EXTINF line"))
                pending = None
                continue
            pending = parsed
            pending_line = line_no
            continue
        if upper.startswith("#EXTGRP:"):
            group = line.split(":", 1)[1].strip()
            continue
        if line.startswith("#"):
            # Comments, EXTVLCOPT, EXT-X-* tags in HLS playlists, etc.
            continue

        # URL line
        url = line.strip().strip('"').strip("'")
        if pending is None:
            result.warnings.append(
                ParseIssue(line_no, "missing_extinf", "URL without preceding EXTINF was skipped")
            )
            continue
        pending["attributes"].setdefault("group-title", group) if group else None
        entry_group = pending["attributes"].get("group-title", "") or group
        name = pending["name"] or pending["attributes"].get("tvg-name", "") or url
        if not _valid_http_url(url):
            result.errors.append(
                ParseIssue(line_no, "invalid_url", f"Unsupported or malformed URL skipped: {url[:80]}")
            )
            pending = None
            continue
        if len(result.entries) >= max_entries:
            result.errors.append(
                ParseIssue(line_no, "too_many_entries", f"Playlist exceeds {max_entries} entries")
            )
            break
        result.entries.append(
            M3UEntry(
                name=name.strip(),
                url=url,
                attributes=dict(pending["attributes"]),
                group=entry_group.strip(),
                duration=pending["duration"],
                line_number=pending_line,
            )
        )
        pending = None

    if pending is not None:
        result.errors.append(ParseIssue(pending_line, "missing_url", "EXTINF entry has no URL"))

    return result


def _escape_attr(value: str) -> str:
    value = "" if value is None else str(value)
    value = re.sub(r"[\r\n\t]+", " ", value)
    value = value.replace('"', "'")
    return value.strip()


def generate_m3u(channels: list[dict], *, epg_url: str | None = None) -> str:
    """Generate an M3U playlist from normalized channel dictionaries."""
    header = "#EXTM3U"
    if epg_url:
        header += f' x-tvg-url="{_escape_attr(epg_url)}"'
    lines = [header]
    for channel in channels:
        url = (channel.get("url") or "").strip()
        if not url:
            continue
        cid = _escape_attr(channel.get("tvg_id") or channel.get("id", ""))
        name = _escape_attr(channel.get("name", ""))
        logo = _escape_attr(channel.get("logo", "")) if str(channel.get("logo", "")).startswith(("http://", "https://")) else ""
        country = _escape_attr(channel.get("country", ""))
        language = _escape_attr(channel.get("language", "") or ", ".join(channel.get("languages") or []))
        group = _escape_attr(channel.get("category", "") or "General")
        attrs = [
            f'tvg-id="{cid}"',
            f'tvg-name="{name}"',
            f'tvg-logo="{logo}"',
            f'tvg-country="{country}"',
            f'tvg-language="{language}"',
            f'group-title="{group}"',
        ]
        lines.append(f"#EXTINF:-1 {' '.join(attrs)},{name}")
        lines.append(url)
    return "\n".join(lines) + "\n"


def generate_all_streams_m3u(channels: list[dict], *, epg_url: str | None = None) -> str:
    """Generate the all-streams playlist variant.

    Every eligible distinct stream gets its own entry sharing the canonical
    ``tvg-id``. Display names gain a quality/source suffix when a channel has
    more than one stream so entries stay distinguishable in IPTV apps.
    Identical URLs are never emitted twice.
    """
    header = "#EXTM3U"
    if epg_url:
        header += f' x-tvg-url="{_escape_attr(epg_url)}"'
    lines = [header]
    seen_urls: set[str] = set()
    for channel in channels:
        streams = channel.get("streams")
        if not (isinstance(streams, list) and streams):
            streams = [
                {"url": channel.get("url"), "quality": channel.get("quality", "")},
                *[{"url": u, "quality": ""} for u in (channel.get("fallback_urls") or [])],
            ]
        cid = _escape_attr(channel.get("tvg_id") or channel.get("id", ""))
        base_name = _escape_attr(channel.get("name", ""))
        logo = _escape_attr(channel.get("logo", "")) if str(channel.get("logo", "")).startswith(("http://", "https://")) else ""
        country = _escape_attr(channel.get("country", ""))
        language = _escape_attr(channel.get("language", "") or ", ".join(channel.get("languages") or []))
        group = _escape_attr(channel.get("category", "") or "General")
        multiple = len([s for s in streams if isinstance(s, dict) and s.get("url")]) > 1
        for stream in streams:
            if not isinstance(stream, dict):
                continue
            url = str(stream.get("url") or "").strip()
            if not url or url in seen_urls:
                continue
            seen_urls.add(url)
            quality = _escape_attr(stream.get("quality", ""))
            source_name = _escape_attr(stream.get("source_name", ""))
            suffix_parts = [part for part in (quality, source_name) if part]
            display = base_name
            if multiple and suffix_parts:
                display = f"{base_name} ({' · '.join(suffix_parts)})"
            attrs = [
                f'tvg-id="{cid}"',
                f'tvg-name="{base_name}"',
                f'tvg-logo="{logo}"',
                f'tvg-country="{country}"',
                f'tvg-language="{language}"',
                f'group-title="{group}"',
            ]
            lines.append(f"#EXTINF:-1 {' '.join(attrs)},{display}")
            lines.append(url)
    return "\n".join(lines) + "\n"
