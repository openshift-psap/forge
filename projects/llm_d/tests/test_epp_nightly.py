import gzip
import json

import pytest

from projects.caliper.cli.s3_export import build_s3_prefix
from projects.caliper.engine.kpi.analyze import run_kpi_analysis
from projects.caliper.orchestration.postprocess_config import CaliperOrchestrationPostprocessConfig
from projects.core.library import config, env
from projects.core.notifications.provider import NotificationContext
from projects.llm_d.orchestration import nightly_slack
from projects.llm_d.postprocess.llm_d.nightly_kpis import (
    AFFINITY_COUNTER,
    PROMPT_COUNTER,
    _prometheus_kpis,
)


def test_gemma_nightly_configures_s3_baseline_and_slack(tmp_path, monkeypatch):
    monkeypatch.setenv("ARTIFACT_DIR", str(tmp_path))
    env.init()
    monkeypatch.setattr(config, "project", None)
    config.write_variables_override(presets=["gemma-nightly"])
    config.init(env.FORGE_HOME / "projects/llm_d/orchestration", apply_cluster_config=False)

    project = config.project
    postprocess = CaliperOrchestrationPostprocessConfig.model_validate(
        project.get_config("caliper.postprocess")
    )
    assert postprocess.plugin_module == "projects.llm_d.postprocess.llm_d.nightly_kpis"
    assert postprocess.s3.bucket == "psap-dashboard-data"
    assert (
        build_s3_prefix(postprocess.s3.instance, postprocess.s3.directory) == "llm_d/epp-nightly/"
    )
    assert postprocess.s3.import_.max_downloads == 1
    assert postprocess.s3.import_.include_kpis_json and postprocess.s3.export.enabled
    assert not postprocess.analyze.fail_on_regression
    provider = nightly_slack.EppNightlySlackProvider()
    assert provider.get_channel_id() == "C0B9T6JUW74"
    assert provider.should_notify(NotificationContext({}, "completed", "llm_d"))


def test_nightly_compares_when_recipe_or_workload_changes_on_same_image(tmp_path):
    def write_kpis(path, run_id, workload, serving, ttft):
        path.write_text(
            json.dumps(
                {
                    "schema_version": "2",
                    "tests": [
                        {
                            "run_id": run_id,
                            "labels": {
                                "epp_image_digest": "sha256:same-image",
                                "run_uuid": run_id,
                                "workload_config": workload,
                                "serving_config": serving,
                            },
                            "kpis": [
                                {"kpi_id": "ttft_p95", "value": ttft, "higher_is_better": False}
                            ],
                        }
                    ],
                }
            )
        )

    history = tmp_path / "history"
    history.mkdir()
    current = tmp_path / "kpis.json"
    report = tmp_path / "kpi_analyze.json"
    write_kpis(history / "kpis.json", "previous", "workload-a", "recipe-a", 100)
    write_kpis(current, "current", "workload-b", "recipe-b", 120)

    run_kpi_analysis(current, history, report, "projects.llm_d.postprocess.llm_d.nightly_kpis")

    (result,) = json.loads(report.read_text())["results"]
    assert result["verdict"] == "REGRESSION"
    assert result["baseline_values"][0]["comparison_keys"]["run_uuid"] == "previous"


def test_prometheus_kpis_use_both_pods_and_keep_zero(tmp_path):
    dump = tmp_path / "open_metrics.gz"
    series = [
        (PROMPT_COUNTER, 'pod="model-a",source="local_compute"', 100, 150),
        (PROMPT_COUNTER, 'pod="model-a",source="local_cache_hit"', 100, 250),
        (PROMPT_COUNTER, 'pod="model-b",source="local_compute"', 20, 170),
        (PROMPT_COUNTER, 'pod="model-b",source="local_cache_hit"', 50, 100),
        (f"kserve_{PROMPT_COUNTER}", 'pod="model-b",source="local_cache_hit"', 50, 100),
        (AFFINITY_COUNTER, 'pod="router",outcome="sticky"', 50, 140),
        (AFFINITY_COUNTER, 'pod="router",outcome="no_match"', 11, 21),
        (AFFINITY_COUNTER, 'pod="some-other-router",outcome="load_override"', 2, 222),
    ]
    with gzip.open(dump, "wt") as file:
        for metric, labels, previous, current in series:
            file.write(f"{metric}{{{labels}}} {previous} 100\n{metric}{{{labels}}} {current} 110\n")
    records = _prometheus_kpis(dump, 100, 111, {"model-a", "model-b"}, {"router"})
    kpis = {record.kpi_id: record.value for record in records}
    assert kpis["vllm_local_cache_hit_share"] == pytest.approx(0.5)
    assert kpis["affinity_sticky_share"] == pytest.approx(0.9)
    assert kpis["affinity_load_override_share"] == 0
    assert kpis["affinity_load_override_decisions"] == 0

    assert _prometheus_kpis(dump, 112, 120, {"model-a", "model-b"}, {"router"}) == []


def test_slack_posts_improvements_and_regressions_in_reply(monkeypatch):
    def result(name, before, after, verdict):
        return {
            "kpi_id": name,
            "unit": "ms" if name == "ttft_p95" else "count",
            "verdict": verdict,
            "higher_is_better": False,
            "current_value": {
                "value": after,
                "comparison_keys": {"epp_image_digest": "sha256:new"},
            },
            "baseline_values": [
                {"value": before, "comparison_keys": {"epp_image_digest": "sha256:old"}}
            ],
            "details": {
                "baseline_mean": before,
                "relative_change": (after - before) / before if before else 0,
            },
        }

    report = {
        "overall": {"verdict": "REGRESSION_DETECTED"},
        "results": [
            result("ttft_p95", 100, 80, "PASS"),
            result("failed_requests", 0, 1, "REGRESSION"),
        ],
    }
    monkeypatch.setattr(nightly_slack, "load_analyze_report", lambda _context: report)
    provider = nightly_slack.EppNightlySlackProvider()
    context = NotificationContext({}, "completed", "llm_d", pr_number="561")
    assert provider.get_thread_anchor(context) is None
    assert "2 significant change(s)" in provider.format_message(context)
    assert "failed requests" not in provider.format_message(context)
    (reply,) = provider.format_thread_replies(context)
    assert "Improvement" in reply and "-20.0%" in reply
    assert "Regression" in reply and "increase from zero" in reply
