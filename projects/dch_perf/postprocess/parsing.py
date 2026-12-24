"""DCH parsing — extracted from plugin.py (SRP)."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

try:
    from projects.caliper.engine.kpi.dataclasses import CompletionData, TimingData  # type: ignore
    from projects.caliper.engine.model import BaseTestNode  # type: ignore

    HAS_CALIPER = True
    _caliper_import_error = None
except Exception as _import_exc:
    HAS_CALIPER = False
    _caliper_import_error = _import_exc

    class BaseTestNode:  # type: ignore[no-redef]
        directory: Path  # type: ignore
        test_labels: dict  # type: ignore


try:
    from projects.core.library.postprocess import create_test_metadata  # type: ignore

    HAS_CREATE_METADATA = True
except Exception:
    HAS_CREATE_METADATA = False
    create_test_metadata = None  # type: ignore

try:
    HAS_DCH = True
except Exception:
    HAS_DCH = False


def _labels_from_node(node) -> dict[str, Any]:
    raw = getattr(node, "test_labels", {}) or {}
    inner = raw.get("labels") if isinstance(raw, dict) else None
    if isinstance(inner, dict):
        return dict(inner)
    if isinstance(raw, dict):
        return dict(raw)
    return {}


def _iso_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _ensure_caliper_metadata(
    directory: Path, labels: dict[str, Any], meta: dict[str, Any], summary: dict[str, Any]
) -> None:
    if not HAS_CALIPER or TimingData is None:
        return
    try:
        from projects.caliper.engine.constants import METADATA_FILE  # type: ignore

        meta_path = Path(directory) / METADATA_FILE
    except Exception:
        meta_path = Path(directory) / "__caliper_test_metadata__.yaml"
    if meta_path.exists():
        return
    try:
        started = meta.get("started_at") or meta.get("measured_started_at") or _iso_now()
        schedule = meta.get("schedule") or {}
        window_s = float(
            schedule.get("window_s") or summary.get("measurement", {}).get("window_s") or 120
        )
        try:
            dt = datetime.fromisoformat(started.replace("Z", "+00:00"))
            end_iso = (
                datetime.fromtimestamp(dt.timestamp() + window_s, tz=UTC)
                .isoformat()
                .replace("+00:00", "Z")
            )
        except Exception:
            end_iso = _iso_now()
        timing = TimingData()  # type: ignore[call-arg]
        timing.set_phase("test", started, end_iso)
        timing.set_phase("benchmark", started, end_iso)
        verdict = summary.get("verdict", "ok")
        no_completion = bool(summary.get("no_completion"))
        success = verdict == "ok" and not no_completion
        msg = verdict if isinstance(verdict, str) else ("ok" if success else "failed")
        completion = CompletionData(success=success, message=msg)  # type: ignore[call-arg]
        if HAS_CREATE_METADATA and create_test_metadata is not None:
            create_test_metadata(
                Path(directory),
                {str(k): str(v) for k, v in labels.items()},
                timing=timing,
                completion=completion,
                dump_config=False,
            )  # type: ignore[misc]
        else:
            import yaml  # type: ignore

            payload: dict[str, Any] = {
                "version": "1",
                "labels": {str(k): str(v) for k, v in labels.items()},
                "timing": timing.to_dict() if hasattr(timing, "to_dict") else {},  # type: ignore
                "completion": completion.to_dict() if hasattr(completion, "to_dict") else {},  # type: ignore
            }
            meta_path.parent.mkdir(parents=True, exist_ok=True)
            with meta_path.open("w", encoding="utf-8") as fh:
                yaml.safe_dump(payload, fh, sort_keys=False)
        logger.info("Created Caliper metadata for %s (success=%s)", directory, success)
    except Exception as exc:
        logger.debug("create_test_metadata failed for %s: %s", directory, exc)


def parse_run_directory(node) -> tuple[dict[str, Any], dict[str, Any], list[str]]:
    """Extract metrics from a DCH run dir."""
    warnings: list[str] = []
    labels: dict[str, Any] = _labels_from_node(node)
    dir_path = Path(node.directory) if getattr(node, "directory", None) else None
    candidates: list[Path] = []
    for p in getattr(node, "artifact_paths", []) or []:
        if (
            p.name.endswith("-summary.json")
            or p.name.endswith("-run.json")
            or p.name in ("summary.json", "run.json")
        ):
            candidates.append(Path(p))
    if not candidates and dir_path and dir_path.exists():
        candidates.extend(sorted(dir_path.glob("*-summary.json")))
        candidates.extend(sorted(dir_path.glob("*-run.json")))
        candidates.extend(sorted(dir_path.glob("summary.json")))
        candidates.extend(sorted(dir_path.glob("run.json")))
        if not candidates:
            candidates.extend(sorted(dir_path.glob("runs/*/*-summary.json")))
    if not candidates:
        warnings.append(f"{dir_path}: no summary/run JSON found")
        return {}, labels, warnings
    summary_path = next((c for c in candidates if "summary" in c.name), candidates[0])
    run_path = next(
        (c for c in candidates if c.name.endswith("-run.json") and c != summary_path), None
    )
    raw_summary: dict[str, Any] = {}
    raw_run: dict[str, Any] = {}
    try:
        raw_summary = json.loads(Path(summary_path).read_text(encoding="utf-8"))
    except Exception as exc:
        warnings.append(f"{summary_path}: JSON parse failed: {exc}")
    if run_path:
        try:
            raw_run = json.loads(Path(run_path).read_text(encoding="utf-8"))
        except Exception as exc:
            warnings.append(f"{run_path}: JSON parse failed: {exc}")
    meta = raw_summary.get("meta") or raw_run.get("meta") or raw_summary.get("run_meta") or {}
    summary_block = (
        raw_summary.get("summary") or raw_summary.get("measurement") or raw_summary or {}
    )
    totals = summary_block.get("totals") or {}
    measurement = summary_block.get("measurement") or summary_block.get("measurements") or {}
    if not meta and isinstance(raw_summary, dict) and "run_id" in raw_summary:
        meta = raw_summary
    if not measurement and isinstance(raw_summary, dict) and "tps" in raw_summary:
        measurement = raw_summary
    tps = measurement.get("tps") or summary_block.get("tps") or raw_summary.get("tps")
    e2e = measurement.get("do_get_e2e_ms") or {}
    p95 = e2e.get("p95_ms") if isinstance(e2e, dict) else None
    if p95 is None:
        p95 = (
            measurement.get("p95_ms")
            or summary_block.get("p95_ms")
            or raw_summary.get("p95_ms")
            or raw_summary.get("p95")
        )
    requests = totals.get("requests") if isinstance(totals, dict) else None
    if requests is None:
        requests = measurement.get("requests") or summary_block.get("requests")
    errors = totals.get("errors") if isinstance(totals, dict) else None
    error_rate = totals.get("error_rate") if isinstance(totals, dict) else None
    if error_rate is None and requests is not None and errors is not None and requests:
        try:
            error_rate = float(errors) / float(requests)
        except Exception:
            error_rate = 0.0
    throttled_pct = None
    if isinstance(meta, dict):
        throttled_pct = meta.get("throttled_pct") or meta.get("cpu_throttled_pct")
    if throttled_pct is None and isinstance(summary_block, dict):
        throttled_pct = summary_block.get("throttled_pct")
    metrics = {
        "throughput": float(tps) if tps is not None else 0.0,
        "tps": float(tps) if tps is not None else 0.0,
        "latency_p95_ms": float(p95) if p95 is not None else None,
        "p95_ms": float(p95) if p95 is not None else None,
        "p95": float(p95) if p95 is not None else None,
        "error_rate": float(error_rate) if error_rate is not None else 0.0,
        "requests": int(requests) if requests is not None else 0,
        "throttled_pct": float(throttled_pct) if throttled_pct is not None else None,
    }
    if metrics["p95_ms"] is None:
        metrics.pop("p95_ms")
        metrics.pop("p95")
        metrics.pop("latency_p95_ms")
    if isinstance(meta, dict) and meta:
        for k in (
            "backend",
            "tier",
            "shape",
            "path",
            "sizing",
            "concurrency",
            "run_id",
            "connection_id",
            "client_mode",
            "bytes_basis",
        ):
            if k in meta and k not in labels:
                labels[k] = str(meta[k])
        run_id = meta.get("run_id")
        if run_id and "run_id" not in labels:
            labels["run_id"] = str(run_id)
        if isinstance(meta.get("backend"), str):
            try:
                from dch_perf.catalog import GATED, SLUG  # type: ignore

                backend = meta.get("backend")
                if backend not in GATED:
                    cell = SLUG.get(backend, backend)
                else:
                    cell = f"{SLUG.get(backend, backend)}-{meta.get('tier')}-{meta.get('shape')}"
                labels.setdefault("cell", cell)
            except Exception:
                labels.setdefault("cell", str(meta.get("backend", "")))
            labels.setdefault("backend", str(meta.get("backend", "")))
        if "path" in meta and "sizing" in meta:
            arm = "direct" if meta.get("path") == "direct" else f"dch/{meta.get('sizing')}"
            labels.setdefault("arm", arm)
    if "scenario" not in labels and "cell" in labels:
        labels["scenario"] = (
            f"{labels.get('cell')}/{labels.get('arm', '')}@{labels.get('concurrency', '')}"
        )
    if dir_path and isinstance(meta, dict) and isinstance(summary_block, dict):
        _ensure_caliper_metadata(
            dir_path,
            labels,
            meta if isinstance(meta, dict) else {},
            summary_block if isinstance(summary_block, dict) else {},
        )
    return metrics, labels, warnings
