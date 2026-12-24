"""Single source for artifact directory (Rule 7 — eliminates 5 copies).

All toolboxes previously duplicated _artifact_dir(). This module owns it.
"""

from __future__ import annotations

import os
import pathlib


def artifact_dir(override: str | pathlib.Path | None = None) -> pathlib.Path:
    """Resolve Forge artifact dir — thread-safe via env.ARTIFACT_DIR when Forge is present."""
    if override:
        return pathlib.Path(override)
    for key in ("ARTIFACT_DIR", "FORGE_ARTIFACT_DIR", "DCH_FORGE_RESULTS"):
        if env_val := os.environ.get(key):
            return pathlib.Path(env_val)
    # Forge env fallback (thread-local, minimal/llm_d pattern)
    try:
        from projects.core.library import env  # type: ignore

        return pathlib.Path(env.ARTIFACT_DIR)
    except Exception:
        return pathlib.Path("forge-artifacts") / "runs"


def results_dir_from_settings(settings: dict) -> pathlib.Path:
    coll = settings.get("collection") or {}
    if path := coll.get("results_dir"):
        return pathlib.Path(path)
    if path := settings.get("results_dir"):
        return pathlib.Path(path)
    return artifact_dir() / "runs"
