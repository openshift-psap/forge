from pathlib import Path

import yaml

from projects.core.library.config import Config
from projects.mlflow.orchestration.ci import _validate_pipeline_spec

ORCHESTRATION = Path(__file__).parents[1] / "orchestration"


def _yaml(relative_path):
    return yaml.safe_load((ORCHESTRATION / relative_path).read_text())


def test_source_presets_route_results_to_separate_experiments():
    presets = _yaml("presets.d/presets.yaml")
    caliper = _yaml("config.d/caliper.yaml")

    assert caliper["export"]["backend"]["mlflow"]["config"]["workspace"] == "mlflow-nightly"
    assert (
        caliper["export"]["backend"]["mlflow"]["config"]["experiment"]
        == "forge-mlflow-trace-reply-midstream"
    )
    assert (
        presets["upstream"]["caliper.export.backend.mlflow.config.experiment"]
        == "forge-mlflow-trace-reply-upstream"
    )
    assert (
        presets["downstream"]["caliper.export.backend.mlflow.config.experiment"]
        == "forge-mlflow-trace-reply-downstream"
    )
    assert presets["midstream"]["extends"] == ["mlflow-benchmark"]
    assert presets["upstream"]["extends"] == ["mlflow-benchmark"]


def test_nightly_matrix_uses_fixed_iops_storage_class():
    presets = _yaml("presets.d/presets.yaml")

    assert (
        presets["nightly-matrix-upstream"]["platform.storage_class"] == "ibmc-vpc-block-10iops-tier"
    )


def test_postgresql_and_k6_images_are_pinned_by_digest():
    defaults = yaml.safe_load(
        (ORCHESTRATION.parent / "toolbox/apply_infra/images.yaml").read_text()
    )
    images = _yaml("config.d/images.yaml")

    assert "@sha256:" in defaults["postgresql"]
    assert "@sha256:" in images["k6"]


def test_pr_testing_preset_collects_pr_run_settings():
    presets = _yaml("presets.d/presets.yaml")
    preset = presets["pr-testing"]

    assert preset["extends"] == ["upstream"]
    assert preset["test.agents"] == 1024
    assert preset["platform.replicas"] == 1
    assert preset["platform.storage_class"] == "ibmc-vpc-block-10iops-tier"
    assert preset["caliper.postprocess.s3.import.enabled"] is False
    assert preset["caliper.postprocess.s3.export.enabled"] is False
    assert preset["caliper.postprocess.analyze.enabled"] is False
    assert preset["caliper.export.backend.mlflow.config.workspace"] == "ashtarkb"
    assert preset["caliper.export.backend.mlflow.config.experiment"] == "mlflow-testing-prs"


def test_nightly_status_presets_use_distinct_experiments_and_sources():
    presets = _yaml("presets.d/presets.yaml")

    for source in ("upstream", "midstream", "downstream"):
        preset = presets[f"nightly-status-{source}"]
        assert preset["nightly.source"] == source
        assert (
            preset["caliper.export.backend.mlflow.config.experiment"] == f"nightly-status-{source}"
        )


def test_nightly_status_presets_select_the_shared_handler_child_settings():
    preset_config = Config(ORCHESTRATION / "config.yaml")
    preset_config.config["presets"] = _yaml("presets.d/presets.yaml")

    midstream = preset_config.resolve_preset("nightly-status-midstream")
    assert midstream["nightly.source"] == "midstream"
    assert midstream["nightly.forge.args"] == ["nightly-matrix-midstream"]
    assert midstream["nightly.forge.version_key"].endswith("mlflow_image_digest")

    upstream = preset_config.resolve_preset("nightly-status-upstream")
    assert upstream["nightly.source"] == "upstream"
    assert upstream["nightly.forge.args"] == ["nightly-matrix-upstream"]
    assert upstream["nightly.forge.version_key"].endswith("mlflow_commit_sha")


def test_midstream_uses_stable_tags_while_receiver_pins_mlflow_digest():
    presets = _yaml("presets.d/presets.yaml")
    nightly = _yaml("config.d/nightly.yaml")
    midstream = presets["midstream"]

    assert midstream["platform.mode"] == "standalone"
    assert midstream["images.operator"] == "quay.io/opendatahub/mlflow-operator:odh-stable"
    assert midstream["images.mlflow"] == "quay.io/opendatahub/mlflow:odh-stable"
    assert nightly["source"] == "midstream"
    assert nightly["sources"]["midstream"]["receiver"]["tag"] == "odh-stable"
    assert nightly["sources"]["midstream"]["verifier"]["version_parameter"] == "mlflow_image_digest"
    assert "forge" not in nightly["sources"]["midstream"]
    assert "forge" not in nightly["sources"]["upstream"]
    assert nightly["forge"]["args"] == ["nightly-matrix-midstream"]
    assert presets["nightly-status-midstream"]["nightly.forge.args"] == ["nightly-matrix-midstream"]
    assert presets["nightly-status-upstream"]["nightly.forge.args"] == ["nightly-matrix-upstream"]


def test_ibm_cloud_pipeline_accepts_source_workload_presets(monkeypatch, tmp_path):
    config_path = tmp_path / "config.yaml"
    config_path.write_text("presets: {}\n")
    preset_config = Config(config_path)
    preset_config.load_presets(ORCHESTRATION / "presets.d")
    monkeypatch.setattr("projects.mlflow.orchestration.ci.config.project", preset_config)
    for preset in (
        "midstream",
        "upstream",
        "one-agent-midstream",
        "one-agent-upstream",
        "lot-agent-midstream",
        "lot-agent-upstream",
        "full-matrix-midstream",
        "full-matrix-upstream",
        "nightly-matrix-midstream",
        "nightly-matrix-upstream",
    ):
        _validate_pipeline_spec(
            {
                "pipeline": "forge-cloud-cluster",
                "clusterless": True,
                "executionEngine": {"forge": {"args": [preset]}},
            }
        )


def test_workload_presets_extend_each_source_with_requested_agent_counts():
    presets = _yaml("presets.d/presets.yaml")
    full_matrix = [1, 2, 4, 8, 16, 32, 64, 128, 256, 512, 1024, 2048]

    for source in ("upstream", "midstream"):
        assert presets[f"one-agent-{source}"]["extends"] == [source]
        assert presets[f"one-agent-{source}"]["test.agents"] == 1
        assert presets[f"one-agent-{source}"]["test.matrix_benchmarking.dimensions"] == {
            "test.agents": [1],
            "platform.replicas": [1],
        }
        assert presets[f"lot-agent-{source}"]["extends"] == [source]
        assert presets[f"lot-agent-{source}"]["test.agents"] == 128
        assert presets[f"lot-agent-{source}"]["test.matrix_benchmarking.dimensions"] == {
            "test.agents": [128],
            "platform.replicas": [1],
        }
        assert (
            presets[f"full-matrix-{source}"]["test.matrix_benchmarking.dimensions"]["test.agents"]
            == full_matrix
        )
        assert presets[f"full-matrix-{source}"]["test.matrix_benchmarking.dimensions"][
            "platform.replicas"
        ] == [1]

    nightly = presets["nightly-matrix"]
    assert nightly["test.matrix_benchmarking.dimensions"]["test.agents"] == [1, 2, 4, 8, 16]
    assert presets["nightly-matrix-midstream"]["extends"] == ["midstream", "nightly-matrix"]
    assert presets["nightly-matrix-upstream"]["extends"] == ["upstream", "nightly-matrix"]
    resolved = Config(ORCHESTRATION / "config.yaml")
    resolved.config["presets"] = presets
    assert resolved.resolve_preset("nightly-matrix-midstream")[
        "test.matrix_benchmarking.dimensions"
    ]["test.agents"] == [1, 2, 4, 8, 16]
    assert resolved.resolve_preset("nightly-matrix-upstream")[
        "test.matrix_benchmarking.dimensions"
    ] == {
        "test.agents": [64, 128, 256, 512, 1024, 2048],
        "platform.replicas": [1],
    }
    assert not {"standalone", "nightly", "midstream-nightly", "upstream-nightly"} & set(presets)


def test_nightly_child_enables_chai_regression_prompt():
    notifications = _yaml("config.d/notifications.yaml")
    nightly = _yaml("config.d/nightly.yaml")

    assert notifications["slack"]["allow_chai"] is False
    assert notifications["slack"]["chai_user_id"] == "U0AKNPBBVT7"
    prompt = notifications["slack"]["chai_prompt"]
    assert "use the lessons learned for mlflow regression testing" in prompt
    assert "kpis that regressed" in prompt
    assert nightly["forge"]["configOverrides"] == {"notifications.slack.allow_chai": True}
