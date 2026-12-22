from __future__ import annotations

from pathlib import Path

from projects.ag_praxis.postprocess.ag_praxis.plugin import _generate_rps_scaling_report
from projects.caliper.engine.model import UnifiedResultRecord, UnifiedRunModel


def _endpoint_record(
    test_base_path: str,
    endpoint: str,
    rates: list[float],
    concurrencies: list[float],
    *,
    latencies: list[float] | None = None,
    successful: list[int] | None = None,
    errored: list[int] | None = None,
    product_version: str | None = None,
):
    labels = {"endpoint": endpoint}
    if product_version is not None:
        labels["product_version"] = product_version

    curves: dict = {"intended_concurrency": concurrencies}
    if latencies is not None:
        curves["request_latency_median"] = latencies
    if successful is not None:
        curves["successful_requests"] = successful
    if errored is not None:
        curves["errored_requests"] = errored

    return UnifiedResultRecord(
        test_base_path=test_base_path,
        distinguishing_labels=labels,
        metrics={
            "request_rate": rates,
            "performance_curves": curves,
        },
        run_identity={"guidellm": True},
    )


def _make_model(base_dir: Path, records: list[UnifiedResultRecord]) -> UnifiedRunModel:
    return UnifiedRunModel(
        plugin_module="projects.ag_praxis.postprocess.ag_praxis.plugin",
        base_directory=str(base_dir),
        test_nodes=[],
        unified_result_records=records,
    )


def _figure(records, metric="rps"):
    """Build the report figure directly from records."""
    from projects.ag_praxis.postprocess.ag_praxis.rps_scaling_report import (
        _build_figure,
        _lines_from_records,
        _sort_lines,
    )

    lines = _sort_lines(_lines_from_records(records), "svc")
    return _build_figure(lines, "svc", cutoff=0.05, metric=metric)


def _label_texts(fig):
    """The overhead label texts, in figure order."""
    return [text for trace in fig.data if trace.mode == "text" for text in trace.text]


def _box_traces(fig):
    """The label background box traces (filled polygons)."""
    return [trace for trace in fig.data if getattr(trace, "fill", None) == "toself"]


def test_overhead_labels_against_svc_reference(tmp_path):
    records = [
        _endpoint_record(
            "test/000__svc", "svc", [100.0, 100.0], [10.0, 20.0], latencies=[1.0, 1.0]
        ),
        _endpoint_record(
            "test/001__praxis",
            "maas/praxis",
            [80.0, 60.0],
            [10.0, 20.0],
            latencies=[1.5, 2.0],
        ),
    ]

    fig = _figure(records)

    svc_trace, praxis_trace = fig.data[0], fig.data[1]
    # the reference line comes first and carries no labels
    assert svc_trace.name == "svc (reference)"
    assert svc_trace.marker.symbol == "diamond"
    # the other line carries the overhead in % and in ms/request at every
    # shared rate point: 20%/500ms and 40%/1000ms against svc
    assert praxis_trace.name == "maas/praxis"
    assert list(praxis_trace.x) == [10.0, 20.0]
    assert _label_texts(fig) == ["+20.0% +500ms", "+40.0% +1000ms"]
    # each label sits in a box: a filled polygon behind, bordered with the
    # line color, and a text trace on top — plain scatter primitives, so the
    # old kaleido PNG export renders them too
    boxes = _box_traces(fig)
    assert len(boxes) == 1
    assert boxes[0].fillcolor == "rgba(255, 255, 255, 0.8)"
    assert boxes[0].line.color == praxis_trace.line.color
    assert list(boxes[0].x)[:4] == [
        boxes[0].x[0],
        boxes[0].x[1],
        boxes[0].x[1],
        boxes[0].x[0],
    ]
    assert boxes[0].x[4] is None  # None gap separates the second box
    # the label text is anchored above its rate point
    text_trace = next(trace for trace in fig.data if trace.mode == "text")
    assert list(text_trace.x) == [10.0, 20.0]
    assert 80.0 < list(text_trace.y)[0] < 100.0
    # request rate is log-scaled: a constant relative overhead is a constant offset
    assert fig.layout.yaxis.type == "log"
    assert not any(tr.marker.symbol == "x" for tr in fig.data)
    assert "overhead vs the svc reference endpoint" in fig.layout.title.text


def test_log_axis_range_stays_within_the_data(tmp_path):
    """The y range must stay pinned near the data (was: autorange blowing to ~10^50)."""
    import math

    records = [
        _endpoint_record(
            "test/000__svc",
            "svc",
            [60.0, 120.0, 240.0],
            [10.0, 40.0, 160.0],
            latencies=[0.5, 0.5, 0.5],
        ),
        _endpoint_record(
            "test/001__praxis",
            "maas/praxis",
            [50.0, 100.0, 200.0],
            [10.0, 40.0, 160.0],
            latencies=[0.6, 0.6, 0.6],
        ),
    ]

    fig = _figure(records)
    assert fig.layout.yaxis.range is not None, "log range must be pinned, not autocomputed"

    # what plotly would actually render (needs kaleido, like the PNG exports)
    rendered = fig.full_figure_for_development(warn=False).layout.yaxis.range

    lo, hi = rendered
    # the data spans 50..240 req/s; padding is small fractions of the span,
    # never orders of magnitude
    assert math.log10(40) <= lo <= math.log10(50)
    assert math.log10(240) <= hi <= math.log10(400)


def test_latency_figure_overhead_labels(tmp_path):
    """The e2e latency figure shows the latency overhead in % and ms/request."""
    records = [
        _endpoint_record(
            "test/000__svc", "svc", [100.0, 100.0], [10.0, 20.0], latencies=[1.0, 1.0]
        ),
        _endpoint_record(
            "test/001__praxis",
            "maas/praxis",
            [80.0, 60.0],
            [10.0, 20.0],
            latencies=[1.5, 2.0],
        ),
    ]

    fig = _figure(records, metric="latency")

    assert fig is not None
    assert "E2E Latency by Endpoint" in fig.layout.title.text
    assert fig.layout.yaxis.title.text == "Median Request Latency (ms, log scale)"
    # latency is drawn in ms
    svc_trace = next(trace for trace in fig.data if trace.name == "svc (reference)")
    assert list(svc_trace.y) == [1000.0, 1000.0]
    # overhead: +50%/+500ms and +100%/+1000ms of/against the svc latency
    assert _label_texts(fig) == ["+50.0% +500ms", "+100.0% +1000ms"]


def test_latency_figure_without_latency_data_is_skipped(tmp_path):
    records = [
        _endpoint_record("test/000__svc", "svc", [100.0], [10.0]),
        _endpoint_record("test/001__praxis", "maas/praxis", [80.0], [10.0]),
    ]

    assert _figure(records, metric="latency") is None


def test_overhead_table_columns_ordered_oldest_version_first(tmp_path):
    """The table columns follow the product version, not the endpoint order:
    3.5 comes before 3.6 even when ENDPOINT_ORDER ranks the 3.6 endpoint
    (maas/praxis) before the 3.5 one (default)."""
    records = [
        _endpoint_record(
            "test/000__svc", "svc", [100.0], [10.0], latencies=[1.0], product_version="RHOAI-3.6.0"
        ),
        _endpoint_record(
            "test/001__praxis",
            "maas/praxis",
            [90.0],
            [10.0],
            latencies=[1.1],
            product_version="RHOAI-3.6.0",
        ),
        _endpoint_record(
            "test/002__default",
            "default",
            [80.0],
            [10.0],
            latencies=[1.5],
            product_version="RHOAI-3.5.4",
        ),
    ]
    model = _make_model(tmp_path, records)
    output_dir = tmp_path / "postprocessing"

    report = _generate_rps_scaling_report(model, output_dir, None)

    assert report is not None
    html = (output_dir / report.path).read_text(encoding="utf-8")
    assert (
        "<th>Concurrency</th><th>3.5.4 default</th><th>3.6.0 maas/praxis</th>"
        "<th>% difference</th>" in html
    )
    # % difference: the 3.6 request rate against the 3.5 one, as the
    # baseline: (90-80)/80 = +12.50
    assert (
        "<tr><td>10</td><td>-20.0 req/s (-20.0%)</td><td>-10.0 req/s (-10.0%)</td>"
        "<td>+12.50</td></tr>" in html
    )


def test_report_contains_pivoted_overhead_tables(tmp_path):
    """Below each plot: one row per shared rate point, one column per
    configuration (except the reference), with the time overhead, the
    metric-relative overhead percentage, and the symmetric percent difference
    of the added latency between the configurations."""
    records = [
        _endpoint_record(
            "test/000__svc",
            "svc",
            [100.0, 100.0],
            [10.0, 20.0],
            latencies=[1.0, 1.0],
            product_version="RHOAI-3.6.0",
        ),
        _endpoint_record(
            "test/001__default",
            "default",
            [80.0, 60.0],
            [10.0, 20.0],
            latencies=[1.5, 2.0],
            product_version="RHOAI-3.5.4",
        ),
        _endpoint_record(
            "test/002__optim",
            "optim",
            [90.0, 70.0],
            [10.0, 20.0],
            latencies=[1.1, 1.6],
            product_version="RHOAI-3.6.0",
        ),
    ]
    model = _make_model(tmp_path, records)
    output_dir = tmp_path / "postprocessing"

    report = _generate_rps_scaling_report(model, output_dir, None)

    assert report is not None
    html = (output_dir / report.path).read_text(encoding="utf-8")
    # compact column names: label keys and the common RHOAI token stripped,
    # product version first — no Configuration column, no reference column;
    # column order: Concurrency, then the configurations, then % difference
    assert (
        "<th>Concurrency</th><th>3.5.4 default</th><th>3.6.0 optim</th>"
        "<th>% difference</th>" in html
    )

    # RPS improvement table: the request-rate difference against svc
    # (absolute and relative), then the request rate of the second
    # configuration (3.6.0 optim) against the first one (3.5.4 default), as
    # the baseline: (90-80)/80 = +12.50 and (70-60)/60 = +16.67
    assert "RPS improvement" in html
    assert (
        "<tr><td>10</td><td>-20.0 req/s (-20.0%)</td><td>-10.0 req/s (-10.0%)</td>"
        "<td>+12.50</td></tr>" in html
    )
    assert (
        "<tr><td>20</td><td>-40.0 req/s (-40.0%)</td><td>-30.0 req/s (-30.0%)</td>"
        "<td>+16.67</td></tr>" in html
    )

    # latency table: same rate points, latency-relative overhead percentage,
    # and the same added-latency reduction
    assert "Median e2e request latency by endpoint" in html
    assert "E2E latency overhead vs svc, per rate point" in html
    assert (
        "<tr><td>10</td><td>+500 ms (+50.0%)</td><td>+100 ms (+10.0%)</td>"
        "<td>-80.00</td></tr>" in html
    )
    assert (
        "<tr><td>20</td><td>+1000 ms (+100.0%)</td><td>+600 ms (+60.0%)</td>"
        "<td>-40.00</td></tr>" in html
    )

    # the reference line has no column in either overhead table
    # (the RPS summary table does list it, as the reference)
    for heading in (
        "RPS improvement",
        "E2E latency overhead vs svc, per rate point",
    ):
        table_start = html.index(heading)
        table_html = html[table_start:]
        assert "<th>3.6.0 svc</th>" not in table_html[: table_html.index("</table>")]
        assert "<td>svc</td>" not in table_html[: table_html.index("</table>")]


def test_lines_distinguished_by_all_varying_parameters(tmp_path):
    """Same endpoint, different product versions: two lines, never one average."""
    records = [
        _endpoint_record("test/000__svc", "svc", [100.0], [10.0], product_version="RHOAI-3.6.0"),
        _endpoint_record(
            "test/001__default", "default", [90.0], [10.0], product_version="RHOAI-3.5.4"
        ),
        _endpoint_record(
            "test/002__default", "default", [80.0], [10.0], product_version="RHOAI-3.6.0"
        ),
        _endpoint_record("test/003__optim", "optim", [70.0], [10.0], product_version="RHOAI-3.6.0"),
    ]

    fig = _figure(records)

    # every varying parameter appears in the legend names
    # (box and text label traces reuse the line names but are not in the legend)
    line_traces = [trace for trace in fig.data if trace.mode == "lines+markers"]
    assert [trace.name for trace in line_traces] == [
        "endpoint=svc, product_version=RHOAI-3.6.0 (reference)",
        "endpoint=default, product_version=RHOAI-3.5.4",
        "endpoint=default, product_version=RHOAI-3.6.0",
        "endpoint=optim, product_version=RHOAI-3.6.0",
    ]
    # overheads against the unique svc line, one boxed label per line
    assert _label_texts(fig) == ["+10.0%", "+20.0%", "+30.0%"]


def test_reference_matched_by_product_version(tmp_path):
    """Several svc references: each line compares against its own product version."""
    records = [
        _endpoint_record("test/000__svc", "svc", [100.0], [10.0], product_version="RHOAI-3.5.4"),
        _endpoint_record("test/001__svc", "svc", [200.0], [10.0], product_version="RHOAI-3.6.0"),
        _endpoint_record(
            "test/002__default", "default", [80.0], [10.0], product_version="RHOAI-3.5.4"
        ),
        _endpoint_record(
            "test/003__optim", "optim", [100.0], [10.0], product_version="RHOAI-3.6.0"
        ),
    ]

    fig = _figure(records)

    # default@3.5.4 vs svc@3.5.4 (100), not svc@3.6.0 (200);
    # optim@3.6.0 vs svc@3.6.0 (200)
    assert _label_texts(fig) == ["+20.0%", "+50.0%"]


def test_endpoint_faster_than_reference_shows_negative_overhead(tmp_path):
    records = [
        _endpoint_record("test/000__svc", "svc", [100.0], [10.0], latencies=[1.0]),
        _endpoint_record("test/001__praxis", "maas/praxis", [120.0], [10.0], latencies=[0.8]),
    ]

    fig = _figure(records)

    assert _label_texts(fig) == ["-20.0% -200ms"]


def test_missing_latency_shows_percentage_only(tmp_path):
    records = [
        _endpoint_record("test/000__svc", "svc", [100.0], [10.0], latencies=[1.0]),
        _endpoint_record("test/001__praxis", "maas/praxis", [80.0], [10.0]),
    ]

    fig = _figure(records)

    assert _label_texts(fig) == ["+20.0%"]


def test_levels_missing_from_the_reference_have_no_label(tmp_path):
    records = [
        _endpoint_record("test/000__svc", "svc", [100.0], [10.0]),
        _endpoint_record("test/001__praxis", "maas/praxis", [80.0, 50.0], [10.0, 30.0]),
    ]

    fig = _figure(records)

    # concurrency 30 was not measured by the reference: no annotation there
    assert _label_texts(fig) == ["+20.0%"]


def test_line_stops_at_first_error_above_cutoff(tmp_path):
    records = [
        _endpoint_record("test/000__svc", "svc", [100.0, 100.0], [10.0, 20.0]),
        _endpoint_record(
            "test/001__praxis",
            "maas/praxis",
            [80.0, 30.0, 5.0],
            [10.0, 20.0, 30.0],
            successful=[100, 50, 0],
            errored=[0, 50, 100],
        ),
    ]

    fig = _figure(records)

    praxis_line = next(trace for trace in fig.data if trace.name == "maas/praxis")
    # the line stops before the first point above the cutoff; concurrency 30
    # is never drawn, and only the kept point is labeled
    assert list(praxis_line.x) == [10.0]
    assert _label_texts(fig) == ["+20.0%"]
    # an ✕ replaces the failing point (its err label stays plain trace text)
    praxis_cutoff = next(trace for trace in fig.data if trace.marker.symbol == "x")
    assert list(praxis_cutoff.x) == [20.0]
    assert list(praxis_cutoff.text) == ["err 50%"]
    # the ✕ point contributed to the drawn range, the later point did not
    assert list(fig.layout.xaxis.range)[1] < 30.0
    assert ">5% failed requests" in fig.layout.title.text


def test_global_report_gathers_endpoints_across_test_directories(tmp_path):
    """One global report: each endpoint benchmarked in its own test directory still compares."""
    records = [
        _endpoint_record("test/000__svc", "svc", [100.0, 90.0], [10.0, 20.0]),
        _endpoint_record("test/001__praxis", "maas/praxis", [80.0, 70.0], [10.0, 20.0]),
        _endpoint_record("test/002__default", "default", [95.0, 80.0], [10.0, 20.0]),
    ]
    model = _make_model(tmp_path, records)
    output_dir = tmp_path / "postprocessing"

    report = _generate_rps_scaling_report(model, output_dir, None)

    assert report is not None
    assert report.scope == "global"
    assert report.title == "Endpoint RPS Scaling"
    assert report.path == "global/ag_praxis/endpoint_rps_scaling.html"
    report_file = output_dir / report.path
    assert report_file.is_file()
    html = report_file.read_text(encoding="utf-8")
    assert "RPS Scaling by Endpoint" in html
    assert "overhead vs the svc reference endpoint" in html
    # overhead labels from the endpoints of the other test directories
    assert "+20.0%" in html
    assert "+11.1%" in html


def test_no_endpoint_records_yields_no_report(tmp_path):
    model = _make_model(tmp_path, [])
    output_dir = tmp_path / "postprocessing"

    assert _generate_rps_scaling_report(model, output_dir, None) is None


def test_configured_error_ratio_cutoff_from_plugin_settings(tmp_path):
    """A high error_ratio_cutoff keeps a noisy-but-alive endpoint on the line."""
    records = [
        _endpoint_record("test/000__svc", "svc", [100.0, 100.0], [10.0, 20.0]),
        _endpoint_record(
            "test/001__praxis",
            "maas/praxis",
            [80.0, 30.0],
            [10.0, 20.0],
            successful=[100, 50],
            errored=[0, 10],
        ),
    ]
    model = _make_model(tmp_path, records)
    output_dir = tmp_path / "postprocessing"

    report = _generate_rps_scaling_report(model, output_dir, {"error_ratio_cutoff": 0.30})

    assert report is not None
    html = (output_dir / report.path).read_text(encoding="utf-8")
    # no truncation happened: the cutoff subtitle is absent
    assert "failed requests" not in html


def test_missing_reference_endpoint_warns(tmp_path):
    record = _endpoint_record("test/000__praxis", "maas/praxis", [100.0], [10.0])
    model = _make_model(tmp_path, [record])
    output_dir = tmp_path / "postprocessing"

    report = _generate_rps_scaling_report(model, output_dir, None)

    assert report is not None
    html = (output_dir / report.path).read_text(encoding="utf-8")
    assert "Reference endpoint &#x27;svc&#x27; not captured" in html
