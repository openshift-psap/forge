"""Parity report builder — verdict and markdown."""

from __future__ import annotations

THROUGHPUT_TOLERANCE = 0.20
LATENCY_TOLERANCE = 0.30
CELLS = (("postgres", "S", "narrow"), ("postgres", "M", "narrow"))
RUNGS = (1, 16, 64, 256, 1024)


def verdict(
    baseline_value: float | None,
    forge_value: float | None,
    tolerance: float,
    *,
    higher_is_better: bool = True,
) -> str:
    if baseline_value is None or forge_value is None:
        return "MISSING"
    delta = forge_value - baseline_value
    if not higher_is_better:
        delta = -delta
    ratio = abs(delta) / baseline_value if baseline_value else 0.0
    return "OK" if ratio <= tolerance else ("IMPROVED" if delta > 0 else "REGRESSED")


def build_report(baseline: dict[tuple, dict], forge: dict[tuple, dict]) -> str:
    lines: list[str] = []
    lines.append("# PostgreSQL parity report — Forge vs archived report\n")
    lines.append(
        f"Tolerances: throughput ±{THROUGHPUT_TOLERANCE:.0%}, p95 ±{LATENCY_TOLERANCE:.0%}\n"
    )
    lines.append(
        "Dirty cells (≥5% recorded errors) are reported separately; a dirty Forge rung is a parity failure even when the median matches.\n"
    )
    lines.append(
        "| Cell | Arm | C | Report tps | Forge tps | Δ tps | tps verdict | Report p95 | Forge p95 | Δ p95 | p95 verdict | Forge err | Verdict |"
    )
    lines.append("|" + "---|" * 12)
    regressions = missing = dirty_forge = 0
    for cell in CELLS:
        for arm in ("direct", "dch/default", "dch/headroom"):
            for rung in RUNGS:
                key = (*cell, arm, rung)
                base, got = baseline.get(key, {}), forge.get(key, {})
                bt, ft = base.get("tps"), got.get("tps")
                bp, fp = base.get("p95"), got.get("p95")
                err = got.get("error_rate")
                tv = verdict(bt, ft, THROUGHPUT_TOLERANCE)
                pv = verdict(bp, fp, LATENCY_TOLERANCE, higher_is_better=False)
                if tv == "MISSING" or pv == "MISSING":
                    missing += 1
                if tv == "REGRESSED" or pv == "REGRESSED":
                    regressions += 1
                if err is not None and err >= 0.05:
                    dirty_forge += 1
                overall = (
                    "REGRESSED"
                    if tv == "REGRESSED" or pv == "REGRESSED"
                    else "DIRTY"
                    if err is not None and err >= 0.05
                    else "MISSING"
                    if tv == "MISSING" or pv == "MISSING"
                    else "OK"
                )
                lines.append(
                    f"| {cell[1]}/{cell[2]} | {arm} | {rung} | {fmt(bt)} | {fmt(ft)} | {delta(ft, bt)} | {tv} | {fmt(bp)} | {fmt(fp)} | {delta(fp, bp)} | {pv} | {'n/a' if err is None else f'{err:.1%}'} | {overall} |"
                )
    lines += [
        "",
        "## Summary\n",
        f"- Regressed cells: **{regressions}**",
        f"- Missing cells: **{missing}**",
        f"- Dirty Forge rungs (≥5% errors): **{dirty_forge}**",
        "\nA cell is **REGRESSED** when throughput or p95 moves outside the tolerance in the worse direction.",
    ]
    return "\n".join(lines) + "\n"


def fmt(v: float | None) -> str:
    return "·" if v is None else f"{v:,.0f}" if v >= 1000 else f"{v:,.1f}"


def delta(forge: float | None, base: float | None) -> str:
    return "·" if forge is None or base is None else f"{forge - base:+,.1f}"


_fmt = fmt
_delta = delta
