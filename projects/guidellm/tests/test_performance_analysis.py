"""Tests for performance-analysis plot legend ordering and colors."""

from __future__ import annotations

import pytest

from projects.caliper.engine.model import UnifiedResultRecord

try:
    import pandas  # noqa: F401

    _has_pandas = True
except ModuleNotFoundError:
    _has_pandas = False

needs_pandas = pytest.mark.skipif(not _has_pandas, reason="pandas not installed")


def _record(auth_timeout: str):
    return UnifiedResultRecord(
        test_base_path="/test",
        distinguishing_labels={"auth_timeout": auth_timeout},
        metrics={
            "request_rate": [10.0, 20.0],
            "performance_curves": {
                "intended_concurrency": [256, 512],
                "request_concurrency": [240.0, 480.0],
                "output_tokens_per_second": [100.0, 200.0],
                "tokens_per_second": [150.0, 300.0],
            },
        },
        run_identity={"guidellm": True},
        parse_notes=[],
    )


@needs_pandas
def test_requested_vs_effective_legend_order_is_natural() -> None:
    from projects.guidellm.postprocess.guidellm.plotting.legend_style import (
        config_color_map,
    )
    from projects.guidellm.postprocess.guidellm.plotting.performance_analysis import (
        create_dataframe_from_records,
        create_requested_vs_effective_concurrency_plot,
        create_token_throughput_vs_concurrency_plot,
    )

    # lexicographic legend order would be "10s", "15s", "1s", "5s"
    records = [_record(v) for v in ("15s", "1s", "10s", "5s")]
    df = create_dataframe_from_records(records)
    expected_colors = config_color_map(["1s", "5s", "10s", "15s"])

    for build in (
        create_requested_vs_effective_concurrency_plot,
        create_token_throughput_vs_concurrency_plot,
    ):
        fig = build(df)
        assert fig is not None
        config_traces = [t for t in fig.data if t.name in expected_colors]
        assert [t.name for t in config_traces] == ["1s", "5s", "10s", "15s"]
        for trace in config_traces:
            assert trace.line.color == expected_colors[trace.name]


@needs_pandas
def test_requested_vs_effective_x_sorted_numerically() -> None:
    from projects.guidellm.postprocess.guidellm.plotting.performance_analysis import (
        create_dataframe_from_records,
        create_requested_vs_effective_concurrency_plot,
    )

    df = create_dataframe_from_records([_record("1s")])
    fig = create_requested_vs_effective_concurrency_plot(df)

    assert fig is not None
    assert list(fig.data[0].x) == [256, 512]


@needs_pandas
def test_error_ratio_computed_from_request_totals() -> None:
    from projects.guidellm.postprocess.guidellm.plotting.performance_analysis import (
        create_dataframe_from_records,
    )

    record = _record("1s")
    record.metrics["performance_curves"]["successful_requests"] = [90, 80]
    record.metrics["performance_curves"]["errored_requests"] = [10, 20]

    df = create_dataframe_from_records([record])

    assert df["error_ratio"].tolist() == pytest.approx([0.1, 0.2])


@needs_pandas
def test_error_ratio_stays_missing_without_request_totals() -> None:
    """An unavailable error ratio must survive cleanup as NaN, not become 0."""
    from projects.guidellm.postprocess.guidellm.plotting.performance_analysis import (
        create_dataframe_from_records,
    )

    df = create_dataframe_from_records([_record("1s")])

    assert df["error_ratio"].isna().all()
