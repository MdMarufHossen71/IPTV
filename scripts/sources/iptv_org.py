"""Adapters for iptv-org metadata API and public country playlists."""

from __future__ import annotations

from collections import defaultdict
from typing import Any
from urllib.parse import urlsplit

from normalize_channels import (
    choose_primary_category,
    clean_display_name,
    infer_category_from_name,
    infer_quality,
    normalize_categories,
    normalize_country,
    normalize_languages,
    normalize_name,
    resolve_language,
    url_dedupe_key,
)
from parse_m3u import parse_m3u
from policy import check_url, classify_stream_trust, is_blocked_channel, load_policy

from .base import Fetcher, make_candidate

API_BASE = "https://iptv-org.github.io/api/"
STREAMS_RAW_BASE = "https://raw.githubusercontent.com/iptv-org/iptv/master/streams/{country}.m3u"

SOURCE_CREDIT = "iptv-org/iptv"
SOURCE_URL = "https://github.com/iptv-org/iptv"
API_CREDIT = "iptv-org/api"
API_URL = "https://github.com/iptv-org/api"


def _valid_website(url: str | None) -> str:
    if not url or not isinstance(url, str):
        return ""
    value = url.strip()
    if value.startswith(("http://", "https://")):
        return value
    return ""


def _split_tvg_id(tvg_id: str) -> tuple[str, str]:
    raw = (tvg_id or "").strip()
    if "@" in raw:
        base, feed = raw.split("@", 1)
        return base.strip(), feed.strip()
    return raw, ""


class IptvOrgMetadata:
    """In-memory index over the iptv-org public API datasets."""

    def __init__(
        self,
        channels: list[dict],
        feeds: list[dict],
        streams: list[dict],
        logos: list[dict],
        blocklist: list[dict],
    ) -> None:
        self.channels = [c for c in channels if isinstance(c, dict) and c.get("id")]
        self.feeds = [f for f in feeds if isinstance(f, dict)]
        self.streams = [s for s in streams if isinstance(s, dict)]
        self.logos = [l for l in logos if isinstance(l, dict)]
        self.channel_by_id: dict[str, dict] = {c["id"]: c for c in self.channels}

        self.feeds_by_channel: dict[str, list[dict]] = defaultdict(list)
        self.feed_by_key: dict[tuple[str, str], dict] = {}
        for feed in self.feeds:
            channel_id = feed.get("channel")
            if not channel_id:
                continue
            self.feeds_by_channel[channel_id].append(feed)
            self.feed_by_key[(channel_id, str(feed.get("id", "")))] = feed

        self.streams_by_url_key: dict[str, dict] = {}
        for stream in self.streams:
            url = stream.get("url")
            if not url:
                continue
            key = url_dedupe_key(url)
            self.streams_by_url_key.setdefault(key, stream)

        self.logo_by_channel: dict[str, str] = {}
        for logo in self.logos:
            channel_id = logo.get("channel")
            url = logo.get("url")
            if not channel_id or not isinstance(url, str) or not url.startswith("https://"):
                continue
            if not logo.get("in_use"):
                continue
            score = 0
            if url.lower().endswith(".svg"):
                score = 1
            current = self.logo_by_channel.get(channel_id)
            if not current or score > 0:
                self.logo_by_channel[channel_id] = url
        for logo in self.logos:
            channel_id = logo.get("channel")
            url = logo.get("url")
            if channel_id and url and channel_id not in self.logo_by_channel and str(url).startswith("https://"):
                self.logo_by_channel[channel_id] = url

        self.blocklist: dict[str, str] = {}
        for item in blocklist:
            if not isinstance(item, dict) or not item.get("channel"):
                continue
            self.blocklist.setdefault(str(item["channel"]), str(item.get("reason") or "blocked"))

        self._name_index: dict[tuple[str | None, str], list[dict]] = defaultdict(list)
        for channel in self.channels:
            country = normalize_country(channel.get("country")) or (channel.get("country") or None)
            names = [channel.get("name", ""), *(channel.get("alt_names") or [])]
            seen: set[str] = set()
            for name in names:
                norm = normalize_name(name)
                if not norm or norm in seen:
                    continue
                seen.add(norm)
                self._name_index[(country, norm)].append(channel)
                self._name_index[(None, norm)].append(channel)

    @classmethod
    def from_api(cls, fetcher: Fetcher, api_base: str = API_BASE) -> "IptvOrgMetadata":
        channels = fetcher.get_json(api_base + "channels.json")
        feeds = fetcher.get_json(api_base + "feeds.json")
        streams = fetcher.get_json(api_base + "streams.json")
        logos = fetcher.get_json(api_base + "logos.json")
        try:
            blocklist = fetcher.get_json(api_base + "blocklist.json")
        except Exception:  # noqa: BLE001 - blocklist is an optional safety layer
            blocklist = []
        if not isinstance(channels, list) or not isinstance(streams, list):
            raise ValueError("Unexpected iptv-org API response shape")
        return cls(
            channels=channels,
            feeds=feeds if isinstance(feeds, list) else [],
            streams=streams,
            logos=logos if isinstance(logos, list) else [],
            blocklist=blocklist if isinstance(blocklist, list) else [],
        )

    def lookup_by_url(self, url: str) -> tuple[dict | None, dict | None]:
        if not url:
            return None, None
        stream = self.streams_by_url_key.get(url_dedupe_key(url))
        if not stream:
            return None, None
        channel = self.channel_by_id.get(stream.get("channel", ""))
        return channel, stream

    def lookup_by_name(self, name: str, country: str | None = None) -> list[dict]:
        norm = normalize_name(name)
        if not norm:
            return []
        if country:
            hits = self._name_index.get((country, norm))
            if hits:
                return hits
        return self._name_index.get((None, norm), [])

    def languages_for(self, channel_id: str, feed_id: str = "") -> tuple[list[str], list[str]]:
        feeds = self.feeds_by_channel.get(channel_id, [])
        feed = None
        if feed_id:
            feed = self.feed_by_key.get((channel_id, feed_id))
            if feed is None:
                # Some playlists use quality labels (SD/HD) while feed ids differ.
                feed = next(
                    (f for f in feeds if str(f.get("format", "")).lower().startswith(feed_id.lower())),
                    None,
                )
        if feed is None:
            feed = next((f for f in feeds if f.get("is_main")), feeds[0] if feeds else None)
        codes = feed.get("languages") if feed else []
        names: list[str] = []
        norm_codes: list[str] = []
        for code in codes or []:
            resolved = resolve_language(code)
            if resolved:
                name, norm_code = resolved
                if name not in names:
                    names.append(name)
                if norm_code not in norm_codes:
                    norm_codes.append(norm_code)
            else:
                norm_codes.append(str(code))
        return names, norm_codes

    def metadata_for_channel(self, channel: dict, feed_id: str = "") -> dict:
        channel_id = str(channel.get("id", ""))
        name = clean_display_name(channel.get("name") or channel_id)
        alt_names = [
            clean_display_name(a)
            for a in (channel.get("alt_names") or [])
            if isinstance(a, str) and clean_display_name(a)
        ]
        categories = normalize_categories(channel.get("categories") or [])
        languages, language_codes = self.languages_for(channel_id, feed_id)
        return {
            "name": name,
            "alt_names": alt_names,
            "country": normalize_country(channel.get("country")) or "",
            "categories": categories,
            "category": choose_primary_category(categories, None, name),
            "languages": languages,
            "language_codes": language_codes,
            "language": languages[0] if languages else "",
            "tvg_id": channel_id,
            "upstream_id": channel_id,
            "logo": self.logo_by_channel.get(channel_id, ""),
            "official_website": _valid_website(channel.get("website")),
        }

    def find_channel_for_candidate(self, candidate: dict) -> tuple[dict | None, dict | None]:
        """Return (metadata channel, matched stream entry if any)."""
        tvg_id = str(candidate.get("tvg_id") or candidate.get("upstream_id") or "")
        base = _split_tvg_id(tvg_id)[0]
        if base and base in self.channel_by_id:
            return self.channel_by_id[base], None
        for url in [candidate.get("url"), *(candidate.get("fallback_urls") or [])]:
            channel, stream = self.lookup_by_url(str(url or ""))
            if channel:
                return channel, stream
        country = normalize_country(candidate.get("country")) or None
        hits = self.lookup_by_name(str(candidate.get("name") or ""), country)
        if len(hits) == 1:
            return hits[0], None
        if hits and country:
            same_country = [h for h in hits if normalize_country(h.get("country")) == country]
            if len(same_country) == 1:
                return same_country[0], None
        return None, None

    def enrich_candidate(self, candidate: dict) -> dict:
        """Fill empty metadata fields without overwriting curated manual values."""
        channel, stream = self.find_channel_for_candidate(candidate)
        if not channel:
            return candidate
        channel_id = str(channel.get("id"))
        feed_id = str(candidate.get("feed_id") or "")
        if not feed_id and stream:
            feed_id = str(stream.get("feed") or "")
        meta = self.metadata_for_channel(channel, feed_id)

        result = dict(candidate)
        result["upstream_id"] = channel_id
        result["tvg_id"] = str(candidate.get("tvg_id") or channel_id)
        if not result.get("name"):
            result["name"] = meta["name"]
        if not result.get("country"):
            result["country"] = meta["country"]
        if not result.get("category"):
            result["category"] = meta["category"]
        existing_categories = normalize_categories(result.get("categories") or [])
        if not existing_categories and result.get("category"):
            existing_categories = normalize_categories([result["category"]])
        merged_categories: list[str] = []
        for item in [*existing_categories, *meta["categories"]]:
            if item and item not in merged_categories:
                merged_categories.append(item)
        result["categories"] = merged_categories

        if not result.get("language") and not result.get("languages"):
            result["languages"] = list(meta["languages"])
            result["language_codes"] = list(meta["language_codes"])
            result["language"] = meta["language"]
        if not result.get("logo"):
            result["logo"] = meta["logo"]
        if not result.get("official_website"):
            result["official_website"] = meta["official_website"]
        if not result.get("quality") and stream:
            result["quality"] = infer_quality(str(result.get("url") or ""), stream.get("quality"))
        if not result.get("quality"):
            result["quality"] = infer_quality(str(result.get("url") or ""), None, result.get("name"))

        # Keep curated names first, then upstream aliases.
        alt_names: list[str] = []
        own_norm = normalize_name(str(result.get("name") or ""))
        for alt in [*(result.get("alt_names") or []), *meta["alt_names"]]:
            cleaned = clean_display_name(str(alt))
            if not cleaned or normalize_name(cleaned) == own_norm or cleaned in alt_names:
                continue
            alt_names.append(cleaned)
        result["alt_names"] = alt_names

        provenance = list(result.get("provenance") or [])
        marker = (API_URL, "metadata")
        if not any((p.get("source_url"), p.get("role")) == marker for p in provenance if isinstance(p, dict)):
            provenance.append(
                {
                    "source": "iptv-org-api",
                    "source_credit": API_CREDIT,
                    "source_url": API_URL,
                    "role": "metadata",
                }
            )
        result["provenance"] = provenance
        return result


class IptvOrgStreamsAdapter:
    """Collects channel streams from iptv-org country playlists."""

    def __init__(
        self,
        fetcher: Fetcher,
        metadata: IptvOrgMetadata,
        countries: list[str] | None = None,
        streams_base: str = STREAMS_RAW_BASE,
    ) -> None:
        self.fetcher = fetcher
        self.metadata = metadata
        self.countries = [c.lower() for c in (countries or ["bd"])]
        self.streams_base = streams_base
        self.warnings: list[str] = []

    def _candidate_for_entry(self, entry, country: str) -> tuple[str, dict] | None:
        tvg_base, feed_id = _split_tvg_id(entry.tvg_id)
        channel, stream = self.metadata.lookup_by_url(entry.url)
        if stream:
            tvg_base = str(stream.get("channel") or tvg_base)
            feed_id = str(stream.get("feed") or feed_id)
        channel = channel or self.metadata.channel_by_id.get(tvg_base)
        if not channel:
            hits = self.metadata.lookup_by_name(entry.name, country.upper())
            if len(hits) == 1:
                channel = hits[0]
                tvg_base = str(channel.get("id"))
        if channel:
            channel_id = str(channel.get("id"))
            meta = self.metadata.metadata_for_channel(channel, feed_id)
            name = meta["name"]
            candidate_country = meta["country"] or country.upper()
            categories = meta["categories"]
            category = meta["category"]
            languages = meta["languages"]
            language_codes = meta["language_codes"]
            logo = meta["logo"]
            official_website = meta["official_website"]
            alt_names = meta["alt_names"]
        else:
            channel_id = tvg_base or normalize_name(entry.name)
            name = clean_display_name(entry.name)
            candidate_country = country.upper()
            categories = []
            category = infer_category_from_name(name)
            languages, language_codes = normalize_languages(entry.tvg_language)
            logo = ""
            official_website = ""
            alt_names = []

        quality = infer_quality(entry.url, stream.get("quality") if stream else None, entry.name)
        candidate = make_candidate(
            name=name,
            alt_names=alt_names,
            logo=logo,
            url=entry.url,
            fallback_urls=[],
            category=category,
            categories=categories,
            country=candidate_country,
            languages=languages,
            language_codes=language_codes,
            language=languages[0] if languages else "",
            tvg_id=tvg_base or channel_id,
            feed_id=feed_id,
            upstream_id=channel_id if channel else "",
            quality=quality or "",
            official_website=official_website,
            manual=False,
            priority=50,
            source="iptv-org",
            source_credit=SOURCE_CREDIT,
            source_url=SOURCE_URL,
            provenance=[
                {
                    "source": "iptv-org",
                    "source_credit": SOURCE_CREDIT,
                    "source_url": SOURCE_URL,
                    "role": "stream",
                    "original_name": entry.name,
                    "url": entry.url,
                }
            ],
        )
        key = channel_id or f"{candidate_country}:{normalize_name(name)}"
        return key, candidate

    def load(self) -> list[dict]:
        grouped: dict[str, dict] = {}
        order: list[str] = []
        for country in self.countries:
            url = self.streams_base.format(country=country)
            try:
                text = self.fetcher.get_text(url).text()
            except Exception as exc:  # noqa: BLE001
                message = f"iptv-org playlist fetch failed for {country}: {exc}"
                self.warnings.append(message)
                continue
            parsed = parse_m3u(text)
            for issue in parsed.errors[:5]:
                self.warnings.append(f"iptv-org/{country} line {issue.line}: {issue.message}")
            for entry in parsed.entries:
                built = self._candidate_for_entry(entry, country)
                if not built:
                    continue
                key, candidate = built
                if key not in grouped:
                    grouped[key] = candidate
                    order.append(key)
                    continue
                target = grouped[key]
                urls = [target.get("url"), *(target.get("fallback_urls") or [])]
                if entry.url not in urls:
                    target.setdefault("fallback_urls", []).append(entry.url)
                target.setdefault("provenance", []).append(
                    {
                        "source": "iptv-org",
                        "source_credit": SOURCE_CREDIT,
                        "source_url": SOURCE_URL,
                        "role": "stream",
                        "original_name": entry.name,
                        "url": entry.url,
                    }
                )
                if entry.name and entry.name != target.get("name"):
                    cleaned = clean_display_name(entry.name)
                    if cleaned and cleaned not in target.setdefault("alt_names", []) and cleaned.lower() != target["name"].lower():
                        target["alt_names"].append(cleaned)
        return [grouped[key] for key in order]


_UNTRUSTED_STREAM_HOSTS = (
    "antik.sk",
    "freem3u.xyz",
    "0472.org",
    "pishow.tv",
    "klowdtv.com",
    "nxplay.com.br",
    "jmp2.uk",
    "ektv.in",
    "tangotv.in",
    "wcetv.com",
    "cgtn.com",  # allowlisted explicitly only by prefer patterns
)

_QUALITY_RANK = {"4K": 50, "1080p": 40, "720p": 30, "576p": 20, "480p": 10, "360p": 5, "SD": 5}


class IptvOrgCatalogAdapter:
    """Builds a curated multi-source catalog from a selection of channel IDs.

    Each selection item may be a plain channel id or an object with optional
    ``feed_languages``, ``feeds``, ``prefer``, ``avoid``, ``name``,
    ``category``, ``categories``, ``country`` and ``priority`` overrides.
    Only policy-compliant HTTPS streams are selected; up to three URLs are
    kept per channel (primary + fallbacks) ordered by trust and quality.
    """

    def __init__(
        self,
        metadata: IptvOrgMetadata,
        selection: list,
        policy: dict | None = None,
    ) -> None:
        self.metadata = metadata
        self.policy = policy or load_policy()
        self.selection = [self._normalize_selection(item) for item in selection if item]
        self.warnings: list[str] = []

    @staticmethod
    def _normalize_selection(item) -> dict:
        if isinstance(item, str):
            return {"id": item.strip()}
        if not isinstance(item, dict):
            raise ValueError(f"Invalid curated selection entry: {item!r}")
        result = dict(item)
        result["id"] = str(result.get("id", "")).strip()
        if not result["id"]:
            raise ValueError("Curated selection entry is missing an id")
        return result

    def _streams_for_channel(self, entry: dict, channel: dict) -> list[dict]:
        channel_id = str(channel.get("id"))
        feeds = {str(f.get("id") or "") for f in self.metadata.feeds_by_channel.get(channel_id, [])}
        feed_languages = {str(x).lower() for x in (entry.get("feed_languages") or [])}
        wanted_feeds = {str(x) for x in (entry.get("feeds") or [])}
        avoid = [str(x).lower() for x in (entry.get("avoid") or [])]

        blocked, _code, _reason = is_blocked_channel(
            {
                "name": entry.get("name") or channel.get("name", ""),
                "tvg_id": channel_id,
                "upstream_id": channel_id,
                "alt_names": channel.get("alt_names") or [],
            },
            self.policy,
            self.metadata.blocklist,
        )
        if blocked:
            return []

        rows: list[dict] = []
        for stream in self.metadata.streams:
            if stream.get("channel") != channel_id:
                continue
            url = str(stream.get("url") or "")
            if not url.lower().startswith("https://"):
                continue
            if any(token in url.lower() for token in avoid):
                continue
            try:
                host = (urlsplit(url).hostname or "").lower()
            except ValueError:
                host = ""
            if not host:
                continue
            if any(host == bad or host.endswith("." + bad) for bad in _UNTRUSTED_STREAM_HOSTS):
                # Only allow when explicitly preferred by the curator.
                if not any(token.lower() in url.lower() for token in (entry.get("prefer") or [])):
                    continue
            decision = check_url(url, self.policy)
            if not decision.allowed:
                continue

            feed_id = str(stream.get("feed") or "")
            feed = self.metadata.feed_by_key.get((channel_id, feed_id)) or {}
            feed_langs = {str(c).lower() for c in (feed.get("languages") or [])}
            if wanted_feeds and feed_id not in wanted_feeds:
                continue
            if feed_languages and not (feed_langs & feed_languages):
                continue

            trust = classify_stream_trust(url, channel.get("website"), self.policy)
            prefer = [str(x) for x in (entry.get("prefer") or [])]
            prefer_rank = -1
            for idx, token in enumerate(prefer):
                if token.lower() in url.lower():
                    prefer_rank = idx
                    break
            quality = infer_quality(url, stream.get("quality"), None) or ""
            labels = [str(x) for x in (stream.get("labels") or [])]
            rows.append(
                {
                    "url": url,
                    "feed": feed_id,
                    "feed_languages": sorted(feed_langs),
                    "trust": trust,
                    "prefer_rank": prefer_rank,
                    "quality": quality,
                    "labels": labels,
                    "stream": stream,
                    "score": 0,
                }
            )

        if not rows:
            return []

        # Multi-stream policy: never discard a legitimate alternate URL just
        # because a trusted one exists. Trusted/official and explicitly
        # preferred URLs rank first (see _score); questionable aggregator
        # hosts were already filtered above via _UNTRUSTED_STREAM_HOSTS.
        if entry.get("allow_community") is False:
            rows = [row for row in rows if row["trust"] in ("official", "fast")]
            if not rows:
                return []

        # Re-score now that filtering is done.
        for row in rows:
            row["score"] = self._score(
                trust=row["trust"],
                prefer_rank=row["prefer_rank"],
                quality=row["quality"],
                labels=row["labels"],
            )
        rows.sort(key=lambda r: (-r["score"], r["url"]))
        return rows

    @staticmethod
    def _score(
        *,
        trust: str,
        prefer_rank: int,
        quality: str,
        labels: list[str],
    ) -> int:
        score = {"official": 30, "fast": 20, "community": 0}.get(trust, 0)
        if prefer_rank >= 0:
            score += 200 - prefer_rank * 10
        score += _QUALITY_RANK.get(str(quality), 0)
        if any("geo-blocked" in label.lower() for label in labels):
            score -= 25
        return score

    def _select(self, entry: dict, channel: dict) -> tuple[dict, list[dict]]:
        channel_id = str(channel.get("id"))
        feed_id = ""
        if len(entry.get("feeds") or []) == 1:
            feed_id = str(entry["feeds"][0])
        rows = self._streams_for_channel(entry, channel)
        meta = self.metadata.metadata_for_channel(channel, feed_id)
        if rows and not feed_id:
            feed_id = rows[0]["feed"]
            meta = self.metadata.metadata_for_channel(channel, feed_id)

        name = entry.get("name") or meta["name"]
        country = normalize_country(entry.get("country")) or meta["country"]
        categories_override = entry.get("categories")
        category_override = entry.get("category")
        if categories_override:
            categories = normalize_categories(categories_override)
            category = choose_primary_category(categories, category_override, name)
        elif category_override:
            categories = [category_override]
            category = category_override
        else:
            categories = list(meta["categories"])
            category = meta["category"]

        languages = list(meta["languages"])
        language_codes = list(meta["language_codes"])
        if entry.get("language"):
            languages, language_codes = normalize_languages([entry["language"]])
        if entry.get("languages"):
            languages, language_codes = normalize_languages(entry["languages"])

        candidate = make_candidate(
            name=name,
            alt_names=meta["alt_names"],
            logo=meta["logo"],
            url=rows[0]["url"] if rows else "",
            fallback_urls=[row["url"] for row in rows[1:3]],
            category=category,
            categories=categories,
            country=country,
            languages=languages,
            language_codes=language_codes,
            language=languages[0] if languages else "",
            tvg_id=channel_id,
            feed_id=feed_id,
            upstream_id=channel_id,
            quality=(rows[0]["quality"] if rows else "") or "",
            official_website=meta["official_website"],
            manual=False,
            priority=int(entry.get("priority") or 50),
            source="iptv-org",
            source_credit=SOURCE_CREDIT,
            source_url=SOURCE_URL,
            provenance=[
                {
                    "source": "iptv-org",
                    "source_credit": SOURCE_CREDIT,
                    "source_url": SOURCE_URL,
                    "role": "stream",
                    "feed": row["feed"],
                    "url": row["url"],
                    "trust": row["trust"],
                }
                for row in rows
            ],
            _selection_entry=entry,
        )
        if rows:
            provenance = candidate["provenance"]
            provenance.append(
                {
                    "source": "iptv-org-api",
                    "source_credit": API_CREDIT,
                    "source_url": API_URL,
                    "role": "metadata",
                }
            )
        else:
            candidate["provenance"].append(
                {
                    "source": "iptv-org-api",
                    "source_credit": API_CREDIT,
                    "source_url": API_URL,
                    "role": "metadata",
                }
            )
        candidate["selected_streams"] = [
            {
                "url": row["url"],
                "feed": row["feed"],
                "trust": row["trust"],
                "quality": row["quality"],
                "labels": row["labels"],
            }
            for row in rows
        ]
        # Full multi-stream candidate list consumed by build_data.streams.
        candidate["all_streams"] = [
            {
                "url": row["url"],
                "feed": row["feed"],
                "feed_id": row["feed"],
                "trust": row["trust"],
                "quality": row["quality"],
                "labels": row["labels"],
                "languages": row.get("feed_languages") or [],
                "source_repository": "iptv-org/iptv",
                "source_name": "iptv-org/iptv",
                "source_url": SOURCE_URL,
                "configured_priority": 50,
                "pinned": bool(entry.get("pinned_streams")) and row["url"] == rows[0]["url"],
            }
            for row in rows
        ]
        candidate["stream_trust"] = rows[0]["trust"] if rows else ""
        return candidate, rows

    def build(self) -> tuple[list[dict], list[dict]]:
        """Return (candidates, unresolved) where unresolved channels have no allowed stream."""
        candidates: list[dict] = []
        unresolved: list[dict] = []
        for entry in self.selection:
            channel_id = entry["id"]
            channel = self.metadata.channel_by_id.get(channel_id)
            if not channel:
                message = f"Curated channel id not found in iptv-org metadata: {channel_id}"
                self.warnings.append(message)
                unresolved.append({"id": channel_id, "reason": "not_found", "message": message})
                continue
            candidate, rows = self._select(entry, channel)
            if not rows:
                unresolved.append(
                    {
                        "id": channel_id,
                        "name": channel.get("name", ""),
                        "reason": "no_allowed_stream",
                        "message": "No policy-compliant HTTPS stream found for curated channel",
                    }
                )
                continue
            candidates.append(candidate)
        return candidates, unresolved
