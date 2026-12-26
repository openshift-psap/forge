"""Report builder — verdict and markdown (single purpose)."""

from __future__ import annotations

TPS_FLOOR_FACTOR = 0.85
P95_CEILING_FACTOR = 1.25
ERROR_RATE_MAX = 0.001


def verdict(
    baseline_val: float | None,
    forge_val: float | None,
    *,
    floor_factor=None,
    ceiling_factor=None,
    higher_is_better=True,
) -> str:
    if baseline_val is None or forge_val is None:
        return "MISSING"
    if higher_is_better:
        if floor_factor is not None and forge_val < baseline_val * floor_factor:
            return "REGRESSED"
        if forge_val > baseline_val * 1.2:
            return "IMPROVED"
        return "OK"
    if ceiling_factor is not None and forge_val > baseline_val * ceiling_factor:
        return "REGRESSED"
    if forge_val < baseline_val * 0.8:
        return "IMPROVED"
    return "OK"


def build_report(
    baseline: dict[tuple, dict], forge: dict[tuple, dict], thresholds: dict
) -> tuple[str, dict]:
    tps_floor = float(thresholds.get("tps_floor_factor", TPS_FLOOR_FACTOR))
    p95_ceil = float(thresholds.get("p95_ceiling_factor", P95_CEILING_FACTOR))
    err_max = float(thresholds.get("error_rate_max", ERROR_RATE_MAX))
    cells_cfg = thresholds.get("cells", {}) or {}

    lines: list[str] = []
    lines.append("# Regression vs report baseline (2026-12-03)\n")
    lines.append(
        f"Tolerances: tps ≥ {tps_floor:.0%} of baseline, p95 ≤ {p95_ceil:.0%} of baseline, errors ≤ {err_max:.1%} (§13.5). Dirty baseline (≥5 % errors) excluded from verdict.\n"
    )
    lines.append(
        "| Cell | Arm | C | Baseline tps | Forge tps | Δ tps | tps verdict | Baseline p95 | Forge p95 | Δ p95 | p95 verdict | err | Verdict |"
    )
    lines.append("|" + "---|" * 12)

    regressed = missing = dirty_forge = improved = 0
    for key in sorted(set(baseline.keys()) | set(forge.keys())):
        cell, arm, rung = key
        base, got = baseline.get(key, {}), forge.get(key, {})
        if base.get("tps_dirty") or base.get("p95_dirty"):
            continue
        base_tps, forge_tps = base.get("tps"), got.get("tps")
        base_p95, forge_p95 = base.get("p95_ms"), got.get("p95_ms")
        err = got.get("error_rate")
        cell_thr = cells_cfg.get(cell, {}) if isinstance(cells_cfg.get(cell), dict) else {}
        ct_floor = float(cell_thr.get("tps_floor_factor", tps_floor))
        ct_ceil = float(cell_thr.get("p95_ceiling_factor", p95_ceil))
        tps_v = verdict(base_tps, forge_tps, floor_factor=ct_floor, higher_is_better=True)
        p95_v = verdict(base_p95, forge_p95, ceiling_factor=ct_ceil, higher_is_better=False)
        if tps_v == "MISSING" or p95_v == "MISSING":
            missing += 1
        if tps_v == "REGRESSED" or p95_v == "REGRESSED":
            regressed += 1
        if tps_v == "IMPROVED" or p95_v == "IMPROVED":
            improved += 1
        if err is not None and err > err_max:
            dirty_forge += 1
        overall = "OK"
        if tps_v == "REGRESSED" or p95_v == "REGRESSED":
            overall = "REGRESSED"
        elif err is not None and err > err_max:
            overall = "DIRTY"
        elif tps_v == "MISSING" or p95_v == "MISSING":
            overall = "MISSING"
        elif tps_v == "IMPROVED" or p95_v == "IMPROVED":
            overall = "IMPROVED"

        def _fmt(v):
            return "·" if v is None else f"{v:,.0f}" if v >= 1000 else f"{v:,.1f}"

        def _delta(fv, bv):
            return "·" if fv is None or bv is None or bv == 0 else f"{(fv - bv) / bv:+.0%}"

        lines.append(
            f"| {cell} | {arm} | {rung} | {_fmt(base_tps)} | {_fmt(forge_tps)} | {_delta(forge_tps, base_tps)} | {tps_v} | {_fmt(base_p95)} | {_fmt(forge_p95)} | {_delta(forge_p95, base_p95)} | {p95_v} | {'·' if err is None else f'{err:.1%}'} | {overall} |"
        )

    lines += [
        "",
        "## Summary\n",
        f"- Regressed: **{regressed}**",
        f"- Missing (no Forge run for baseline cell): **{missing}**",
        f"- Dirty Forge (>{err_max:.1%} errors): **{dirty_forge}**",
        f"- Improved: **{improved}**",
        "",
        "Dirty baseline (≥5 % errors in report) excluded. A cell is REGRESSED when tps < floor × baseline or p95 > ceiling × baseline.",
    ]
    summary = {
        "baseline_cells": len(baseline),
        "forge_cells": len(forge),
        "regressed": regressed,
        "missing": missing,
        "dirty": dirty_forge,
        "improved": improved,
    }
    return "\n".join(lines) + "\n", summary
