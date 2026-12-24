"""Forge results loader — medians from runs/*/run.json."""

from __future__ import annotations

import glob
import json
import pathlib
import re
import statistics


def load_forge_results(results_dir: pathlib.Path) -> dict[tuple, dict]:
    grouped: dict[tuple, list[dict]] = {}
    patterns = [
        str(results_dir / "*" / "run.json"),
        str(results_dir / "*" / "summary.json"),
        str(results_dir / "*-summary.json"),
        str(results_dir / "*/summary.json"),
    ]
    paths: list[str] = []
    for pat in patterns:
        paths.extend(glob.glob(pat))

    for path in sorted(set(paths)):
        try:
            payload = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
        except Exception:
            continue
        key, entry = _parse_one(payload, path)
        if key is None:
            continue
        grouped.setdefault(key, []).append(entry)

    medians: dict[tuple, dict] = {}
    for key, runs in grouped.items():
        tps_vals = [r["tps"] for r in runs if r["tps"] is not None]
        p95_vals = [r["p95_ms"] for r in runs if r["p95_ms"] is not None]
        err_vals = [r["error_rate"] for r in runs if r["error_rate"] is not None]
        medians[key] = {
            "reps": len(runs),
            "tps": statistics.median(tps_vals) if tps_vals else None,
            "p95_ms": statistics.median(p95_vals) if p95_vals else None,
            "error_rate": max(err_vals) if err_vals else None,
            "run_ids": [r["run_id"] for r in runs],
        }
    return medians


def _parse_one(payload: dict, path: str) -> tuple[tuple | None, dict | None]:
    meta = payload.get("meta") or {}
    summary = payload.get("summary") or payload
    measurement = summary.get("measurement") or summary
    totals = summary.get("totals") or {}

    backend = meta.get("backend") or payload.get("backend")
    tier = meta.get("tier") or payload.get("tier")
    shape = meta.get("shape") or payload.get("shape")
    path_v = meta.get("path") or payload.get("path")
    sizing = meta.get("sizing") or payload.get("sizing") or "default"
    concurrency = meta.get("concurrency")
    if concurrency is None:
        concurrency = payload.get("concurrency")
    if concurrency is None:
        concurrency = measurement.get("concurrency")
    if concurrency is None:
        m = re.search(r"-c(\d+)-", pathlib.Path(path).name)
        if m:
            try:
                concurrency = int(m.group(1))
            except ValueError:
                pass
    if concurrency is None:
        return None, None

    cell = _cell(payload, backend, tier, shape)
    arm = _arm(payload, path_v, sizing)
    tps = measurement.get("tps")
    if tps is None:
        tps = payload.get("tps")
    e2e = measurement.get("do_get_e2e_ms") or {}
    p95 = e2e.get("p95_ms")
    if p95 is None:
        p95 = measurement.get("p95_ms")
    if p95 is None:
        p95 = measurement.get("p95")
    if p95 is None:
        p95 = payload.get("p95_ms")
    error_rate = totals.get("error_rate")
    if error_rate is None:
        req = totals.get("requests")
        if req is None:
            req = measurement.get("requests")
        err = totals.get("errors")
        if err is None:
            err = measurement.get("errors")
        if req and err is not None:
            try:
                error_rate = float(err) / float(req) if float(req) else 0.0
            except Exception:
                pass
    try:
        rung = int(concurrency)
    except Exception:
        return None, None
    key = (str(cell), str(arm), rung)
    entry = {
        "tps": tps,
        "p95_ms": p95,
        "error_rate": error_rate,
        "run_id": meta.get("run_id") or pathlib.Path(path).parent.name,
    }
    return key, entry


def _cell(payload: dict, backend, tier, shape) -> str:
    if backend in ("milvus", "elasticsearch", "neo4j") or (tier == "S=M=L"):
        if backend == "elasticsearch" or "es" in str(payload.get("cell", "")).lower():
            return "es"
        if backend == "milvus":
            return "milvus"
        if backend == "neo4j":
            return "neo4j"
        return str(payload.get("cell") or backend or "unknown")
    bmap = {"postgres": "pg", "s3": "s3", "pg": "pg"}
    b = bmap.get(str(backend), str(backend))
    cell = payload.get("cell") or (f"{b}-{tier}-{shape}" if tier and shape else str(backend))
    return cell.replace("postgres", "pg") if cell.startswith("postgres") else cell


def _arm(payload: dict, path_v, sizing) -> str:
    if path_v == "direct" or str(payload.get("arm", "")).startswith("direct"):
        return "direct"
    if sizing == "headroom" or "headroom" in str(payload.get("arm", "")):
        return "dch/headroom"
    if sizing == "default" or path_v == "dch":
        return "dch/default"
    return str(payload.get("arm") or ("direct" if path_v == "direct" else f"dch/{sizing}"))


_load_forge_results = load_forge_results
