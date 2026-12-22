"""Shared Caliper trace report tests.

Covers the plan's Caliper reporting row: a report is generated from retained,
sanitized artifacts (no collector, no benchmark), distinguishes span duration
from producer-supplied numeric attributes, and never fails native ingestion.

The report is pure and artifact-only, so these tests use a synthetic bundle
rather than a running server.
"""

from __future__ import annotations

import gzip
import json
from pathlib import Path

import pytest
import yaml

from projects.caliper.engine.tracing.bundle import (
    ARCHIVE_FILENAME,
    SUMMARY_FILENAME,
    discover_bundles,
    sha256_of_file,
)
from projects.caliper.postprocess.helpers import tracing_report


def _span(trace_id, span_id, name, *, service, status_code=0, attrs=None, parent=""):
    return {
        "traceId": trace_id,
        "spanId": span_id,
        "parentSpanId": parent,
        "name": name,
        "startTimeUnixNano": "1700000000000000000",
        "endTimeUnixNano": "1700000000500000000",
        "status": {"code": status_code},
        "attributes": attrs or [],
    }


def _record(trace_id, service, spans):
    return {
        "resourceSpans": [
            {
                "resource": {
                    "attributes": [{"key": "service.name", "value": {"stringValue": service}}]
                },
                "scopeSpans": [{"scope": {"name": "vllm"}, "spans": spans}],
            }
        ]
    }


def _write_bundle(root: Path) -> Path:
    test_dir = root / "000__workload"
    test_dir.mkdir(parents=True)
    (test_dir / "__caliper_test_metadata__.yaml").write_text(
        yaml.safe_dump({"version": "1", "labels": {"workload": "w"}}), encoding="utf-8"
    )
    bundle_dir = test_dir / "traces"
    bundle_dir.mkdir()
    archive = bundle_dir / ARCHIVE_FILENAME
    with gzip.open(archive, "wt", encoding="utf-8") as handle:
        handle.write(
            json.dumps(
                _record(
                    "a" * 32,
                    "forge-svc",
                    [
                        _span(
                            "a" * 32,
                            "0" * 16,
                            "POST /v1/completions",
                            service="forge-svc",
                            attrs=[
                                {
                                    "key": "gen_ai.usage.output_tokens",
                                    "value": {"intValue": "42"},
                                },
                            ],
                        ),
                        _span(
                            "a" * 32,
                            "1" * 16,
                            "generate",
                            service="forge-svc",
                            parent="0" * 16,
                            status_code=2,
                        ),
                    ],
                )
            )
            + "\n"
        )
    summary = {
        "schema_version": 1,
        "identity": {"schema_version": 1, "test_id": "000__workload"},
        "config": {"mode": "standard", "sample_ratio": 1.0, "sanitization_policy_version": 1},
        "time": {},
        "data": {
            "archive_relative_path": ARCHIVE_FILENAME,
            "checksum": {"algorithm": "sha256", "value": sha256_of_file(archive)},
            "byte_count": archive.stat().st_size,
            "trace_count": 1,
            "span_count": 2,
            "observed_services": ["forge-svc"],
        },
        "quality": {"rootless_traces": 0},
        "status": {"state": "collected", "reason": ""},
    }
    (bundle_dir / SUMMARY_FILENAME).write_text(json.dumps(summary), encoding="utf-8")
    return test_dir


def test_build_report_summarizes_operations_and_quality(tmp_path: Path):
    _write_bundle(tmp_path)
    bundle = discover_bundles(tmp_path)[0]
    report = tracing_report.build_report(bundle)

    assert report["test_id"] == "000__workload"
    assert report["totals"]["span_count"] == 2
    assert report["totals"]["error_spans"] == 1
    assert report["config"]["mode"] == "standard"

    ops = {(o["service"], o["operation"]) for o in report["operations"]}
    assert ("forge-svc", "generate") in ops
    gen = next(o for o in report["operations"] if o["operation"] == "generate")
    assert gen["error_count"] == 1
    assert gen["duration_ms"]["unit"] == "ms"

    # Producer-supplied numeric attributes are reported separately with provenance.
    names = {a["name"] for a in report["numeric_attributes"]}
    assert "gen_ai.usage.output_tokens" in names
    assert all(a["provenance"] == "producer-attribute" for a in report["numeric_attributes"])


def test_write_report_creates_json_and_html(tmp_path: Path):
    _write_bundle(tmp_path)
    bundle = discover_bundles(tmp_path)[0]
    out = tmp_path / "000__workload" / "reports"
    paths = tracing_report.write_report(bundle, out)

    assert paths["json"].is_file()
    assert paths["html"].is_file()
    html_text = paths["html"].read_text(encoding="utf-8")
    assert "Trace distribution report" in html_text
    # Reviewed span names appear in the table.
    assert "generate" in html_text


def _postprocessing_dir(tmp_path: Path, monkeypatch) -> Path:
    """The postprocessing directory, which is ARTIFACT_DIR while postprocessing runs."""
    from projects.core.library import env

    postprocessing_dir = tmp_path / "05__postprocessing"
    postprocessing_dir.mkdir()
    monkeypatch.setattr(env, "ARTIFACT_DIR", postprocessing_dir)
    return postprocessing_dir


def test_orchestrator_scans_artifact_tree_not_output_dir(tmp_path: Path, monkeypatch):
    """Postprocess runs in NNN__postprocessing; bundles live in the artifact tree.

    A report must be generated from ``artifacts_dir`` even when the current
    output directory is somewhere else entirely.
    """
    from projects.caliper.orchestration.postprocess import CaliperPostprocessOrchestrator

    artifacts_dir = tmp_path / "artifacts"
    _write_bundle(artifacts_dir)
    postprocessing_dir = _postprocessing_dir(tmp_path, monkeypatch)

    orchestrator = CaliperPostprocessOrchestrator(
        {}, artifacts_dir=artifacts_dir, output_dir=postprocessing_dir
    )
    orchestrator._generate_trace_reports()

    report_dir = postprocessing_dir / "reports" / "000__workload" / "tracing"
    assert (report_dir / tracing_report.REPORT_HTML_FILENAME).is_file()
    assert (report_dir / tracing_report.REPORT_JSON_FILENAME).is_file()


def test_reports_are_written_to_postprocessing_and_recorded(tmp_path: Path, monkeypatch):
    """Reports land in the postprocessing directory, never in the test node.

    The step lists them like visualize reports, so the reports index and the
    notification link them.
    """
    from projects.caliper.orchestration.postprocess import CaliperPostprocessOrchestrator

    artifacts_dir = tmp_path / "artifacts"
    _write_bundle(artifacts_dir)
    test_dir_before = sorted(p.relative_to(artifacts_dir) for p in artifacts_dir.rglob("*"))
    postprocessing_dir = _postprocessing_dir(tmp_path, monkeypatch)

    orchestrator = CaliperPostprocessOrchestrator(
        {}, artifacts_dir=artifacts_dir, output_dir=postprocessing_dir
    )
    orchestrator._generate_trace_reports()

    assert sorted(p.relative_to(artifacts_dir) for p in artifacts_dir.rglob("*")) == (
        test_dir_before
    )
    step = orchestrator.steps[-1]["trace_reports"]
    assert step["status"] == "success"
    assert step["generated_files"] == 1
    assert step["output_files"] == [
        {
            "path": f"000__workload/tracing/{tracing_report.REPORT_HTML_FILENAME}",
            "title": "Trace distribution",
            "scope": "000__workload",
            "source": "tracing",
        }
    ]
    assert step["output_dir"] == "reports"
    assert (postprocessing_dir / "reports" / step["output_files"][0]["path"]).is_file()


def test_no_bundle_records_no_trace_report_step(tmp_path: Path):
    from projects.caliper.orchestration.postprocess import CaliperPostprocessOrchestrator

    orchestrator = CaliperPostprocessOrchestrator(
        {}, artifacts_dir=tmp_path / "artifacts", output_dir=tmp_path / "post"
    )
    orchestrator._run_trace_reports_step()

    assert orchestrator.steps == []
    assert orchestrator.trace_reports_failed is None


def test_report_failure_notifies_and_fails_postprocessing(tmp_path, monkeypatch):
    from unittest.mock import Mock

    from projects.caliper.orchestration.postprocess import CaliperPostprocessOrchestrator
    from projects.caliper.orchestration.postprocess_outcome import FINAL_KPI_PIPELINE_FAILED
    from projects.core.library import ci

    postprocessing_dir = _postprocessing_dir(tmp_path, monkeypatch)
    obj = CaliperPostprocessOrchestrator({}, artifacts_dir=tmp_path, output_dir=postprocessing_dir)
    monkeypatch.setattr(
        obj, "_generate_trace_reports", Mock(side_effect=ValueError("private payload"))
    )
    notify = Mock()
    monkeypatch.setattr(ci, "add_notification_file", notify)

    obj._run_trace_reports_step()

    assert obj.trace_reports_failed is True
    assert obj.steps[-1]["trace_reports"]["status"] == "failed"
    notify.assert_called_once()
    assert "private payload" not in str(notify.call_args)
    final_status = obj._compute_final_status()
    assert final_status == FINAL_KPI_PIPELINE_FAILED
    assert obj._build_result(final_status, {})["success"] is False


@pytest.mark.parametrize(
    ("parse_failed", "final_status"),
    [(False, "success"), (True, "parse_visualize_failed")],
    ids=["parse-ok", "parse-failed"],
)
def test_workflow_runs_trace_reports_before_the_status_reports(
    tmp_path: Path, monkeypatch, parse_failed: bool, final_status: str
):
    """The trace reports are a workflow step, independent of the parse output.

    They run before the final status is computed, so the reports index and
    the status page list them, also when parse failed.
    """
    from projects.caliper.orchestration.postprocess import CaliperPostprocessOrchestrator

    artifacts_dir = tmp_path / "artifacts"
    _write_bundle(artifacts_dir)
    postprocessing_dir = _postprocessing_dir(tmp_path, monkeypatch)
    orchestrator = CaliperPostprocessOrchestrator(
        {"parse": {"enabled": True}}, artifacts_dir=artifacts_dir, output_dir=postprocessing_dir
    )

    def fake_parse():
        orchestrator.parse_failed = parse_failed

    status_report_steps = []
    monkeypatch.setattr(orchestrator, "_setup_paths", lambda: None)
    monkeypatch.setattr(orchestrator, "_run_parse_step", fake_parse)
    monkeypatch.setattr(orchestrator, "_run_visualize_step", lambda: None)
    monkeypatch.setattr(orchestrator, "_run_kpi_and_ai_data_steps", lambda: None)
    monkeypatch.setattr(
        orchestrator,
        "_generate_reports",
        lambda result: status_report_steps.extend(result["steps"]),
    )
    monkeypatch.setattr(orchestrator, "_save_postprocess_status_yaml", lambda _result: None)

    result = orchestrator._execute_orchestration()

    assert result["final_status"] == final_status
    assert [next(iter(step)) for step in status_report_steps] == ["trace_reports"]
    assert status_report_steps[0]["trace_reports"]["status"] == "success"
    assert orchestrator.trace_reports_failed is False
