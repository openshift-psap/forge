"""Tests for the guidellm test status report (red-flag indicators)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from projects.caliper.engine.model import BaseTestNode, UnifiedResultRecord
from projects.caliper.postprocess.prometheus.status import STATUS_OK, STATUS_RED
from projects.guidellm.postprocess.guidellm.plotting.test_status import (
    build_guidellm_status_sections,
    extract_rate_windows,
    generate_test_status_report,
)

try:
    import plotly  # noqa: F401

    _has_plotly = True
except ModuleNotFoundError:
    _has_plotly = False

needs_plotly = pytest.mark.skipif(not _has_plotly, reason="plotly not installed")


def _record(
    concurrency: list[int],
    successful: list[int],
    errored: list[int],
    error_breakdown: list[dict] | None = None,
    **extra_curves,
) -> UnifiedResultRecord:
    return UnifiedResultRecord(
        test_base_path="/test",
        distinguishing_labels={"facet": "default"},
        metrics={
            "performance_curves": {
                "intended_concurrency": concurrency,
                "successful_requests": successful,
                "errored_requests": errored,
                **extra_curves,
            },
            "error_breakdown": error_breakdown or [{} for _ in concurrency],
        },
        run_identity={"guidellm": True},
        parse_notes=[],
    )


def test_clean_run_all_ok():
    record = _record([64, 128], [2128, 4268], [0, 0])
    sections = build_guidellm_status_sections([record])

    assert len(sections) == 1
    error_rates = [i for i in sections[0].indicators if i.id == "error_rate"]
    assert len(error_rates) == 2
    assert all(i.status == STATUS_OK for i in error_rates)
    assert error_rates[0].scope == "rate 64"


def test_failing_rate_is_red():
    # ~95% errors at rate 256 — the maas_praxis rate4x256 failure shape
    record = _record(
        [64, 256],
        [2136, 384],
        [0, 8164],
        error_breakdown=[
            {},
            {"HTTPStatusError('500 Internal Server Error')": 8164},
        ],
    )
    sections = build_guidellm_status_sections([record])

    by_scope = {i.scope: i for i in sections[0].indicators if i.id == "error_rate"}
    assert by_scope["rate 64"].status == STATUS_OK
    assert by_scope["rate 256"].status == STATUS_RED
    assert abs(by_scope["rate 256"].value - 8164 / 8548) < 1e-9
    assert "8164 errored / 384 successful" in by_scope["rate 256"].detail

    # dominant error category inherits the worst error-rate status
    categories = [i for i in sections[0].indicators if i.id == "error_category"]
    assert len(categories) == 1
    assert categories[0].status == STATUS_RED
    assert categories[0].value == 8164


def test_latency_peaks_informational_by_default():
    record = _record(
        [64],
        [100],
        [0],
        ttft_p95=[12.5],
        tpot_p95=[0.9],
        output_tok_per_sec=[2500.0],
    )
    sections = build_guidellm_status_sections([record])
    by_id = {i.id: i for i in sections[0].indicators}

    assert by_id["ttft_p95_peak"].value == 12.5
    assert by_id["ttft_p95_peak"].status == STATUS_OK  # no threshold configured
    assert "informational" in by_id["ttft_p95_peak"].threshold
    assert by_id["tpot_p95_peak"].value == 0.9
    assert by_id["output_throughput_peak"].value == 2500.0


def test_threshold_override_changes_verdict():
    record = _record([64], [100], [5])
    sections = build_guidellm_status_sections([record], thresholds={"error_rate_red": 0.01})
    indicator = sections[0].indicators[0]
    assert indicator.status == STATUS_RED  # 5% > 1%


def test_no_requests_is_skipped():
    record = _record([64], [0], [0])
    sections = build_guidellm_status_sections([record])
    assert [i for i in sections[0].indicators if i.id == "error_rate"] == []


def _write_benchmark(directory: Path, name: str, streams: int, start: float, end: float) -> Path:
    path = directory / name
    payload = {
        "benchmarks": [
            {
                "config": {"strategy": {"type_": "concurrent", "streams": streams}},
                "start_time": start,
                "end_time": end,
            }
        ]
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_extract_rate_windows_merges_replicas(tmp_path):
    _write_benchmark(tmp_path, "benchmarks-rate-64-0.json", 64, 100.0, 200.0)
    _write_benchmark(tmp_path, "benchmarks-rate-64-1.json", 64, 150.0, 260.0)
    _write_benchmark(tmp_path, "benchmarks-rate-256-0.json", 256, 300.0, 400.0)
    node = BaseTestNode(
        directory=tmp_path,
        test_labels={},
        artifact_paths=sorted(tmp_path.glob("benchmarks-*.json")),
    )

    windows = extract_rate_windows(node)
    assert [w.label for w in windows] == ["rate 256", "rate 64"]

    by_label = {w.label: w for w in windows}
    # replicas merged: min start, max end
    assert by_label["rate 64"].start == datetime.fromtimestamp(100.0, tz=UTC)
    assert by_label["rate 64"].end == datetime.fromtimestamp(260.0, tz=UTC)
    assert by_label["rate 256"].start == datetime.fromtimestamp(300.0, tz=UTC)


def test_extract_rate_windows_tolerates_garbage(tmp_path):
    bad = tmp_path / "benchmarks-corrupt.json"
    bad.write_text("{not json", encoding="utf-8")
    node = BaseTestNode(directory=tmp_path, test_labels={}, artifact_paths=[bad])
    assert extract_rate_windows(node) == []


@needs_plotly
def test_generate_test_status_report_returns_path(tmp_path):
    record = _record([64], [2136], [0])
    path = generate_test_status_report([record], tmp_path, report_number=0)

    assert path is not None
    report_path = Path(path)
    assert report_path.name == "000__test_status_report.html"
    html = report_path.read_text()
    assert "status-ok" in html
    assert "rate 64" in html


def test_generate_test_status_report_no_guidellm_records(tmp_path):
    assert generate_test_status_report([], tmp_path) is None

    foreign = UnifiedResultRecord(
        test_base_path="/test",
        distinguishing_labels={},
        metrics={"no_benchmarks_found": True},
        run_identity={},
        parse_notes=[],
    )
    assert generate_test_status_report([foreign], tmp_path) is None
