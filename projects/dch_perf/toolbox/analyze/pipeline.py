"""Analyze pipeline — dataset, KPIs, CSV, plots, regression (one responsibility per function)."""

from __future__ import annotations

import csv
import json
import logging
import pathlib
from typing import Any

logger = logging.getLogger(__name__)


def load_dataset(results_dir: pathlib.Path):
    from dch_perf.analysis.dataset import Dataset, Quarantine  # type: ignore

    quarantine = (
        Quarantine.load(results_dir / "quarantine.txt")
        if (results_dir / "quarantine.txt").exists()
        else Quarantine()
    )
    ds = Dataset.load(str(results_dir), quarantine=quarantine, include_quarantined=False)
    return ds


def build_kpis(dataset, pairing) -> tuple[dict[str, Any], list[dict]]:
    kpis: dict[str, Any] = {
        "runs": len(dataset.runs),
        "pairs": len(pairing.pairs) if hasattr(pairing, "pairs") else 0,
        "pairing": pairing.summary() if hasattr(pairing, "summary") else {},
        "coverage": dataset.as_records() if hasattr(dataset, "as_records") else [],
    }
    records = pairing.as_records() if hasattr(pairing, "as_records") else []
    kpis["pairs_detail"] = records
    return kpis, records


def write_kpis(kpis: dict, results_dir: pathlib.Path, out_dir: pathlib.Path | None) -> pathlib.Path:
    out_dir = out_dir or results_dir.parent / "kpis_and_reports"
    if results_dir.name == "runs":
        kpi_path = results_dir.parent / "kpis" / "kpis.json"
    else:
        kpi_path = (
            (out_dir / "kpis" / "kpis.json")
            if out_dir.name != "runs"
            else out_dir.parent / "kpis" / "kpis.json"
        )
        # fallback simple
        if out_dir.name == "runs":
            kpi_path = out_dir.parent / "kpis" / "kpis.json"
        elif out_dir != results_dir:
            kpi_path = out_dir / "kpis" / "kpis.json"
        else:
            kpi_path = results_dir.parent / "kpis" / "kpis.json"
        # prefer runs parent
        if results_dir.name == "runs":
            kpi_path = results_dir.parent / "kpis" / "kpis.json"
    # Actually deterministic: if results_dir == .../runs then .../kpis/kpis.json else .../kpis/kpis.json
    if results_dir.name == "runs":
        kpi_path = results_dir.parent / "kpis" / "kpis.json"
    else:
        kpi_path = (
            (out_dir / "kpis" / "kpis.json")
            if out_dir
            else results_dir.parent / "kpis" / "kpis.json"
        )
    kpi_path.parent.mkdir(parents=True, exist_ok=True)
    kpi_path.write_text(json.dumps(kpis, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    logger.info("Wrote %s (%d runs)", kpi_path, kpis.get("runs", 0))
    return kpi_path


def write_csv(records: list[dict], kpi_path: pathlib.Path) -> None:
    csv_path = kpi_path.parent / "dashboard.csv"
    try:
        with csv_path.open("w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(
                [
                    "cell",
                    "arm",
                    "concurrency",
                    "tps",
                    "p95_ms",
                    "overhead_p95_pct",
                    "bytes_basis",
                    "run_id",
                ]
            )
            for rec in records:
                w.writerow(
                    [
                        rec.get("cell", ""),
                        rec.get("arm", ""),
                        rec.get("concurrency", ""),
                        rec.get("tps", rec.get("dch_tps", "")),
                        rec.get("p95_ms", rec.get("dch_p95_ms", "")),
                        rec.get("overhead_p95_pct", ""),
                        rec.get("bytes_basis", ""),
                        rec.get("run_id", rec.get("dch_run_id", "")),
                    ]
                )
        logger.info("Wrote %s", csv_path)
    except Exception as exc:
        logger.warning("dashboard.csv failed: %s", exc)


def write_tables(
    dataset, pairing, kpi_path: pathlib.Path, results_dir: pathlib.Path
) -> pathlib.Path:
    from dch_perf.analysis import tables  # type: ignore

    md_path = (
        results_dir.parent / "reports" / "summary.md"
        if results_dir.name == "runs"
        else kpi_path.parent.parent / "reports" / "summary.md"
    )
    if results_dir.name == "runs":
        md_path = results_dir.parent / "reports" / "summary.md"
    md_path.parent.mkdir(parents=True, exist_ok=True)
    tables_data = [
        ("Coverage", tables.coverage(dataset)),
        ("Headline", tables.headline(pairing)),
        ("Per backend", tables.per_backend(pairing)),
        ("Excluded pairs", tables.exclusions(pairing)),
        ("Runs", tables.run_index(dataset)),
    ]
    md_path.write_text(
        "\n\n".join(f"## {t}\n\n{b}" for t, b in tables_data) + "\n", encoding="utf-8"
    )
    logger.info("Wrote %s", md_path)
    return md_path


def write_plots(dataset, pairing, records: list[dict], plots_out: pathlib.Path) -> None:
    try:
        from dch_perf.analysis import plots  # type: ignore

        cells = sorted({rec.get("cell") for rec in records if rec.get("cell")})
        for cell_id in cells[:10]:
            plots.plot_cell(dataset, cell_id, plots_out)
        if getattr(pairing, "pairs", None):
            try:
                plots.kept_figure(pairing, plots_out / "kept-by-backend.png")
            except Exception:
                pass
        for p in plots_out.glob("*.png"):
            logger.info("Plot: %s", p)
    except Exception as exc:
        logger.warning("Plots failed: %s", exc)


def run_regression(results_dir: pathlib.Path, plots_out: pathlib.Path, root: pathlib.Path) -> None:
    baseline_json = root / "forge" / "docs" / "baseline-report-20261203.json"
    baseline_csv = root / "forge" / "docs" / "legacy-baseline.csv"
    if not (baseline_json.exists() or baseline_csv.exists()):
        logger.info("No baseline at %s — skipping regression", baseline_json)
        return
    try:
        from forge.projects.dch_perf.toolbox.analyze.regression import build_report as _reg_build
        from forge.projects.dch_perf.toolbox.analyze.regression import (
            _load_baseline as _reg_load_base,
        )
        from forge.projects.dch_perf.toolbox.analyze.regression import (
            _load_forge_results as _reg_load_forge,
        )
        from forge.projects.dch_perf.toolbox.analyze.regression import _load_thresholds as _reg_thr

        bl_path = baseline_json if baseline_json.exists() else baseline_csv
        baseline = _reg_load_base(bl_path)
        forge_map = _reg_load_forge(results_dir)
        thresholds = _reg_thr()
        md, summary = _reg_build(baseline, forge_map, thresholds)
        (plots_out / "regression.md").write_text(md, encoding="utf-8")
        (plots_out / "regression.json").write_text(
            json.dumps(summary, indent=2) + "\n", encoding="utf-8"
        )
        logger.info("Wrote regression: %s %s", plots_out / "regression.md", summary)
        if summary.get("regressed") or summary.get("dirty"):
            logger.warning(
                "⚠️ REGRESSED=%s DIRTY=%s", summary.get("regressed"), summary.get("dirty")
            )
    except Exception as exc:
        logger.warning("Regression compare failed: %s", exc, exc_info=True)
    try:
        from forge.projects.dch_perf.toolbox.analyze.legacy import compare_legacy

        delta_path = plots_out / "delta-vs-legacy.md"
        # kpis passed via outer scope — caller handles legacy separately if needed
        _ = delta_path
    except Exception:
        pass
