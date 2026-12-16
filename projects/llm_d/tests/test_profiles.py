from __future__ import annotations

import base64
import json
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from projects.core.library import config as core_config
from projects.core.library import env
from projects.llm_d.orchestration import ci as llmd_ci
from projects.llm_d.orchestration import runtime_config, test_phase
from projects.llm_d.orchestration.render_inference_service import (
    _apply_workload_node_selector,
    render_inference_service_from_parts,
)
from projects.rhoai.library import deploy as rhoai_deploy

PROJECT_ORCHESTRATION_DIR = Path(__file__).resolve().parents[1] / "orchestration"


@pytest.fixture(autouse=True)
def _reset_project_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ARTIFACT_DIR", str(tmp_path / "artifacts"))
    env.init()
    core_config.project = None
    yield
    core_config.project = None


def _init_project_config() -> None:
    core_config.init(PROJECT_ORCHESTRATION_DIR, apply_cluster_config=False)


def test_deployment_presets_resolve_deployments() -> None:
    _init_project_config()

    core_config.project.apply_preset("deployment-approximate-prefix-cache")
    assert runtime_config.get_deployment_profile_name() == "approximate-prefix-cache"

    core_config.project.apply_preset("deployment-precise-prefix-cache")
    assert runtime_config.get_deployment_profile_name() == "precise-prefix-cache"

    core_config.project.apply_preset("deployment-distributed-default")
    assert runtime_config.get_deployment_profile_name() == "distributed-default"


def test_release_deployment_profiles_have_expected_shape() -> None:
    _init_project_config()

    core_config.project.set_config("runtime.deployment_profile", "release-approximate-prefix-cache")
    approximate = runtime_config.get_deployment_profile()
    core_config.project.set_config("runtime.deployment_profile", "release-precise-prefix-cache")
    precise = runtime_config.get_deployment_profile()
    core_config.project.set_config("runtime.deployment_profile", "release-distributed-default")
    distributed = runtime_config.get_deployment_profile()

    for profile in (approximate, precise, distributed):
        assert profile["replicas"] == 4
        assert profile["tensor_parallelism"] == 2

    assert isinstance(approximate["scheduler"], dict)
    assert isinstance(precise["scheduler"], dict)
    assert distributed["scheduler"] == {}


@pytest.mark.parametrize(
    ("preset", "model_name", "replicas", "tensor_parallelism", "peak_prefill_throughput"),
    [
        ("cpt-release-testing-gpt-oss-120b", "openai/gpt-oss-120b", 4, 2, 55928),
        (
            "cpt-release-testing-gemma-4-26b-fp8",
            "RedHatAI/gemma-4-26B-A4B-it-FP8-dynamic",
            8,
            1,
            60040,
        ),
    ],
)
def test_default_3_6ga_uses_model_topology(
    preset: str,
    model_name: str,
    replicas: int,
    tensor_parallelism: int,
    peak_prefill_throughput: int,
) -> None:
    _init_project_config()
    core_config.project.apply_preset(preset)
    assert (
        core_config.project.get_config("runtime.router.peak_prefill_throughput", print=False)
        == peak_prefill_throughput
    )
    if preset == "cpt-release-testing-gemma-4-26b-fp8":
        assert runtime_config.get_deployment_profile_name() == "default-3.6GA"
    core_config.project.set_config("runtime.deployment_profile", "default-3.6GA")
    core_config.project.set_config("model_cache.enabled", False)

    profile = runtime_config.get_deployment_profile()
    assert profile["replicas"] == replicas
    assert profile["tensor_parallelism"] == tensor_parallelism

    manifest = render_inference_service_from_parts(
        config_dir=PROJECT_ORCHESTRATION_DIR,
        namespace="forge-llm-d",
        inference_service=runtime_config.get_platform_config()["inference_service"],
        model_name=runtime_config.get_model_name(),
        model_slug=runtime_config.get_model_slug(),
        deployment_profile=profile,
        model_cache=runtime_config.get_model_cache_config(),
    )
    assert manifest["spec"]["model"]["name"] == model_name
    assert manifest["spec"]["replicas"] == replicas
    assert manifest["spec"]["parallelism"]["tensor"] == tensor_parallelism
    gpu_requests = manifest["spec"]["template"]["containers"][0]["resources"]["requests"]
    assert gpu_requests["nvidia.com/gpu"] == str(tensor_parallelism)

    vllm_args = next(
        item["value"]
        for item in manifest["spec"]["template"]["containers"][0]["env"]
        if item["name"] == "VLLM_ADDITIONAL_ARGS"
    )
    gemma_args = (
        "--kv-cache-dtype=fp8",
        "--reasoning-parser=gemma4",
        "--tool-call-parser=gemma4",
        "--enable-auto-tool-choice",
    )
    for arg in gemma_args:
        assert (arg in vllm_args) == (preset == "cpt-release-testing-gemma-4-26b-fp8")

    scheduler_args = manifest["spec"]["router"]["scheduler"]["template"]["containers"][0]["args"]
    scheduler_config = yaml.safe_load(scheduler_args[-1])
    prefix_affinity = next(
        plugin
        for plugin in scheduler_config["plugins"]
        if plugin["type"] == "prefix-cache-affinity-filter"
    )
    assert prefix_affinity["parameters"]["peakPrefillThroughput"] == peak_prefill_throughput


def test_active_profile_inference_service_name_matches_rendered_name() -> None:
    _init_project_config()
    core_config.project.set_config("runtime.deployment_profile", "precise-prefix-cache")

    assert runtime_config.get_inference_service_name() == "llm-d-precise-prefix-cache"


@pytest.mark.parametrize(
    ("preset", "expected_deployment"),
    [
        ("smoke", "approximate-prefix-cache"),
        ("smoke-precise", "precise-prefix-cache"),
        ("smoke-default-scheduler", "distributed-default"),
        ("smoke-dashboard-csv", "approximate-prefix-cache"),
    ],
)
def test_smoke_presets_inherit_deployment_modes(preset: str, expected_deployment: str) -> None:
    _init_project_config()
    core_config.project.apply_preset(preset)
    assert runtime_config.get_deployment_profile_name() == expected_deployment
    assert runtime_config.get_model_name() == "Qwen/Qwen3-0.6B"
    # All smoke presets inherit smoke-base which sets runtime.benchmark_key: short
    assert runtime_config.get_benchmark_config() is not None


def test_smoke_dashboard_csv_preset_enables_dry_run_sync_and_test_vault(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _init_project_config()
    core_config.project.apply_preset("smoke-dashboard-csv")
    core_config.project.set_config("caliper.postprocess.s3.import.enabled", False)
    core_config.project.set_config("caliper.postprocess.s3.export.enabled", False)

    assert core_config.project.get_config("caliper.postprocess.csv_dashboard.enabled", print=False)
    assert core_config.project.get_config("caliper.postprocess.csv_dashboard.dry_run", print=False)

    calls: list[dict[str, object]] = []
    monkeypatch.setattr(llmd_ci.vault, "init", lambda **kwargs: calls.append(kwargs))
    llmd_ci.init_vaults_for_phase("test")

    assert "psap-forge-aws-s3-export" in calls[0]["mandatory_vaults"]


def test_benchmark_workloads_are_available() -> None:
    _init_project_config()

    short = core_config.project.get_config("workloads.benchmarks.short", print=False)
    concurrent = core_config.project.get_config(
        "workloads.benchmarks.concurrent-1k-1k", print=False
    )
    heavy = core_config.project.get_config("workloads.benchmarks.heavy-heterogeneous", print=False)
    multi_turn = core_config.project.get_config("workloads.benchmarks.multi-turn", print=False)

    for benchmark in (short, concurrent, heavy):
        assert benchmark["timeout_seconds"] == 3600
    assert multi_turn["timeout_seconds"] == 7200

    assert concurrent["benchconf"] == "psap-inference/concurrent-1k-1k-equal"
    assert heavy["benchconf"] == "psap-inference/concurrent-8k-800-norm"
    assert multi_turn["benchconf"] == "psap-inference/concurrent-128-128-multiturn"


def test_benchmark_resolution_applies_workload_defaults_and_per_benchmark_overrides() -> None:
    _init_project_config()

    core_config.project.set_config("runtime.benchmark_key", "concurrent-1k-1k")
    concurrent = runtime_config.get_benchmark_config()
    assert concurrent is not None
    assert concurrent["job_name"] == "guidellm-benchmark"
    assert concurrent["image"] == "ghcr.io/vllm-project/guidellm:v0.8.1"
    assert concurrent["pvc_size"] == "1Gi"
    assert concurrent["timeout_seconds"] == 3600

    core_config.project.set_config("runtime.benchmark_key", "multi-turn")
    multi_turn = runtime_config.get_benchmark_config()
    assert multi_turn is not None
    assert multi_turn["job_name"] == "guidellm-benchmark"
    assert multi_turn["image"] == "ghcr.io/vllm-project/guidellm:v0.8.1"
    assert multi_turn["pvc_size"] == "1Gi"
    assert multi_turn["timeout_seconds"] == 7200


@pytest.mark.parametrize("keep_full_benchmark_file", [False, True])
def test_guidellm_benchmark_forwards_model_and_full_result_setting(
    monkeypatch: pytest.MonkeyPatch,
    keep_full_benchmark_file: bool,
) -> None:
    _init_project_config()
    core_config.project.set_config("runtime.model_name", "openai/gpt-oss-120b")
    core_config.project.set_config("runtime.deployment_profile", "release-distributed-default")
    core_config.project.set_config("runtime.benchmark_key", "concurrent-1k-1k")
    core_config.project.set_config(
        "workloads.keep_full_benchmark_file",
        keep_full_benchmark_file,
    )
    core_config.project.set_config("prom.capture.enabled", False)

    captured: dict[str, object] = {}

    def _fake_run(**kwargs):
        captured.update(kwargs)
        return 0

    mock_config_path = Path("/mock/benchconf/config.yaml")
    monkeypatch.setattr(test_phase.run_guidellm_benchmark_command, "run", _fake_run)
    monkeypatch.setattr(
        test_phase.benchconf_lib, "resolve_config_path", lambda ref: mock_config_path
    )
    monkeypatch.setattr(test_phase.benchconf_lib, "_is_enabled", lambda: True)
    monkeypatch.setattr(test_phase.benchconf_lib, "maybe_install_custom_version", lambda: None)
    monkeypatch.setattr(test_phase.benchconf_lib, "save_version", lambda: None)

    monkeypatch.setattr(
        test_phase,
        "update_test_labels_with_timing",
        lambda _dir, _section, _event: datetime.now(UTC),
    )
    test_phase.run_guidellm_benchmark(None, endpoint_url="https://example.test/llm-d")

    assert captured["timeout"] == 3600
    assert captured["config_path"] == mock_config_path
    assert captured["keep_full_benchmark_file"] is keep_full_benchmark_file
    guidellm_args = captured["guidellm_args"]
    assert isinstance(guidellm_args, list)
    assert "--tokenizer=kind=huggingface_auto,model=openai/gpt-oss-120b" in guidellm_args


def test_release_preset_expands_benchmark_list_and_merges_workload_args() -> None:
    _init_project_config()

    core_config.project.apply_preset("cpt-release-testing-gpt-oss-120b")

    assert (
        core_config.project.get_config(
            "caliper.export.backend.mlflow.config.experiment", print=False
        )
        == "cpt-llm-d"
    )
    assert (
        core_config.project.get_config("cpt.kpi.labels.test_harness", print=False)
        == "rhoai-release"
    )

    assert core_config.project.get_config("runtime.deployment_profile", print=False) == [
        "release-distributed-default",
        "release-precise-prefix-cache",
        "release-approximate-prefix-cache",
    ]
    assert runtime_config.get_model_cache_config()["pvc"]["size"] == "300Gi"
    assert runtime_config.get_benchmark_keys() == [
        "concurrent-1k-1k",
        "heavy-heterogeneous",
        "multi-turn",
        "concurrent-8k-1k",
    ]

    run_specs = runtime_config.get_run_specs()
    for run_spec in run_specs:
        with runtime_config.activate_run_spec(run_spec):
            benchmark = runtime_config.get_benchmark_config()
            assert benchmark["args"]["backend"] == "request_format=/v1/completions"


def test_gpt_release_preset_produces_deployment_workload_matrix() -> None:
    _init_project_config()

    core_config.project.apply_preset("cpt-release-testing-gpt-oss-120b")

    run_specs = runtime_config.get_run_specs()

    assert len(run_specs) == 12
    assert {spec.benchmark_key for spec in run_specs} == {
        "concurrent-1k-1k",
        "heavy-heterogeneous",
        "multi-turn",
        "concurrent-8k-1k",
    }
    assert all(spec.model_name == "openai/gpt-oss-120b" for spec in run_specs)
    assert {spec.deployment_profile_name for spec in run_specs} == {
        "release-distributed-default",
        "release-precise-prefix-cache",
        "release-approximate-prefix-cache",
    }


def test_llama_release_preset_produces_deployment_workload_matrix() -> None:
    _init_project_config()

    core_config.project.apply_preset("cpt-release-testing-llama-33-70b")

    assert (
        core_config.project.get_config(
            "caliper.export.backend.mlflow.config.experiment", print=False
        )
        == "cpt-llm-d"
    )
    assert (
        core_config.project.get_config("cpt.kpi.labels.test_harness", print=False)
        == "rhoai-release"
    )

    run_specs = runtime_config.get_run_specs()
    assert len(run_specs) == 12
    assert {spec.deployment_profile_name for spec in run_specs} == {
        "release-distributed-default",
        "release-precise-prefix-cache",
        "release-approximate-prefix-cache",
    }
    assert {spec.benchmark_key for spec in run_specs} == {
        "concurrent-1k-1k",
        "heavy-heterogeneous",
        "multi-turn",
        "concurrent-8k-1k",
    }
    assert {spec.namespace for spec in run_specs} == {"forge-llm-d"}


def test_test_matrix_continues_after_a_failed_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    _init_project_config()
    run_specs = [
        SimpleNamespace(
            deployment_profile_name="distributed-default",
            benchmark_key="multi-turn",
            artifact_dirname="failed-entry",
        ),
        SimpleNamespace(
            deployment_profile_name="precise-prefix-cache",
            benchmark_key="multi-turn",
            artifact_dirname="next-entry",
        ),
    ]
    calls: list[str] = []

    monkeypatch.setattr(test_phase.runtime_config, "get_run_specs", lambda: run_specs)
    monkeypatch.setattr(
        test_phase.runtime_config,
        "activate_run_spec",
        lambda _run_spec: nullcontext(),
    )

    def _test_entry() -> int:
        calls.append("run")
        if len(calls) == 1:
            raise RuntimeError("expected test failure")
        return 0

    monkeypatch.setattr(test_phase, "do_test", _test_entry)

    assert test_phase.run_all_tests(stop_on_error=False) == 1
    assert calls == ["run", "run"]


def test_precise_profile_preserves_kv_events_json_for_the_serving_eval() -> None:
    _init_project_config()
    core_config.project.set_config("runtime.deployment_profile", "release-precise-prefix-cache")

    profile = runtime_config.get_deployment_profile()
    args = profile["vllm_extra"]["args"]
    assert args["kv_events_config"].startswith('\'{"enable_kv_cache_events"')


def test_ci_init_uses_framework_project_args_preset_and_keeps_var_overrides() -> None:
    variable_overrides_path = env.ARTIFACT_DIR / "000__ci_metadata" / "variable_overrides.yaml"
    variable_overrides_path.parent.mkdir(parents=True, exist_ok=True)
    variable_overrides_path.write_text(
        yaml.safe_dump(
            {
                "project.args": ["cpt-release-testing-gpt-oss-120b"],
                "runtime.benchmark_key": "multi-turn",
            },
            sort_keys=True,
        ),
        encoding="utf-8",
    )

    llmd_ci.init()

    assert runtime_config.get_model_name() == "openai/gpt-oss-120b"
    assert core_config.project.get_config("runtime.deployment_profile", print=False) == [
        "release-distributed-default",
        "release-precise-prefix-cache",
        "release-approximate-prefix-cache",
    ]
    assert runtime_config.get_benchmark_keys() == ["multi-turn"]


def test_list_vaults_only_includes_rhoai_custom_catalog_vaults_for_custom_catalog_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _init_project_config()

    calls: list[dict[str, object]] = []

    def _fake_init(**kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(llmd_ci.vault, "init", _fake_init)

    core_config.project.set_config("platform.rhoai.custom_catalog.enabled", False)
    llmd_ci.init_vaults_for_phase("prepare")

    assert "psap-rhoai-rc" not in calls[0]["mandatory_vaults"]
    assert "psap-forge-staging-image-pull" not in calls[0]["mandatory_vaults"]

    core_config.project.set_config("platform.rhoai.custom_catalog.enabled", True)
    llmd_ci.init_vaults_for_phase("prepare")

    assert "psap-rhoai-rc" in calls[1]["mandatory_vaults"]
    assert "psap-forge-staging-image-pull" in calls[1]["mandatory_vaults"]


def test_prepare_phase_adds_rhoai_custom_catalog_vaults_only_for_custom_catalog_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _init_project_config()

    calls: list[dict[str, object]] = []

    def _fake_init(**kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(llmd_ci.vault, "init", _fake_init)

    core_config.project.set_config("platform.rhoai.custom_catalog.enabled", False)
    llmd_ci.init_vaults_for_phase("prepare")

    core_config.project.set_config("platform.rhoai.custom_catalog.enabled", True)
    llmd_ci.init_vaults_for_phase("prepare")

    assert "psap-rhoai-rc" not in calls[0]["mandatory_vaults"]
    assert "psap-forge-staging-image-pull" not in calls[0]["mandatory_vaults"]
    assert "psap-rhoai-rc" in calls[1]["mandatory_vaults"]
    assert "psap-forge-staging-image-pull" in calls[1]["mandatory_vaults"]


def test_prepare_rhoai_operator_runs_registry_setup_before_custom_catalog_deployment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _init_project_config()

    platform = {
        "operators": {
            "rhcl-operator": {
                "package": "rhcl-operator",
                "namespace": "openshift-operators",
                "source": "redhat-operators",
                "channel": "stable",
            },
            "rhods-operator": {
                "package": "rhods-operator",
                "namespace": "redhat-ods-operator",
                "source": "redhat-operators",
                "channel": "stable-3.x",
            },
        },
        "rhoai": {
            "custom_catalog": {
                "enabled": True,
                "name": "rhoai-catalog-dev",
                "namespace": "openshift-marketplace",
                "image": "quay.io/rhoai/rhoai-fbc-fragment@sha256:test",
                "display_name": "Red Hat OpenShift AI",
                "publisher": "RHOAI Development Catalog",
                "pull_secret": {
                    "vault": {
                        "name": "psap-rhoai-rc",
                        "content": "rhoai_rc.secret",
                    }
                },
                "staging_pull_secret": {
                    "vault": {
                        "name": "psap-forge-staging-image-pull",
                        "content": ".dockerconfigjson",
                    }
                },
            },
            "namespace": "redhat-ods-applications",
            "datasciencecluster_name": "default-dsc",
            "components": ["kserve"],
            "required_crds_before_dsc": ["datascienceclusters.datasciencecluster.opendatahub.io"],
            "required_crds_after_dsc": ["llminferenceservices.serving.kserve.io"],
        },
    }

    calls: list[object] = []

    monkeypatch.setattr(
        rhoai_deploy, "prepare_rhcl_operator", lambda platform: calls.append("rhcl")
    )
    monkeypatch.setattr(
        rhoai_deploy,
        "prepare_rhoai_pull_secret",
        lambda custom_catalog: calls.append(("pull", custom_catalog.image)),
    )
    monkeypatch.setattr(
        rhoai_deploy,
        "deploy_rhoai_custom_catalog",
        lambda custom_catalog: calls.append(("catalog", custom_catalog.publisher)),
    )
    monkeypatch.setattr(
        rhoai_deploy,
        "ensure_operator_subscription",
        lambda operator_spec: calls.append(("sub", operator_spec["package"])),
    )
    monkeypatch.setattr(
        rhoai_deploy,
        "ensure_required_crds_before_dsc",
        lambda rhoai: calls.append("crds"),
    )
    monkeypatch.setattr(
        rhoai_deploy,
        "ensure_dsci",
        lambda: calls.append("dsci"),
    )

    rhoai_deploy.prepare_rhoai_operator(
        platform=platform,
        rhoai=platform["rhoai"],
        icsp_applier=lambda: calls.append("icsp"),
    )

    assert calls == [
        "rhcl",
        ("pull", "quay.io/rhoai/rhoai-fbc-fragment@sha256:test"),
        "icsp",
        ("catalog", "RHOAI Development Catalog"),
        ("sub", "rhods-operator"),
        "crds",
        "dsci",
    ]


def test_custom_catalog_pull_secret_path_uses_explicit_vault_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, str] = {}

    def _fake_get_vault_content_path(vault_name: str, content_name: str):
        captured["vault_name"] = vault_name
        captured["content_name"] = content_name
        return Path("/tmp/rhoai_rc.secret")

    monkeypatch.setattr(rhoai_deploy.vault, "get_vault_content_path", _fake_get_vault_content_path)

    path = rhoai_deploy.custom_catalog_pull_secret_path(
        {
            "pull_secret": {
                "vault": {
                    "name": "psap-rhoai-rc",
                    "content": "rhoai_rc.secret",
                }
            },
        }
    )

    assert path == Path("/tmp/rhoai_rc.secret")
    assert captured == {
        "vault_name": "psap-rhoai-rc",
        "content_name": "rhoai_rc.secret",
    }


def test_wait_for_rhoai_pull_secret_ready_treats_empty_mcp_status_as_not_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mcp_outputs = iter(["", "True"])
    clock = {"value": 0.0}

    def _fake_monotonic() -> float:
        value = clock["value"]
        clock["value"] += 0.1
        return value

    def _fake_sleep(_seconds: float) -> None:
        clock["value"] += 0.1

    def _fake_oc_get_json(*args, **kwargs):
        payload = {
            "auths": {
                "quay.io": {"auth": "token-a"},
                "registry.stage.redhat.io": {"auth": "token-b"},
            }
        }
        return {
            "data": {
                ".dockerconfigjson": base64.b64encode(json.dumps(payload).encode("utf-8")).decode(
                    "utf-8"
                )
            }
        }

    def _fake_oc(*args, **kwargs):
        if args[:2] == ("get", "mcp"):
            return type("Result", (), {"stdout": next(mcp_outputs), "returncode": 0})()
        raise AssertionError(f"Unexpected oc call: {args}")

    monkeypatch.setattr(rhoai_deploy, "oc_get_json", _fake_oc_get_json)
    monkeypatch.setattr(rhoai_deploy, "oc", _fake_oc)
    monkeypatch.setattr(rhoai_deploy.time, "monotonic", _fake_monotonic)
    monkeypatch.setattr(rhoai_deploy.time, "sleep", _fake_sleep)

    rhoai_deploy.wait_for_rhoai_pull_secret_ready(timeout_seconds=1, poll_interval_seconds=0)


def test_registries_present_accepts_parent_registry_auth_entries() -> None:
    pull_secret = {
        "auths": {
            "quay.io": {"auth": "token-a"},
            "registry.stage.redhat.io": {"auth": "token-b"},
        }
    }

    assert rhoai_deploy._registries_present(
        pull_secret,
        (
            "quay.io/rhoai",
            "registry.stage.redhat.io/rhaii",
            "registry.stage.redhat.io/rhaii-early-access",
        ),
    )


def test_prepare_rhoai_pull_secret_merges_dockerconfigjson_registry_auths(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _init_project_config()

    rc_pull_secret_path = tmp_path / "rhoai_rc.secret"
    rc_pull_secret_path.write_text(
        "test-user:test-token",
        encoding="utf-8",
    )

    staging_pull_secret_path = tmp_path / ".dockerconfigjson"
    staging_pull_secret_path.write_text(
        json.dumps(
            {
                "auths": {
                    "registry.stage.redhat.io/rhaii": {"auth": "token-a"},
                    "registry.stage.redhat.io/rhaii-early-access": {"auth": "token-b"},
                }
            }
        ),
        encoding="utf-8",
    )

    current_secret = {
        "data": {
            ".dockerconfigjson": base64.b64encode(json.dumps({"auths": {}}).encode("utf-8")).decode(
                "utf-8"
            )
        }
    }
    merged_payload: dict[str, object] = {}

    monkeypatch.setattr(
        rhoai_deploy.vault,
        "get_vault_content_path",
        lambda vault_name, content_name: (
            rc_pull_secret_path
            if (vault_name, content_name) == ("psap-rhoai-rc", "rhoai_rc.secret")
            else staging_pull_secret_path
        ),
    )
    monkeypatch.setattr(rhoai_deploy, "oc_get_json", lambda *args, **kwargs: current_secret)

    def _fake_oc(*args, **kwargs):
        if args[:2] == ("set", "data"):
            from_file = next((arg for arg in args if str(arg).startswith("--from-file=")), "")
            payload_path = Path(from_file.rsplit("=", 1)[1])
            merged_payload.update(json.loads(payload_path.read_text(encoding="utf-8")))
            return type("Result", (), {"stdout": "", "returncode": 0})()
        raise AssertionError(f"Unexpected oc call: {args}")

    monkeypatch.setattr(rhoai_deploy, "oc", _fake_oc)
    monkeypatch.setattr(rhoai_deploy, "wait_for_rhoai_pull_secret_ready", lambda **kwargs: None)

    rhoai_deploy.prepare_rhoai_pull_secret(
        rhoai_deploy.RhoaiCustomCatalogConfig.model_validate(
            {
                "enabled": True,
                "name": "rhoai-catalog-dev",
                "namespace": "openshift-marketplace",
                "image": "quay.io/rhoai/rhoai-fbc-fragment@sha256:test",
                "display_name": "Red Hat OpenShift AI",
                "publisher": "RHOAI Development Catalog",
                "pull_secret": {"vault": {"name": "psap-rhoai-rc", "content": "rhoai_rc.secret"}},
                "staging_pull_secret": {
                    "vault": {
                        "name": "psap-forge-staging-image-pull",
                        "content": ".dockerconfigjson",
                    }
                },
            }
        )
    )

    assert merged_payload["auths"]["quay.io/rhoai"]["auth"] == base64.b64encode(
        b"test-user:test-token"
    ).decode("utf-8")
    assert merged_payload["auths"]["registry.stage.redhat.io/rhaii"]["auth"] == "token-a"
    assert (
        merged_payload["auths"]["registry.stage.redhat.io/rhaii-early-access"]["auth"] == "token-b"
    )


def test_model_and_deployment_profile_accept_yaml_list_strings() -> None:
    _init_project_config()

    core_config.project.set_config(
        "runtime.model_name",
        "[openai/gpt-oss-120b, Qwen/Qwen3-0.6B]",
    )
    core_config.project.set_config(
        "runtime.deployment_profile",
        "[distributed-default, precise-prefix-cache]",
    )

    run_specs = runtime_config.get_run_specs()

    assert [(spec.model_name, spec.deployment_profile_name) for spec in run_specs] == [
        ("openai/gpt-oss-120b", "distributed-default"),
        ("openai/gpt-oss-120b", "precise-prefix-cache"),
        ("Qwen/Qwen3-0.6B", "distributed-default"),
        ("Qwen/Qwen3-0.6B", "precise-prefix-cache"),
    ]
    assert run_specs[0].model_slug == "openai-gpt-oss-120b"
    assert run_specs[2].model_slug == "qwen-qwen3-0-6b"
    # With a single benchmark_key (or null), benchmark fields reflect the scalar
    assert all(spec.benchmark_key is not None or spec.benchmark_slug is None for spec in run_specs)


def test_3d_matrix_with_multiple_benchmark_keys() -> None:
    _init_project_config()

    core_config.project.set_config(
        "runtime.model_name",
        ["openai/gpt-oss-120b", "Qwen/Qwen3-0.6B"],
    )
    core_config.project.set_config(
        "runtime.deployment_profile",
        ["distributed-default", "precise-prefix-cache"],
    )
    core_config.project.set_config(
        "runtime.benchmark_key",
        ["concurrent-1k-1k", "multi-turn"],
    )

    run_specs = runtime_config.get_run_specs()

    # 2 models x 2 profiles x 2 benchmarks = 8 specs
    assert len(run_specs) == 8
    assert all(spec.benchmark_key is not None for spec in run_specs)
    assert all(spec.benchmark_slug is not None for spec in run_specs)

    assert run_specs[0].model_name == "openai/gpt-oss-120b"
    assert run_specs[0].deployment_profile_name == "distributed-default"
    assert run_specs[0].benchmark_key == "concurrent-1k-1k"


def test_null_benchmark_key_produces_smoke_only_specs() -> None:
    _init_project_config()

    core_config.project.set_config("runtime.benchmark_key", None)

    run_specs = runtime_config.get_run_specs()

    assert len(run_specs) == 1
    assert run_specs[0].benchmark_key is None
    assert run_specs[0].benchmark_slug is None


def test_single_benchmark_key_backward_compatible() -> None:
    _init_project_config()

    core_config.project.apply_preset("smoke")

    run_specs = runtime_config.get_run_specs()

    assert len(run_specs) == 1
    assert run_specs[0].benchmark_key == "short"
    assert run_specs[0].benchmark_slug == "short"
    assert run_specs[0].artifact_dirname == "llmd__short__approximate-prefix-cache"


def test_activate_run_spec_sets_benchmark_key() -> None:
    _init_project_config()

    core_config.project.set_config(
        "runtime.benchmark_key",
        "[concurrent-1k-1k, multi-turn]",
    )

    run_specs = runtime_config.get_run_specs()

    for run_spec in run_specs:
        with runtime_config.activate_run_spec(run_spec):
            keys = runtime_config.get_benchmark_keys()
            assert keys == [run_spec.benchmark_key]
            assert runtime_config.get_benchmark_config() is not None


def test_benchmark_deployment_overrides() -> None:
    _init_project_config()

    core_config.project.set_config("runtime.benchmark_key", "concurrent-1k-1k")
    core_config.project.config["workloads"]["benchmarks"]["concurrent-1k-1k"][
        "deployment_overrides"
    ] = {"vllm_args": ["--max-model-len=8192"]}

    overrides = runtime_config.get_benchmark_deployment_overrides()
    assert overrides == {"vllm_args": ["--max-model-len=8192"]}


def test_benchmark_deployment_overrides_empty_when_not_set() -> None:
    _init_project_config()

    core_config.project.set_config("runtime.benchmark_key", "concurrent-1k-1k")

    overrides = runtime_config.get_benchmark_deployment_overrides()
    assert overrides == {}


def test_benchmark_deployment_overrides_empty_when_no_benchmark() -> None:
    _init_project_config()

    core_config.project.set_config("runtime.benchmark_key", None)

    overrides = runtime_config.get_benchmark_deployment_overrides()
    assert overrides == {}


def test_render_uses_sanitized_model_name_and_profile_resources() -> None:
    _init_project_config()
    core_config.project.set_config("model_cache.enabled", False)
    core_config.project.set_config("runtime.model_name", "openai/gpt-oss-120b")
    core_config.project.set_config("runtime.deployment_profile", "release-distributed-default")

    manifest = render_inference_service_from_parts(
        config_dir=str(PROJECT_ORCHESTRATION_DIR),
        namespace="forge-llm-d",
        inference_service=runtime_config.get_platform_config()["inference_service"],
        model_name=runtime_config.get_model_name(),
        model_slug=runtime_config.get_model_slug(),
        deployment_profile=runtime_config.get_deployment_profile(),
        model_cache=runtime_config.get_model_cache_config(),
    )

    assert manifest["spec"]["replicas"] == 4
    assert manifest["spec"]["model"]["uri"] == "hf://openai/gpt-oss-120b"
    assert manifest["spec"]["model"]["name"] == "openai/gpt-oss-120b"
    assert manifest["spec"]["template"]["containers"][0]["resources"] == {
        "requests": {"nvidia.com/gpu": "2"},
        "limits": {"nvidia.com/gpu": "2"},
    }
    assert manifest["spec"]["router"]["scheduler"] == {}


@pytest.mark.parametrize(
    ("roce_override", "decode_resources", "prefill_resources"),
    [
        (None, {"composite.dra.io/gpu-nic-pair": "4"}, {"composite.dra.io/gpu-nic-pair": "1"}),
        (
            {"example.com/rdma-nic": 2},
            {"nvidia.com/gpu": "4", "example.com/rdma-nic": "2"},
            {"nvidia.com/gpu": "1", "example.com/rdma-nic": "2"},
        ),
    ],
)
def test_roce_resource_rendering(
    roce_override: dict[str, int] | None,
    decode_resources: dict[str, str],
    prefill_resources: dict[str, str],
) -> None:
    _init_project_config()
    core_config.project.set_config("model_cache.enabled", False)
    core_config.project.set_config("runtime.model_name", "openai/gpt-oss-120b")
    core_config.project.set_config("runtime.deployment_profile", "pd-p.tp1-p.x8-d.tp4-d.x2")
    core_config.project.set_config("deployments.pd.roce.enabled", True)
    if roce_override is not None:
        core_config.project.set_config("deployments.pd.roce.resources", roce_override)

    manifest = render_inference_service_from_parts(
        config_dir=str(PROJECT_ORCHESTRATION_DIR),
        namespace="forge-llm-d",
        inference_service=runtime_config.get_platform_config()["inference_service"],
        model_name=runtime_config.get_model_name(),
        model_slug=runtime_config.get_model_slug(),
        deployment_profile=runtime_config.get_deployment_profile(),
        model_cache=runtime_config.get_model_cache_config(),
        deployment_profile_name=runtime_config.get_deployment_profile_name(),
    )

    decode = manifest["spec"]["template"]["containers"][0]["resources"]
    prefill = manifest["spec"]["prefill"]["template"]["containers"][0]["resources"]
    assert decode == {
        "requests": decode_resources,
        "limits": decode_resources,
    }
    assert prefill == {
        "requests": prefill_resources,
        "limits": prefill_resources,
    }


def test_render_uses_embedded_scheduler_config() -> None:
    _init_project_config()
    core_config.project.set_config("model_cache.enabled", False)
    core_config.project.set_config("runtime.model_name", "Qwen/Qwen3-0.6B")
    core_config.project.set_config("runtime.deployment_profile", "approximate-prefix-cache")

    manifest = render_inference_service_from_parts(
        config_dir=str(PROJECT_ORCHESTRATION_DIR),
        namespace="forge-llm-d",
        inference_service=runtime_config.get_platform_config()["inference_service"],
        model_name=runtime_config.get_model_name(),
        model_slug=runtime_config.get_model_slug(),
        deployment_profile=runtime_config.get_deployment_profile(),
        model_cache=runtime_config.get_model_cache_config(),
    )

    scheduler = manifest["spec"]["router"]["scheduler"]
    assert scheduler["template"]["containers"][0]["args"][-2] == "--config-text"
    assert "EndpointPickerConfig" in scheduler["template"]["containers"][0]["args"][-1]


@pytest.mark.parametrize("profile", ["approximate-prefix-cache", "precise-prefix-cache"])
def test_tracing_instruments_rendered_epp_profile(profile) -> None:
    _init_project_config()
    core_config.project.set_config("model_cache.enabled", False)
    core_config.project.set_config("runtime.model_name", "Qwen/Qwen3-0.6B")
    core_config.project.set_config("runtime.deployment_profile", profile)
    core_config.project.set_config("tracing.mode", "standard")
    core_config.project.set_config("tracing.sample_ratio", 1.0)
    manifest = yaml.safe_load(test_phase._build_inference_service_manifest().read_text())
    epp = manifest["spec"]["router"]["scheduler"]["template"]["containers"][0]
    assert epp["args"][-1] == "--tracing=true"
    config_index = epp["args"].index("--config-text")
    assert "EndpointPickerConfig" in epp["args"][config_index + 1]
    for flag in ("--pool-name", "--pool-namespace", "--cert-path", "--secure-serving"):
        assert flag in epp["args"]
    env_values = {entry["name"]: entry.get("value") for entry in epp["env"]}
    assert env_values["OTEL_SERVICE_NAME"].endswith("-epp")
    assert env_values["OTEL_TRACES_SAMPLER_ARG"] == "1"
    assert env_values["TOKENIZER_CACHE_DIR"] == "/tmp/tokenizer-cache"


def test_render_removes_scheduler_when_deployment_requests_null_scheduler() -> None:
    _init_project_config()
    core_config.project.set_config("model_cache.enabled", False)
    core_config.project.config["deployments"]["profiles"]["no-scheduler"] = {
        "replicas": 1,
        "tensor_parallelism": 1,
        "scheduler": None,
        "vllm_args": [],
    }
    core_config.project.set_config("runtime.model_name", "Qwen/Qwen3-0.6B")
    core_config.project.set_config("runtime.deployment_profile", "no-scheduler")

    manifest = render_inference_service_from_parts(
        config_dir=str(PROJECT_ORCHESTRATION_DIR),
        namespace="forge-llm-d",
        inference_service=runtime_config.get_platform_config()["inference_service"],
        model_name=runtime_config.get_model_name(),
        model_slug=runtime_config.get_model_slug(),
        deployment_profile=runtime_config.get_deployment_profile(),
        model_cache=runtime_config.get_model_cache_config(),
    )

    assert "scheduler" not in manifest["spec"]["router"]


def test_benchmark_job_name_from_activated_spec() -> None:
    _init_project_config()

    core_config.project.apply_preset("cpt-release-testing-gpt-oss-120b")

    for run_spec in runtime_config.get_run_specs():
        with runtime_config.activate_run_spec(run_spec):
            assert runtime_config.get_benchmark_job_name() == "guidellm-benchmark"


def test_smoke_preset_benchmark_behavior() -> None:
    _init_project_config()

    core_config.project.apply_preset("smoke")
    # The smoke preset enables the short benchmark
    assert runtime_config.get_benchmark_keys() == ["short"]

    run_spec = runtime_config.get_run_specs()[0]
    with runtime_config.activate_run_spec(run_spec):
        assert runtime_config.get_benchmark_job_name() == "guidellm-benchmark"


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("no", ["no"]),
        ("yes", ["yes"]),
        ("null", ["null"]),
        ("123", ["123"]),
        ("1.5", ["1.5"]),
        ("meta-llama/Llama-3.1-8B-Instruct", ["meta-llama/Llama-3.1-8B-Instruct"]),
        # Properly quoted list strings (valid Python literals):
        (
            "['openai/gpt-oss-120b', \"Qwen/Qwen3-0.6B\"]",
            ["openai/gpt-oss-120b", "Qwen/Qwen3-0.6B"],
        ),
        # Edge cases now handled by ast.literal_eval:
        ("['a', 'b,c']", ["a", "b,c"]),  # Comma inside quotes
        ("[1, 2, 3]", ["1", "2", "3"]),  # Numbers in brackets
        # Actual Python lists (from YAML parsing):
        (["a", "b"], ["a", "b"]),
        ([1, 2, 3], ["1", "2", "3"]),
    ],
)
def test_normalize_string_or_list_treats_scalars_as_literals(raw: str, expected: list[str]) -> None:
    assert runtime_config._normalize_string_or_list(raw, "runtime.test") == expected


def test_render_supports_oci_model_uri() -> None:
    _init_project_config()
    core_config.project.set_config("model_cache.enabled", True)
    core_config.project.set_config(
        "runtime.model_name",
        "oci://registry.redhat.io/rhelai1/modelcar-llama-3-1-8b-instruct-fp8-dynamic:1.5",
    )
    core_config.project.set_config("runtime.deployment_profile", "distributed-default")

    manifest = render_inference_service_from_parts(
        config_dir=str(PROJECT_ORCHESTRATION_DIR),
        namespace="forge-llm-d",
        inference_service=runtime_config.get_platform_config()["inference_service"],
        model_name=runtime_config.get_model_name(),
        model_slug=runtime_config.get_model_slug(),
        deployment_profile=runtime_config.get_deployment_profile(),
        model_cache=runtime_config.get_model_cache_config(),
    )

    # Should use PVC-cached URI when model cache is enabled
    assert manifest["spec"]["model"]["uri"].startswith("pvc://")
    # Model slug should sanitize the full OCI path (truncated to 32 chars)
    assert manifest["spec"]["model"]["name"] == "oci-registry-redhat-io-rhelai1-m"


def test_get_model_uri_detects_scheme() -> None:
    _init_project_config()

    # Plain name → hf:// prefix
    core_config.project.set_config("runtime.model_name", "meta-llama/Llama-3.1-8B")
    assert runtime_config.get_model_uri() == "hf://meta-llama/Llama-3.1-8B"

    # OCI URI → passed through
    core_config.project.set_config("runtime.model_name", "oci://registry.example.com/model:tag")
    assert runtime_config.get_model_uri() == "oci://registry.example.com/model:tag"

    # HF URI → passed through
    core_config.project.set_config("runtime.model_name", "hf://Qwen/Qwen3-0.6B")
    assert runtime_config.get_model_uri() == "hf://Qwen/Qwen3-0.6B"


def _render_with_profile(profile: str) -> dict:
    core_config.project.set_config("runtime.deployment_profile", profile)
    return render_inference_service_from_parts(
        config_dir=str(PROJECT_ORCHESTRATION_DIR),
        namespace="forge-llm-d",
        inference_service=runtime_config.get_platform_config()["inference_service"],
        model_name=runtime_config.get_model_name(),
        model_slug=runtime_config.get_model_slug(),
        deployment_profile=runtime_config.get_deployment_profile(),
        model_cache=runtime_config.get_model_cache_config(),
    )


def test_render_applies_workload_node_selector() -> None:
    _init_project_config()
    core_config.project.set_config("model_cache.enabled", False)
    core_config.project.set_config("runtime.model_name", "openai/gpt-oss-120b")
    core_config.project.set_config(
        "deployments.defaults.node_selector", {"kubernetes.io/hostname": "gpu-node-1"}
    )

    manifest = _render_with_profile("simple-tp1-x1")

    assert manifest["spec"]["template"]["nodeSelector"] == {"kubernetes.io/hostname": "gpu-node-1"}
    # simple deployments have no router at all
    assert "router" not in manifest["spec"]


def test_render_omits_workload_node_selector_by_default() -> None:
    _init_project_config()
    core_config.project.set_config("model_cache.enabled", False)
    core_config.project.set_config("runtime.model_name", "Qwen/Qwen3-0.6B")

    manifest = _render_with_profile("simple-tp1-x1")

    assert "nodeSelector" not in manifest["spec"]["template"]


def test_render_applies_workload_node_selector_to_prefill_pods() -> None:
    _init_project_config()
    core_config.project.set_config("model_cache.enabled", False)
    core_config.project.set_config("runtime.model_name", "openai/gpt-oss-120b")
    core_config.project.set_config(
        "deployments.defaults.node_selector", {"kubernetes.io/hostname": "gpu-node-1"}
    )

    manifest = _render_with_profile("pd-d.x1-p.tp1-d.tp1-p.x1")

    assert manifest["spec"]["template"]["nodeSelector"] == {"kubernetes.io/hostname": "gpu-node-1"}
    assert manifest["spec"]["prefill"]["template"]["nodeSelector"] == {
        "kubernetes.io/hostname": "gpu-node-1"
    }


def test_render_workload_node_selector_leaves_scheduler_untouched() -> None:
    _init_project_config()
    core_config.project.set_config("model_cache.enabled", False)
    core_config.project.set_config("runtime.model_name", "openai/gpt-oss-120b")
    core_config.project.set_config(
        "deployments.defaults.node_selector", {"kubernetes.io/hostname": "gpu-node-1"}
    )

    manifest = _render_with_profile("intelligentrouting-tp1-x1")

    assert manifest["spec"]["template"]["nodeSelector"] == {"kubernetes.io/hostname": "gpu-node-1"}
    assert manifest["spec"]["router"]["scheduler"]["template"]["nodeSelector"] == {
        "nvidia.com/gpu.present": "true"
    }


def test_workload_node_selector_merges_with_existing_template_selector() -> None:
    manifest = {
        "spec": {
            "template": {"nodeSelector": {"zone": "a", "kubernetes.io/hostname": "old"}},
            "prefill": {"template": {"nodeSelector": {"zone": "b"}}},
        }
    }

    _apply_workload_node_selector(manifest, {"node_selector": {"kubernetes.io/hostname": "new"}})

    assert manifest["spec"]["template"]["nodeSelector"] == {
        "zone": "a",
        "kubernetes.io/hostname": "new",
    }
    assert manifest["spec"]["prefill"]["template"]["nodeSelector"] == {
        "zone": "b",
        "kubernetes.io/hostname": "new",
    }


def test_workload_node_selector_handles_null_template_selector() -> None:
    manifest = {"spec": {"template": {"nodeSelector": None}}}

    _apply_workload_node_selector(manifest, {"node_selector": {"zone": "a"}})

    assert manifest["spec"]["template"]["nodeSelector"] == {"zone": "a"}


def test_tracing_smoke_preset_enables_tracing_over_the_shared_defaults() -> None:
    from projects.cluster.library.tracing.lifecycle import resolve_settings
    from projects.cluster.library.tracing.models import DEFAULT_COLLECTOR_IMAGE, TracingMode

    _init_project_config()
    core_config.project.apply_preset("tracing-smoke")

    settings = resolve_settings()
    assert settings.mode is TracingMode.STANDARD
    assert settings.sample_ratio == 1.0
    assert settings.collector_image == DEFAULT_COLLECTOR_IMAGE


def test_render_adds_profiler_annotations_when_enabled() -> None:
    _init_project_config()
    core_config.project.set_config("model_cache.enabled", False)
    core_config.project.set_config("runtime.model_name", "openai/gpt-oss-120b")
    core_config.project.set_config("profiler.enabled", True)
    core_config.project.set_config("profiler.ranges", "500-503")

    manifest = _render_with_profile("simple-tp1-x1")

    # The CRD propagates spec.labels/spec.annotations to the workload pods
    # (spec.template has no metadata field).
    assert manifest["spec"]["labels"]["vllm-profiler/enabled"] == "true"
    assert manifest["spec"]["annotations"]["vllm.profiler/ranges"] == "500-503"


def test_render_omits_profiler_annotations_by_default() -> None:
    _init_project_config()
    core_config.project.set_config("model_cache.enabled", False)
    core_config.project.set_config("runtime.model_name", "Qwen/Qwen3-0.6B")

    manifest = _render_with_profile("simple-tp1-x1")

    assert "vllm-profiler/enabled" not in manifest["spec"].get("labels", {})
    assert "startupProbe" not in manifest["spec"]["template"]["containers"][0]


def test_qwen35_routing_comparison_preset_renders_expected_deployments() -> None:
    _init_project_config()
    core_config.project.apply_preset("qwen35-122b-a10b-routing-comparison")
    core_config.project.set_config("model_cache.enabled", False)

    assert (
        core_config.project.get_config(
            "caliper.export.backend.mlflow.config.experiment", print=False
        )
        == "qwen35-122b-a10b-routing-comparison"
    )
    assert (
        core_config.project.get_config("cpt.kpi.labels.product_version", print=False)
        == "RHOAI-3.6.0-RC2"
    )

    run_specs = runtime_config.get_run_specs()
    assert len(run_specs) == 2
    assert [spec.deployment_profile_name for spec in run_specs] == [
        "intelligentrouting-tp4-x4",
        "simple-tp4-x4",
    ]
    assert all(spec.model_name == "Qwen/Qwen3.5-122B-A10B" for spec in run_specs)
    assert all(spec.benchmark_key == "concurrent-3k-prefix-1k-100" for spec in run_specs)

    expected_image = (
        "registry.redhat.io/rhaii/vllm-cuda-rhel9"
        "@sha256:6685c88319c66c6456afd325bf4e1b97b9582fa3258aee3c9ff8cc9a230f3efa"
    )

    for run_spec in run_specs:
        with runtime_config.activate_run_spec(run_spec):
            profile = runtime_config.get_deployment_profile()
            workload = runtime_config.get_workload_config()
            manifest = render_inference_service_from_parts(
                config_dir=PROJECT_ORCHESTRATION_DIR,
                namespace=runtime_config.get_namespace(),
                inference_service=runtime_config.get_platform_config()["inference_service"],
                model_name=runtime_config.get_model_name(),
                model_slug=runtime_config.get_model_slug(),
                deployment_profile=profile,
                model_cache=runtime_config.get_model_cache_config(),
                deployment_profile_name=run_spec.deployment_profile_name,
                workload=workload,
            )

            assert manifest["spec"]["model"]["name"] == "Qwen/Qwen3.5-122B-A10B"
            assert manifest["spec"]["replicas"] == 4
            assert manifest["spec"]["parallelism"]["tensor"] == 4

            container = manifest["spec"]["template"]["containers"][0]
            assert container["image"] == expected_image
            assert container["resources"]["requests"]["nvidia.com/gpu"] == "4"
            assert container["resources"]["limits"]["nvidia.com/gpu"] == "4"

            env_map = {item["name"]: item["value"] for item in container["env"]}
            assert env_map["USER"] == "benchflow"
            assert env_map["HOME"] == "/tmp"
            assert env_map["PYTHONHASHSEED"] == "42"

            vllm_args = env_map["VLLM_ADDITIONAL_ARGS"]
            for expected_arg in (
                '--speculative-config=\'{"method":"mtp","num_speculative_tokens":4}\'',
                "--gpu-memory-utilization=0.9",
                "--seed=42",
                "--enable-prefix-caching",
                "--enable-prompt-tokens-details",
                "--max-model-len=8192",
            ):
                assert expected_arg in vllm_args

            volumes = manifest["spec"]["template"]["volumes"]
            assert {"name": "shm", "emptyDir": {"medium": "Memory", "sizeLimit": "16Gi"}} in volumes
            assert {"name": "shm", "mountPath": "/dev/shm"} in container["volumeMounts"]
            assert container["startupProbe"] == {
                "httpGet": {"path": "/health", "port": 8000, "scheme": "HTTPS"},
                "initialDelaySeconds": 0,
                "periodSeconds": 10,
                "timeoutSeconds": 5,
                "failureThreshold": 180,
            }

            if run_spec.deployment_profile_name == "intelligentrouting-tp4-x4":
                assert "scheduler" in manifest["spec"]["router"]
            else:
                assert "router" not in manifest["spec"]


def test_local_config_file_benchmark_bypasses_benchconf(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _init_project_config()
    core_config.project.apply_preset("qwen35-122b-a10b-routing-comparison")
    core_config.project.set_config("runtime.deployment_profile", "simple-tp4-x4")
    core_config.project.set_config("prom.capture.enabled", False)

    captured: dict[str, object] = {}

    def _fake_run(**kwargs):
        captured.update(kwargs)
        return 0

    def _fail_if_called(*_args, **_kwargs):
        raise AssertionError("benchconf must not be called for local config_file workloads")

    monkeypatch.setattr(test_phase.run_guidellm_benchmark_command, "run", _fake_run)
    monkeypatch.setattr(test_phase.benchconf_lib, "resolve_config_path", _fail_if_called)
    monkeypatch.setattr(
        test_phase,
        "update_test_labels_with_timing",
        lambda _dir, _section, _event: datetime.now(UTC),
    )

    test_phase.run_guidellm_benchmark(None, endpoint_url="https://example.test/llm-d")

    expected_path = (
        PROJECT_ORCHESTRATION_DIR / "manifests" / "workloads" / "concurrent-3k-prefix-1k-100.yaml"
    )
    assert captured["config_path"] == expected_path
    assert captured["timeout"] == 7200

    config_data = yaml.safe_load(expected_path.read_text(encoding="utf-8"))
    assert config_data["spec"]["profile"] == {
        "kind": "concurrent",
        "warmup": 75,
        "rampup_duration": 35,
    }
    assert config_data["spec"]["seed"] == {"kind": "static", "value": 42}
    assert config_data["spec"]["data"][0]["prompt_tokens"] == 1000
    assert config_data["spec"]["data"][0]["output_tokens"] == 100
    assert config_data["spec"]["data"][0]["prefix_buckets"] == [
        {"bucket_weight": 100, "prefix_tokens": 3000, "prefix_count": 1}
    ]
    assert config_data["spec"]["constraints"] == [{"kind": "max_duration", "seconds": 675}]
    assert [entry["profile.streams"] for entry in config_data["benchmarks"]] == [
        1,
        4,
        8,
        16,
        32,
        64,
        128,
        256,
        512,
    ]


def test_missing_local_config_file_raises_file_not_found() -> None:
    _init_project_config()
    with pytest.raises(FileNotFoundError, match="Benchmark config_file not found"):
        test_phase._resolve_benchmark_config_path(
            {"config_file": "manifests/workloads/does-not-exist.yaml"}
        )


def test_qwen35_online_pilot_preset_renders_three_serving_paths() -> None:
    _init_project_config()
    core_config.project.apply_preset("qwen35-122b-a10b-online-pilot")
    core_config.project.set_config("model_cache.enabled", False)

    assert (
        core_config.project.get_config(
            "caliper.export.backend.mlflow.config.experiment", print=False
        )
        == "qwen35-122b-a10b-online-pilot"
    )
    assert (
        core_config.project.get_config("cpt.kpi.labels.product_version", print=False)
        == "RHOAI-3.6.0-RC2"
    )

    run_specs = runtime_config.get_run_specs()
    assert [spec.deployment_profile_name for spec in run_specs] == [
        "pilot-default",
        "pilot-stock-svc",
        "pilot-v023-svc",
    ]
    assert all(spec.model_name == "Qwen/Qwen3.5-122B-A10B" for spec in run_specs)
    assert all(spec.benchmark_key == "constant-3k-prefix-tool-calling" for spec in run_specs)

    expected_images = {
        "pilot-default": None,
        "pilot-stock-svc": (
            "registry.redhat.io/rhaii/vllm-cuda-rhel9"
            "@sha256:6685c88319c66c6456afd325bf4e1b97b9582fa3258aee3c9ff8cc9a230f3efa"
        ),
        "pilot-v023-svc": (
            "docker.io/vllm/vllm-openai"
            "@sha256:3a1e7f5904e1a1192a02aa0086ceaffc33985d7044c7bb25b3a43d61bdbe3ac0"
        ),
    }

    for run_spec in run_specs:
        with runtime_config.activate_run_spec(run_spec):
            profile = runtime_config.get_deployment_profile()
            workload = runtime_config.get_workload_config()
            manifest = render_inference_service_from_parts(
                config_dir=PROJECT_ORCHESTRATION_DIR,
                namespace=runtime_config.get_namespace(),
                inference_service=runtime_config.get_platform_config()["inference_service"],
                model_name=runtime_config.get_model_name(),
                model_slug=runtime_config.get_model_slug(),
                deployment_profile=profile,
                model_cache=runtime_config.get_model_cache_config(),
                deployment_profile_name=run_spec.deployment_profile_name,
                workload=workload,
            )

            assert manifest["spec"]["replicas"] == 4
            assert manifest["spec"]["parallelism"]["tensor"] == 4

            container = manifest["spec"]["template"]["containers"][0]
            assert container.get("image") == expected_images[run_spec.deployment_profile_name]

            env_map = {item["name"]: item["value"] for item in container["env"]}
            vllm_args = env_map["VLLM_ADDITIONAL_ARGS"]
            for expected_arg in (
                "--dtype=bfloat16",
                "--max-model-len=20480",
                "--async-scheduling",
                "--default-chat-template-kwargs='{\"enable_thinking\":false}'",
                "--enable-auto-tool-choice",
                "--tool-call-parser=qwen3_coder",
                '--limit-mm-per-prompt=\'{"image":0,"video":0}\'',
                '--speculative-config=\'{"method":"mtp","num_speculative_tokens":4}\'',
                "--gpu-memory-utilization=0.9",
                "--seed=42",
                "--enable-prefix-caching",
                "--mamba-cache-mode=align",
                "--enable-prompt-tokens-details",
                "--trust-remote-code",
            ):
                assert expected_arg in vllm_args

            if run_spec.deployment_profile_name == "pilot-default":
                assert "scheduler" in manifest["spec"]["router"]
            else:
                assert "router" not in manifest["spec"]

    expected_path = (
        PROJECT_ORCHESTRATION_DIR
        / "manifests"
        / "workloads"
        / "constant-3k-prefix-tool-calling.yaml"
    )
    assert (
        test_phase._resolve_benchmark_config_path(
            core_config.project.get_config(
                "workloads.benchmarks['constant-3k-prefix-tool-calling']", print=False
            )
        )
        == expected_path
    )
    config_data = yaml.safe_load(expected_path.read_text(encoding="utf-8"))
    assert config_data["spec"]["profile"] == {
        "kind": "constant",
        "warmup": 75,
        "rampup_duration": 35,
    }
    assert config_data["spec"]["backend"]["stream"] is False
    assert config_data["spec"]["backend"]["max_tokens"] == 2048
    assert config_data["spec"]["backend"]["extras"]["body"]["tool_choice"] == "required"
    assert config_data["spec"]["data"][0]["server_tool_call_turns"] == [0]
    assert "output_tokens" not in config_data["spec"]["data"][0]
    assert config_data["spec"]["constraints"] == [{"kind": "max_duration", "seconds": 1275}]
    assert [entry["profile.rate"] for entry in config_data["benchmarks"]] == [2, 6]
