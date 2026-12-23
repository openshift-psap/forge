"""
Dataclass models for Caliper postprocess status.

These models are used for generating and parsing postprocess_status.yaml files
for notifications and status reporting.

The outcome vocabulary they rely on (``FinalPostprocessStatus``,
``PostprocessOutcome``, ``classify_postprocess_outcome``…) lives in
:mod:`projects.core.library.postprocess_outcome`, the lower-layer module that
``projects/core/library`` reads the status files with.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

from projects.core.library.postprocess_outcome import (
    FinalPostprocessStatus,
    PostprocessClassification,
    PostprocessOutcome,
    PostprocessTestPhase,
    any_step_status,
    classify_postprocess_outcome,
    test_failed_from_phase,
)


class StepStatus(StrEnum):
    """Individual step status levels."""

    SUCCESS = "success"
    FAILED = "failed"
    WARNING = "warning"
    DISABLED = "disabled"
    SKIPPED = "skipped"
    REGRESSION_DETECTED = "regression_detected"


@dataclass
class PostprocessTestPhaseInfo:
    """Test phase information."""

    phase: PostprocessTestPhase
    message: str | None = None


@dataclass
class BaseStepResult:
    """Base class for step results."""

    status: StepStatus
    completed_at: float
    log_file: str | None = None
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary for serialization."""
        result = {}
        for field_name, field_value in self.__dict__.items():
            if field_value is not None:
                if isinstance(field_value, StepStatus):
                    result[field_name] = field_value.value
                else:
                    result[field_name] = field_value
        return result


@dataclass
class ParseStepResult(BaseStepResult):
    """Parse step result."""

    plugin_module: str | None = None
    record_count: int | None = None
    parse_cache_ref: str | None = None
    detail: str | None = None
    exit_code: int | None = None


@dataclass
class VisualizeStepResult(BaseStepResult):
    """Visualize step result."""

    plugin_module: str | None = None
    output_files: list[dict[str, str]] = field(default_factory=list)
    output_dir: str | None = None
    generated_files: int = 0
    error: str | None = None
    message: str | None = None
    exit_code: int | None = None


@dataclass
class TraceReportsStepResult(BaseStepResult):
    """Trace report step result.

    ``output_files`` has the same shape as the visualize step's, so the reports
    index and the notification list trace reports like visualize reports.
    """

    output_files: list[dict[str, str]] = field(default_factory=list)
    output_dir: str | None = None
    generated_files: int = 0
    error: str | None = None


@dataclass
class KpiGenerateStepResult(BaseStepResult):
    """KPI generation step result."""

    output_file: str | None = None
    error: str | None = None
    html_file: str | None = None


@dataclass
class KpiAnalysisStepResult(BaseStepResult):
    """KPI analysis step result."""

    success: bool | None = None
    exit_code: int | None = None
    output_file: str | None = None
    regressions_detected: bool | None = None
    regression_count: int | None = None
    total_kpis: int | None = None
    error: str | None = None
    message: str | None = None
    html_file: str | None = None


@dataclass
class AiDataStepResult(BaseStepResult):
    """AI data export step result."""

    output_file: str | None = None
    ai_data_dir: str | None = None
    error: str | None = None


@dataclass
class S3StepResult(BaseStepResult):
    """S3 import/export step result."""

    success: bool | None = None
    exit_code: int | None = None
    detail: str | None = None
    output_dir: str | None = None
    file_count: int | None = None
    uploaded_files: int | None = None
    total_files: int | None = None
    exported_path: str | None = None
    imported_path: str | None = None
    error: str | None = None


@dataclass
class CsvExportStepResult(BaseStepResult):
    """CSV export step result."""

    output_file: str | None = None
    kpi_count: int | None = None
    error: str | None = None


@dataclass
class PostprocessStatus:
    """Complete postprocess status for YAML generation and parsing."""

    final_status: FinalPostprocessStatus
    success: bool | str  # Can be bool or "warning"
    base_directory: str
    test_phase: PostprocessTestPhaseInfo
    steps: list[dict[str, Any]] = field(default_factory=list)
    extra_mlflow_parameters: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_orchestration_result(cls, result: dict[str, Any]) -> PostprocessStatus:
        """Create PostprocessStatus from orchestration result dict."""

        # Parse test phase
        test_phase_data = result.get("test_phase", {})
        test_phase = PostprocessTestPhaseInfo(
            phase=PostprocessTestPhase(test_phase_data.get("phase", "NOT_AVAILABLE")),
            message=test_phase_data.get("message"),
        )

        return cls(
            final_status=FinalPostprocessStatus(result["final_status"]),
            success=result["success"],
            base_directory=result["base_directory"],
            test_phase=test_phase,
            steps=result.get("steps", []),
            extra_mlflow_parameters=result.get("extra_mlflow_parameters") or {},
        )

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary for YAML serialization."""
        result = {
            "final_status": self.final_status.value,
            "success": self.success,
            "base_directory": self.base_directory,
            "test_phase": {
                "phase": self.test_phase.phase.value,
                "message": self.test_phase.message,
            },
            "steps": self.steps,
        }
        if self.extra_mlflow_parameters:
            result["extra_mlflow_parameters"] = self.extra_mlflow_parameters
        return result

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PostprocessStatus:
        """Parse from dictionary (loaded from YAML)."""

        # Parse test phase
        test_phase_data = data.get("test_phase", {})
        test_phase = PostprocessTestPhaseInfo(
            phase=PostprocessTestPhase(test_phase_data.get("phase", "NOT_AVAILABLE")),
            message=test_phase_data.get("message"),
        )

        return cls(
            final_status=FinalPostprocessStatus(data["final_status"]),
            success=data["success"],
            base_directory=data["base_directory"],
            test_phase=test_phase,
            steps=data.get("steps", []),
            extra_mlflow_parameters=data.get("extra_mlflow_parameters") or {},
        )

    def get_step_result(self, step_name: str) -> dict[str, Any] | None:
        """Get result for a specific step."""
        for step in self.steps:
            if step_name in step:
                return step[step_name]
        return None

    def has_regressions(self) -> bool:
        """Check if any step detected regressions."""
        analyse_step = self.get_step_result("analyse_kpis")
        if analyse_step:
            return analyse_step.get("regressions_detected", False)
        return False

    def is_success(self) -> bool:
        """Check if the overall postprocess was successful."""
        return self.final_status == FinalPostprocessStatus.SUCCESS

    def is_failure(self) -> bool:
        """Check if the postprocess failed."""
        return not self.is_success() and self.success is not True

    def has_failed_steps(self) -> bool:
        """Check whether any post-processing step failed."""
        return any_step_status(self.steps, "failed")

    def is_test_failure(self) -> bool:
        """Check whether the test phase failed (as opposed to the post-processing)."""
        return test_failed_from_phase(self.test_phase.phase, self.final_status)

    def is_postprocess_failure(self) -> bool:
        """Check whether the post-processing itself failed, independently of the test phase."""
        return self.classify().outcome == PostprocessOutcome.POSTPROCESS_FAILURE

    def classify(self) -> PostprocessClassification:
        """Classify post-processing health independently of the test-phase outcome."""
        return classify_postprocess_outcome(self.to_dict())

    def get_failure_reason(self) -> str | None:
        """Get human-readable failure reason."""
        if self.is_success():
            return None

        match self.final_status:
            case FinalPostprocessStatus.TEST_FAILED:
                return f"Test phase failed: {self.test_phase.message}"
            case FinalPostprocessStatus.PARSE_VISUALIZE_FAILED:
                details = self._get_failed_step_details("parse", "visualize")
                if details:
                    return f"Parse or visualize step failed: {details}"
                return "Parse or visualize step failed"
            case FinalPostprocessStatus.KPI_PIPELINE_FAILED:
                details = self._get_failed_step_details(
                    "artifacts_to_kpis",
                    "artifacts_to_ai_data",
                    "s3_import",
                    "s3_export",
                    "analyse_kpis",
                    "trace_reports",
                )
                if details:
                    return f"KPI pipeline failed: {details}"
                return "KPI pipeline failed"
            case FinalPostprocessStatus.PERFORMANCE_REGRESSION:
                return "Performance regression detected"
            case FinalPostprocessStatus.PERFORMANCE_INCREASE:
                return "Performance improvement detected"
            case _:
                return f"Unknown failure: {self.final_status}"

    def _get_failed_step_details(self, *step_names: str) -> str | None:
        """Extract error details from failed steps."""
        failed_details = []
        for name in step_names:
            step = self.get_step_result(name)
            if step and step.get("status") == "failed":
                detail = step.get("error") or step.get("detail") or step.get("reason")
                if detail:
                    failed_details.append(f"{name}: {detail}")
                else:
                    failed_details.append(name)
        return "; ".join(failed_details) if failed_details else None


# Helper functions for creating status objects


def create_postprocess_status(
    final_status: FinalPostprocessStatus,
    success: bool | str,
    base_directory: str,
    test_phase: PostprocessTestPhaseInfo,
    steps: list[dict[str, Any]] | None = None,
) -> PostprocessStatus:
    """Create a PostprocessStatus object."""
    return PostprocessStatus(
        final_status=final_status,
        success=success,
        base_directory=base_directory,
        test_phase=test_phase,
        steps=steps or [],
    )


def create_test_phase_info(
    phase: PostprocessTestPhase,
    message: str | None = None,
) -> PostprocessTestPhaseInfo:
    """Create a PostprocessTestPhaseInfo object."""
    return PostprocessTestPhaseInfo(phase=phase, message=message)


# YAML I/O functions


def save_postprocess_status_yaml(status: PostprocessStatus, file_path: Path) -> None:
    """Save PostprocessStatus to YAML file."""
    import yaml

    file_path.parent.mkdir(parents=True, exist_ok=True)
    with open(file_path, "w", encoding="utf-8") as f:
        yaml.dump(status.to_dict(), f, default_flow_style=False, sort_keys=True)


def load_postprocess_status_yaml(file_path: Path) -> PostprocessStatus:
    """Load PostprocessStatus from YAML file."""
    import yaml

    with open(file_path, encoding="utf-8") as f:
        data = yaml.safe_load(f)

    return PostprocessStatus.from_dict(data)
