"""Channel normalization helpers: names, countries, languages, categories, URLs."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from functools import lru_cache
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parents[1]
REFERENCE_DIR = ROOT / "data" / "reference"

QUALITY_TOKENS = (
    "uhd",
    "fhd",
    "hd",
    "sd",
    "4k",
    "8k",
    "1080p",
    "1080i",
    "720p",
    "576p",
    "480p",
    "360p",
    "60fps",
    "50fps",
    "hevc",
    "h264",
)

_TRACKING_PARAMS = {"fbclid", "gclid", "dclid", "msclkid", "igshid", "mc_cid", "mc_eid"}

_COUNTRY_ALIASES = {
    "UK": "UK",
    "GB": "UK",
    "UNITED KINGDOM": "UK",
    "GREAT BRITAIN": "UK",
    "USA": "US",
    "UNITED STATES": "US",
    "UNITED STATES OF AMERICA": "US",
    "UAE": "AE",
    "UNITED ARAB EMIRATES": "AE",
    "SOUTH KOREA": "KR",
    "KOREA": "KR",
    "REPUBLIC OF KOREA": "KR",
    "RUSSIA": "RU",
    "RUSSIAN FEDERATION": "RU",
    "VIETNAM": "VN",
    "VIET NAM": "VN",
    "IRAN": "IR",
    "SYRIA": "SY",
    "TURKEY": "TR",
    "TURKIYE": "TR",
    "CZECH REPUBLIC": "CZ",
    "CZECHIA": "CZ",
    "EUROPE": "EU",
    "INTERNATIONAL": "INT",
    "GLOBAL": "INT",
    "BANGLADESH": "BD",
    "INDIA": "IN",
    "PAKISTAN": "PK",
    "SAUDI ARABIA": "SA",
    "SRI LANKA": "LK",
    "NEPAL": "NP",
    "CHINA": "CN",
    "JAPAN": "JP",
    "GERMANY": "DE",
    "FRANCE": "FR",
    "SPAIN": "ES",
    "ITALY": "IT",
    "CANADA": "CA",
    "AUSTRALIA": "AU",
    "BRAZIL": "BR",
    "QATAR": "QA",
    "AUSTRIA": "AT",
    "SLOVAKIA": "SK",
    "ROMANIA": "RO",
    "NETHERLANDS": "NL",
    "SWITZERLAND": "CH",
    "SWEDEN": "SE",
    "NORWAY": "NO",
    "DENMARK": "DK",
    "POLAND": "PL",
    "PORTUGAL": "PT",
    "MEXICO": "MX",
    "ARGENTINA": "AR",
    "SOUTH AFRICA": "ZA",
    "NIGERIA": "NG",
    "KENYA": "KE",
    "EGYPT": "EG",
    "INDONESIA": "ID",
    "MALAYSIA": "MY",
    "PHILIPPINES": "PH",
    "THAILAND": "TH",
    "SINGAPORE": "SG",
    "HONG KONG": "HK",
    "TAIWAN": "TW",
    "IRELAND": "IE",
    "BELGIUM": "BE",
    "GREECE": "GR",
    "UKRAINE": "UA",
    "ISRAEL": "IL",
    "IRAQ": "IQ",
    "KUWAIT": "KW",
    "OMAN": "OM",
    "BAHRAIN": "BH",
    "JORDAN": "JO",
    "LEBANON": "LB",
    "MOROCCO": "MA",
    "ALGERIA": "DZ",
    "TUNISIA": "TN",
    "NEW ZEALAND": "NZ",
    "COLOMBIA": "CO",
    "CHILE": "CL",
    "PERU": "PE",
    "VENEZUELA": "VE",
}

_COMMON_LANGUAGE_CODES = {
    "en": "eng",
    "bn": "ben",
    "hi": "hin",
    "es": "spa",
    "fr": "fra",
    "de": "deu",
    "ar": "ara",
    "pt": "por",
    "ru": "rus",
    "zh": "zho",
    "ja": "jpn",
    "ko": "kor",
    "it": "ita",
    "tr": "tur",
    "ur": "urd",
    "ta": "tam",
    "te": "tel",
    "ml": "mal",
    "kn": "kan",
    "mr": "mar",
    "gu": "guj",
    "pa": "pan",
    "ne": "nep",
    "si": "sin",
    "id": "ind",
    "ms": "msa",
    "th": "tha",
    "vi": "vie",
    "nl": "nld",
    "pl": "pol",
    "sv": "swe",
    "no": "nor",
    "da": "dan",
    "fi": "fin",
    "el": "ell",
    "he": "heb",
    "fa": "fas",
    "sw": "swa",
    "ro": "ron",
    "sk": "slk",
    "cs": "ces",
    "hu": "hun",
    "uk": "ukr",
    "sr": "srp",
    "hr": "hrv",
    "bg": "bul",
    "ca": "cat",
    "eu": "eus",
    "gl": "glg",
    "af": "afr",
}

_CATEGORY_SYNONYMS = {
    "tv": "General",
    "general": "General",
    "news": "News",
    "sport": "Sports",
    "sports": "Sports",
    "entertainment": "Entertainment",
    "music": "Music",
    "kid": "Kids",
    "kids": "Kids",
    "children": "Kids",
    "animation": "Animation",
    "religious": "Religious",
    "religion": "Religious",
    "documentary": "Documentary",
    "docs": "Documentary",
    "movie": "Movies",
    "movies": "Movies",
    "cinema": "Movies",
    "series": "Series",
    "lifestyle": "Lifestyle",
    "business": "Business",
    "family": "Family",
    "legislative": "Legislative",
    "culture": "Culture",
    "science": "Science",
    "weather": "Weather",
    "shop": "Shop",
    "shopping": "Shop",
    "comedy": "Comedy",
    "cooking": "Cooking",
    "travel": "Travel",
    "education": "Education",
    "classic": "Classic",
    "auto": "Auto",
    "outdoor": "Outdoor",
    "relax": "Relax",
    "dance": "Dance",
    "quiz": "Quiz",
    "shop": "Shop",
}

_QUALITY_SUFFIX_RE = re.compile(
    r"\s*(?:\((?:uhd|fhd|hd|sd|4k|8k|1080p|1080i|720p|576p|480p|360p|60fps)\)|\b(?:uhd|fhd|4k|8k|1080p|720p|576p|480p|360p)\b)\s*$",
    re.IGNORECASE,
)


def _load_reference(name: str) -> list[dict]:
    path = REFERENCE_DIR / f"{name}.json"
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


@lru_cache(maxsize=1)
def load_reference_data() -> dict:
    countries = _load_reference("countries")
    categories = _load_reference("categories")
    languages = _load_reference("languages")

    country_names = {"EU": "Europe", "INT": "International"}
    country_codes: dict[str, str] = {"EU": "EU", "INT": "INT"}
    for item in countries:
        code = str(item.get("code", "")).upper()
        name = str(item.get("name", ""))
        if not code:
            continue
        country_codes[code] = code
        country_names[code] = name
        if name:
            country_codes[re.sub(r"\s+", " ", name).strip().upper()] = code

    language_name_by_code: dict[str, str] = {}
    language_code_by_name: dict[str, str] = {}
    for item in languages:
        code = str(item.get("code", "")).lower()
        name = str(item.get("name", ""))
        if not code or not name:
            continue
        language_name_by_code[code] = name
        language_code_by_name.setdefault(name.casefold(), code)

    category_names: dict[str, str] = {}
    for item in categories:
        cid = str(item.get("id", "")).lower()
        name = str(item.get("name", ""))
        if cid and name:
            category_names[cid] = name

    return {
        "countries": countries,
        "country_codes": country_codes,
        "country_names": country_names,
        "language_name_by_code": language_name_by_code,
        "language_code_by_name": language_code_by_name,
        "category_names": category_names,
    }


def strip_accents(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", value or "")
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def normalize_name(name: str) -> str:
    """Normalize a channel name for matching and duplicate detection."""
    value = strip_accents(str(name or "")).casefold()
    value = re.sub(r"\([^)]*\)", " ", value)
    value = re.sub(r"\[[^\]]*\]", " ", value)
    value = re.sub(r"\b(?:" + "|".join(QUALITY_TOKENS) + r")\b", " ", value)
    value = value.replace("_", " ")
    value = re.sub(r"[^\w]+", " ", value, flags=re.UNICODE)
    return re.sub(r"\s+", " ", value).strip()


def clean_display_name(name: str) -> str:
    value = re.sub(r"[\r\n\t]+", " ", str(name or ""))
    value = re.sub(r"\s+", " ", value).strip()
    previous = None
    while previous != value:
        previous = value
        value = _QUALITY_SUFFIX_RE.sub("", value).strip()
    return value


def normalize_country(value: str | None) -> str | None:
    if value is None:
        return None
    raw = re.sub(r"\s+", " ", str(value)).strip()
    if not raw:
        return None
    upper = raw.upper()
    ref = load_reference_data()
    aliases = {k.upper(): v for k, v in _COUNTRY_ALIASES.items()}
    if upper in _COUNTRY_ALIASES:
        return _COUNTRY_ALIASES[upper]
    if upper in aliases:
        return aliases[upper]
    if upper in ref["country_codes"]:
        return ref["country_codes"][upper]
    # Country names from reference are stored with original casing.
    folded = ref["country_codes"].get(upper)
    if folded:
        return folded
    if len(upper) == 2 and upper.isalpha():
        return upper if upper in ref["country_codes"] else None
    return None


def country_display_name(code: str | None) -> str:
    if not code:
        return ""
    ref = load_reference_data()
    return ref["country_names"].get(code.upper(), code.upper())


def resolve_language(value: str | None) -> tuple[str, str] | None:
    """Return (display_name, iso639_3_code) for a language name or code."""
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    ref = load_reference_data()
    lowered = raw.casefold()
    code = lowered
    if len(lowered) == 2 and lowered in _COMMON_LANGUAGE_CODES:
        code = _COMMON_LANGUAGE_CODES[lowered]
    if code in ref["language_name_by_code"]:
        return ref["language_name_by_code"][code], code
    if lowered in ref["language_code_by_name"]:
        name = ref["language_code_by_name"][lowered]
        # Preserve the display casing from the reference list.
        for c, n in ref["language_name_by_code"].items():
            if n.casefold() == lowered:
                return n, c
        return raw, name
    aliases = {
        "bangla": ("Bengali", "ben"),
        "bengali": ("Bengali", "ben"),
        "english": ("English", "eng"),
        "hindi": ("Hindi", "hin"),
        "spanish": ("Spanish", "spa"),
        "french": ("French", "fra"),
        "german": ("German", "deu"),
        "arabic": ("Arabic", "ara"),
        "portuguese": ("Portuguese", "por"),
        "russian": ("Russian", "rus"),
        "chinese": ("Chinese", "zho"),
        "japanese": ("Japanese", "jpn"),
        "korean": ("Korean", "kor"),
        "italian": ("Italian", "ita"),
        "turkish": ("Turkish", "tur"),
        "urdu": ("Urdu", "urd"),
        "malayalam": ("Malayalam", "mal"),
        "tamil": ("Tamil", "tam"),
        "telugu": ("Telugu", "tel"),
        "nepali": ("Nepali", "nep"),
        "indonesian": ("Indonesian", "ind"),
    }
    return aliases.get(lowered)


def normalize_languages(values: str | list[str] | None) -> tuple[list[str], list[str]]:
    """Return (language names, language codes) de-duplicated in order."""
    if values is None:
        return [], []
    items = [values] if isinstance(values, str) else list(values)
    names: list[str] = []
    codes: list[str] = []
    for item in items:
        resolved = resolve_language(item)
        if not resolved:
            continue
        name, code = resolved
        if name not in names:
            names.append(name)
        if code not in codes:
            codes.append(code)
    return names, codes


def language_code_to_name(code: str) -> str | None:
    ref = load_reference_data()
    name = ref["language_name_by_code"].get(str(code).lower())
    return name


def normalize_category(value: str | None) -> str:
    if not value:
        return ""
    raw = re.sub(r"\s+", " ", str(value)).strip()
    lowered = raw.casefold()
    ref = load_reference_data()
    if lowered in _CATEGORY_SYNONYMS:
        return _CATEGORY_SYNONYMS[lowered]
    if lowered in ref["category_names"]:
        return ref["category_names"][lowered]
    for cid, name in ref["category_names"].items():
        if name.casefold() == lowered:
            return name
    # Title-case unknown categories rather than dropping them.
    return raw[:1].upper() + raw[1:]


def normalize_categories(values: str | list[str] | None) -> list[str]:
    if values is None:
        return []
    items = [values] if isinstance(values, str) else list(values)
    result: list[str] = []
    for item in items:
        mapped = normalize_category(item)
        if mapped and mapped not in result:
            result.append(mapped)
    return result


def infer_category_from_name(name: str) -> str:
    n = normalize_name(name)
    rules = [
        ("Legislative", r"\b(sangsad|parliament|legislative|congress)\b"),
        ("News", r"\b(news|news24|news 24|24 news|headlines|times now|cnn|bbc|aljazeera|dw|france24|france 24|euronews|nhk|arirang|cgtn|trt|voa|bloomberg|abc news|sky news|wion|india today|news nation|newsnation|iran press)\b"),
        ("Sports", r"\b(sport|sports|football|cricket|golf|tennis|nba|nfl|fifa|redbull|red bull|real madrid|bein|eurosport|olympic)\b"),
        ("Movies", r"\b(movie|movies|cinema|film|filmrise|moviesphere)\b"),
        ("Kids", r"\b(kids|kid|cartoon|toon|baby|duck tv|child)\b"),
        ("Music", r"\b(music|vevo|trace|mtv|jazz|pop|hip hop|clubbing)\b"),
        ("Religious", r"\b(islam|islamic|quran|buddhist|temple|church|gospel|tbn|3abn|hope channel|shalom|dawah|madan|makkah|medina)\b"),
        ("Documentary", r"\b(documentary|discovery|nat geo|national geographic|nature|naturescape|nasa|history|travelxp)\b"),
        ("Business", r"\b(business|bloomberg)\b"),
        ("Lifestyle", r"\b(lifestyle|travel|fashion|cooking|food)\b"),
        ("Family", r"\bfamily\b"),
    ]
    for category, pattern in rules:
        if re.search(pattern, n):
            return category
    return ""


def choose_primary_category(categories: list[str], override: str | None, name: str) -> str:
    if override:
        mapped = normalize_category(override)
        if mapped:
            return mapped
    if categories:
        # Prefer specific categories over generic ones.
        for preferred in (
            "News",
            "Sports",
            "Movies",
            "Kids",
            "Music",
            "Religious",
            "Documentary",
            "Legislative",
            "Business",
            "Lifestyle",
            "Family",
            "Culture",
            "Science",
            "Entertainment",
            "General",
        ):
            if preferred in categories:
                return preferred
        return categories[0]
    return infer_category_from_name(name) or "General"


def normalize_quality(value: str | None) -> str | None:
    if value is None:
        return None
    raw = re.sub(r"\s+", " ", str(value)).strip().lower()
    if not raw:
        return None
    mapping = {
        "4k": "4K",
        "2160p": "4K",
        "uhd": "4K",
        "1080p": "1080p",
        "1080i": "1080p",
        "fhd": "1080p",
        "720p": "720p",
        "hd": "720p",
        "576p": "576p",
        "480p": "480p",
        "sd": "SD",
        "360p": "360p",
        "240p": "240p",
    }
    return mapping.get(raw, raw.upper() if len(raw) <= 4 else raw)


def quality_from_name(name: str) -> str | None:
    match = re.search(
        r"(?:\b(4k|8k|uhd|fhd|1080p|1080i|720p|576p|480p|360p|sd|hd)\b)",
        str(name or ""),
        re.IGNORECASE,
    )
    if not match:
        return None
    return normalize_quality(match.group(1))


def infer_quality(url: str, declared: str | None = None, name: str | None = None) -> str | None:
    if declared:
        q = normalize_quality(declared)
        if q:
            return q
    if name:
        q = quality_from_name(name)
        if q:
            return q
    match = re.search(r"(\d{3,4})x(\d{3,4})", str(url or ""))
    if match:
        height = int(match.group(2))
        if height >= 2160:
            return "4K"
        if height >= 1080:
            return "1080p"
        if height >= 720:
            return "720p"
        if height >= 480:
            return "480p"
        return f"{height}p"
    return None


def normalize_url(url: str) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
    except ValueError:
        return raw
    if not parts.scheme or not parts.netloc:
        return raw
    return urlunsplit((parts.scheme.lower(), parts.netloc, parts.path, parts.query, ""))


def url_dedupe_key(url: str) -> str:
    raw = normalize_url(url)
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
    except ValueError:
        return raw
    host = (parts.hostname or "").lower()
    try:
        port = parts.port
    except ValueError:
        port = None
    netloc = host
    if port and not ((parts.scheme == "http" and port == 80) or (parts.scheme == "https" and port == 443)):
        netloc = f"{host}:{port}"
    query_pairs = []
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        if key.lower().startswith("utm_") or key.lower() in _TRACKING_PARAMS:
            continue
        query_pairs.append((key, value))
    query = urlencode(sorted(query_pairs))
    path = parts.path or "/"
    return urlunsplit((parts.scheme.lower(), netloc, path, query, ""))


def is_hls_url(url: str) -> bool:
    lowered = str(url or "").lower()
    try:
        path = urlsplit(lowered).path
    except ValueError:
        path = lowered
    return path.endswith(".m3u8") or ".m3u8" in lowered or "format=m3u8" in lowered


def stream_format(url: str) -> str:
    return "hls" if is_hls_url(url) else "direct"


def slugify(value: str, max_length: int = 48) -> str:
    ascii_value = strip_accents(str(value or "")).encode("ascii", "ignore").decode("ascii").lower()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_value).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)[:max_length].strip("-")
    return slug


def make_channel_id(name: str, country: str | None, existing_ids: set[str] | None = None) -> str:
    existing_ids = existing_ids or set()
    base = slugify(name)
    if not base:
        digest = hashlib.sha1(f"{name}|{country or ''}".encode("utf-8")).hexdigest()[:8]
        base = f"channel-{digest}"
    if country and base in existing_ids:
        candidate = f"{base}-{country.lower()}"
        if candidate not in existing_ids:
            return candidate
    candidate = base
    counter = 2
    while candidate in existing_ids:
        candidate = f"{base}-{counter}"
        counter += 1
    return candidate
