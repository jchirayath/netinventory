"""Shared paths for the energy tools. Data stays in ./data (or ENERGY_DATA),
which ignores itself in git: usage shows when people are home."""
import os
from pathlib import Path

DATA = Path(os.environ.get("ENERGY_DATA", Path(__file__).resolve().parent / "data"))

# Key dates for the attic study
INSULATION_REMOVED = "2025-08-20"
INSULATION_INSTALLED = "2026-12-27"  # new insulation, both attics, ducts repaired


def data_dir(*parts):
    DATA.mkdir(parents=True, exist_ok=True)
    guard = DATA / ".gitignore"
    if not guard.exists():
        guard.write_text("# Household energy data: never commit.\n*\n")
    p = DATA.joinpath(*parts)
    p.mkdir(parents=True, exist_ok=True)
    return p
