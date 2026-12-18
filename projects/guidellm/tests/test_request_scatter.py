"""Tests for request scatter report: token count extraction and token scatter plot."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from projects.caliper.engine.model import BaseTestNode
from projects.guidellm.postprocess.guidellm.dashboard import (
    _extract_dashboard_metrics,
    _merge_replica_performance_curves,
)
from projects.guidellm.postprocess.guidellm.plotting.request_scatter import (
    create_error_scatter_plot,
    create_token_scatter_plot,
)

try:
    import plotly  # noqa: F401

    _has_plotly = True
except ModuleNotFoundError:
    _has_plotly = False

needs_plotly = pytest.mark.skipif(not _has_plotly, reason="plotly not installed")

_BENCHMARK_WITH_TOKENS = {
    "config": {"strategy": {"type_": "concurrent", "streams": 4}},
    "scheduler_metrics": {
        "start_time": 100.0,
        "end_time": 200.0,
        "requests_made": {"successful": 2, "errored": 0},
    },
    "metrics": {},
    "requests": {
        "successful": [
            {
                "request_start_time": 101.0,
                "request_latency": 1.5,
                "prompt_tokens": 235,
                "output_tokens": 128,
            },
            {
                "request_start_time": 102.0,
                "request_latency": 2.5,
                "prompt_tokens": 300,
                "output_tokens": 64,
            },
        ],
        "errored": [],
    },
}


def _make_node(tmp_path: Path, benchmarks: list[dict]) -> BaseTestNode:
    bench_file = tmp_path / "benchmarks.json"
    payload = {"benchmarks": benchmarks, "config": {"spec": {}}}
    bench_file.write_text(json.dumps(payload), encoding="utf-8")
    return BaseTestNode(directory=tmp_path, test_labels={}, artifact_paths=[bench_file])


def test_request_scatter_tokens_extracted(tmp_path: Path) -> None:
    node = _make_node(tmp_path, [_BENCHMARK_WITH_TOKENS])
    extra, _curves = _extract_dashboard_metrics(node)

    scatter = extra["request_scatter"]
    assert len(scatter) == 1
    point = scatter[0]
    assert point["start_times"] == [1.0, 2.0]
    assert point["latencies"] == [1.5, 2.5]
    assert point["output_tokens"] == [128, 64]
    assert point["prompt_tokens"] == [235, 300]


def test_request_scatter_tokens_skipped_for_incomplete_requests(tmp_path: Path) -> None:
    benchmark = {
        **_BENCHMARK_WITH_TOKENS,
        "requests": {
            "successful": _BENCHMARK_WITH_TOKENS["requests"]["successful"]
            + [{"request_start_time": 103.0}],  # no latency: whole request skipped
            "errored": [],
        },
    }
    node = _make_node(tmp_path, [benchmark])
    extra, _curves = _extract_dashboard_metrics(node)

    point = extra["request_scatter"][0]
    assert len(point["start_times"]) == 2
    assert point["output_tokens"] == [128, 64]
    assert point["prompt_tokens"] == [235, 300]


def test_request_scatter_errors_extracted(tmp_path: Path) -> None:
    # errored requests carry start/end time but no request_latency (real GuideLLM output)
    benchmark = {
        **_BENCHMARK_WITH_TOKENS,
        "requests": {
            "successful": _BENCHMARK_WITH_TOKENS["requests"]["successful"],
            "errored": [
                {
                    "request_start_time": 104.0,
                    "request_end_time": 104.5,
                    "request_latency": None,
                    "info": {"error": "500 Internal Server Error"},
                },
                {"request_start_time": 105.0, "request_end_time": 110.0},
                {"request_start_time": None, "request_end_time": 111.0},  # skipped: no start
                {"request_start_time": 112.0, "request_end_time": None},  # skipped: no end
            ],
        },
    }
    node = _make_node(tmp_path, [benchmark])
    extra, _curves = _extract_dashboard_metrics(node)

    point = extra["request_scatter"][0]
    assert point["error_start_times"] == [4.0, 5.0]
    assert point["error_latencies"] == [0.5, 5.0]


def test_merge_replica_scatter_concatenates_tokens() -> None:
    curves = {"intended_concurrency": [4, 4]}
    scatter = [
        {
            "concurrency": 4,
            "start_times": [1.0, 2.0],
            "latencies": [1.5, 2.5],
            "output_tokens": [128, 64],
            "prompt_tokens": [235, 300],
        },
        {
            "concurrency": 4,
            "start_times": [3.0],
            "latencies": [0.5],
            "output_tokens": [32],
            "prompt_tokens": [100],
        },
    ]

    _merged_curves, _breakdown, merged_scatter = _merge_replica_performance_curves(
        curves, None, scatter
    )

    assert merged_scatter is not None
    assert len(merged_scatter) == 1
    point = merged_scatter[0]
    assert point["concurrency"] == 8
    assert point["start_times"] == [1.0, 2.0, 3.0]
    assert point["latencies"] == [1.5, 2.5, 0.5]
    assert point["output_tokens"] == [128, 64, 32]
    assert point["prompt_tokens"] == [235, 300, 100]


def test_merge_replica_scatter_drops_misaligned_tokens() -> None:
    curves = {"intended_concurrency": [4, 4]}
    scatter = [
        {
            "concurrency": 4,
            "start_times": [1.0, 2.0],
            "latencies": [1.5, 2.5],
            "output_tokens": [128, 64],
            "prompt_tokens": [235, 300],
        },
        # replica without token data: token counts must be dropped, not misaligned
        {
            "concurrency": 4,
            "start_times": [3.0],
            "latencies": [0.5],
        },
    ]

    _merged_curves, _breakdown, merged_scatter = _merge_replica_performance_curves(
        curves, None, scatter
    )

    assert merged_scatter is not None
    point = merged_scatter[0]
    assert point["start_times"] == [1.0, 2.0, 3.0]
    assert point["latencies"] == [1.5, 2.5, 0.5]
    assert "output_tokens" not in point
    assert "prompt_tokens" not in point


def test_merge_replica_scatter_concatenates_errors() -> None:
    curves = {"intended_concurrency": [4, 4]}
    scatter = [
        {
            "concurrency": 4,
            "start_times": [1.0],
            "latencies": [1.5],
            "error_start_times": [2.0, 3.0],
            "error_latencies": [0.2, 4.9],
        },
        {
            "concurrency": 4,
            "start_times": [4.0],
            "latencies": [0.5],
            "error_start_times": [5.0],
            "error_latencies": [0.3],
        },
    ]

    _merged_curves, _breakdown, merged_scatter = _merge_replica_performance_curves(
        curves, None, scatter
    )

    assert merged_scatter is not None
    point = merged_scatter[0]
    assert point["error_start_times"] == [2.0, 3.0, 5.0]
    assert point["error_latencies"] == [0.2, 4.9, 0.3]


def test_merge_replica_scatter_errors_default_empty() -> None:
    # replica data extracted before this feature has no error keys
    curves = {"intended_concurrency": [4, 4]}
    scatter = [
        {"concurrency": 4, "start_times": [1.0], "latencies": [1.5]},
        {"concurrency": 4, "start_times": [2.0], "latencies": [0.5]},
    ]

    _merged_curves, _breakdown, merged_scatter = _merge_replica_performance_curves(
        curves, None, scatter
    )

    assert merged_scatter is not None
    point = merged_scatter[0]
    assert point["error_start_times"] == []
    assert point["error_latencies"] == []


def test_merge_replica_curves_keep_highest_max() -> None:
    curves = {
        "intended_concurrency": [4, 4],
        "ttft_max": [1.0, 5.0],
        "request_latency_max": [0.5, 2.0],
        "request_rate_max": [2.0, 8.0],
        "output_tokens_per_second_max": [10.0, 30.0],
        "tokens_per_second": [100.0, 150.0],
        "request_rate_p10": [3.0, 5.0],
    }

    merged, _breakdown, _scatter = _merge_replica_performance_curves(curves, None, None)

    assert merged["intended_concurrency"] == [8]
    # max curves preserve the highest replica observation, not their mean
    assert merged["ttft_max"] == [5.0]
    assert merged["request_latency_max"] == [2.0]
    assert merged["request_rate_max"] == [8.0]
    assert merged["output_tokens_per_second_max"] == [30.0]
    # throughput is still summed across replicas
    assert merged["tokens_per_second"] == [250.0]
    # per-update rate percentile curves merge on the cumulated scale: summed
    assert merged["request_rate_p10"] == [8.0]


@needs_plotly
def test_token_scatter_plot_created() -> None:
    entry = {
        "legend_name": "test-config",
        "scatter": [
            {
                "concurrency": 4,
                "start_times": [1.0, 2.0, 3.0],
                "latencies": [1.5, 2.5, 0.5],
                "output_tokens": [128, 64, None],
                "prompt_tokens": [235, 300, 999],
            }
        ],
    }

    fig = create_token_scatter_plot(entry, " (test)")

    assert fig is not None
    assert len(fig.data) == 1
    trace = fig.data[0]
    assert list(trace.x) == [1.0, 2.0]
    assert list(trace.y) == [128, 64]
    assert list(trace.customdata) == [235, 300]
    assert "Output Tokens Per Response" in fig.layout.title.text


@needs_plotly
def test_token_scatter_plot_skipped_without_tokens() -> None:
    entry = {
        "legend_name": "test-config",
        "scatter": [
            {
                "concurrency": 4,
                "start_times": [1.0, 2.0],
                "latencies": [1.5, 2.5],
            }
        ],
    }

    assert create_token_scatter_plot(entry) is None


@needs_plotly
def test_error_scatter_plot_created() -> None:
    entry = {
        "legend_name": "test-config",
        "scatter": [
            {
                "concurrency": 4,
                "start_times": [1.0, 2.0],
                "latencies": [1.5, 2.5],
                "error_start_times": [1.2, 3.0],
                "error_latencies": [0.2, 4.9],
            },
            {
                "concurrency": 8,
                "start_times": [5.0],
                "latencies": [0.5],
                "error_start_times": [6.0],
                "error_latencies": [1.6],
            },
        ],
    }

    fig = create_error_scatter_plot(entry, " (test)")

    assert fig is not None
    # merged across concurrency points: one successful trace + one errored trace
    assert len(fig.data) == 2
    successful, errored = fig.data
    assert list(successful.x) == [1.0, 2.0, 5.0]
    assert list(successful.y) == [1.5, 2.5, 0.5]
    assert list(errored.x) == [1.2, 3.0, 6.0]
    assert list(errored.y) == [0.2, 4.9, 1.6]
    assert "Error-Response Latency" in fig.layout.title.text
    assert "50.0% errors" in fig.layout.title.text


@needs_plotly
def test_error_scatter_plot_skipped_without_errors() -> None:
    entry = {
        "legend_name": "test-config",
        "scatter": [
            {
                "concurrency": 4,
                "start_times": [1.0],
                "latencies": [1.5],
                "error_start_times": [],
                "error_latencies": [],
            }
        ],
    }

    assert create_error_scatter_plot(entry) is None


@needs_plotly
def test_error_scatter_plot_only_error_trace_without_successes() -> None:
    entry = {
        "legend_name": "test-config",
        "scatter": [
            {
                "concurrency": 4,
                "start_times": [],
                "latencies": [],
                "error_start_times": [1.2],
                "error_latencies": [0.2],
            }
        ],
    }

    fig = create_error_scatter_plot(entry)

    assert fig is not None
    assert len(fig.data) == 1
    assert list(fig.data[0].y) == [0.2]
