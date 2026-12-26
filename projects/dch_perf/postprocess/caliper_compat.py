"""Caliper types with lightweight fallbacks for standalone postprocessing."""

from __future__ import annotations

from pathlib import Path
from typing import Any

# Optional Forge / Caliper imports with graceful fallback
try:
    from projects.caliper.engine.kpi import (
        KpiComputationStatus,
        KpiRecord,
        get_kpi_functions,
        is_curve_kpi,
    )
    from projects.caliper.engine.model import (
        BaseTestNode,
        ParseResult,
        PostProcessingPlugin,
        ReportFile,
        UnifiedResultRecord,
        UnifiedRunModel,
    )

    HAS_CALIPER = True
    _caliper_import_error = None
except Exception as _import_exc:  # pragma: no cover
    HAS_CALIPER = False
    _caliper_import_error = _import_exc
    from dataclasses import dataclass, field

    @dataclass
    class BaseTestNode:  # type: ignore[no-redef]
        directory: Path
        test_labels: dict[str, Any]
        artifact_paths: list[Path] = field(default_factory=list)
        test_path: Path = field(default_factory=lambda: Path(""))

    @dataclass
    class UnifiedResultRecord:  # type: ignore[no-redef]
        test_base_path: str
        distinguishing_labels: dict[str, Any]
        metrics: dict[str, Any]
        run_identity: dict[str, Any] = field(default_factory=dict)
        parse_notes: list[str] = field(default_factory=list)

    @dataclass
    class ParseResult:  # type: ignore[no-redef]
        records: list[UnifiedResultRecord]
        warnings: list[str] = field(default_factory=list)

    @dataclass
    class ReportFile:  # type: ignore[no-redef]
        source: str
        scope: str
        title: str
        path: str

        def to_dict(self) -> dict[str, str]:
            return {
                "source": self.source,
                "scope": self.scope,
                "title": self.title,
                "path": self.path,
            }

    @dataclass
    class UnifiedRunModel:  # type: ignore[no-redef]
        plugin_module: str = ""
        base_directory: str = ""
        test_nodes: list[BaseTestNode] = field(default_factory=list)
        unified_result_records: list[UnifiedResultRecord] = field(default_factory=list)
        parse_cache_ref: str | None = None
        schema_version: str = "1"
        excluded_test_directories: list[dict[str, Any]] = field(default_factory=list)

    class PostProcessingPlugin:  # type: ignore[no-redef]
        def parse(self, nodes: list[BaseTestNode]) -> ParseResult:
            return ParseResult(records=[], warnings=[])

        def visualize(
            self,
            model,
            output_dir,
            report_ids=None,
            group_id=None,
            visualize_config=None,
            plugin_settings=None,
        ):
            return []

        def compute_kpis(self, model):
            return [], {}

        def kpi_catalog(self):
            return []

    KpiRecord = KpiComputationStatus = object  # type: ignore

    def get_kpi_functions(_module):  # type: ignore[no-redef]
        return {}

    def is_curve_kpi(_function):  # type: ignore[no-redef]
        return False
