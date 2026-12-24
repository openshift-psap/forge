#!/usr/bin/env python3
"""Regression gate — thin entry, departments do work."""

from __future__ import annotations

import argparse
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[5]
DEFAULT_BASELINE_JSON = ROOT / "forge" / "docs" / "baseline-report-20261203.json"
DEFAULT_BASELINE_CSV = ROOT / "forge" / "docs" / "legacy-baseline.csv"

from forge.projects.dch_perf.toolbox.analyze.baseline_loader import (  # noqa: E402
    load_baseline,
    load_thresholds,
)
from forge.projects.dch_perf.toolbox.analyze.forge_loader import load_forge_results  # noqa: E402
from forge.projects.dch_perf.toolbox.analyze.report_builder import build_report  # noqa: E402

# backwards compat
_load_baseline = load_baseline
_load_forge_results = load_forge_results
_load_thresholds = load_thresholds


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--results", type=pathlib.Path, required=True)
    p.add_argument("--baseline", type=pathlib.Path, default=DEFAULT_BASELINE_JSON)
    p.add_argument("--out", type=pathlib.Path, required=True)
    p.add_argument("--strict", action="store_true")
    p.add_argument("--thresholds", type=pathlib.Path, default=None)
    args = p.parse_args(argv)

    bp = (
        args.baseline
        if args.baseline.exists()
        else DEFAULT_BASELINE_CSV
        if DEFAULT_BASELINE_CSV.exists()
        else args.baseline
    )
    if not bp.exists():
        print(f"baseline not found: {args.baseline}", file=sys.stderr)
        return 1

    thr = load_thresholds()
    if args.thresholds and args.thresholds.exists():
        import yaml

        thr.update(yaml.safe_load(args.thresholds.read_text(encoding="utf-8")) or {})

    baseline = load_baseline(bp)
    forge = load_forge_results(args.results)
    md, summary = build_report(baseline, forge, thr)

    out_json: pathlib.Path = args.out
    out_md = (
        out_json.with_suffix(".md")
        if out_json.suffix == ".json"
        else out_json.parent / "regression.md"
    )
    if out_json.suffix != ".json":
        out_md, out_json = out_json, out_json.with_suffix(".json")

    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_md.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    out_md.write_text(md, encoding="utf-8")
    print(f"wrote {out_md}\nwritten {out_json}\n{json.dumps(summary, indent=2)}")
    if args.strict:
        if summary["regressed"] > 0 or summary["dirty"] > 0:
            return 2
        # fail on empty coverage — missing coverage is not green
        if summary.get("forge_cells", 0) == 0:
            print("strict fail: no Forge results found", file=sys.stderr)
            return 2
        # if preset expects N cells but we have 0, treat missing as failure (allow documented plateau)
        # For now require at least 1 cell; future: compare to expected preset coverage
        if summary.get("missing", 0) >= summary.get("baseline_cells", 0):
            print("strict fail: all baseline cells missing", file=sys.stderr)
            return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
