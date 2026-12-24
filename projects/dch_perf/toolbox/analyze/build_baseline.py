#!/usr/bin/env python3
"""Build forge/docs/baseline-report-20261203.json from perf/README-status.md §5.1/§5.2.

The report PDF (DCH Data Path Performance and Scale (5).pdf) is rendered from
perf-results/report/report.html via perf/scripts/report.py — same tables as
perf/README-status.md. This script parses the markdown tables so the baseline
is reproducible without manual CSV export.

Usage:
    python -m forge.projects.dch_perf.toolbox.analyze.build_baseline \\
        --source perf/README-status.md \\
        --out forge/docs/baseline-report-20261203.json
"""

from __future__ import annotations

import argparse
import csv
import json
import pathlib
import re

ARM_LABELS = {"direct": "direct", "DCH default": "dch/default", "DCH headroom": "dch/headroom"}
RUNGS = [1, 2, 4, 8, 16, 32, 64, 128, 256, 512, 1024]
ROOT = pathlib.Path(__file__).resolve().parents[5]


def _clean(value: str) -> tuple[float | None, bool]:
    dirty = "†" in value
    text = value.replace("†", "").replace("~", "").strip()
    if text in ("·", "", "—", "-"):
        return None, dirty
    try:
        return float(text), dirty
    except ValueError:
        return None, dirty


def parse(source: pathlib.Path) -> list[dict]:
    text = source.read_text(encoding="utf-8")
    tps_block = re.compile(r"### 5\.1 Throughput.*?\n(.*?)\n### 5\.2", re.S).search(text)
    p95_block = re.compile(r"### 5\.2 Latency.*?\n(.*?)\n### 5\.3", re.S).search(text)
    if not tps_block or not p95_block:
        raise SystemExit(f"could not locate §5.1/§5.2 in {source}")

    def rows(block: str) -> list[list[str]]:
        out = []
        for line in block.splitlines():
            if not (
                line.startswith("| postgres |")
                or line.startswith("| s3 |")
                or line.startswith("| milvus |")
                or line.startswith("| elasticsearch |")
                or line.startswith("| neo4j |")
            ):
                continue
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if len(cells) >= 15:
                out.append(cells)
        return out

    baseline: dict[tuple, dict] = {}
    for cells in rows(tps_block.group(1)):
        backend, tier, shape, config = cells[0], cells[1], cells[2], cells[3]
        arm = ARM_LABELS.get(config)
        if not arm:
            continue
        for rung, idx in zip(RUNGS, range(4, 15), strict=False):
            val, dirty = _clean(cells[idx])
            key = (backend, tier, shape, arm, rung)
            baseline.setdefault(key, {})["tps"] = val
            baseline[key]["tps_dirty"] = dirty

    for cells in rows(p95_block.group(1)):
        backend, tier, shape, config = cells[0], cells[1], cells[2], cells[3]
        arm = ARM_LABELS.get(config)
        if not arm:
            continue
        for rung, idx in zip(RUNGS, range(4, 15), strict=False):
            val, dirty = _clean(cells[idx])
            key = (backend, tier, shape, arm, rung)
            baseline.setdefault(key, {})["p95"] = val
            baseline[key]["p95_dirty"] = dirty

    records = []
    bmap = {"postgres": "pg", "s3": "s3"}
    for (backend, tier, shape, arm, rung), vals in sorted(baseline.items()):
        if backend in ("milvus", "elasticsearch", "neo4j"):
            cell = "es" if backend == "elasticsearch" else backend
        else:
            cell = f"{bmap[backend]}-{tier}-{shape}"
        records.append(
            {
                "backend": backend,
                "tier": tier,
                "shape": shape,
                "arm": arm,
                "rung": rung,
                "cell": cell,
                "tps": vals.get("tps"),
                "tps_dirty": vals.get("tps_dirty", False),
                "p95_ms": vals.get("p95"),
                "p95_dirty": vals.get("p95_dirty", False),
            }
        )
    return records


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--source", type=pathlib.Path, default=ROOT / "perf" / "README-status.md")
    p.add_argument(
        "--out",
        type=pathlib.Path,
        default=ROOT / "forge" / "docs" / "baseline-report-20261203.json",
    )
    p.add_argument("--pdf", type=str, default=None, help="PDF path for provenance only")
    args = p.parse_args(argv)

    records = parse(args.source)
    payload = {
        "source": f"{args.source} §5.1/§5.2 (2026-11-15) + DCH Report 2026-12-03",
        "report_pdf": args.pdf
        or "DCH Data Path Performance and Scale (5).pdf — 32pp, 2026-12-03, PSAP-2988",
        "cluster": "dch-perf-nnskb, K8s v1.33.6, DCH default 100m/256Mi req 1CPU/512Mi lim, headroom 2vCPU/4Gi no lim",
        "schedule": "30s settle / 120s window / 30s drain, repeats 3 at C<=16, 2 above",
        "notes": "Dirty † = ≥5% errors in worst repeat; p95 covers completed requests only; direct arm pooled above backend slot wall",
        "rungs": RUNGS,
        "records": records,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    # CSV sibling
    csv_path = args.out.with_suffix(".csv").with_name("legacy-baseline.csv")
    if csv_path.parent == args.out.parent:
        csv_path = args.out.parent / "legacy-baseline.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(
            [
                "cell",
                "backend",
                "tier",
                "shape",
                "arm",
                "rung",
                "tps",
                "tps_dirty",
                "p95_ms",
                "p95_dirty",
            ]
        )
        for r in records:
            w.writerow(
                [
                    r["cell"],
                    r["backend"],
                    r["tier"],
                    r["shape"],
                    r["arm"],
                    r["rung"],
                    r["tps"] if r["tps"] is not None else "",
                    r["tps_dirty"],
                    r["p95_ms"] if r["p95_ms"] is not None else "",
                    r["p95_dirty"],
                ]
            )
    print(f"wrote {args.out} ({len(records)} records)")
    print(f"wrote {csv_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
