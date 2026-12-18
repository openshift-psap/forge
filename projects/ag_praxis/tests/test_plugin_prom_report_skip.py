"""Skip flag for the generic Prometheus report generation (report_prometheus_metrics)."""

from __future__ import annotations

from pathlib import Path

import yaml

from projects.ag_praxis.postprocess.ag_praxis.plugin import (
    PROMETHEUS_REPORT_ID,
    AgPraxisPlugin,
)
from projects.caliper.engine.model import BaseTestNode, UnifiedRunModel


def _make_capture_tree(base: Path, group_name: str) -> Path:
    capture_dir = base / group_name
    prom_dir = capture_dir / "prometheus_metrics"
    profiles_dir = capture_dir / "src" / "metric_profiles"
    prom_dir.mkdir(parents=True)
    profiles_dir.mkdir(parents=True)

    prom_dir.joinpath("metrics_metadata.yaml").write_text(
        yaml.safe_dump(
            {
                "timestamp": "2026-01-01T00:00:00Z",
                "variables": {},
                "results": {
                    "resource_cpu": {
                        "status": "ok",
                        "description": "CPU usage",
                        "unit": "cores",
                    }
                },
            }
        )
    )
    profiles_dir.joinpath("resource_cpu.yaml").write_text(
        yaml.safe_dump([{"query": "x", "metricName": "resource_cpu", "unit": "cores"}])
    )
    prom_dir.joinpath("resource_cpu.json").write_text("[]")
    return capture_dir


def _make_model(tmp_path: Path) -> UnifiedRunModel:
    base_dir = tmp_path / "artifacts"
    test_dir = base_dir / "000__svc"
    _make_capture_tree(
        test_dir / "008__prometheus_metrics", "000__capture_prometheus_metrics_resources"
    )

    node = BaseTestNode(
        directory=test_dir,
        test_labels={},
        artifact_paths=sorted(test_dir.rglob("*")),
        test_path=Path("000__svc"),
    )

    return UnifiedRunModel(
        plugin_module="projects.ag_praxis.postprocess.ag_praxis.plugin",
        base_directory=str(base_dir),
        test_nodes=[node],
        unified_result_records=[],
    )


def _visualize(tmp_path: Path, *, plugin_settings: dict | None):
    model = _make_model(tmp_path)
    output_dir = tmp_path / "reports"
    plugin = AgPraxisPlugin()
    reports = plugin.visualize(
        model,
        output_dir,
        [PROMETHEUS_REPORT_ID],
        None,
        None,
        plugin_settings=plugin_settings,
    )
    return reports, output_dir


def test_prometheus_report_generated_by_default(tmp_path):
    reports, output_dir = _visualize(tmp_path, plugin_settings=None)

    assert [r.source for r in reports] == ["prometheus_metrics"]
    assert list(output_dir.rglob("*.html"))


def test_prometheus_report_skipped(tmp_path):
    reports, output_dir = _visualize(tmp_path, plugin_settings={"skip_prometheus_report": True})

    assert reports == []
    leftovers = [
        p for p in output_dir.rglob("*") if "prometheus_metrics" in str(p.relative_to(output_dir))
    ]
    assert not leftovers
