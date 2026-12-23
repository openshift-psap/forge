"""Unit tests for RHAIIS vLLM major-release nightly receiver, CPT launcher, and wiring."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from projects.core.dsl.utils.k8s import is_valid_k8s_name
from projects.core.nightly.base_receiver import ResolvedImage
from projects.core.notifications.provider import NotificationContext
from projects.rhaiis.nightly_resolvers import cpt_launcher, dockerhub_receiver
from projects.rhaiis.nightly_resolvers.cpt_launcher import (
    RhaiisCptNightlyLauncher,
    expand_cpt_pipeline,
    format_kickoff_slack_message,
)
from projects.rhaiis.nightly_resolvers.dockerhub_receiver import (
    DockerHubMajorReleaseReceiver,
    format_version_label,
    parse_major_release_tag,
)

RHAIIS_ORCH_DIR = Path(__file__).resolve().parents[1] / "orchestration"
CPT_FILE = RHAIIS_ORCH_DIR / "cpt.d" / "cpt.yaml"
GITOPS_NIGHTLIES_DIR = Path(__file__).resolve().parents[3] / "fournos" / "gitops" / "nightlies"

_FAKE_DIGEST = "sha256:" + "a" * 64


class _FakeResponse:
    def __init__(
        self, status_code: int = 200, payload: dict | None = None, headers: dict | None = None
    ):
        self.status_code = status_code
        self._payload = payload or {}
        self.headers = headers or {}

    @property
    def ok(self) -> bool:
        return 200 <= self.status_code < 300

    def json(self) -> dict:
        return self._payload


class _FakeSession:
    def __init__(self, pages: list[dict], manifests: dict[str, _FakeResponse]):
        self._pages = pages
        self._manifests = manifests
        self.headers: dict[str, str] = {}
        self.requested_urls: list[str] = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def get(self, url: str, **kwargs):
        self.requested_urls.append(url)
        if "auth.docker.io/token" in url:
            return _FakeResponse(200, {"token": "fake-token"})
        if "hub.docker.com/v2/repositories/" in url:
            page_idx = (
                sum(1 for u in self.requested_urls if "hub.docker.com/v2/repositories/" in u) - 1
            )
            return _FakeResponse(200, self._pages[page_idx])
        if "registry-1.docker.io/v2/" in url:
            tag = url.rsplit("/manifests/", 1)[1]
            return self._manifests[tag]
        raise AssertionError(f"Unexpected URL: {url}")


# ---------------------------------------------------------------------------
# Docker Hub major-release receiver
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tag", "expected"),
    [
        ("v0.35.0", (0, 35)),
        ("v0.34.0", (0, 34)),
        ("v0.33.0", (0, 33)),
        ("v1.0.0", (1, 0)),
        ("v0.27.1", None),
        ("v0.33.0rc3", None),
        ("v0.35.0-x86_64", None),
        ("v0.35.0-efa", None),
        ("v0.35.0-aarch64", None),
        ("nightly", None),
        ("latest", None),
        ("cu135-nightly", None),
    ],
)
def test_parse_major_release_tag(tag, expected):
    assert parse_major_release_tag(tag) == expected


def test_format_version_label():
    assert format_version_label("v0.35.0") == "vLLM-0.35.0"
    assert format_version_label("v0.34.0") == "vLLM-0.34.0"
    with pytest.raises(ValueError, match="major release tag"):
        format_version_label("v0.35.1")


def test_dockerhub_receiver_selects_highest_major_and_previous_compare_version(monkeypatch):
    pages = [
        {
            "results": [
                {"name": "nightly"},
                {"name": "v0.35.0-x86_64"},
                {"name": "v0.35.1"},
                {"name": "v0.33.0rc3"},
                {"name": "v0.34.0"},
                {"name": "v0.35.0"},
            ],
            "next": "https://hub.docker.com/v2/repositories/vllm/vllm-openai/tags?page=2",
        },
        {
            "results": [
                {"name": "v0.33.0"},
                {"name": "v0.32.0-cu129"},
            ],
            "next": None,
        },
    ]
    manifests = {
        "v0.35.0": _FakeResponse(200, headers={"Docker-Content-Digest": _FAKE_DIGEST}),
    }
    monkeypatch.setattr(
        dockerhub_receiver.requests, "Session", lambda: _FakeSession(pages, manifests)
    )

    receiver = DockerHubMajorReleaseReceiver(
        {
            "repository": "vllm/vllm-openai",
            "engine": "vllm",
            "accelerator": "nvidia",
            "version_prefix": "vLLM-",
        }
    )
    resolved = receiver.resolve()

    assert resolved == ResolvedImage(
        version="vLLM-0.35.0",
        overrides={
            "rhaiis.engines.vllm.images.nvidia": "vllm/vllm-openai:v0.35.0",
            "tests.rhaiis.version": "vLLM-0.35.0",
            "tests.rhaiis.compare_version": "vLLM-0.34.0",
        },
    )


def test_dockerhub_receiver_falls_back_when_top_tag_manifest_is_404(monkeypatch):
    pages = [
        {
            "results": [
                {"name": "v0.36.0"},
                {"name": "v0.35.0"},
                {"name": "v0.34.0"},
            ],
            "next": None,
        }
    ]
    manifests = {
        "v0.36.0": _FakeResponse(404),
        "v0.35.0": _FakeResponse(200, headers={"Docker-Content-Digest": _FAKE_DIGEST}),
    }
    monkeypatch.setattr(
        dockerhub_receiver.requests, "Session", lambda: _FakeSession(pages, manifests)
    )

    receiver = DockerHubMajorReleaseReceiver({"repository": "vllm/vllm-openai"})
    resolved = receiver.resolve()

    assert resolved.version == "vLLM-0.35.0"
    assert resolved.overrides["rhaiis.engines.vllm.images.nvidia"] == "vllm/vllm-openai:v0.35.0"
    assert resolved.overrides["tests.rhaiis.compare_version"] == "vLLM-0.34.0"


# ---------------------------------------------------------------------------
# CPT matrix expansion (real cpt.yaml: cpt-rhaiis-3.6-h200)
# ---------------------------------------------------------------------------


def test_expand_cpt_rhaiis_3_6_h200_on_zeus():
    image = ResolvedImage(
        version="vLLM-0.35.0",
        overrides={
            "rhaiis.engines.vllm.images.nvidia": "vllm/vllm-openai:v0.35.0",
            "tests.rhaiis.version": "vLLM-0.35.0",
            "tests.rhaiis.compare_version": "vLLM-0.34.0",
        },
    )

    jobs = expand_cpt_pipeline(
        cpt_file=CPT_FILE,
        cpt_pipeline="cpt-rhaiis-3.6-h200",
        cluster="zeus",
        image=image,
        compare_version="vLLM-0.34.0",
        base_overrides={
            "caliper.postprocess.csv_dashboard.enabled": True,
            "rhaiis.profiler.enabled": True,
            "tests.rhaiis.slack_notify_always": True,
        },
        slack_user="S0CV57NA9BQ",
        child_experiment="rhaiis-vllm-nightly",
        version_key="caliper.export.backend.mlflow.config.parameters.vllm_version",
        launch_id="a1b2c3",
    )

    cpt_data = yaml.safe_load(CPT_FILE.read_text())
    expected_models = list(cpt_data["cpt-rhaiis-3.6-h200"]["__models"].keys())
    assert [j.model_entry for j in jobs] == expected_models
    assert len(jobs) == 20

    # All job names AND their final hyphen-delimited tokens (used by RHAIIS
    # deployment naming and post-cleanup) must be unique and K8s-valid.
    job_names = [j.job_name for j in jobs]
    assert len(set(job_names)) == len(jobs)
    final_tokens = [name.rsplit("-", 1)[-1] for name in job_names]
    assert len(set(final_tokens)) == len(jobs)
    assert all(token.startswith("a1b2c3") for token in final_tokens)
    for name in job_names:
        assert len(name) <= 63
        assert is_valid_k8s_name(name), name

    # A second launch for the same model produces a distinct final cleanup token.
    second_launch = expand_cpt_pipeline(
        cpt_file=CPT_FILE,
        cpt_pipeline="cpt-rhaiis-3.6-h200",
        cluster="zeus",
        image=image,
        compare_version="vLLM-0.34.0",
        base_overrides={},
        slack_user="S0CV57NA9BQ",
        child_experiment="rhaiis-vllm-nightly",
        version_key=None,
        launch_id="d4e5f6",
    )
    second_tokens = {j.job_name.rsplit("-", 1)[-1] for j in second_launch}
    assert set(final_tokens).isdisjoint(second_tokens)

    by_entry = {j.model_entry: j for j in jobs}

    # Check a TP1 model with default workloads
    qwen_vl = by_entry["qwen3-vl-30b/tp1"]
    assert qwen_vl.args == ["nvidia", "vllm", "zeus", "qwen3-vl-30b"]
    assert qwen_vl.tp == 1
    assert qwen_vl.gpu_type == "h200"
    assert qwen_vl.overrides["tests.rhaiis.workload_keys"] == [
        "ci-quick",
        "profile1",
        "profile2",
        "profile4",
        "profile7",
        "profile6",
    ]
    assert qwen_vl.overrides["rhaiis.engines.vllm.images.nvidia"] == "vllm/vllm-openai:v0.35.0"
    assert qwen_vl.overrides["tests.rhaiis.version"] == "vLLM-0.35.0"
    assert qwen_vl.overrides["tests.rhaiis.compare_version"] == "vLLM-0.34.0"
    assert qwen_vl.overrides["tests.rhaiis.slack_user"] == "S0CV57NA9BQ"
    assert qwen_vl.overrides["rhaiis.profiler.enabled"] is True
    assert qwen_vl.overrides["caliper.postprocess.csv_dashboard.enabled"] is True
    assert qwen_vl.overrides["tests.rhaiis.slack_notify_always"] is True
    assert (
        qwen_vl.overrides["caliper.export.backend.mlflow.config.experiment"]
        == "rhaiis-vllm-nightly"
    )
    assert (
        qwen_vl.overrides["caliper.export.backend.mlflow.config.parameters.vllm_version"]
        == "vLLM-0.35.0"
    )

    # Check a TP8 model with per-model __workloads & vllm args
    deepseek = by_entry["deepseek-v4-pro/tp8"]
    assert deepseek.args == ["nvidia", "vllm", "zeus", "deepseek-v4-pro"]
    assert deepseek.tp == 8
    assert deepseek.overrides["tests.rhaiis.workload_keys"] == [
        "profile1",
        "profile2",
        "profile4",
        "profile5",
        "profile7",
        "profile6",
    ]
    assert deepseek.overrides["rhaiis.engines.vllm.args.kv-cache-dtype"] == "fp8"
    assert deepseek.overrides["rhaiis.engines.vllm.args.tokenizer-mode"] == "deepseek_v4"


def test_expand_cpt_rejects_unsupported_cluster():
    with pytest.raises(ValueError, match="not supported"):
        expand_cpt_pipeline(
            cpt_file=CPT_FILE,
            cpt_pipeline="cpt-rhaiis-3.6-h200",
            cluster="b200",
            image=ResolvedImage(version="vLLM-0.35.0", overrides={}),
            compare_version="vLLM-0.34.0",
            base_overrides={},
            slack_user="",
            child_experiment=None,
            version_key=None,
            launch_id="a1b2c3",
        )


# ---------------------------------------------------------------------------
# RhaiisCptNightlyLauncher execution & kickoff Slack message
# ---------------------------------------------------------------------------


def test_cpt_launcher_submits_all_models_with_nightly_priority_and_sends_kickoff(
    monkeypatch, tmp_path
):
    cfg_values = {
        "nightly.fjob.cluster": "zeus",
        "nightly.fjob.exclusive": False,
        "nightly.fjob.priority": "nightly",
        "nightly.fjob.pipeline": "forge-full",
        "nightly.fjob.owner": "Harshith-umesh",
        "nightly.fjob.capture_pod_logs": False,
        "nightly.fjob.env": {"PULL_PULL_SHA": None, "PULL_NUMBER": None},
        "nightly.fjob.extraEnv": {"CUSTOM_FLAG": "1"},
        "nightly.forge.configOverrides": {
            "caliper.postprocess.csv_dashboard.enabled": True,
            "rhaiis.profiler.enabled": True,
            "tests.rhaiis.slack_notify_always": True,
        },
        "nightly.forge.version_key": "caliper.export.backend.mlflow.config.parameters.vllm_version",
        "tests.rhaiis.slack_user": "S0CV57NA9BQ",
    }

    class _FakeCfg:
        def get_config(self, key, default=None):
            return cfg_values.get(key, default)

    submitted_calls = []

    def fake_submit_and_wait(project, **kwargs):
        submitted_calls.append((project, kwargs))
        return SimpleNamespace(final_job_name=kwargs["job_name"])

    kickoff_messages = []
    notifications = []

    monkeypatch.setattr(cpt_launcher.config, "project", _FakeCfg())
    monkeypatch.setattr(cpt_launcher.env, "ARTIFACT_DIR", tmp_path)
    monkeypatch.setattr(cpt_launcher, "submit_and_wait", fake_submit_and_wait)
    monkeypatch.setattr(
        cpt_launcher,
        "_send_kickoff_slack_message",
        lambda msg: kickoff_messages.append(msg) or True,
    )
    monkeypatch.setattr(
        cpt_launcher.ci_lib,
        "add_notification_file",
        lambda name, msg, **kw: notifications.append((name, msg)),
    )

    launcher = RhaiisCptNightlyLauncher(
        {
            "cpt_pipeline": "cpt-rhaiis-3.6-h200",
            "child_experiment": "rhaiis-vllm-nightly",
            "slack_user": "S0CV57NA9BQ",
            "notify_kickoff": True,
            "wait": False,
        }
    )

    image = ResolvedImage(
        version="vLLM-0.35.0",
        overrides={
            "rhaiis.engines.vllm.images.nvidia": "vllm/vllm-openai:v0.35.0",
            "tests.rhaiis.version": "vLLM-0.35.0",
            "tests.rhaiis.compare_version": "vLLM-0.34.0",
        },
    )

    # Even if last_version skipped vLLM-0.34.0 (e.g. last_version="vLLM-0.33.0"),
    # the launcher preserves the receiver's previous-major baseline (vLLM-0.34.0).
    metadata = launcher.launch(
        project="rhaiis",
        image=image,
        last_version="vLLM-0.33.0",
        verifier_cfg={"experiment": "rhaiis-vllm-nightly-status"},
        verifier=SimpleNamespace(),
    )

    assert metadata == {"test_experiment": "rhaiis-vllm-nightly"}
    assert len(submitted_calls) == 20

    cpt_run_ids = set()
    for project, kwargs in submitted_calls:
        assert project == "rhaiis"
        assert kwargs["cluster_name"] == "zeus"
        assert kwargs["exclusive"] is False
        assert kwargs["priority"] == "nightly"
        assert kwargs["wait"] is False
        assert kwargs["gpu_type"] == "h200"
        assert kwargs["pipeline_name"] == "forge-full"
        assert kwargs["owner"] == "Harshith-umesh"
        assert kwargs["env"]["CUSTOM_FLAG"] == "1"
        assert kwargs["variables_overrides"]["tests.rhaiis.version"] == "vLLM-0.35.0"
        assert kwargs["variables_overrides"]["tests.rhaiis.compare_version"] == "vLLM-0.34.0"
        assert kwargs["variables_overrides"]["tests.rhaiis.slack_user"] == "S0CV57NA9BQ"

        ann = kwargs["annotations"]
        cpt_run_ids.add(ann["fournos.dev/cpt-run-id"])
        assert ann["fournos.dev/cpt-pipeline-key"] == "cpt-rhaiis-3.6-h200"
        cpt_meta = json.loads(ann["fournos.dev/cpt-run-metadata"])
        assert cpt_meta["project"] == "rhaiis"
        assert cpt_meta["pipeline_key"] == "cpt-rhaiis-3.6-h200"
        assert cpt_meta["version_label"] == "vLLM-0.35.0"
        assert cpt_meta["cluster"] == "zeus"
        assert cpt_meta["accelerator"] == "nvidia"
        assert cpt_meta["engine"] == "vllm"
        assert cpt_meta["engine_version"] == "vllm/vllm-openai:v0.35.0"
        assert cpt_meta["fournos_pipeline"] == "forge-full"
        assert cpt_meta["owner"] == "Harshith-umesh"
        assert cpt_meta["configured_model_count"] == 20
        assert cpt_meta["model_key"] == cpt_meta["model_name"]
        assert cpt_meta["model_preset"] == kwargs["args"][-1]
        assert cpt_meta["workloads"] == kwargs["variables_overrides"]["tests.rhaiis.workload_keys"]

    # All 20 child jobs must share one CPT run ID so Control Center groups them together.
    assert len(cpt_run_ids) == 1

    # Submitted jobs artifact is persisted
    summary = json.loads((tmp_path / "submitted_cpt_jobs.json").read_text())
    assert summary["cpt_run_id"] == next(iter(cpt_run_ids))
    assert summary["version"] == "vLLM-0.35.0"
    assert summary["compare_version"] == "vLLM-0.34.0"
    assert summary["priority"] == "nightly"
    assert len(summary["jobs"]) == 20

    # Exactly one kickoff message tagging psap-rhaiis-alerts-team (S0CV57NA9BQ)
    assert len(kickoff_messages) == 1
    msg = kickoff_messages[0]
    assert "<!subteam^S0CV57NA9BQ>" in msg
    assert "vLLM-0.35.0" in msg
    assert "vLLM-0.34.0" in msg
    assert "vllm/vllm-openai:v0.35.0" in msg
    assert "cpt-rhaiis-3.6-h200" in msg
    assert "zeus" in msg
    assert "priority: nightly" in msg
    assert "Jobs Launched:* 20" in msg

    assert notifications and notifications[0][0] == "nightly-cpt-launched"


def test_format_kickoff_slack_message_formats_group_mention():
    msg = format_kickoff_slack_message(
        version="vLLM-0.35.0",
        compare_version="vLLM-0.34.0",
        serving_image="vllm/vllm-openai:v0.35.0",
        cpt_pipeline="cpt-rhaiis-3.6-h200",
        cluster="zeus",
        priority="nightly",
        owner="Harshith-umesh",
        slack_user="S0CV57NA9BQ",
        submitted_jobs=[("qwen3-vl-30b/tp1", "rhaiis-vllm-0-35-0-qwen3-vl-30b-tp1-01")],
    )
    assert "*Triggered by:* <!subteam^S0CV57NA9BQ>" in msg
    assert "*Compare Version:* vLLM-0.34.0" in msg
    assert "`qwen3-vl-30b/tp1` → `rhaiis-vllm-0-35-0-qwen3-vl-30b-tp1-01`" in msg


# ---------------------------------------------------------------------------
# Project config loading, CI wiring, Slack silence, and GitOps manifest
# ---------------------------------------------------------------------------


def test_rhaiis_nightly_config_and_presets_load_cleanly(monkeypatch, tmp_path):
    from projects.core.library import config, env

    monkeypatch.setenv("ARTIFACT_DIR", str(tmp_path))
    monkeypatch.setattr(env, "ARTIFACT_DIR", tmp_path)
    monkeypatch.setattr(env, "BASE_ARTIFACT_DIR", tmp_path)

    try:
        config.project = None
        config.write_variables_override(presets=["nightly-status"])
        config.init(RHAIIS_ORCH_DIR, apply_cluster_config=False)

        assert config.project.get_config("nightly.source") == "vllm_dockerhub"
        assert config.project.get_config("nightly.fjob.cluster") == "zeus"
        assert config.project.get_config("nightly.fjob.exclusive") is False
        assert config.project.get_config("nightly.fjob.priority") == "nightly"
        assert config.project.get_config("nightly.force") is False
        assert config.project.get_config("tests.rhaiis.slack_user") == "S0CV57NA9BQ"
        assert config.project.get_config("tests.rhaiis.slack_notify_always") is False
        assert config.project.get_config("caliper.postprocess.csv_dashboard.enabled") is False
        assert (
            config.project.get_config("caliper.export.backend.mlflow.config.experiment")
            == "rhaiis-vllm-nightly-status"
        )

        # Verify core nightly-force preset stacks cleanly on nightly-status
        config.project = None
        config.write_variables_override(presets=["nightly-status", "nightly-force"])
        config.init(RHAIIS_ORCH_DIR, apply_cluster_config=False)
        assert config.project.get_config("nightly.force") is True
    finally:
        config.project = None


def test_slack_provider_is_silent_on_skipped_nightly(monkeypatch):
    from projects.core.library import config
    from projects.rhaiis.orchestration.slack_provider import RhaiisSlackProvider

    class _Cfg:
        def get_config(self, key, default=None):
            return True if key == "tests.rhaiis.slack_notify_always" else default

    monkeypatch.setattr(config, "project", _Cfg())
    provider = RhaiisSlackProvider()
    ctx = NotificationContext(
        project_name="rhaiis",
        finish_reason="skipped",
        status={"success": True},
    )
    assert provider.should_notify(ctx) is False


def test_resolve_fournos_spec_skips_hardware_for_clusterless_nightly(monkeypatch):
    import sys

    sys.path.insert(0, str(RHAIIS_ORCH_DIR))
    try:
        import ci as rhaiis_ci
    finally:
        sys.path.pop(0)

    monkeypatch.setattr(
        rhaiis_ci,
        "resolve_hardware_request",
        lambda hw: pytest.fail("should not resolve GPU hardware for clusterless/nightly"),
    )

    spec = {"clusterless": True, "pipeline": "nightly", "hardware": {"gpuCount": 1}}
    rhaiis_ci.resolve_fournos_spec(spec)
    assert spec["hardware"] is None


def test_gitops_nightly_manifest_and_kustomization():
    kustomization = yaml.safe_load((GITOPS_NIGHTLIES_DIR / "kustomization.yaml").read_text())
    assert "rhaiis-vllm-nightly.yaml" in kustomization["resources"]

    manifest = yaml.safe_load((GITOPS_NIGHTLIES_DIR / "rhaiis-vllm-nightly.yaml").read_text())
    assert manifest["kind"] == "FournosJob"
    assert manifest["metadata"]["name"] == "rhaiis-vllm-nightly"
    assert manifest["spec"]["clusterless"] is True
    assert manifest["spec"]["exclusive"] is False
    assert manifest["spec"]["pipeline"] == "nightly"
    assert manifest["spec"]["executionEngine"]["forge"] == {
        "project": "rhaiis",
        "args": ["nightly-status"],
    }
