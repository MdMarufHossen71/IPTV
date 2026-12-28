"""Shared HTTP/caching helpers and candidate construction for source adapters."""

from __future__ import annotations

import hashlib
import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

USER_AGENT = "IPTV-Aggregator/2.0 (+https://github.com/MdMarufHossen71/IPTV)"
DEFAULT_TIMEOUT = 30
DEFAULT_MAX_BYTES = 32 * 1024 * 1024
DEFAULT_CACHE_TTL = 3600


class FetchError(RuntimeError):
    """Raised when an upstream resource cannot be retrieved."""


@dataclass
class FetchResult:
    body: bytes
    url: str
    from_cache: bool = False
    stale_cache: bool = False
    fetched_at: float = 0.0

    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")


class Fetcher:
    """Small cached HTTP client using only the Python standard library."""

    def __init__(
        self,
        cache_dir: str | Path = ".cache",
        *,
        refresh: bool = False,
        offline: bool = False,
        timeout: int = DEFAULT_TIMEOUT,
        cache_ttl: int = DEFAULT_CACHE_TTL,
        min_interval: float = 0.15,
        log=None,
    ) -> None:
        self.cache_dir = Path(cache_dir)
        self.refresh = refresh
        self.offline = offline
        self.timeout = timeout
        self.cache_ttl = cache_ttl
        self.min_interval = min_interval
        self._last_request = 0.0
        self.log = log or (lambda message: None)
        self.warnings: list[str] = []

    def _cache_paths(self, url: str) -> tuple[Path, Path]:
        digest = hashlib.sha256(url.encode("utf-8")).hexdigest()
        return self.cache_dir / f"{digest}.bin", self.cache_dir / f"{digest}.meta.json"

    def _read_cache(self, url: str) -> tuple[bytes, float] | None:
        body_path, meta_path = self._cache_paths(url)
        if not body_path.exists():
            return None
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}
            return body_path.read_bytes(), float(meta.get("fetched_at", 0.0))
        except (OSError, ValueError):
            return None

    def _write_cache(self, url: str, body: bytes) -> None:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        body_path, meta_path = self._cache_paths(url)
        now = time.time()
        body_path.write_bytes(body)
        meta_path.write_text(
            json.dumps({"url": url, "fetched_at": now}, ensure_ascii=False), encoding="utf-8"
        )

    def get(self, url: str, *, max_bytes: int = DEFAULT_MAX_BYTES, cache_ttl: int | None = None) -> FetchResult:
        ttl = self.cache_ttl if cache_ttl is None else cache_ttl
        cached = self._read_cache(url)

        if self.offline:
            if cached:
                return FetchResult(cached[0], url, from_cache=True, fetched_at=cached[1])
            raise FetchError(f"Offline mode and no cached copy exists for {url}")

        if cached and not self.refresh and ttl > 0 and (time.time() - cached[1]) < ttl:
            return FetchResult(cached[0], url, from_cache=True, fetched_at=cached[1])

        last_error: Exception | None = None
        attempts = 2 if not self.offline else 1
        for attempt in range(attempts):
            if self.min_interval > 0:
                wait = self.min_interval - (time.time() - self._last_request)
                if wait > 0:
                    time.sleep(wait)
            self._last_request = time.time()
            try:
                request = urllib.request.Request(
                    url,
                    headers={
                        "User-Agent": USER_AGENT,
                        "Accept": "*/*",
                        "Accept-Encoding": "identity",
                    },
                )
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    chunks: list[bytes] = []
                    total = 0
                    while True:
                        chunk = response.read(128 * 1024)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > max_bytes:
                            raise FetchError(f"Response from {url} exceeds {max_bytes} bytes")
                        chunks.append(chunk)
                    body = b"".join(chunks)
                self._write_cache(url, body)
                return FetchResult(body, url, from_cache=False, fetched_at=time.time())
            except FetchError:
                raise
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_error = exc
                if attempt + 1 < attempts:
                    time.sleep(0.8 * (attempt + 1))

        if cached:
            message = f"Using stale cache for {url} after fetch failure: {last_error}"
            self.warnings.append(message)
            self.log(f"[warn] {message}")
            return FetchResult(cached[0], url, from_cache=True, stale_cache=True, fetched_at=cached[1])

        raise FetchError(f"Failed to fetch {url}: {last_error}")

    def get_text(self, url: str, **kwargs: Any) -> FetchResult:
        return self.get(url, **kwargs)

    def get_json(self, url: str, **kwargs: Any) -> Any:
        result = self.get(url, **kwargs)
        try:
            return json.loads(result.text())
        except ValueError as exc:
            raise FetchError(f"Invalid JSON from {url}: {exc}") from exc


def make_candidate(**fields: Any) -> dict:
    """Create a candidate channel dict with stable defaults."""
    candidate: dict[str, Any] = {
        "id": "",
        "name": "",
        "alt_names": [],
        "logo": "",
        "url": "",
        "fallback_urls": [],
        "category": "",
        "categories": [],
        "country": "",
        "languages": [],
        "language_codes": [],
        "language": "",
        "tvg_id": "",
        "feed_id": "",
        "upstream_id": "",
        "quality": "",
        "official_website": "",
        "is_radio": False,
        "manual": False,
        "priority": 50,
        "source": "",
        "source_credit": "",
        "source_url": "",
        "provenance": [],
    }
    for key, value in fields.items():
        if value is not None:
            candidate[key] = value
    return candidate
