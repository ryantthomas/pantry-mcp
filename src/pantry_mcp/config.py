"""Where the pantry lives on disk.

Everything is under one directory so the whole lake is portable, backup-able,
and — because recipes are also written out as markdown — greppable and
git-friendly. Override with the PANTRY_HOME environment variable.
"""

from __future__ import annotations

import os
from pathlib import Path


def pantry_home() -> Path:
    raw = os.environ.get("PANTRY_HOME")
    home = Path(raw).expanduser() if raw else Path.home() / ".pantry"
    home.mkdir(parents=True, exist_ok=True)
    return home


def db_path() -> Path:
    return pantry_home() / "pantry.db"


def recipes_dir() -> Path:
    d = pantry_home() / "recipes"
    d.mkdir(parents=True, exist_ok=True)
    return d
