"""Loadgen config helpers — single responsibility: settings + matrix (Rule 2,5)."""

from __future__ import annotations

import json
import logging
import os
import pathlib

logger = logging.getLogger(__name__)

ROOT = pathlib.Path(__file__).resolve().parents[5]
ORCH = pathlib.Path(__file__).resolve().parents[2] / "orchestration"


def load_settings(settings_path: str | pathlib.Path | None = None) -> dict:
    """Load DCH connection settings from file or Forge config."""
    explicit_path = settings_path or os.environ.get("DCH_FORGE_SETTINGS")
    if explicit_path and pathlib.Path(explicit_path).exists():
        text = pathlib.Path(explicit_path).read_text(encoding="utf-8")
        try:
            if str(explicit_path).endswith((".yaml", ".yml")):
                import yaml  # type: ignore[import-untyped]

                return yaml.safe_load(text) or {}
            return json.loads(text)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to parse %s: %s", explicit_path, exc)

    try:
        from projects.core.library import config as forge_config  # type: ignore[import-not-found]

        forge_settings = forge_config.project.get_config("dch_perf", print=False)
        if forge_settings:
            return forge_settings  # type: ignore[no-any-return]
    except Exception:
        pass

    legacy_connections = ROOT / "perf" / "state" / "connections.json"
    if legacy_connections.exists():
        try:
            data = json.loads(legacy_connections.read_text(encoding="utf-8"))
            backends = data.get("backends", {})
            connection_ids = {k: v.get("connection_id", "") for k, v in backends.items()}
            # Merge runtime defaults (insecure true) when Forge not available
            runtime_file = ORCH / "config.d" / "runtime.yaml"
            runtime_defaults: dict = {}
            if runtime_file.exists():
                try:
                    import yaml  # type: ignore[import-untyped]

                    runtime_defaults = (
                        yaml.safe_load(runtime_file.read_text(encoding="utf-8")) or {}
                    ).get("dch_perf", {}) or {}
                except Exception:
                    pass
            return {
                "connection_ids": connection_ids,
                "tenant_id": data.get("tenant_id", "opendatahub"),
                "insecure": runtime_defaults.get("insecure", True),
                "ca_cert": runtime_defaults.get("ca_cert"),
                "namespace": runtime_defaults.get("namespace", "opendatahub"),
                "load_namespace": runtime_defaults.get("load_namespace", "perf-loadgen"),
                "flight_endpoint": runtime_defaults.get(
                    "flight_endpoint", "dch-flight-service.opendatahub.svc:8443"
                ),
            }
        except Exception:  # noqa: BLE001
            pass

    logger.warning("No settings found — using dummy connection_ids (dry-run only)")
    return {
        "connection_ids": {
            "postgres": "00000000-0000-0000-0000-000000000001",
            "s3": "00000000-0000-0000-0000-000000000002",
            "milvus": "00000000-0000-0000-0000-000000000003",
            "elasticsearch": "00000000-0000-0000-0000-000000000004",
            "neo4j": "00000000-0000-0000-0000-000000000005",
        },
        "endpoint": "dch-flight-service.opendatahub.svc:8443",
    }


def effective_matrix_config(raw_config: dict, presets: list[str] | None = None) -> dict:
    """Merge presets.d/presets.yaml overrides into matrix config (Rule 6 — fail fast)."""
    matrix = dict(raw_config.get("matrix") or {}) if isinstance(raw_config, dict) else {}
    if not presets:
        return matrix

    presets_file = ORCH / "presets.d" / "presets.yaml"
    if not presets_file.exists():
        logger.warning("presets file missing: %s", presets_file)
        return matrix

    try:
        import yaml  # type: ignore[import-untyped]

        all_presets = yaml.safe_load(presets_file.read_text(encoding="utf-8")) or {}
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to load presets: %s", exc)
        return matrix

    for preset_name in presets:
        preset = all_presets.get(preset_name)
        if preset is None:
            logger.warning("Preset %r not found", preset_name)
            continue

        dch_perf = preset.get("dch_perf") if isinstance(preset, dict) else None
        if not isinstance(dch_perf, dict):
            continue

        if matrix_overlay := dch_perf.get("matrix"):
            if not isinstance(matrix_overlay, dict):
                raise ValueError(f"preset {preset_name!r} matrix must be a dict")
            matrix.update(matrix_overlay)
            logger.info("Applied preset %r matrix: %s", preset_name, matrix_overlay)

        for key in ("execution", "sizings", "backends"):
            if override := dch_perf.get(key):
                if isinstance(raw_config.get(key), dict) and isinstance(override, dict):
                    raw_config.setdefault(key, {}).update(override)  # type: ignore[union-attr]
                else:
                    raw_config[key] = override

    return matrix


def build_plan(matrix_config: dict):  # type: ignore[no-untyped-def]
    """Build MatrixSpec → Plan, validating via dch-perf (Rule 9 — no hallucinated API)."""
    try:
        import dch_perf  # noqa: F401 # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError("dch-perf not installed: pip install -e dch-perf-lab/") from exc

    from dch_perf.matrix import MatrixSpec  # type: ignore[import-not-found]

    if not matrix_config:
        return MatrixSpec().plan()

    allowed = {"cells", "arms", "rungs", "repeats", "schedule", "overhead_per_run_s"}
    spec_dict = {k: v for k, v in matrix_config.items() if k in allowed}
    spec = MatrixSpec.from_dict(spec_dict)
    return spec.plan()
