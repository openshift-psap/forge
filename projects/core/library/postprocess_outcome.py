"""Shared outcome contract for ``postprocess_status.yaml``.

``projects/caliper`` writes the status files; ``projects/core/library`` reads
and classifies them for notifications and reports. This module holds the
vocabulary shared by both sides, so it must stay importable by
``projects/core/library`` without depending on ``projects/caliper``
(AGENTS.md layering) — it imports nothing outside the standard library.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any


class FinalPostprocessStatus(StrEnum):
    """Final postprocess status levels."""

    SUCCESS = "success"
    TEST_FAILED = "test_failed"
    PARSE_VISUALIZE_FAILED = "parse_visualize_failed"
    KPI_PIPELINE_FAILED = "kpi_pipeline_failed"
    PERFORMANCE_REGRESSION = "performance_regression"
    PERFORMANCE_INCREASE = "performance_increase"


class PostprocessTestPhase(StrEnum):
    """Test phase outcomes."""

    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    NOT_AVAILABLE = "NOT_AVAILABLE"


class PostprocessOutcome(StrEnum):
    """Post-processing health, independent of the test-phase outcome."""

    SUCCESS = "success"
    WARNING = "warning"
    POSTPROCESS_FAILURE = "postprocess_failure"
    PERFORMANCE_REGRESSION = "performance_regression"
    PERFORMANCE_INCREASE = "performance_increase"


@dataclass(frozen=True)
class PostprocessClassification:
    """Post-processing health classification, separated from the test-phase outcome."""

    outcome: PostprocessOutcome
    test_failed: bool


def any_step_status(steps: Any, status: str) -> bool:
    """Check whether any post-processing step has the given status.

    Handles both the current ``steps`` format (list of ``{step_name: step_data}``)
    and the legacy dict format.
    """
    if isinstance(steps, Mapping):
        return any(
            step_data.get("status") == status
            for step_data in steps.values()
            if isinstance(step_data, Mapping)
        )
    if isinstance(steps, list):
        return any(
            step_data.get("status") == status
            for step in steps
            if isinstance(step, Mapping)
            for step_data in step.values()
            if isinstance(step_data, Mapping)
        )
    return False


def test_failed_from_phase(phase: str | None, final_status: str | None) -> bool:
    """Derive the test-phase failure flag.

    An explicit SUCCESS/FAILED phase is authoritative; a missing or
    NOT_AVAILABLE phase falls back to ``final_status``.
    """
    if phase in (PostprocessTestPhase.SUCCESS, PostprocessTestPhase.FAILED):
        return phase == PostprocessTestPhase.FAILED
    return final_status == FinalPostprocessStatus.TEST_FAILED


def classify_postprocess_outcome(status_data: Mapping[str, Any]) -> PostprocessClassification:
    """Classify post-processing health from a raw postprocess status dict.

    Answers "did the post-processing itself fail?" independently of the test-phase
    outcome. ``final_status`` gives ``test_failed`` top priority, so it masks real
    post-processing step failures — the steps are therefore inspected first.

    Tolerates missing keys so it can be used directly on ``yaml.safe_load`` results.

    Args:
        status_data: Raw postprocess status dict (or ``PostprocessStatus.to_dict()``).

    Returns:
        Classification with the post-processing outcome and whether the test phase failed.

    Raises:
        ValueError: If ``status_data`` is not a mapping.
    """
    if not isinstance(status_data, Mapping):
        raise ValueError(
            f"postprocess status data must be a mapping, got {type(status_data).__name__}"
        )

    final_status = status_data.get("final_status")
    success = status_data.get("success")

    test_phase = status_data.get("test_phase")
    phase = test_phase.get("phase") if isinstance(test_phase, Mapping) else None
    test_failed = test_failed_from_phase(phase, final_status)

    steps = status_data.get("steps", [])
    has_failed_steps = any_step_status(steps, "failed")
    has_warning_steps = any_step_status(steps, "warning")
    has_regression_step = any_step_status(steps, "regression_detected")

    # Step failures first: a "test_failed" label masks real post-processing failures.
    if has_failed_steps:
        return PostprocessClassification(PostprocessOutcome.POSTPROCESS_FAILURE, test_failed)

    # A regression-detected analysis step must not classify as SUCCESS, whatever
    # final_status says — the writer may suppress the performance_regression label.
    # PERFORMANCE_REGRESSION surfaces the regression without raising the CI FAILURE
    # flag; fail_on_regression gating stays decided by the writer.
    if has_regression_step:
        return PostprocessClassification(PostprocessOutcome.PERFORMANCE_REGRESSION, test_failed)

    # Warnings-only: the writer sets success="warning" only when no step actually failed.
    if success == "warning" or (test_failed and has_warning_steps):
        return PostprocessClassification(PostprocessOutcome.WARNING, test_failed)

    if final_status in (
        FinalPostprocessStatus.PARSE_VISUALIZE_FAILED,
        FinalPostprocessStatus.KPI_PIPELINE_FAILED,
    ):
        return PostprocessClassification(PostprocessOutcome.POSTPROCESS_FAILURE, test_failed)

    if final_status == FinalPostprocessStatus.PERFORMANCE_REGRESSION:
        return PostprocessClassification(PostprocessOutcome.PERFORMANCE_REGRESSION, test_failed)

    if final_status == FinalPostprocessStatus.PERFORMANCE_INCREASE:
        return PostprocessClassification(PostprocessOutcome.PERFORMANCE_INCREASE, test_failed)

    if (
        final_status in (FinalPostprocessStatus.SUCCESS, FinalPostprocessStatus.TEST_FAILED)
        or success is True
    ):
        return PostprocessClassification(PostprocessOutcome.SUCCESS, test_failed)

    # Unknown final_status with a falsy success field: conservatively a failure.
    return PostprocessClassification(PostprocessOutcome.POSTPROCESS_FAILURE, test_failed)


def postprocess_outcome_emoji(classification: PostprocessClassification) -> str:
    """Emoji for a post-processing classification.

    A regression is a red CI gate; an improvement or a warning is not a failure.
    A failed test phase does not make the post-processing fail, but downgrades
    the header from a success to a warning.
    """
    if classification.outcome in (
        PostprocessOutcome.POSTPROCESS_FAILURE,
        PostprocessOutcome.PERFORMANCE_REGRESSION,
    ):
        return "❌"
    if classification.outcome in (
        PostprocessOutcome.WARNING,
        PostprocessOutcome.PERFORMANCE_INCREASE,
    ):
        return "⚠️"
    if classification.test_failed:
        return "⚠️"
    return "✅"
