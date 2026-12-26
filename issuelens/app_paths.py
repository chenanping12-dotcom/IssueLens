"""Shared paths for local IssueLens application state."""

from __future__ import annotations

import os
from pathlib import Path


APP_DATA_DIR_ENV = "ISSUELENS_APP_DATA_DIR"


def app_data_dir() -> Path:
    """Return the application state directory for the current user."""
    override = os.environ.get(APP_DATA_DIR_ENV)
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA")
        if base:
            return Path(base) / "IssueLens"
    return Path.home() / ".issuelens"
