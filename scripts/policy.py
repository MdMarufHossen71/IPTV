"""Content and URL policy checks for the IPTV catalog.

The project only publishes publicly available, free-to-view stream URLs.
These checks are deliberately conservative: they reject structural patterns
commonly used by private IPTV panels, tokenized/leaked links, DRM streams and
well-known subscription-only channels. No network request is made here so the
checks are deterministic and safe to run in unit tests.
"""

from __future__ import annotations

import base64
import ipaddress
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_POLICY_PATH = ROOT / "data" / "policy.json"

DEFAULT_BLOCKED_QUERY_PARAMS = {
    "token",
    "access_token",
    "auth",
    "authorization",
    "sig",
    "signature",
    "expires",
    "expire",
    "hdnea",
    "hdnts",
    "wmsauthsign",
    "txsecret",
    "txtime",
    "password",
    "pass",
    "pwd",
    "username",
    "api_key",
    "apikey",
    "md5",
    "hash",
    "jwt",
    "session",
    "sessionid",
    "key",
}

DEFAULT_BLOCKED_PORTS = {8080, 8093, 8095, 25461}

DEFAULT_POLICY = {
    "version": 1,
    "description": "Policy applied to every stream URL before publication.",
    "blocked_query_params": sorted(DEFAULT_BLOCKED_QUERY_PARAMS),
    "blocked_ports": sorted(DEFAULT_BLOCKED_PORTS),
    "blocked_hosts": [
        "app.ncare.live",
        "app24.jagobd.com.bd",
        "www.jagobd.com.bd",
        "fl5.moveonjoy.com",
        "moveonjoy.com",
        "m3uworld4k.paid4k.workers.dev",
        "freem3u.xyz",
        "jmp2.uk",
        "www.bozztv.com",
        "bozztv.com",
    ],
    "blocked_host_suffixes": [
        "ncare.live",
        "jagobd.com.bd",
        "aynaott.com",
        "paid4k.workers.dev",
        "workers.dev",
        "moveonjoy.com",
        "freem3u.xyz",
        "bozztv.com",
    ],
    "blocked_url_patterns": [],
    "blocked_channel_names": [
        "Star Movies",
        "Sony MAX",
        "Star Plus",
        "Zee TV",
        "Sony TV",
        "Fox Sports 2",
        "Eurosport",
        "Cartoon Network",
        "Discovery Kids",
        "Discovery Channel",
        "National Geographic",
        "Telemundo",
    ],
    "blocked_channel_ids": [],
    "blocked_name_patterns": [
        r"^star\b",
        r"^sony (max|tv|sab|pix|ent|liv|wah|ten\d*|sports)\b",
        r"^zee (tv|cinema|cafe|bangla|news|studio|anmol|salaam|action|bollywood)\b",
        r"^fox sports\b",
        r"^eurosport\b",
        r"^cartoon network\b",
        r"^discovery( channel| kids)?$",
        r"^national geographic\b",
        r"^telemundo$",
        r"^hbo\b",
        r"^starz\b",
        r"^showtime\b",
        r"^espn\b",
        r"^sky sports\b",
        r"^dazn\b",
        r"^tnt sports\b",
        r"^canal\s*\+",
        r"^sky cinema\b",
        r"^t sports\b",
        r"^tsports\b",
    ],
    "fast_host_suffixes": [
        "amagi.tv",
        "wurl.tv",
        "wurl.com",
        "tubitv.com",
        "tubi.io",
        "uplynk.com",
        "rakuten.tv",
    ],
    "blocked_regions": [],
}

_OPAQUE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9]{8,}$")
_PANEL_PATH_RE = re.compile(r"/(8080|8093|8095|25461)(?:/|$)")
_DRM_RE = re.compile(
    r"(widevine|playready|fairplay|clearkey|(?:^|[/_.\-])drm(?:[/_.\-]|$))",
    re.IGNORECASE,
)
_BASE64_SEGMENT_RE = re.compile(r"^[A-Za-z0-9+/_=-]{32,}$")


@dataclass
class PolicyDecision:
    allowed: bool
    code: str = "ok"
    reason: str = ""
    flags: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "allowed": self.allowed,
            "code": self.code,
            "reason": self.reason,
            "flags": list(self.flags),
        }


def _deep_merge(base: dict, override: dict) -> dict:
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, list) and key in merged and isinstance(merged[key], list):
            merged[key] = sorted({*map(str, merged[key]), *map(str, value)})
        else:
            merged[key] = value
    return merged


def load_policy(path: str | Path | None = None) -> dict:
    """Load policy JSON merged over safe defaults."""
    policy = json.loads(json.dumps(DEFAULT_POLICY))
    policy_path = Path(path) if path else DEFAULT_POLICY_PATH
    if policy_path.exists():
        data = json.loads(policy_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError(f"Policy file must contain a JSON object: {policy_path}")
        policy = _deep_merge(policy, data)
    return policy


def _host_blocked(host: str, policy: dict) -> bool:
    blocked_hosts = {h.lower().strip(".") for h in policy.get("blocked_hosts", [])}
    if host in blocked_hosts:
        return True
    for suffix in policy.get("blocked_host_suffixes", []):
        suffix = suffix.lower().strip(".")
        if host == suffix or host.endswith("." + suffix):
            return True
    return False


def _looks_like_xtream_base64(segment: str) -> bool:
    if not _BASE64_SEGMENT_RE.match(segment):
        return False
    padded = segment + "=" * (-len(segment) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded.replace("+", "-").replace("/", "_"))
    except Exception:  # noqa: BLE001
        raw = b""
    if raw:
        try:
            decoded = raw.decode("utf-8", errors="strict").lower()
        except UnicodeDecodeError:
            decoded = ""
        if any(marker in decoded for marker in ("server_", "get.php", "player_api", "xtream")):
            return True
    return False


def _is_opaque_path_token(segment: str) -> bool:
    if not _OPAQUE_SEGMENT_RE.match(segment):
        return False
    if len(segment) < 8:
        return False
    # Random-looking mixed case + digit identifiers (e.g. aynaott/ncare paths).
    upper = sum(1 for c in segment if c.isupper())
    lower = sum(1 for c in segment if c.islower())
    digits = sum(1 for c in segment if c.isdigit())
    return upper >= 2 and lower >= 2 and digits >= 1


def check_url(url: str, policy: dict | None = None) -> PolicyDecision:
    """Validate a stream URL against protocol, privacy and policy rules."""
    policy = policy or DEFAULT_POLICY

    if not isinstance(url, str):
        return PolicyDecision(False, "invalid_url", "URL is not a string")
    raw = url.strip()
    if not raw:
        return PolicyDecision(False, "invalid_url", "Empty URL")
    if len(raw) > 2048:
        return PolicyDecision(False, "invalid_url", "URL is too long")
    if any(ord(ch) < 32 or ch.isspace() for ch in raw):
        return PolicyDecision(False, "invalid_url", "URL contains whitespace or control characters")

    try:
        parts = urlsplit(raw)
    except ValueError as exc:
        return PolicyDecision(False, "invalid_url", f"Malformed URL: {exc}")

    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        return PolicyDecision(False, "unsupported_scheme", f"Unsupported URL scheme: {scheme or '(none)'}")

    if parts.username is not None or parts.password is not None:
        return PolicyDecision(False, "credentials_in_url", "URL contains embedded credentials")

    host = (parts.hostname or "").lower().rstrip(".")
    if not host:
        return PolicyDecision(False, "invalid_url", "URL has no host")

    if host == "localhost" or host.endswith((".localhost", ".local", ".internal", ".lan")):
        return PolicyDecision(False, "private_host", "Local/private host is not allowed")

    # Reject literal IP addresses (public or private): typical of private panels.
    try:
        ip = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        ip = None
    if ip is not None:
        kind = "private_ip" if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved) else "ip_host"
        return PolicyDecision(False, kind, "Raw IP address hosts are not published")

    if _host_blocked(host, policy):
        return PolicyDecision(False, "blocked_host", f"Host is blocked by policy: {host}")

    try:
        port = parts.port
    except ValueError:
        return PolicyDecision(False, "invalid_url", "Invalid port in URL")
    blocked_ports = {int(p) for p in policy.get("blocked_ports", [])}
    if port is not None and port in blocked_ports:
        return PolicyDecision(False, "blocked_port", f"Port {port} is blocked by policy")

    path_decoded = unquote(parts.path or "/")
    for pattern in policy.get("blocked_url_patterns", []):
        try:
            if re.search(pattern, raw, re.IGNORECASE):
                return PolicyDecision(False, "blocked_url_pattern", f"URL matches blocked pattern: {pattern}")
        except re.error:
            continue

    if _PANEL_PATH_RE.search(path_decoded):
        return PolicyDecision(False, "private_panel_path", "URL looks like a private IPTV panel path")

    if _DRM_RE.search(path_decoded) or _DRM_RE.search(parts.query or ""):
        return PolicyDecision(False, "drm_indicator", "URL contains DRM/licence indicators")

    fast_host = any(
        host == suffix.lower().strip(".") or host.endswith("." + suffix.lower().strip("."))
        for suffix in policy.get("fast_host_suffixes", [])
    )
    segments = [seg for seg in path_decoded.split("/") if seg]
    for segment in segments:
        if _looks_like_xtream_base64(segment):
            return PolicyDecision(False, "xtream_credentials", "URL contains an encoded IPTV panel credential")
        # Legitimate FAST platforms (Wurl, Amagi, ...) use opaque base64-like
        # path identifiers, so skip the heuristic for those trusted hosts.
        if not fast_host and _is_opaque_path_token(segment):
            return PolicyDecision(False, "opaque_path_token", "URL contains an opaque token-like path segment")

    query_pairs = parse_qsl(parts.query, keep_blank_values=True)
    blocked_params = {p.lower() for p in policy.get("blocked_query_params", [])}
    query_names = [name.lower() for name, _ in query_pairs]
    for name, _value in query_pairs:
        if name.lower() in blocked_params:
            return PolicyDecision(False, "tokenized_url", f"URL contains blocked query parameter: {name}")
    # Common signed-URL pattern: ?e=<unix-ts>&u=<uuid>&token=... (token caught above; detect e+u too)
    if "e" in query_names and "u" in query_names:
        e_val = next((v for k, v in query_pairs if k.lower() == "e"), "")
        u_val = next((v for k, v in query_pairs if k.lower() == "u"), "")
        if e_val.isdigit() and len(e_val) >= 9 and re.match(r"^[0-9a-fA-F-]{16,}$", u_val):
            return PolicyDecision(False, "tokenized_url", "URL looks like an expiring signed link")

    flags: list[str] = []
    if scheme == "http":
        flags.append("insecure_http")

    return PolicyDecision(True, "ok", "", flags)


def _normalize_channel_label(value: str) -> str:
    value = (value or "").lower()
    value = re.sub(r"\([^)]*\)", " ", value)
    value = re.sub(r"[^a-z0-9]+", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def is_blocked_channel(
    record: dict,
    policy: dict | None = None,
    upstream_blocklist: dict[str, str] | None = None,
) -> tuple[bool, str, str]:
    """Return (blocked, code, reason) for a candidate channel record."""
    policy = policy or DEFAULT_POLICY

    labels = {
        _normalize_channel_label(str(record.get(k, "")))
        for k in ("id", "name", "tvg_id", "upstream_id")
        if record.get(k)
    }
    for alt in record.get("alt_names") or []:
        if alt:
            labels.add(_normalize_channel_label(str(alt)))
    labels.discard("")

    blocked_ids = {_normalize_channel_label(str(x)) for x in policy.get("blocked_channel_ids", [])}
    blocked_names = {_normalize_channel_label(str(x)) for x in policy.get("blocked_channel_names", [])}
    if labels & blocked_ids:
        return True, "blocked_channel", "Channel is on the subscription-only blocklist"
    if labels & blocked_names:
        return True, "blocked_channel", "Channel is on the subscription-only blocklist"

    name = _normalize_channel_label(str(record.get("name", "")))
    for pattern in policy.get("blocked_name_patterns", []):
        try:
            if re.search(pattern, name):
                return True, "blocked_channel", f"Channel matches subscription-only pattern: {pattern}"
        except re.error:
            continue

    upstream_id = record.get("tvg_id") or record.get("upstream_id")
    if upstream_id and upstream_blocklist:
        reason = upstream_blocklist.get(str(upstream_id))
        if reason:
            return True, "upstream_blocklist", f"Blocked by iptv-org blocklist ({reason})"

    return False, "", ""


_LONG_TOKEN_SEGMENT_RE = re.compile(r"[A-Za-z0-9+/_=-]{28,}")


def sanitize_url(url: str) -> str:
    """Return a redacted URL safe to publish in audit/review reports.

    Query parameter values and long token-like path segments are removed so
    that expiring signed links or leaked panel credentials are never copied
    into review-queue artifacts.
    """
    if not isinstance(url, str):
        return ""
    raw = url.strip()
    try:
        parts = urlsplit(raw)
    except ValueError:
        return "[invalid-url]"
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    netloc = host
    try:
        port = parts.port
    except ValueError:
        port = None
    if port:
        netloc = f"{host}:{port}"
    path = _LONG_TOKEN_SEGMENT_RE.sub("[redacted]", parts.path or "")
    if parts.query:
        try:
            names = sorted({name for name, _ in parse_qsl(parts.query, keep_blank_values=True)})
        except ValueError:
            names = ["redacted"]
        query = "&".join(f"{name}=REDACTED" for name in names)
    else:
        query = ""
    safe = urlunsplit((scheme, netloc, path, query, ""))
    return safe[:300]


def registrable_domain(host: str) -> str:
    host = (host or "").lower().strip(".")
    labels = host.split(".")
    if len(labels) <= 2:
        return host
    return ".".join(labels[-2:])


def classify_stream_trust(url: str, official_website: str | None = None, policy: dict | None = None) -> str:
    """Classify a stream host as official, fast (free ad-supported TV platform) or community."""
    policy = policy or DEFAULT_POLICY
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return "community"
    if not host:
        return "community"

    if host.endswith((".gov", ".gov.bd", ".gov.uk", ".gov.au", ".gov.in", ".gc.ca")):
        return "official"
    if host.startswith("www."):
        host_wo = host[4:]
    else:
        host_wo = host

    if official_website:
        try:
            site_host = (urlsplit(official_website).hostname or "").lower()
        except ValueError:
            site_host = ""
        if site_host:
            if host == site_host or host_wo == site_host or registrable_domain(host) == registrable_domain(site_host):
                return "official"

    for suffix in policy.get("fast_host_suffixes", []):
        suffix = suffix.lower().strip(".")
        if host == suffix or host.endswith("." + suffix):
            return "fast"
    return "community"


def filter_channel_urls(record: dict, policy: dict) -> tuple[list[str], list[dict]]:
    """Split a record's URLs into allowed and rejected lists without mutating input."""
    urls: list[str] = []
    if record.get("url"):
        urls.append(record["url"])
    for item in record.get("fallback_urls") or []:
        if item:
            urls.append(item)

    allowed: list[str] = []
    rejected: list[dict] = []
    seen: set[str] = set()
    for url in urls:
        decision = check_url(url, policy)
        key = url.strip()
        if not decision.allowed:
            rejected.append({"url": key, **decision.as_dict()})
            continue
        if key in seen:
            continue
        seen.add(key)
        allowed.append(key)
    return allowed, rejected
