from __future__ import annotations

import json
from pathlib import Path

from projects.caliper.engine.model import BaseTestNode, ParseResult, UnifiedResultRecord
from projects.guidellm.postprocess.guidellm import dashboard
from projects.guidellm.postprocess.guidellm.dashboard import (
    _extract_dashboard_metrics,
    enrich_guidellm_parse_result,
)
from projects.guidellm.toolbox.run_guidellm_benchmark import SKIP_FROM_POSTPROCESSING_MARKER

_MINIMAL_BENCHMARK = {
    "config": {"strategy": {"type_": "concurrent", "streams": 8}},
    "scheduler_metrics": {"start_time": 0.0, "end_time": 1.0},
    "metrics": {
        "requests_per_second": {"successful": {"mean": 1.0}},
        "input_tokens_per_second": {"successful": {"mean": 1.0}},
        "output_tokens_per_second": {"successful": {"mean": 1.0}},
        "request_latency": {"successful": {"median": 1.0, "percentiles": {"p95": 1.0}}},
        "time_to_first_token_ms": {
            "successful": {
                "median": 1.0,
                "percentiles": dict.fromkeys(("p10", "p25", "p50", "p75", "p90", "p95"), 1.0),
            }
        },
        "inter_token_latency_ms": {
            "successful": {
                "median": 1.0,
                "percentiles": dict.fromkeys(("p10", "p25", "p50", "p75", "p90", "p95"), 1.0),
            }
        },
        "time_per_output_token_ms": {"successful": {"median": 1.0, "percentiles": {"p95": 1.0}}},
    },
}


def _write_payload(path: Path, *, spec: dict, args: dict | None = None) -> None:
    payload: dict = {"benchmarks": [_MINIMAL_BENCHMARK], "config": {"spec": spec}}
    if args is not None:
        payload["args"] = args
    path.write_text(json.dumps(payload), encoding="utf-8")


def _extract(tmp_path: Path, *, filename: str = "benchmarks.json", **kwargs) -> dict:
    bench_file = tmp_path / filename
    _write_payload(bench_file, **kwargs)
    node = BaseTestNode(directory=tmp_path, test_labels={}, artifact_paths=[bench_file])
    extra, _ = _extract_dashboard_metrics(node)
    return extra


def test_tokens_from_config_spec(tmp_path: Path) -> None:
    extra = _extract(
        tmp_path,
        spec={"data": [{"prompt_tokens": 2048, "output_tokens": 512}]},
    )
    assert extra["prompt_toks"] == 2048
    assert extra["output_toks"] == 512


def test_tokens_from_default_benchmark_filename(tmp_path: Path) -> None:
    extra = _extract(
        tmp_path,
        filename="benchmarks-default.json",
        spec={"data": [{"prompt_tokens": 2048, "output_tokens": 512}]},
    )
    assert extra["prompt_toks"] == 2048
    assert extra["output_toks"] == 512


def test_dashboard_metrics_include_job_mlflow_destination(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        dashboard,
        "_read_job_mlflow_destination",
        lambda: {"run_id": "job-run", "experiment_id": "264"},
    )

    benchmark_file = tmp_path / "benchmarks-default.json"
    _write_payload(
        benchmark_file,
        spec={"data": [{"prompt_tokens": 2048, "output_tokens": 512}]},
    )
    node = BaseTestNode(
        directory=tmp_path,
        test_labels={},
        artifact_paths=[benchmark_file],
        test_path=Path("benchmark"),
    )
    result = enrich_guidellm_parse_result(
        ParseResult(
            records=[
                UnifiedResultRecord(
                    test_base_path="benchmark",
                    distinguishing_labels={},
                    metrics={},
                    run_identity={"guidellm": True},
                )
            ]
        ),
        [node],
    )

    metrics = result.records[0].metrics
    assert metrics["mlflow_run_id"] == "job-run"
    assert metrics["mlflow_experiment_id"] == "264"


def test_request_type_from_config_spec(tmp_path: Path) -> None:
    extra = _extract(
        tmp_path,
        spec={"backend": {"request_format": "/v1/completions"}},
    )
    assert extra["request_type"] == "/v1/completions"


def test_args_preferred_over_config_spec(tmp_path: Path) -> None:
    extra = _extract(
        tmp_path,
        spec={
            "data": [{"prompt_tokens": 999, "output_tokens": 999}],
            "backend": {"request_format": "/v1/chat/completions"},
        },
        args={
            "data": [{"prompt_tokens": 128, "output_tokens": 64}],
            "request_type": "/v1/completions",
        },
    )
    assert extra["prompt_toks"] == 128
    assert extra["output_toks"] == 64
    assert extra["request_type"] == "/v1/completions"


def test_results_marked_skip_from_postprocessing_are_not_benchmark_artifacts(
    tmp_path: Path,
) -> None:
    results = tmp_path / "000__run_guidellm_benchmark/results"
    results.mkdir(parents=True)
    benchmark_file = results / "benchmarks-default.json"
    assert dashboard.is_benchmarks_artifact(benchmark_file)

    (results / SKIP_FROM_POSTPROCESSING_MARKER).write_text("", encoding="utf-8")
    assert not dashboard.is_benchmarks_artifact(benchmark_file)


def test_aggregate_replica_curve_keeps_highest_max() -> None:
    x_scale = dashboard._compute_x_scale([4.0, 4.0])

    # two replicas at concurrency 4: the merged max keeps the highest observation
    assert dashboard._aggregate_replica_curve(
        [[4.0, 0.5], [4.0, 2.0]], "request_latency_max", x_scale
    ) == [[8.0, 2.0]]

    # colliding cumulated x-values resolve to the highest observation too
    assert dashboard._aggregate_replica_curve(
        [[2.0, 0.5], [4.0, 2.0], [2.0, 6.0]],
        "request_rate_max",
        {2.0: 4.0, 4.0: 4.0},
    ) == [[4.0, 6.0]]


def test_enrich_flags_replica_merged_percentiles(tmp_path: Path) -> None:
    node = BaseTestNode(
        directory=tmp_path,
        test_labels={},
        artifact_paths=[],
        test_path=Path("benchmark"),
    )
    record = UnifiedResultRecord(
        test_base_path="benchmark",
        distinguishing_labels={},
        metrics={
            "request_rate": [10.0, 12.0],
            "performance_curves": {
                "intended_concurrency": [4, 4],
                "ttft_max": [1.0, 5.0],
                "request_rate_p10": [3.0, 5.0],
                "request_latency_p90": [7.0, 11.0],
            },
        },
        run_identity={"guidellm": True},
    )

    result = enrich_guidellm_parse_result(ParseResult(records=[record]), [node])

    metrics = result.records[0].metrics
    assert metrics["performance_curves_replica_merged"] is True
    assert metrics["performance_curves"]["intended_concurrency"] == [8]
    assert metrics["performance_curves"]["ttft_max"] == [5.0]
    # request_rate means are summed into the merged level's aggregate rate
    assert metrics["request_rate"] == [22.0]
    # per-update rate percentiles merge on the cumulated scale: summed too
    assert metrics["performance_curves"]["request_rate_p10"] == [8.0]
    # latency percentiles stay per-replica averages
    assert metrics["performance_curves"]["request_latency_p90"] == [9.0]


def test_enrich_leaves_single_replica_records_unflagged(tmp_path: Path) -> None:
    node = BaseTestNode(
        directory=tmp_path,
        test_labels={},
        artifact_paths=[],
        test_path=Path("benchmark"),
    )
    record = UnifiedResultRecord(
        test_base_path="benchmark",
        distinguishing_labels={},
        metrics={
            "request_rate": [10.0, 12.0],
            "performance_curves": {
                "intended_concurrency": [4, 8],
                "ttft_max": [1.0, 5.0],
            },
        },
        run_identity={"guidellm": True},
    )

    result = enrich_guidellm_parse_result(ParseResult(records=[record]), [node])

    metrics = result.records[0].metrics
    assert "performance_curves_replica_merged" not in metrics
    assert metrics["request_rate"] == [10.0, 12.0]


# --------------------------------------------------------------------------
# Repeated-sweep iterations (test.benchmark_iterations > 1)
#
# These go through the whole plugin path — GuideLLMParser.parse() followed by
# enrich_guidellm_parse_result() — because the two halves of the metrics are
# only reconciled in enrich: the parser's curve keys and the dashboard's meet
# in one dict and are collapsed together. Asserting on the parser alone hides
# whatever enrich does to its output.
# --------------------------------------------------------------------------


def _plugin_parse(node: BaseTestNode):
    """Parse a node exactly as GuideLLMPlugin.parse() does."""
    from projects.guidellm.postprocess.guidellm.parsing.parsers import GuideLLMParser

    return enrich_guidellm_parse_result(GuideLLMParser().parse([node]), [node])


def _write_iteration_results(
    tmp_path: Path, iteration: int | None, streams: int, request_rates: list[float]
) -> list[Path]:
    """Write one execution's results — one file per replica — and its marker.

    ``iteration`` None writes no marker, like a run from before the feature.
    """
    from projects.guidellm.tests.test_postprocess_parser import _write_benchmark_file
    from projects.guidellm.toolbox.run_guidellm_benchmark import ITERATION_ID_MARKER

    results_dir = tmp_path / ("single" if iteration is None else f"iter{iteration}")
    results_dir.mkdir(parents=True, exist_ok=True)

    paths = []
    for replica, rate in enumerate(request_rates):
        path = results_dir / f"benchmarks-rate-{streams}-{replica}.json"
        _write_benchmark_file(path, streams, request_rate=rate)
        paths.append(path)

    if iteration is not None:
        (results_dir / ITERATION_ID_MARKER).write_text(f"{iteration}\n", encoding="utf-8")
    return paths


def _node(tmp_path: Path, paths: list[Path]) -> BaseTestNode:
    return BaseTestNode(
        directory=tmp_path,
        test_labels={"labels": {"guidellm_loadshape": "sweep"}},
        artifact_paths=paths,
        test_path=Path("benchmark"),
    )


def test_iterations_collapse_to_one_point_per_level(tmp_path: Path) -> None:
    """2 replicas x 2 iterations at streams=32 is ONE level at concurrency 64.

    The replicas of an execution sum (10+30=40, 50+70=120); the two iterations
    then average to 80. Merging iterations as replicas instead would report
    concurrency 128 and a summed rate of 160.
    """
    paths = _write_iteration_results(tmp_path, 1, 32, [10.0, 30.0])
    paths += _write_iteration_results(tmp_path, 2, 32, [50.0, 70.0])

    result = _plugin_parse(_node(tmp_path, paths))

    assert result.warnings == []
    metrics = result.records[0].metrics
    curves = metrics["performance_curves"]

    assert curves["intended_concurrency"] == [64]
    assert metrics["request_rate"] == [80.0]
    # 320 successful per replica -> 640 per execution -> mean 640
    assert curves["successful_requests"] == [640]
    assert curves["errored_requests"] == [4]
    # 34 input + 33 output tokens/s per replica -> 134 per execution
    assert curves["tokens_per_second"] == [134.0]
    # averaged, not summed, across both replicas and iterations
    assert curves["request_latency_median"] == [100.0]
    # per-update rate percentiles sum across replicas (12 per replica), then
    # average across the iterations: 24 in each iteration stays 24
    assert curves["request_rate_p50"] == [24.0]

    assert metrics["performance_curves_replica_merged"] is True
    assert any("repeated-sweep" in note for note in result.records[0].parse_notes)


def test_iterations_keep_every_level_of_a_multi_level_sweep(tmp_path: Path) -> None:
    """Regression: the whole sweep must survive, with un-inflated concurrency.

    1 replica x 3 iterations over levels 32 and 64. Collapsing iterations as
    replicas used to report concurrency [96, 192] and drop the second level's
    throughput to None.
    """
    paths = []
    for iteration in (1, 2, 3):
        paths += _write_iteration_results(tmp_path, iteration, 32, [10.0 * iteration])
        paths += _write_iteration_results(tmp_path, iteration, 64, [20.0 * iteration])

    result = _plugin_parse(_node(tmp_path, paths))

    assert result.warnings == []
    curves = result.records[0].metrics["performance_curves"]

    assert curves["intended_concurrency"] == [32, 64]
    # mean of (10, 20, 30) and of (20, 40, 60)
    assert result.records[0].metrics["request_rate"] == [20.0, 40.0]
    # one replica, so the level throughput is the single file's value
    assert curves["tokens_per_second"] == [67.0, 131.0]
    assert curves["request_latency_p95"] == [120.0, 120.0]
    assert None not in curves["output_tokens_per_second"]


def test_iterations_expose_per_iteration_samples(tmp_path: Path) -> None:
    """The spread lives in repeated_iterations; the curves carry only the mean."""
    paths = _write_iteration_results(tmp_path, 1, 32, [10.0, 30.0])
    paths += _write_iteration_results(tmp_path, 2, 32, [50.0, 70.0])

    metrics = _plugin_parse(_node(tmp_path, paths)).records[0].metrics
    info = metrics["repeated_iterations"]

    assert info["iteration_ids"] == [1, 2]
    assert info["levels"] == [64]
    assert info["samples"]["request_rate"] == {"1": [40.0], "2": [120.0]}
    assert info["samples"]["intended_concurrency"] == {"1": [64], "2": [64]}


def test_partial_iteration_keeps_the_level_and_marks_the_gap(tmp_path: Path) -> None:
    """A sweep that stopped early leaves a level with fewer samples.

    Iteration 1 captures levels 32 and 64, iteration 2 only 32. Level 64 keeps
    its single sample in the mean curve and shows None for iteration 2.
    """
    paths = _write_iteration_results(tmp_path, 1, 32, [40.0])
    paths += _write_iteration_results(tmp_path, 1, 64, [96.0])
    paths += _write_iteration_results(tmp_path, 2, 32, [80.0])

    metrics = _plugin_parse(_node(tmp_path, paths)).records[0].metrics

    assert metrics["performance_curves"]["intended_concurrency"] == [32, 64]
    assert metrics["request_rate"] == [60.0, 96.0]  # (40+80)/2, then the lone 96
    assert metrics["repeated_iterations"]["samples"]["request_rate"] == {
        "1": [40.0, 96.0],
        "2": [80.0, None],
    }


def test_partial_iteration_reports_the_full_level_concurrency(tmp_path: Path) -> None:
    """A lost replica must not turn the level's concurrency into an average.

    Iteration 1 runs 2 replicas at streams=32 (level 64), iteration 2 only 1.
    Averaging the per-iteration totals would report a concurrency of 48.
    """
    paths = _write_iteration_results(tmp_path, 1, 32, [10.0, 30.0])
    paths += _write_iteration_results(tmp_path, 2, 32, [50.0])

    metrics = _plugin_parse(_node(tmp_path, paths)).records[0].metrics

    assert metrics["performance_curves"]["intended_concurrency"] == [64]
    assert metrics["request_rate"] == [45.0]  # (10+30) and 50 -> mean 45


def test_single_iteration_is_unchanged(tmp_path: Path) -> None:
    """Without markers the replica merge behaves exactly as before."""
    paths = _write_iteration_results(tmp_path, None, 32, [10.0, 30.0])

    metrics = _plugin_parse(_node(tmp_path, paths)).records[0].metrics

    assert metrics["performance_curves"]["intended_concurrency"] == [64]
    assert metrics["request_rate"] == [40.0]  # summed across replicas, not averaged
    assert "repeated_iterations" not in metrics
    assert "iteration_ids" not in metrics


def test_marker_on_every_results_dir_is_not_a_repeated_sweep(tmp_path: Path) -> None:
    """One iteration, written with its marker, is still a plain single run."""
    paths = _write_iteration_results(tmp_path, 1, 32, [10.0, 30.0])

    metrics = _plugin_parse(_node(tmp_path, paths)).records[0].metrics

    assert metrics["performance_curves"]["intended_concurrency"] == [64]
    assert metrics["request_rate"] == [40.0]
    assert "repeated_iterations" not in metrics


def test_malformed_marker_warns_once_and_defaults_to_iteration_one(tmp_path: Path) -> None:
    """An unreadable marker is reported, not silently dropped."""
    from projects.guidellm.toolbox.run_guidellm_benchmark import ITERATION_ID_MARKER

    paths = _write_iteration_results(tmp_path, None, 32, [10.0, 30.0])
    (paths[0].parent / ITERATION_ID_MARKER).write_text("not-a-number\n", encoding="utf-8")

    result = _plugin_parse(_node(tmp_path, paths))

    marker_warnings = [w for w in result.warnings if "Malformed iteration marker" in w]
    # two replica files share one results directory: one warning, not two
    assert len(marker_warnings) == 1
    metrics = result.records[0].metrics
    assert "repeated_iterations" not in metrics
    assert metrics["performance_curves"]["intended_concurrency"] == [64]
