#!/usr/bin/env python3
"""Legacy entry point kept for backward compatibility.

The original version of this script scraped many third-party playlists by
channel name only and appended every matching URL -- including expired
signed links, panel credentials and pay-TV streams. That behaviour is
unsafe and has been replaced by the policy-driven catalog pipeline.

Running this script now simply delegates to scripts/build_data.py, which
applies the legal/URL policy, deduplication and provenance tracking.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from build_data import main as _build_main  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    print("[compat] expand_fallbacks.py is deprecated; running the catalog build (scripts/build_data.py).")
    forwarded = list(sys.argv[1:] if argv is None else argv)
    return _build_main(forwarded)


if __name__ == "__main__":
    raise SystemExit(main())
