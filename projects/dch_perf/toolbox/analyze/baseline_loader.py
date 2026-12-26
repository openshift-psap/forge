"""Baseline loading — JSON and CSV, thresholds (single purpose)."""

from __future__ import annotations

import csv
import json
import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[5]
DEFAULT_BASELINE_JSON = ROOT / "forge" / "docs" / "baseline-report-20261203.json"
DEFAULT_BASELINE_CSV = ROOT / "forge" / "docs" / "legacy-baseline.csv"
THRESHOLDS_YAML = pathlib.Path(__file__).resolve().parents[4] / "kpi_thresholds.yaml"
POSTPROCESS_THRESHOLDS = (
    pathlib.Path(__file__).resolve().parents[2] / "postprocess" / "kpi_thresholds.yaml"
)


def load_thresholds() -> dict:
    thr: dict = {}
    for p in (THRESHOLDS_YAML, POSTPROCESS_THRESHOLDS):
        if p.exists():
            try:
                import yaml  # type: ignore

                data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
                for k, v in data.items():
                    if k not in thr:
                        thr[k] = v
            except Exception:
                continue
    return thr


def load_baseline(baseline_path: pathlib.Path) -> dict[tuple, dict]:
    if baseline_path.suffix == ".json":
        return _from_json(baseline_path)
    return _from_csv(baseline_path)


def _from_json(p: pathlib.Path) -> dict[tuple, dict]:
    payload = json.loads(p.read_text(encoding="utf-8"))
    records = payload.get("records", payload) if isinstance(payload, dict) else payload
    out: dict[tuple, dict] = {}
    for rec in records:
        cell, arm, rung = rec.get("cell"), rec.get("arm"), rec.get("rung")
        if cell is None or arm is None or rung is None:
            continue
        out[(str(cell), str(arm), int(rung))] = {
            "tps": rec.get("tps"),
            "p95_ms": rec.get("p95_ms") if "p95_ms" in rec else rec.get("p95"),
            "tps_dirty": bool(rec.get("tps_dirty")),
            "p95_dirty": bool(rec.get("p95_dirty")),
        }
    return out


def _from_csv(p: pathlib.Path) -> dict[tuple, dict]:
    out: dict[tuple, dict] = {}
    with p.open(encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            cell, arm = row.get("cell", "").strip(), row.get("arm", "").strip()
            rung_s = row.get("rung", row.get("concurrency", "")).strip()
            if not cell or not arm or not rung_s:
                continue
            try:
                rung = int(float(rung_s))
            except ValueError:
                continue

            def _f(s: str) -> float | None:
                s = (s or "").strip()
                if s in ("", "·", "—", "-"):
                    return None
                try:
                    return float(s)
                except ValueError:
                    return None

            out[(cell, arm, rung)] = {
                "tps": _f(row.get("tps", "")),
                "p95_ms": _f(row.get("p95_ms", row.get("p95", ""))),
                "tps_dirty": row.get("tps_dirty", "False").lower() == "true",
                "p95_dirty": row.get("p95_dirty", "False").lower() == "true",
            }
    return out


# Backwards compat aliases
_load_thresholds = load_thresholds
_load_baseline = load_baseline
