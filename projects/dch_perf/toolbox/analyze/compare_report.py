#!/usr/bin/env python3
"""Compare Forge PostgreSQL run against archived report tables (thin)."""

from __future__ import annotations

import argparse
import glob
import json
import statistics
import sys
from pathlib import Path

from forge.projects.dch_perf.toolbox.analyze.parity_baseline import parse_baseline
from forge.projects.dch_perf.toolbox.analyze.parity_report import build_report
from forge.projects.dch_perf.toolbox.analyze.parity_report import verdict as verdict

ROOT = Path(__file__).resolve().parents[5]
DEFAULT_BASELINE = ROOT / "forge" / "docs" / "baseline-report-20261203.json"


def load_forge_results(results_dir: Path) -> dict[tuple, dict]:
    grouped: dict[tuple, list[dict]] = {}
    for path in sorted(glob.glob(str(results_dir / "*" / "run.json"))):
        try:
            payload = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        meta, summary = payload.get("meta") or {}, payload.get("summary") or {}
        measurement, totals = summary.get("measurement") or {}, summary.get("totals") or {}
        backend, tier, shape = meta.get("backend"), meta.get("tier"), meta.get("shape")
        if backend != "postgres" or (tier, shape) not in (("S", "narrow"), ("M", "narrow")):
            continue
        path_v = meta.get("path")
        sizing = "default" if path_v == "direct" else meta.get("sizing")
        conc = meta.get("concurrency")
        arm = "direct" if path_v == "direct" else f"dch/{sizing}"
        key = (backend, tier, shape, arm, conc)
        e2e = measurement.get("do_get_e2e_ms") or {}
        grouped.setdefault(key, []).append(
            {
                "tps": measurement.get("tps"),
                "p95": e2e.get("p95_ms"),
                "error_rate": totals.get("error_rate"),
                "run_id": meta.get("run_id"),
            }
        )
    medians: dict[tuple, dict] = {}
    for k, runs in grouped.items():
        medians[k] = {
            "reps": len(runs),
            "tps": statistics.median([r["tps"] for r in runs if r["tps"] is not None])
            if any(r["tps"] is not None for r in runs)
            else None,
            "p95": statistics.median([r["p95"] for r in runs if r["p95"] is not None])
            if any(r["p95"] is not None for r in runs)
            else None,
            "error_rate": max(
                [r["error_rate"] for r in runs if r["error_rate"] is not None], default=None
            ),
            "run_ids": [r["run_id"] for r in runs],
        }
    return medians


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--results", type=Path, required=True)
    p.add_argument("--baseline", type=Path, default=DEFAULT_BASELINE)
    p.add_argument("--out", type=Path, required=True)
    args = p.parse_args(argv)
    baseline = parse_baseline(args.baseline)
    forge = load_forge_results(args.results)
    report = build_report(baseline, forge)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(report, encoding="utf-8")
    rows = [line for line in report.splitlines() if line.startswith("| ")]
    summary = {
        "baseline_cells": len(baseline),
        "forge_cells": len(forge),
        "regressed": sum(line.endswith("| REGRESSED |") for line in rows),
        "dirty": sum(line.endswith("| DIRTY |") for line in rows),
        "missing": sum(line.endswith("| MISSING |") for line in rows),
    }
    args.out.with_suffix(".json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(
        f"wrote {args.out}\nwrote {args.out.with_suffix('.json')}\n{json.dumps(summary, indent=2)}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
