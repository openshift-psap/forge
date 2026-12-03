"""
Test integration between typed postprocess status models and notification formatting.
"""

import sys
import time
from pathlib import Path

# Add the project root to sys.path to import modules directly
sys.path.insert(0, str(Path(__file__).parent.parent.parent.parent))

# Import notification function directly
import importlib.util

from projects.caliper.public.postprocess_models import PostprocessStatus, PostprocessTestPhaseInfo
from projects.core.library.postprocess_outcome import FinalPostprocessStatus, PostprocessTestPhase

notification_spec = importlib.util.spec_from_file_location(
    "notification", Path(__file__).parent.parent / "orchestration" / "notification.py"
)
notification_module = importlib.util.module_from_spec(notification_spec)
notification_spec.loader.exec_module(notification_module)

format_postprocess_status_notification = notification_module.format_postprocess_status_notification


def test_notification_formatting_success():
    """Test notification formatting for successful postprocess."""
    status = PostprocessStatus(
        final_status=FinalPostprocessStatus.SUCCESS,
        success=True,
        base_directory="/test/artifacts",
        test_phase=PostprocessTestPhaseInfo(phase=PostprocessTestPhase.SUCCESS),
        steps=[
            {
                "parse": {
                    "status": "success",
                    "completed_at": time.time(),
                    "record_count": 42,
                    "log_file": "logs/001_parse.log",
                }
            },
            {
                "visualize": {
                    "status": "success",
                    "completed_at": time.time(),
                    "output_dir": "plots/",
                    "output_files": [
                        {
                            "source": "guidellm",
                            "scope": "global",
                            "title": "Performance Analysis",
                            "path": "global/guidellm/000__performance_analysis.html",
                        },
                        {
                            "source": "guidellm",
                            "scope": "global",
                            "title": "Request Status",
                            "path": "global/guidellm/001__request_status.html",
                        },
                    ],
                    "log_file": "logs/002_visualize.log",
                }
            },
        ],
    )

    # Mock file link function
    def mock_get_file_link(file_path, text: str = None):
        # Handle both Path objects and strings
        if hasattr(file_path, "name"):
            filename = file_path.name
            path_str = str(file_path)
        else:
            path_str = str(file_path)
            filename = path_str.split("/")[-1]

        # Strip base directory from path to get relative path
        if "/test/artifacts/" in path_str:
            relative_path = path_str.split("/test/artifacts/")[-1]
        else:
            # For paths that don't contain the base directory, keep the full relative path
            relative_path = path_str

        display_text = text if text else filename
        return f"[{display_text}](https://example.com/artifacts/{relative_path})"

    notification_text = format_postprocess_status_notification(status, mock_get_file_link)
    print(f"Generated notification text:\n{notification_text}\n")

    # Verify overall structure
    assert "✅ **Post-processing Status**" in notification_text
    assert (
        "- ✅ [**parse**](https://example.com/artifacts/logs/001_parse.log): `success`"
        in notification_text
    )
    assert (
        "- ✅ [**visualize**](https://example.com/artifacts/logs/002_visualize.log): `success`"
        in notification_text
    )

    # Verify structured report links are included (grouped by scope/source)
    assert "**Global**" in notification_text
    assert "**Guidellm**:" in notification_text
    assert "📄 [Performance Analysis]" in notification_text
    assert "📄 [Request Status]" in notification_text

    print("✅ Success notification formatting test passed")


def test_notification_lists_trace_reports():
    status = PostprocessStatus(
        final_status=FinalPostprocessStatus.SUCCESS,
        success=True,
        base_directory="/test/artifacts",
        test_phase=PostprocessTestPhaseInfo(phase=PostprocessTestPhase.SUCCESS),
        steps=[
            {
                "trace_reports": {
                    "status": "success",
                    "completed_at": time.time(),
                    "output_dir": "reports",
                    "output_files": [
                        {
                            "source": "tracing",
                            "scope": "000__workload",
                            "title": "Trace distribution",
                            "path": "000__workload/tracing/trace_distribution_report.html",
                        }
                    ],
                }
            },
        ],
    )

    def get_file_link(file_path, text: str = None):
        return f"[{text}](https://example.com/{file_path})"

    text = format_postprocess_status_notification(status, get_file_link)

    assert "- ✅ **trace_reports**: `success`" in text
    assert "**Test `000__workload`**" in text
    assert "**Tracing**:" in text
    assert "📄 [Trace distribution](" in text
    assert "reports/000__workload/tracing/trace_distribution_report.html)" in text


def test_notification_formatting_regression():
    """Test notification formatting for regression detection."""
    status = PostprocessStatus(
        final_status=FinalPostprocessStatus.PERFORMANCE_REGRESSION,
        success=False,
        base_directory="/test/artifacts",
        test_phase=PostprocessTestPhaseInfo(phase=PostprocessTestPhase.SUCCESS),
        steps=[
            {
                "parse": {
                    "status": "success",
                    "completed_at": time.time(),
                    "record_count": 100,
                }
            },
            {
                "analyse_kpis": {
                    "status": "regression_detected",
                    "completed_at": time.time(),
                    "output_file": "analysis.yaml",
                    "regression_count": 3,
                    "total_kpis": 10,
                    "baseline_files_count": 5,
                    "regressions_detected": True,
                }
            },
        ],
    )

    def mock_get_file_link(file_path, text: str = None):
        # Handle both Path objects and strings
        if hasattr(file_path, "name"):
            filename = file_path.name
            path_str = str(file_path)
        else:
            path_str = str(file_path)
            filename = path_str.split("/")[-1]

        # Strip base directory from path to get relative path
        if "/test/artifacts/" in path_str:
            relative_path = path_str.split("/test/artifacts/")[-1]
        else:
            # For paths that don't contain the base directory, keep the full relative path
            relative_path = path_str

        display_text = text if text else filename
        return f"[{display_text}](https://example.com/artifacts/{relative_path})"

    notification_text = format_postprocess_status_notification(status, mock_get_file_link)

    # Verify overall failure status
    assert "❌ **Post-processing Status**" in notification_text

    # Verify parse success
    assert "- ✅ **parse**: `success`" in notification_text

    # Verify regression detection
    assert "- 🚨 **analyse_kpis**: `regression_detected`" in notification_text

    # Verify analysis output file link
    assert "📊 [analysis.yaml](https://example.com/artifacts/analysis.yaml)" in notification_text

    # Verify baseline files count
    assert "📈 Baseline files analyzed: `5`" in notification_text

    print("✅ Regression notification formatting test passed")


def test_notification_formatting_failure():
    """Test notification formatting for failed steps."""
    status = PostprocessStatus(
        final_status=FinalPostprocessStatus.PARSE_VISUALIZE_FAILED,
        success=False,
        base_directory="/test/artifacts",
        test_phase=PostprocessTestPhaseInfo(
            phase=PostprocessTestPhase.FAILED, message="Test execution failed"
        ),
        steps=[
            {
                "parse": {
                    "status": "failed",
                    "completed_at": time.time(),
                    "error": "Invalid JSON format in input file",
                    "reason": "Parsing failed due to malformed data",
                }
            }
        ],
    )

    notification_text = format_postprocess_status_notification(status)

    # Verify overall failure status
    assert "❌ **Post-processing Status**" in notification_text

    # Verify failed step
    assert "- ❌ **parse**: `failed`" in notification_text
    assert "* `Parsing failed due to malformed data`" in notification_text

    print("✅ Failure notification formatting test passed")


def test_notification_without_file_links():
    """Test notification formatting without file link callback."""
    status = PostprocessStatus(
        final_status=FinalPostprocessStatus.SUCCESS,
        success=True,
        base_directory="/test/artifacts",
        test_phase=PostprocessTestPhaseInfo(phase=PostprocessTestPhase.SUCCESS),
        steps=[
            {
                "parse": {
                    "status": "success",
                    "completed_at": time.time(),
                    "log_file": "logs/parse.log",
                }
            }
        ],
    )

    notification_text = format_postprocess_status_notification(status)

    # Verify basic formatting without links
    assert "✅ **Post-processing Status**" in notification_text
    assert "- ✅ **parse**: `success`" in notification_text
    # Should not contain any links
    assert "https://" not in notification_text

    print("✅ No file links notification formatting test passed")


def test_notification_test_failed_postprocess_clean():
    """Test notification formatting: test failed but all post-processing steps succeeded."""
    status = PostprocessStatus(
        final_status=FinalPostprocessStatus.TEST_FAILED,
        success=False,
        base_directory="/test/artifacts",
        test_phase=PostprocessTestPhaseInfo(
            phase=PostprocessTestPhase.FAILED, message="Test execution failed"
        ),
        steps=[
            {
                "parse": {
                    "status": "success",
                    "completed_at": time.time(),
                    "record_count": 42,
                }
            },
            {
                "visualize": {
                    "status": "success",
                    "completed_at": time.time(),
                    "output_dir": "plots/",
                }
            },
        ],
    )

    notification_text = format_postprocess_status_notification(status)

    # Post-processing succeeded — must not be reported as failed, but the test
    # failure downgrades the header to a warning and gets its own step line
    assert "⚠️ **Post-processing Status**" in notification_text
    assert "❌ **Post-processing Status**" not in notification_text
    # The test failure is called out explicitly, before the post-processing steps
    assert "- ⚠️ **test**: `failed`" in notification_text
    assert "* `Test execution failed`" in notification_text
    assert notification_text.index("- ⚠️ **test**") < notification_text.index("- ✅ **parse**")
    assert "- ✅ **parse**: `success`" in notification_text
    assert "- ✅ **visualize**: `success`" in notification_text

    print("✅ Test-failed/clean-postprocess notification formatting test passed")


def test_notification_test_failed_masks_step_failure():
    """Test notification formatting: test failed AND a post-processing step failed."""
    status = PostprocessStatus(
        final_status=FinalPostprocessStatus.TEST_FAILED,
        success=False,
        base_directory="/test/artifacts",
        test_phase=PostprocessTestPhaseInfo(
            phase=PostprocessTestPhase.FAILED, message="Test execution failed"
        ),
        steps=[
            {
                "parse": {
                    "status": "failed",
                    "completed_at": time.time(),
                    "error": "Invalid JSON format in input file",
                }
            }
        ],
    )

    notification_text = format_postprocess_status_notification(status)

    # The step failure must be surfaced even though final_status masks it
    assert "❌ **Post-processing Status**" in notification_text
    assert "- ⚠️ **test**: `failed`" in notification_text
    assert "- ❌ **parse**: `failed`" in notification_text

    print("✅ Masked step failure notification formatting test passed")


def test_notification_warning():
    """Test notification formatting: warnings-only post-processing."""
    status = PostprocessStatus(
        final_status=FinalPostprocessStatus.KPI_PIPELINE_FAILED,
        success="warning",
        base_directory="/test/artifacts",
        test_phase=PostprocessTestPhaseInfo(phase=PostprocessTestPhase.SUCCESS),
        steps=[
            {
                "parse": {
                    "status": "success",
                    "completed_at": time.time(),
                    "record_count": 42,
                }
            },
            {
                "artifacts_to_kpis": {
                    "status": "warning",
                    "completed_at": time.time(),
                    "reason": "some KPIs could not be computed",
                }
            },
        ],
    )

    notification_text = format_postprocess_status_notification(status)

    assert "⚠️ **Post-processing Status**" in notification_text
    assert "- ⚠️ **artifacts_to_kpis**: `warning`" in notification_text

    print("✅ Warning notification formatting test passed")


def test_notification_performance_increase():
    """Test notification formatting: performance improvement is not a failure."""
    status = PostprocessStatus(
        final_status=FinalPostprocessStatus.PERFORMANCE_INCREASE,
        success=False,
        base_directory="/test/artifacts",
        test_phase=PostprocessTestPhaseInfo(phase=PostprocessTestPhase.SUCCESS),
        steps=[
            {
                "parse": {
                    "status": "success",
                    "completed_at": time.time(),
                    "record_count": 42,
                }
            }
        ],
    )

    notification_text = format_postprocess_status_notification(status)

    assert "⚠️ **Post-processing Status**" in notification_text
    assert "❌ **Post-processing Status**" not in notification_text

    print("✅ Performance increase notification formatting test passed")


if __name__ == "__main__":
    # Run tests
    test_notification_formatting_success()
    test_notification_formatting_regression()
    test_notification_formatting_failure()
    test_notification_without_file_links()
    test_notification_test_failed_postprocess_clean()
    test_notification_test_failed_masks_step_failure()
    test_notification_warning()
    test_notification_performance_increase()
    print("✅ All notification integration tests passed!")
