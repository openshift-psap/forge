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
def test_percentile_plots_drop_max_and_log_scale_by_default() -> None:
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
        for expected in ("P10", "P25", "P50", "P75", "P90"):
            assert expected in labels, (build.__name__, labels)
        # the per-update Max dwarfs the percentiles — dropped by default
        assert "Max" not in labels, (build.__name__, labels)

    # default: linear y-axis everywhere
    for build in (
        create_rps_percentiles_plot,
        create_token_throughput_percentiles_plot,
    ):
        assert build(df).layout.yaxis.type is None, build.__name__

    # flags re-enable the Max series and the log scale
    rps_fig = create_rps_percentiles_plot(df, include_max=True, log_scale=True)
    max_trace = next(t for t in rps_fig.data if t.name.endswith(" - Max"))
    assert list(max_trace.y) == [30.0, 55.0]
    assert rps_fig.layout.yaxis.type == "log"
    assert (
        create_token_throughput_percentiles_plot(
            df, include_max=True, log_scale=True
        ).layout.yaxis.type
        == "log"
    )
    # latency percentiles include Max but stay linear
    latency_fig = create_request_latency_percentiles_plot(df, include_max=True)
    assert any(t.name.endswith(" - Max") for t in latency_fig.data)
    assert latency_fig.layout.yaxis.type is None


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
def test_percentile_plots_disclose_replica_merge_rules() -> None:
    """Merged replica levels must disclose the per-family merge rules."""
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
        # rate percentiles summed (cumulated scale), latency percentiles averaged
        assert "summed across replicas" in fig.layout.title.text, build.__name__
        assert "latency percentiles averaged" in fig.layout.title.text, build.__name__

    # unmerged data keeps the plain title
    plain_fig = create_rps_percentiles_plot(plain_df)
    assert "summed across replicas" not in plain_fig.layout.title.text


def _repeated_iterations(samples_by_level: dict[str, list[list[float]]]) -> dict:
    """repeated_iterations metric for a 2-level sweep repeated 3 times.

    samples_by_level: curve key -> [values of iteration 1, iteration 2,
    iteration 3] at each level (one list per level of the mean curve).
    """
    iteration_ids = [1, 2, 3]
    return {
        "iteration_ids": iteration_ids,
        "levels": [256, 512],
        "samples": {
            curve_key: {
                str(it): [per_level[it - 1] for per_level in levels] for it in iteration_ids
            }
            for curve_key, levels in samples_by_level.items()
        },
    }


@needs_pandas
def test_iteration_samples_attach_to_rows_with_column_name_mapping() -> None:
    """The per-iteration spread reaches the dataframe, latency keys gain _s."""
    from projects.guidellm.postprocess.guidellm.plotting.performance_analysis import (
        create_dataframe_from_records,
    )

    record = _record("1s")
    record.metrics["repeated_iterations"] = _repeated_iterations(
        {
            "request_rate": [[10.0, 14.0, 12.0], [20.0, 26.0, 24.0]],
            "request_latency_p50": [[1.0, 1.2, 0.9], [1.5, 1.8, 1.6]],
        }
    )

    df = create_dataframe_from_records([record])

    assert "iteration_samples" in df.columns
    row = df[df["intended_concurrency"] == 256].iloc[0]
    assert row["iteration_samples"]["request_rate"] == [10.0, 14.0, 12.0]
    assert row["iteration_samples"]["request_latency_p50_s"] == [1.0, 1.2, 0.9]

    # plain records (no repeated sweep) keep the old shape
    plain_df = create_dataframe_from_records([_record("5s")])
    assert "iteration_samples" not in plain_df.columns


@needs_pandas
def test_iteration_samples_dropped_when_levels_do_not_align() -> None:
    """Samples that do not line up with the mean curve must not be drawn."""
    from projects.guidellm.postprocess.guidellm.plotting.performance_analysis import (
        create_dataframe_from_records,
    )

    record = _record("1s")
    repeated = _repeated_iterations({"request_rate": [[10.0, 14.0, 12.0], [20.0, 26.0, 24.0]]})
    repeated["levels"] = [111, 222]  # not the levels of the mean curve
    record.metrics["repeated_iterations"] = repeated

    df = create_dataframe_from_records([record])

    assert "iteration_samples" not in df.columns


@needs_pandas
def test_main_plots_draw_min_max_error_bars_across_iterations() -> None:
    from projects.guidellm.postprocess.guidellm.plotting.performance_analysis import (
        create_dataframe_from_records,
        create_throughput_scaling_plot,
    )

    record = _record("1s")
    record.metrics["request_rate"] = [12.0, 70 / 3]  # the means of the samples
    record.metrics["repeated_iterations"] = _repeated_iterations(
        {"request_rate": [[10.0, 14.0, 12.0], [20.0, 26.0, 24.0]]}
    )

    df = create_dataframe_from_records([record])
    fig = create_throughput_scaling_plot(df)

    assert fig is not None
    line = next(t for t in fig.data if t.mode and "lines" in t.mode)
    assert line.error_y.array is not None
    assert list(line.error_y.array) == pytest.approx([14.0 - 12.0, 26.0 - 70 / 3])
    # black, so the bars do not read as a series of their own
    assert line.error_y.color == "black"
    assert list(line.error_y.arrayminus) == pytest.approx([12.0 - 10.0, 70 / 3 - 20.0])
    assert "error bars" in fig.layout.title.text

    # single-iteration runs draw no bars and keep the plain title
    plain_fig = create_throughput_scaling_plot(create_dataframe_from_records([_record("5s")]))
    plain_line = next(t for t in plain_fig.data if t.mode and "lines" in t.mode)
    assert plain_line.error_y.array is None
    assert "error bars" not in plain_fig.layout.title.text


@needs_pandas
def test_percentile_plots_draw_iterations_for_every_series() -> None:
    from projects.guidellm.postprocess.guidellm.plotting.performance_analysis import (
        create_dataframe_from_records,
        create_request_latency_percentiles_plot,
        create_rps_percentiles_plot,
    )

    record = _record("1s")
    record.metrics["repeated_iterations"] = _repeated_iterations(
        {
            "request_latency_p10": [[0.8, 0.9, 0.7], [1.3, 1.4, 1.2]],
            "request_latency_p25": [[0.9, 1.0, 0.8], [1.4, 1.5, 1.3]],
            "request_latency_p50": [[1.0, 1.2, 0.9], [1.5, 1.8, 1.6]],
            "request_latency_p75": [[1.4, 1.6, 1.2], [2.0, 2.2, 1.8]],
            "request_latency_p90": [[2.0, 2.2, 1.8], [2.8, 3.0, 2.6]],
            "request_rate_p10": [[5.0, 6.0, 4.0], [8.0, 9.0, 7.0]],
            "request_rate_p25": [[7.0, 8.0, 6.0], [11.0, 12.0, 10.0]],
            "request_rate_p50": [[10.0, 11.0, 9.0], [16.0, 17.0, 15.0]],
            "request_rate_p75": [[13.0, 14.0, 12.0], [19.0, 20.0, 18.0]],
            "request_rate_p90": [[16.0, 17.0, 15.0], [23.0, 24.0, 22.0]],
        }
    )

    df = create_dataframe_from_records([record])

    for build in (create_request_latency_percentiles_plot, create_rps_percentiles_plot):
        fig = build(df)
        assert fig is not None, build.__name__

        marker_traces = [t for t in fig.data if t.name and t.name.endswith("(all iterations)")]
        plotted = {
            t.name.removesuffix(" (all iterations)").split(" - ")[-1]: t for t in marker_traces
        }
        assert sorted(plotted) == ["P10", "P25", "P50", "P75", "P90"], build.__name__
        assert "every repeated-sweep iteration" in fig.layout.title.text, build.__name__

    latency_fig = create_request_latency_percentiles_plot(df)
    p50_markers = next(
        t for t in latency_fig.data if t.name and t.name.endswith("- P50 (all iterations)")
    )
    # every iteration of both levels, ordered level-outer, iteration-inner
    assert list(p50_markers.x) == [256, 256, 256, 512, 512, 512]
    assert list(p50_markers.y) == [1.0, 1.2, 0.9, 1.5, 1.8, 1.6]
    # the marker traces are grouped with their mean line: no extra legend rows
    assert p50_markers.showlegend is False

    # each point of a series carries its CV across the iterations, both as a
    # text label on the point and in the hover
    p50_line = next(t for t in latency_fig.data if t.name and t.name.endswith("- P50"))
    assert "CV across iterations" in (p50_line.hovertemplate or "")
    assert "text" in p50_line.mode  # the CV label is drawn on the point
    # level 256: samples [1.0, 1.2, 0.9] -> sample std 0.1528 / mean 1.0333
    assert p50_line.customdata[0][0] == "14.8%"
    assert p50_line.customdata[0][1] == 3
    # level 512: samples [1.5, 1.8, 1.6] -> 0.1528 / 1.6333
    assert p50_line.customdata[1][0] == "9.4%"
    assert list(p50_line.text) == ["14.8%", "9.4%"]

    # single-iteration runs keep the plain plot
    plain_fig = create_request_latency_percentiles_plot(
        create_dataframe_from_records([_record("5s")])
    )
    assert not [t for t in plain_fig.data if t.name and "(all iterations)" in t.name]
    plain_p50 = next(t for t in plain_fig.data if t.name and t.name.endswith("- P50"))
    assert plain_p50.customdata is None
    assert "text" not in plain_p50.mode


@needs_pandas
def test_rps_percentiles_cv_table_lists_every_point() -> None:
    from projects.guidellm.postprocess.guidellm.plotting.performance_analysis import (
        create_dataframe_from_records,
        create_rps_percentiles_cv_table,
    )

    # single-iteration runs get no table
    plain_fig = create_rps_percentiles_cv_table(create_dataframe_from_records([_record("1s")]))
    assert plain_fig is None

    record = _record("1s")
    record.metrics["repeated_iterations"] = _repeated_iterations(
        {
            "request_rate_p10": [[5.0, 6.0, 4.0], [8.0, 9.0, 7.0]],
            "request_rate_p50": [[10.0, 11.0, 9.0], [16.0, 17.0, 15.0]],
        }
    )
    df = create_dataframe_from_records([record])

    fig = create_rps_percentiles_cv_table(df)
    assert fig is not None

    table = fig.data[0]
    assert table.type == "table"
    assert list(table.header.values) == ["Percentile", "RPS", "CV"]
    # 2 levels x 5 percentile series = 10 rows, one column group (3 columns)
    assert len(table.cells.values) == 3
    assert len(table.cells.values[0]) == 10

    first = [column[0] for column in table.cells.values]
    # level 256 P10: the record's mean rate 5.0; CV of [5, 6, 4] = 20.0%
    assert first == ["P10 @ c=256", "5.0", "20.0%"]
    # unsampled series keep their row with an n/a CV
    cv_column = list(table.cells.values[2])
    assert cv_column[1] == "n/a"  # P25 @ c=256 (row order: P10, P25, P50, P75, P90)
