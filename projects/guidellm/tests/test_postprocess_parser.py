from __future__ import annotations

import json
from pathlib import Path

from projects.caliper.engine.model import BaseTestNode
from projects.guidellm.postprocess.guidellm.parsing.parsers import GuideLLMParser
from projects.guidellm.toolbox.run_guidellm_benchmark import SKIP_FROM_POSTPROCESSING_MARKER


def _write_benchmark_file(
    path: Path,
    streams: int,
    request_rate: float | None = None,
    legacy_input_metric_name: bool = False,
) -> None:
    # Use provided request_rate or default to 1.5 * streams for variation
    effective_rate = request_rate if request_rate is not None else 1.5 * streams

    # Create different token rates based on streams for ordering verification
    input_tokens_rate = 2.0 + streams  # e.g., 10, 18, 34 for streams 8, 16, 32
    output_tokens_rate = 1.0 + streams  # e.g., 9, 17, 33 for streams 8, 16, 32

    # guidellm v0.8+ emits prompt_tokens_per_second; older releases used
    # input_tokens_per_second for the same metric
    input_metric_name = (
        "input_tokens_per_second" if legacy_input_metric_name else "prompt_tokens_per_second"
    )

    payload = {
        "args": {"rate": streams},
        "metadata": {"label": f"rate-{streams}"},
        "benchmarks": [
            {
                "config": {"strategy": {"type_": "concurrent", "streams": streams}},
                "scheduler": {"state": {"start_time": 0, "end_time": 10}},
                "request_totals": {"successful": streams * 10, "errored": 2},
                "metrics": {
                    "requests_per_second": {
                        "successful": {
                            "mean": effective_rate,
                            "max": 42.0,
                            "percentiles": {
                                "p10": 4.0,
                                "p25": 8.0,
                                "p50": 12.0,
                                "p75": 16.0,
                                "p90": 20.0,
                            },
                        }
                    },
                    input_metric_name: {"successful": {"mean": input_tokens_rate}},
                    "output_tokens_per_second": {
                        "successful": {"mean": output_tokens_rate, "max": 99.0}
                    },
                    "request_latency": {
                        "successful": {
                            "median": 100.0,
                            "max": 150.0,
                            "percentiles": {"p95": 120.0},
                        }
                    },
                    "time_to_first_token_ms": {
                        "successful": {
                            "median": 10.0,
                            "max": 14.0,
                            "percentiles": {
                                "p10": 8.0,
                                "p25": 9.0,
                                "p50": 10.0,
                                "p75": 11.0,
                                "p90": 12.0,
                                "p95": 13.0,
                            },
                        }
                    },
                    "inter_token_latency_ms": {
                        "successful": {
                            "median": 5.0,
                            "percentiles": {
                                "p10": 4.0,
                                "p25": 4.5,
                                "p50": 5.0,
                                "p75": 5.5,
                                "p90": 6.0,
                                "p95": 6.5,
                            },
                        }
                    },
                    "time_per_output_token_ms": {
                        "successful": {"median": 7.0, "percentiles": {"p95": 8.0}}
                    },
                },
            }
        ],
    }
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_parser_accepts_rate_split_benchmark_files(tmp_path: Path) -> None:
    test_dir = tmp_path / "run"
    test_dir.mkdir()
    file_a = test_dir / "benchmarks-rate-32.json"
    file_b = test_dir / "benchmarks-rate-64.json"
    _write_benchmark_file(file_a, 32)
    _write_benchmark_file(file_b, 64)

    parser = GuideLLMParser()
    node = BaseTestNode(
        directory=test_dir,
        test_labels={"labels": {"guidellm_loadshape": "multi-turn"}},
        artifact_paths=[file_b, file_a],
    )

    result = parser.parse([node])

    assert result.warnings == []
    assert len(result.records) == 1

    # Check that both rate configurations are present in the performance curves
    record = result.records[0]
    curves = record.metrics["performance_curves"]
    assert curves["intended_concurrency"] == [32, 64]
    assert record.run_identity == {"guidellm": True}


def test_parser_orders_by_intended_concurrency_not_request_rate(tmp_path: Path) -> None:
    """Test that benchmarks are ordered by intended_concurrency even when request_rate order differs."""
    test_dir = tmp_path / "run"
    test_dir.mkdir()

    # Create benchmarks where request_rate order differs from intended_concurrency order
    # intended_concurrency: 8, 16, 32 (ascending)
    # request_rate: 100, 50, 75 (not ascending)
    file_a = test_dir / "benchmarks-rate-8.json"
    file_b = test_dir / "benchmarks-rate-16.json"
    file_c = test_dir / "benchmarks-rate-32.json"

    _write_benchmark_file(file_a, streams=8, request_rate=100.0)  # highest rate, lowest concurrency
    _write_benchmark_file(file_b, streams=16, request_rate=50.0)  # lowest rate, middle concurrency
    _write_benchmark_file(file_c, streams=32, request_rate=75.0)  # middle rate, highest concurrency

    parser = GuideLLMParser()
    node = BaseTestNode(
        directory=test_dir,
        test_labels={"labels": {"guidellm_loadshape": "multi-turn"}},
        artifact_paths=[file_a, file_b, file_c],
    )

    result = parser.parse([node])

    assert result.warnings == []
    assert len(result.records) == 1

    # Check that curves are ordered by intended_concurrency (8, 16, 32) not request_rate (50, 75, 100)
    record = result.records[0]
    curves = record.metrics["performance_curves"]

    # Verify intended_concurrency curve follows intended order
    assert curves["intended_concurrency"] == [8, 16, 32]

    # Verify tokens_per_second curve follows intended_concurrency order (not rate order)
    # For streams 8: input_tokens=10, output_tokens=9 → total=19
    # For streams 16: input_tokens=18, output_tokens=17 → total=35
    # For streams 32: input_tokens=34, output_tokens=33 → total=67
    # Should be ordered by streams (8, 16, 32), not by request_rate (50, 75, 100)
    assert curves["tokens_per_second"] == [19.0, 35.0, 67.0]

    # Verify request rates are in intended_concurrency order, not ascending rate order
    request_rates = record.metrics["request_rate"]
    assert request_rates == [
        100.0,
        50.0,
        75.0,
    ]  # Rates in intended_concurrency order (8→100, 16→50, 32→75)


def test_parser_emits_exact_request_totals_curves(tmp_path: Path) -> None:
    """Parser-built records carry exact successful/errored counts from request totals."""
    test_dir = tmp_path / "run"
    test_dir.mkdir()
    benchmark = test_dir / "benchmarks-rate-32.json"
    _write_benchmark_file(benchmark, streams=32)

    parser = GuideLLMParser()
    node = BaseTestNode(
        directory=test_dir,
        test_labels={"labels": {"guidellm_loadshape": "concurrent"}},
        artifact_paths=[benchmark],
    )

    result = parser.parse([node])

    assert result.warnings == []
    curves = result.records[0].metrics["performance_curves"]
    assert curves["successful_requests"] == [320]
    assert curves["errored_requests"] == [2]


def test_parser_falls_back_to_legacy_input_tokens_metric_name(tmp_path: Path) -> None:
    """Older guidellm releases emit input_tokens_per_second instead of prompt_tokens_per_second."""
    test_dir = tmp_path / "run"
    test_dir.mkdir()
    benchmark = test_dir / "benchmarks-rate-32.json"
    _write_benchmark_file(benchmark, streams=32, legacy_input_metric_name=True)

    parser = GuideLLMParser()
    node = BaseTestNode(
        directory=test_dir,
        test_labels={"labels": {"guidellm_loadshape": "concurrent"}},
        artifact_paths=[benchmark],
    )

    result = parser.parse([node])

    assert result.warnings == []
    curves = result.records[0].metrics["performance_curves"]
    # For streams 32: input_tokens=34, output_tokens=33 → total=67
    assert curves["tokens_per_second"] == [67.0]


def test_parser_excludes_results_marked_skip_from_postprocessing(tmp_path: Path) -> None:
    """A GuideLLM run marked skip_from_postprocessing (burn-in) must not add a point."""
    test_dir = tmp_path / "001__llmd__concurrent-1k-1k"
    burnin = test_dir / "006__burnin/000__run_guidellm_benchmark/results/benchmarks-default.json"
    measured = (
        test_dir
        / "008__benchmark_concurrent-1k-1k/000__run_guidellm_benchmark/results"
        / "benchmarks-default.json"
    )
    burnin.parent.mkdir(parents=True)
    measured.parent.mkdir(parents=True)
    _write_benchmark_file(burnin, 200)
    (burnin.parent / SKIP_FROM_POSTPROCESSING_MARKER).write_text("", encoding="utf-8")
    _write_benchmark_file(measured, 50)

    parser = GuideLLMParser()
    node = BaseTestNode(
        directory=test_dir,
        test_labels={"labels": {"guidellm_loadshape": "concurrent"}},
        artifact_paths=[burnin, measured],
    )

    result = parser.parse([node])

    assert result.warnings == []
    assert result.records[0].metrics["performance_curves"]["intended_concurrency"] == [50]


def test_ai_eval_export_excludes_results_marked_skip_from_postprocessing(tmp_path: Path) -> None:
    from projects.guidellm.postprocess.guidellm.plugin import get_plugin

    burnin = tmp_path / "006__burnin/000__run_guidellm_benchmark/results/benchmarks-default.json"
    measured = (
        tmp_path / "008__benchmark/000__run_guidellm_benchmark/results/benchmarks-default.json"
    )
    for path in (burnin, measured):
        path.parent.mkdir(parents=True)
        _write_benchmark_file(path, 50)
    (burnin.parent / SKIP_FROM_POSTPROCESSING_MARKER).write_text("", encoding="utf-8")

    files = get_plugin().get_ai_data_artifact_files_for_test(tmp_path)

    assert str(measured.relative_to(tmp_path)) in files
    assert str(burnin.relative_to(tmp_path)) not in files


def test_parser_extracts_rate_percentiles_and_maxima(tmp_path: Path) -> None:
    """RPS percentiles/max and latency/ttft/token maxima must reach the curves."""
    test_dir = tmp_path / "run"
    test_dir.mkdir()
    file = test_dir / "benchmarks-rate-32.json"
    _write_benchmark_file(file, 32)

    parser = GuideLLMParser()
    node = BaseTestNode(
        directory=test_dir,
        test_labels={"labels": {"guidellm_loadshape": "multi-turn"}},
        artifact_paths=[file],
    )

    result = parser.parse([node])
    assert result.warnings == []
    curves = result.records[0].metrics["performance_curves"]

    assert curves["request_rate_p10"] == [4.0]
    assert curves["request_rate_p50"] == [12.0]
    assert curves["request_rate_p90"] == [20.0]
    assert curves["request_rate_max"] == [42.0]
    assert curves["request_latency_max"] == [150.0]
    assert curves["ttft_max"] == [0.014]  # reported in ms, stored in seconds
    assert curves["output_tokens_per_second_max"] == [99.0]
