"""Legacy delta vs PDF baseline — one department."""

from __future__ import annotations

import csv
import json
import logging
import pathlib

logger = logging.getLogger(__name__)


def compare_legacy(
    kpis: dict, legacy_csv: pathlib.Path, out_path: pathlib.Path, root: pathlib.Path
) -> None:
    legacy = {}
    with legacy_csv.open(encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            legacy[row["cell"]] = row

    thresholds: dict = {}
    thr_file = root / "forge" / "kpi_thresholds.yaml"
    if thr_file.exists():
        try:
            import yaml

            thresholds = yaml.safe_load(thr_file.read_text(encoding="utf-8")) or {}
        except Exception:
            pass
    tol = float(thresholds.get("overhead_p95_pct_tolerance", 15.0))

    lines = [
        "# Delta vs Legacy PDF Baseline",
        "",
        f"Tolerance: {tol}%",
        "",
        "| Cell | Legacy overhead | Forge overhead | Δ | Status |",
        "|---|---|---|---|---|",
    ]
    regressions = 0
    for rec in kpis.get("pairs_detail", [])[:20]:
        cell = rec.get("cell", "")
        forge_over = rec.get("overhead_p95_pct")
        leg = legacy.get(cell, {})
        leg_over = leg.get("overhead_p95_pct")
        if forge_over is None or leg_over in (None, ""):
            continue
        try:
            delta = float(forge_over) - float(leg_over)
            status = (
                "✅ ok" if abs(delta) <= tol else "❌ regression" if delta > 0 else "✅ improvement"
            )
            if "regression" in status:
                regressions += 1
            lines.append(f"| {cell} | {leg_over}% | {forge_over}% | {delta:+.1f}pp | {status} |")
        except Exception:
            continue
    lines += ["", f"Regressions above tolerance: {regressions}"]
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    logger.info("Wrote legacy delta: %s (regressions=%d)", out_path, regressions)
    if regressions > 0:
        logger.warning("⚠️ %d KPI(s) regressed beyond %.1f%% — see %s", regressions, tol, out_path)
