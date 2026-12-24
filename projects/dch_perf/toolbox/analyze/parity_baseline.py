"""Baseline parser — JSON and legacy markdown."""

from __future__ import annotations

import json
import re
from pathlib import Path

ARM_LABELS = {"direct": "direct", "DCH default": "dch/default", "DCH headroom": "dch/headroom"}
CELLS = (("postgres", "S", "narrow"), ("postgres", "M", "narrow"))
RUNGS = (1, 16, 64, 256, 1024)
RUNG_INDEX = {1: 0, 16: 4, 64: 6, 256: 8, 1024: 10}


def clean(value: str) -> tuple[float | None, bool]:
    dirty = "†" in value
    text = value.replace("†", "").replace("~", "").strip()
    if text in ("·", "", "—", "-"):
        return None, dirty
    try:
        return float(text), dirty
    except ValueError:
        return None, dirty


def parse_baseline(path: Path) -> dict[tuple, dict]:
    if path.suffix == ".json":
        return _from_json(path)
    return _from_markdown(path)


def _from_json(path: Path) -> dict[tuple, dict]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    records = payload.get("records", payload) if isinstance(payload, dict) else payload
    out: dict[tuple, dict] = {}
    for rec in records:  # type: ignore
        backend, tier, shape, arm, rung = (
            rec.get("backend"),
            rec.get("tier"),
            rec.get("shape"),
            rec.get("arm"),
            rec.get("rung"),
        )
        if None in (backend, tier, shape, arm, rung):
            continue
        out[(backend, tier, shape, arm, int(rung))] = {
            "tps": rec.get("tps"),
            "tps_dirty": bool(rec.get("tps_dirty")),
            "p95": rec.get("p95_ms") if "p95_ms" in rec else rec.get("p95"),
            "p95_dirty": bool(rec.get("p95_dirty")),
        }
    return out


def _from_markdown(path: Path) -> dict[tuple, dict]:
    text = path.read_text(encoding="utf-8")
    section_re = re.compile(r"### 5\.1 Throughput.*?\n(.*?)\n### 5\.2", re.S)
    latency_re = re.compile(r"### 5\.2 Latency.*?\n(.*?)\n### 5\.3", re.S)

    def rows(block: str) -> list[list[str]]:
        out = []
        for line in block.splitlines():
            if not line.startswith("| postgres |"):
                continue
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if len(cells) >= 15:
                out.append(cells)
        return out

    tps_block, p95_block = section_re.search(text), latency_re.search(text)
    if tps_block is None or p95_block is None:
        raise SystemExit(f"could not locate §5.1/§5.2 in {path}")
    baseline: dict[tuple, dict] = {}
    for cells in rows(tps_block.group(1)):
        backend, tier, shape, config = cells[0], cells[1], cells[2], cells[3]
        if (backend, tier, shape) not in CELLS or config not in ARM_LABELS:
            continue
        arm = ARM_LABELS[config]
        for rung, idx in RUNG_INDEX.items():
            v, d = clean(cells[4 + idx])
            baseline.setdefault((backend, tier, shape, arm, rung), {})["tps"] = v
            baseline[(backend, tier, shape, arm, rung)]["tps_dirty"] = d
    for cells in rows(p95_block.group(1)):
        backend, tier, shape, config = cells[0], cells[1], cells[2], cells[3]
        if (backend, tier, shape) not in CELLS or config not in ARM_LABELS:
            continue
        arm = ARM_LABELS[config]
        for rung, idx in RUNG_INDEX.items():
            v, d = clean(cells[4 + idx])
            key = (backend, tier, shape, arm, rung)
            baseline.setdefault(key, {})
            baseline[key]["p95"] = v
            baseline[key]["p95_dirty"] = d
    return baseline
