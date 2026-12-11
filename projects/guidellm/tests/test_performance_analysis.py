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
                "request_rate_p10": [5.0, 8.0],
                "request_rate_p25": [7.0, 11.0],
                "request_rate_p50": [10.0, 16.0],
                "request_rate_p75": [13.0, 19.0],
                "request_rate_p90": [16.0, 23.0],
                "request_rate_max": [30.0, 55.0],
                "request_latency_p10": [1.0, 1.2],
                "request_latency_p25": [1.1, 1.4],
                "request_latency_p50": [1.3, 1.7],
                "request_latency_p75": [1.6, 2.1],
                "request_latency_p90": [2.0, 2.8],
                "request_latency_max": [4.0, 6.0],
                "ttft_p10": [0.1, 0.2],
                "ttft_p25": [0.12, 0.24],
                "ttft_p50": [0.15, 0.3],
                "ttft_p75": [0.2, 0.4],
                "ttft_p90": [0.3, 0.6],
                "ttft_max": [0.8, 1.2],
                "output_tokens_per_second_p10": [40.0, 80.0],
                "output_tokens_per_second_p25": [60.0, 120.0],
                "output_tokens_per_second_p50": [90.0, 180.0],
                "output_tokens_per_second_p75": [130.0, 260.0],
                "output_tokens_per_second_p90": [180.0, 360.0],
                "output_tokens_per_second_max": [400.0, 800.0],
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
def test_rps_scaling_plot_is_line_without_size_encoding() -> None:
    from projects.guidellm.postprocess.guidellm.plotting.performance_analysis import (
        create_dataframe_from_records,
        create_throughput_scaling_plot,
    )

    df = create_dataframe_from_records([_record("1s")])
    fig = create_throughput_scaling_plot(df)

    assert fig is not None
    trace = fig.data[0]
    assert "lines" in trace.mode
    assert "markers" in trace.mode
    # no proportional dot size: marker size must be a fixed scalar, not per-point
    assert not isinstance(trace.marker.size, (list, tuple))
    assert list(trace.x) == [256, 512]
    assert list(trace.y) == [10.0, 20.0]
    assert fig.layout.yaxis.title.text == "Request Rate (req/s)"


@needs_pandas
def test_percentile_plots_include_max_series() -> None:
    from projects.guidellm.postprocess.guidellm.plotting.performance_analysis import (
        create_dataframe_from_records,
        create_request_latency_percentiles_plot,
        create_rps_percentiles_plot,
        create_token_throughput_percentiles_plot,
        create_ttft_percentiles_plot,
    )

    df = create_dataframe_from_records([_record("1s")])

    for build in (
        create_rps_percentiles_plot,
        create_request_latency_percentiles_plot,
        create_ttft_percentiles_plot,
        create_token_throughput_percentiles_plot,
    ):
        fig = build(df)
        assert fig is not None, build.__name__
        labels = [t.name.split(" - ")[-1] for t in fig.data]
        for expected in ("P10", "P25", "P50", "P75", "P90", "Max"):
            assert expected in labels, (build.__name__, labels)

    rps_fig = create_rps_percentiles_plot(df)
    max_trace = next(t for t in rps_fig.data if t.name.endswith(" - Max"))
    assert list(max_trace.y) == [30.0, 55.0]
    # rate percentiles span orders of magnitude (per-update Max) — log y-axis
    assert rps_fig.layout.yaxis.type == "log"
    assert create_token_throughput_percentiles_plot(df).layout.yaxis.type == "log"
    # latency percentiles stay linear
    assert create_request_latency_percentiles_plot(df).layout.yaxis.type is None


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


def _record_with_error_ratios(error_ratios: list[float]):
    """Fixture record with one rate point per requested error ratio."""
    record = _record("1s")
    n_points = len(error_ratios)
    record.metrics["request_rate"] = [10.0 * (i + 1) for i in range(n_points)]
    record.metrics["performance_curves"]["intended_concurrency"] = [
        256 * (i + 1) for i in range(n_points)
    ]
    record.metrics["performance_curves"]["request_concurrency"] = [
        240.0 * (i + 1) for i in range(n_points)
    ]
    record.metrics["performance_curves"]["successful_requests"] = [
        100 - round(ratio * 100) for ratio in error_ratios
    ]
    record.metrics["performance_curves"]["errored_requests"] = [
        round(ratio * 100) for ratio in error_ratios
    ]
    return record


@needs_pandas
def test_line_stops_at_first_error_above_cutoff() -> None:
    from projects.guidellm.postprocess.guidellm.plotting.performance_analysis import (
        ERROR_RATIO_CUTOFF,
        create_dataframe_from_records,
        create_throughput_scaling_plot,
    )

    # a middle point above the default cutoff, a later point far above it
    mid_ratio = round(ERROR_RATIO_CUTOFF + 0.05, 2)
    record = _record_with_error_ratios([0.0, mid_ratio, 0.9])
    df = create_dataframe_from_records([record])
    fig = create_throughput_scaling_plot(df)

    assert fig is not None
    # the line stops before the first point above the cutoff
    assert list(fig.data[0].x) == [256]
    assert list(fig.data[0].y) == [10.0]
    # a dashed segment joins the last healthy point to the ✕ marker
    connector = fig.data[1]
    assert connector.mode == "lines"
    assert connector.line.dash == "dash"
    assert list(connector.x) == [256, 512]
    assert list(connector.y) == [10.0, 20.0]
    assert connector.showlegend is False
    # an ✕ marker replaces that point and carries its error ratio
    cutoff = fig.data[2]
    assert cutoff.marker.symbol == "x"
    assert list(cutoff.x) == [512]
    assert list(cutoff.y) == [20.0]
    assert list(cutoff.text) == [f"err {mid_ratio:.0%}"]
    assert f">{ERROR_RATIO_CUTOFF:.0%}" in fig.layout.title.text
    assert "dashed line" in fig.layout.title.text
    assert "not shown" in fig.layout.title.text


@needs_pandas
def test_line_kept_when_error_ratio_at_cutoff_boundary() -> None:
    """A point exactly at the cutoff does not cut the line."""
    from projects.guidellm.postprocess.guidellm.plotting.performance_analysis import (
        ERROR_RATIO_CUTOFF,
        create_dataframe_from_records,
        create_throughput_scaling_plot,
    )

    record = _record_with_error_ratios([0.0, ERROR_RATIO_CUTOFF])
    df = create_dataframe_from_records([record])
    fig = create_throughput_scaling_plot(df)

    assert fig is not None
    assert len(fig.data) == 1
    assert list(fig.data[0].x) == [256, 512]
    assert "✕" not in fig.layout.title.text


@needs_pandas
def test_error_ratio_thresholds_are_configurable() -> None:
    """Overrides move both the cutoff point and the text threshold."""
    from projects.guidellm.postprocess.guidellm.plotting.performance_analysis import (
        create_dataframe_from_records,
        create_throughput_scaling_plot,
    )

    record = _record_with_error_ratios([0.02, 0.2, 0.6])
    df = create_dataframe_from_records([record])
    fig = create_throughput_scaling_plot(
        df,
        error_ratio_text_threshold=0.01,
        error_ratio_cutoff=0.30,
    )

    assert fig is not None
    # 2% shows as text with the lowered threshold; 20% is below the raised cutoff
    assert list(fig.data[0].x) == [256, 512]
    assert list(fig.data[0].text) == ["err 2.0%", "err 20.0%"]
    # the first point above 30% is joined by the dashed connector...
    connector = fig.data[1]
    assert list(connector.x) == [512, 768]
    assert list(connector.y) == [20.0, 30.0]
    # ...and becomes the ✕
    cutoff = fig.data[2]
    assert cutoff.marker.symbol == "x"
    assert list(cutoff.x) == [768]
    assert list(cutoff.text) == ["err 60%"]
    assert ">30%" in fig.layout.title.text


@needs_pandas
def test_cutoff_at_first_rate_point_marks_x_only() -> None:
    """When the very first point fails, the line vanishes but the ✕ remains."""
    from projects.guidellm.postprocess.guidellm.plotting.performance_analysis import (
        create_dataframe_from_records,
        create_throughput_scaling_plot,
    )

    record = _record_with_error_ratios([0.5])
    df = create_dataframe_from_records([record])
    fig = create_throughput_scaling_plot(df)

    assert fig is not None
    assert len(fig.data[0].x) == 0
    assert fig.data[1].marker.symbol == "x"
    assert list(fig.data[1].x) == [256]


@needs_pandas
def test_report_entrypoints_accept_threshold_settings() -> None:
    """The plugin passes the settings as kwargs only when the entrypoint declares them."""
    import inspect

    from projects.guidellm.postprocess.guidellm.plotting.performance_analysis import (
        generate_comprehensive_performance_report,
        generate_deployment_profile_report,
    )

    for entrypoint in (
        generate_comprehensive_performance_report,
        generate_deployment_profile_report,
    ):
        params = inspect.signature(entrypoint).parameters
        assert "error_ratio_text_threshold" in params, entrypoint.__name__
        assert "error_ratio_cutoff" in params, entrypoint.__name__


@needs_pandas
def test_missing_error_ratio_does_not_cut_line() -> None:
    """No request totals → no cutoff: every point stays on the line."""
    from projects.guidellm.postprocess.guidellm.plotting.performance_analysis import (
        create_dataframe_from_records,
        create_throughput_scaling_plot,
    )

    df = create_dataframe_from_records([_record("1s")])
    fig = create_throughput_scaling_plot(df)

    assert fig is not None
    assert len(fig.data) == 1
    assert list(fig.data[0].x) == [256, 512]


def _grouping_record(loadshape: str, payload: str):
    record = _record("1s")
    record.distinguishing_labels.update({"guidellm_loadshape": loadshape, "payload": payload})
    return record


@needs_pandas
def test_group_keys_none_falls_back_to_loadshape_sections() -> None:
    from projects.guidellm.postprocess.guidellm.plotting.performance_analysis import (
        group_comprehensive_records,
    )

    records = [
        _grouping_record("1-XS_large", "1-XS"),
        _grouping_record("2-M_large", "2-M"),
    ]

    groups = group_comprehensive_records(records, None)

    assert sorted(groups) == ["1-XS_large", "2-M_large"]
    assert groups["1-XS_large"] == [records[0]]


@needs_pandas
def test_group_keys_empty_list_yields_single_section() -> None:
    """group_keys=[] must not fall back to loadshape grouping — it means 'no grouping'."""
    from projects.guidellm.postprocess.guidellm.plotting.performance_analysis import (
        group_comprehensive_records,
    )

    records = [
        _grouping_record("1-XS_large", "1-XS"),
        _grouping_record("2-M_large", "2-M"),
    ]

    groups = group_comprehensive_records(records, [])

    assert list(groups) == ["All Records"]
    assert groups["All Records"] == records


@needs_pandas
def test_group_keys_by_label_key_names_sections_after_values() -> None:
    from projects.guidellm.postprocess.guidellm.plotting.performance_analysis import (
        group_comprehensive_records,
    )

    records = [
        _grouping_record("1-XS_large", "1-XS"),
        _grouping_record("2-M_large", "2-M"),
    ]

    groups = group_comprehensive_records(records, ["payload"])

    assert sorted(groups) == ["1-XS", "2-M"]
    assert groups["1-XS"] == [records[0]]


@needs_pandas
def test_group_keys_composite_renders_key_value_pairs() -> None:
    from projects.guidellm.postprocess.guidellm.plotting.performance_analysis import (
        group_comprehensive_records,
    )

    record = _grouping_record("1-XS_large", "1-XS")

    groups = group_comprehensive_records([record], ["payload", "guidellm_loadshape"])

    assert list(groups) == ["payload=1-XS, guidellm_loadshape=1-XS_large"]


@needs_pandas
def test_percentile_plots_disclose_replica_averaged_percentiles() -> None:
    """Merged replica levels must be labeled as averages of per-replica percentiles."""
    from projects.guidellm.postprocess.guidellm.plotting.performance_analysis import (
        create_dataframe_from_records,
        create_rps_percentiles_plot,
        create_ttft_percentiles_plot,
    )

    plain_df = create_dataframe_from_records([_record("1s")])
    assert not plain_df.attrs.get("percentiles_averaged_across_replicas")

    record = _record("1s")
    record.metrics["performance_curves_replica_merged"] = True
    df = create_dataframe_from_records([record])
    assert df.attrs["percentiles_averaged_across_replicas"]

    for build in (create_rps_percentiles_plot, create_ttft_percentiles_plot):
        fig = build(df)
        assert fig is not None, build.__name__
        assert "averages" in fig.layout.title.text, build.__name__

    # unmerged data keeps the plain title
    plain_fig = create_rps_percentiles_plot(plain_df)
    assert "averages" not in plain_fig.layout.title.text
