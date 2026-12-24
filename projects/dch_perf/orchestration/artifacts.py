"""Artifact directories and helpers — single source for readiness/foundation (DRY)."""

from __future__ import annotations

import json
import logging
import os
import pathlib

logger = logging.getLogger(__name__)

ROOT = pathlib.Path(__file__).resolve().parents[4]


def artifact_dirs() -> tuple[pathlib.Path, pathlib.Path, pathlib.Path]:
    try:
        from projects.core.library import env  # type: ignore

        base = pathlib.Path(env.ARTIFACT_DIR)
    except Exception:
        base = ROOT / "forge-artifacts"
        if override := os.environ.get("ARTIFACT_DIR") or os.environ.get("FORGE_ARTIFACT_DIR"):
            base = pathlib.Path(override)
    readiness = base / "readiness.json"
    foundation = base / "dch-foundation"
    report = foundation / "dch-foundation.json"
    return base, readiness, report


def write_json(path: pathlib.Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def cfg_backends(cfg: dict) -> dict:
    backends = cfg.get("backends") if isinstance(cfg, dict) else None
    if isinstance(backends, dict) and backends:
        return backends
    return {
        "postgres": {"enabled": True, "tier": "S", "namespace": "perf-postgres"},
        "s3": {"enabled": True, "tier": "S", "namespace": "seaweedfs"},
    }
