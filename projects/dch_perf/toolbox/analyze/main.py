#!/usr/bin/env python3
"""DCH Forge — analyze toolbox (thin, departments do work)."""

from __future__ import annotations

import json
import logging
import os
import pathlib
from typing import Any

logger = logging.getLogger(__name__)
ROOT = pathlib.Path(__file__).resolve().parents[5]

try:
    from projects.core.dsl import entrypoint, execute_tasks, shell, task  # type: ignore

    HAS_DSL = True
except Exception:
    HAS_DSL = False

    class _Shell:  # type: ignore
        @staticmethod
        def run(cmd, stdout_dest=None, check: bool = True, timeout: int = 30):
            import shlex
            import subprocess

            if isinstance(cmd, str):
                cmd = shlex.split(cmd)
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
            if stdout_dest:
                pathlib.Path(stdout_dest).parent.mkdir(parents=True, exist_ok=True)
                pathlib.Path(stdout_dest).write_text(
                    proc.stdout or proc.stderr or "", encoding="utf-8"
                )
            if check and proc.returncode != 0:
                raise RuntimeError(f"{cmd}: {proc.stderr[:800]}")
            return proc

    shell = _Shell()  # type: ignore
    task = entrypoint = lambda fn: fn  # type: ignore
    execute_tasks = lambda *_: None  # type: ignore


def _artifact_dir(override: str | None = None) -> pathlib.Path:
    if override:
        return pathlib.Path(override)
    for k in ("ARTIFACT_DIR", "FORGE_ARTIFACT_DIR", "DCH_FORGE_RESULTS"):
        if v := os.environ.get(k):
            return pathlib.Path(v)
    try:
        from projects.core.library import env  # type: ignore

        return pathlib.Path(env.ARTIFACT_DIR)
    except Exception:
        return pathlib.Path("forge-artifacts") / "runs"


def analyze_standalone(
    results_dir: pathlib.Path, out_dir: pathlib.Path | None = None
) -> dict[str, Any]:
    out_dir = out_dir or results_dir.parent / "kpis_and_reports"
    try:
        from dch_perf.analysis import pair_dataset  # type: ignore
        from forge.projects.dch_perf.toolbox.analyze.pipeline import (
            build_kpis,
            load_dataset,
            write_csv,
            write_kpis,
            write_plots,
            write_tables,
        )
    except ImportError as exc:
        logger.error("analysis not available: %s — pip install -e dch-perf-lab/", exc)
        return {"error": str(exc)}

    if not results_dir.exists():
        return {"error": f"not found: {results_dir}"}
    dataset = load_dataset(results_dir)
    if not dataset.runs:
        logger.warning("No usable runs under %s", results_dir)
        return {"runs": 0, "warning": "no usable runs"}

    pairing = pair_dataset(dataset)
    kpis, records = build_kpis(dataset, pairing)
    kpi_path = write_kpis(kpis, results_dir, out_dir)
    write_csv(records, kpi_path)
    md_path = write_tables(dataset, pairing, kpi_path, results_dir)
    write_plots(dataset, pairing, records, md_path.parent)

    # regression + legacy
    baseline_json = ROOT / "forge" / "docs" / "baseline-report-20261203.json"
    baseline_csv = ROOT / "forge" / "docs" / "legacy-baseline.csv"
    if baseline_json.exists() or baseline_csv.exists():
        from forge.projects.dch_perf.toolbox.analyze.pipeline import run_regression

        run_regression(results_dir, md_path.parent, ROOT)
        try:
            from forge.projects.dch_perf.toolbox.analyze.legacy import compare_legacy

            delta_path = md_path.parent / "delta-vs-legacy.md"
            compare_legacy(
                kpis, baseline_csv if baseline_csv.exists() else baseline_json, delta_path, ROOT
            )
        except Exception as exc:
            logger.warning("Legacy compare failed: %s", exc)
    else:
        logger.info("No baseline at %s — skipping regression", baseline_json)
    return kpis


if HAS_DSL:

    @entrypoint
    def run(*, results_dir: str | None = None, artifact_dir: str | None = None):  # type: ignore
        return execute_tasks(locals())

    @task
    def run_analysis(args, ctx):  # type: ignore
        results = pathlib.Path(args.results_dir) if args.results_dir else _artifact_dir()
        out = pathlib.Path(args.artifact_dir) if args.artifact_dir else None
        kpis = analyze_standalone(results, out)
        ctx.kpis = kpis
        if not kpis.get("runs"):
            logger.warning("Analysis produced no runs — check %s", results)

else:

    def run(  # type: ignore[no-redef]
        cfg: dict | None = None,
        results_dir: pathlib.Path | str | None = None,
        artifact_dir: pathlib.Path | str | None = None,
    ) -> dict:
        if cfg and isinstance(cfg, dict):
            results_dir = (
                results_dir
                or cfg.get("collection", {}).get("results_dir")
                or cfg.get("results_dir")
            )
        if results_dir is None:
            base = _artifact_dir()
            results_dir = base / "runs" if base.name != "runs" else base
        results_dir = pathlib.Path(results_dir)
        out_dir = (
            pathlib.Path(artifact_dir)
            if artifact_dir
            else results_dir.parent
            if results_dir.name == "runs"
            else results_dir
        )
        return analyze_standalone(results_dir, out_dir)


if __name__ == "__main__":
    import argparse

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    p = argparse.ArgumentParser(description="DCH analyze toolbox (Forge)")
    p.add_argument("--results-dir", type=str, default=None)
    p.add_argument("--artifact-dir", type=str, default=None)
    a = p.parse_args()
    run(results_dir=a.results_dir, artifact_dir=a.artifact_dir)  # type: ignore[call-arg]
