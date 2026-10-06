#!/usr/bin/env python3
"""Backward-compatible Playa-only entry point.

The weekly scheduler now uses ``refresh_city_brochures_weekly.py`` for every
defined city.  This shim keeps the old command useful for a targeted Playa
refresh while still running the full fresh-research pipeline.
"""
from __future__ import annotations

import sys
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT.parent) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT.parent))

from REAIupdate.scripts.refresh_city_brochures_weekly import main as refresh_all_main  # noqa: E402


if __name__ == "__main__":
    raise SystemExit(refresh_all_main(["--city", "Playa del Carmen"]))
