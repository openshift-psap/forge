"""DCH Forge Caliper postprocess plugin and standalone entry points."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from forge.projects.dch_perf.postprocess import kpis as kpi_module
from forge.projects.dch_perf.postprocess.caliper_compat import (
    HAS_CALIPER,
    BaseTestNode,
    ParseResult,
    PostProcessingPlugin,
    ReportFile,
    UnifiedResultRecord,
    UnifiedRunModel,
)
from forge.projects.dch_perf.postprocess.parsing import parse_run_directory
from forge.projects.dch_perf.postprocess.plots import (
    LatencyChartPlot,
    SummaryTablePlot,
    ThrottlingChartPlot,
    ThroughputChartPlot,
)
from forge.projects.dch_perf.postprocess.plugin_kpis import compute_kpis
from forge.projects.dch_perf.postprocess.standalone import (
    build_kpis as build_kpis,
)
from forge.projects.dch_perf.postprocess.standalone import (
    generate_kpis as generate_kpis,
)
from forge.projects.dch_perf.postprocess.standalone import (
    parse as parse,
)
from forge.projects.dch_perf.postprocess.standalone import (
    parse_artifacts as parse_artifacts,
)
from forge.projects.dch_perf.postprocess.standalone import (
    render as render,
)
from forge.projects.dch_perf.postprocess.standalone import (
    run as run,
)
from forge.projects.dch_perf.postprocess.standalone import (
    visualize as visualize,
)

logger = logging.getLogger(__name__)


class DchPerfPlugin(PostProcessingPlugin):  # type: ignore[misc]
    """Caliper PostProcessingPlugin for DCH perf."""

    def __init__(self):
        self.plots = {
            "throughput_chart": ThroughputChartPlot,
            "latency_chart": LatencyChartPlot,
            "throttling_chart": ThrottlingChartPlot,
            "summary_table": SummaryTablePlot,
        }

    def parse(self, nodes: list[BaseTestNode]) -> ParseResult:  # type: ignore[override]
        records: list[UnifiedResultRecord] = []
        warnings: list[str] = []
        if not nodes:
            logger.warning("DCH parse: no test nodes")
            return ParseResult(records=[], warnings=["no nodes"])
        for node in nodes:
            metrics, labels, w = parse_run_directory(node)
            warnings.extend(w)
            if not metrics:
                metrics = {"throughput": 0.0, "error_rate": 0.0}
                if not labels:
                    labels = {"scenario": str(getattr(node, "test_path", "") or node.directory)}
            str_labels = {str(k): str(v) for k, v in (labels or {}).items()}
            tpath = str(getattr(node, "test_path", "") or node.directory)
            records.append(
                UnifiedResultRecord(
                    test_base_path=tpath,
                    distinguishing_labels=str_labels,
                    metrics=dict(metrics),
                    run_identity={
                        "dch_perf": True,
                        "artifact_dir": str(getattr(node, "directory", "")),
                    },
                    parse_notes=w,
                )
            )
        logger.info(
            "DCH parse: %d records from %d nodes (%d warnings)",
            len(records),
            len(nodes),
            len(warnings),
        )
        return ParseResult(records=records, warnings=warnings)

    def visualize(
        self,
        model: UnifiedRunModel,
        output_dir: Path,
        report_ids: list[str] | None,
        group_id: str | None,
        visualize_config: dict[str, Any] | None,
        plugin_settings: dict[str, Any] | None = None,
    ) -> list[ReportFile]:  # type: ignore[override]
        logger.info(
            "DCH visualize start (model=%s reports=%s)",
            getattr(model, "base_directory", ""),
            report_ids,
        )
        output_dir = Path(output_dir)
        source_dir = output_dir / "global" / "dch_perf"
        source_dir.mkdir(parents=True, exist_ok=True)
        reports: list[ReportFile] = []
        wanted = frozenset(report_ids or self.plots.keys())
        invalid: list[str] = []
        for report_id in wanted:
            plot_cls = self.plots.get(report_id)
            if plot_cls is None:
                logger.warning("plot %r not available", report_id)
                invalid.append(report_id)
                continue
            try:
                path = plot_cls.generate(model, source_dir)
            except Exception as exc:
                logger.warning("Plot %s failed: %s", report_id, exc)
                continue
            try:
                rel = str(Path(path).relative_to(output_dir))
            except Exception:
                rel = str(path)
            reports.append(ReportFile(source="dch_perf", scope="global", title=report_id, path=rel))
        if invalid:
            raise ValueError(
                f"Invalid plot types: {sorted(invalid)}. Available: {sorted(self.plots.keys())}"
            )
        logger.info("DCH visualize done: %d files", len(reports))
        return reports

    def compute_kpis(self, model: UnifiedRunModel) -> tuple[list[Any], Any]:  # type: ignore[override]
        return compute_kpis(model)

    def build_ai_data_payload(self, model: UnifiedRunModel) -> dict[str, Any]:  # type: ignore[override]
        return {
            "schema_version": "1",
            "run_id": getattr(model, "base_directory", ""),
            "metrics": {
                "record_count": len(getattr(model, "unified_result_records", []) or []),
                "cells": sorted(
                    {
                        str(r.distinguishing_labels.get("cell", ""))
                        for r in getattr(model, "unified_result_records", []) or []
                        if r.distinguishing_labels.get("cell")
                    }
                ),
            },
            "optional": {},
        }

    def kpi_catalog(self) -> list[Any]:  # type: ignore[override]
        if not HAS_CALIPER:
            return []
        try:
            return kpi_module.build_catalog_from_functions(kpi_module)  # type: ignore
        except Exception:
            return []


def get_plugin() -> PostProcessingPlugin:
    return DchPerfPlugin()
