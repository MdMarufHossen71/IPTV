"""Adapter for locally curated (manual) channel entries."""

from __future__ import annotations

import json
from pathlib import Path

from .base import make_candidate


class ManualSourceError(RuntimeError):
    pass


def load_manual_channels(path: str | Path) -> list[dict]:
    """Read the manually curated channel list and mark entries as manual."""
    file_path = Path(path)
    if not file_path.exists():
        raise ManualSourceError(f"Manual channel file not found: {file_path}")
    try:
        data = json.loads(file_path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ManualSourceError(f"Invalid JSON in {file_path}: {exc}") from exc
    if not isinstance(data, list):
        raise ManualSourceError(f"Manual channel file must contain a JSON array: {file_path}")

    candidates: list[dict] = []
    for index, raw in enumerate(data, start=1):
        if not isinstance(raw, dict):
            raise ManualSourceError(f"Manual entry #{index} is not an object")
        name = str(raw.get("name", "")).strip()
        if not name:
            raise ManualSourceError(f"Manual entry #{index} has no name")
        candidate = make_candidate(
            **{k: v for k, v in raw.items() if k not in ("provenance",)},
            manual=True,
            priority=100,
            source="manual",
        )
        if not candidate.get("source_credit"):
            candidate["source_credit"] = "Curated by IPTV"
        if not candidate.get("source_url"):
            candidate["source_url"] = "https://github.com/MdMarufHossen71/IPTV"
        provenance = []
        if isinstance(raw.get("provenance"), list):
            provenance.extend(item for item in raw["provenance"] if isinstance(item, dict))
        provenance.append(
            {
                "source": "manual",
                "source_credit": candidate["source_credit"],
                "source_url": candidate["source_url"],
                "role": "curated",
            }
        )
        candidate["provenance"] = provenance
        candidates.append(candidate)
    return candidates
