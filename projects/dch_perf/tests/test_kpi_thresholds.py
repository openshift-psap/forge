"""KPI threshold validation (Rule 10)."""

from __future__ import annotations

import yaml

from projects.dch_perf.toolbox.analyze.baseline_loader import (
    POSTPROCESS_THRESHOLDS,
    load_thresholds,
)
from projects.dch_perf.toolbox.loadgen.config import ORCH


def test_kpi_thresholds_valid() -> None:
    path = POSTPROCESS_THRESHOLDS
    assert path.exists()
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert "overhead_p95_pct_tolerance" in data
    assert "overhead_p95_pct_tolerance" in load_thresholds()
    assert 0 < data["overhead_p95_pct_tolerance"] <= 50
    assert 0 < data["tps_floor_factor"] <= 1.0


def test_presets_yaml_valid() -> None:
    path = ORCH / "presets.d" / "presets.yaml"
    assert path.exists()
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert "quick" in data
    assert "full" in data
    assert "nightly" in data
    for name, preset in data.items():
        cells = ((preset.get("dch_perf") or {}).get("matrix") or {}).get("cells") or []
        assert len(cells) == len(set(cells)), f"preset {name} has duplicate cells: {cells}"
