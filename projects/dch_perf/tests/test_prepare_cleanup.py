"""Contracts for the DCH lifecycle and the existing Forge pipeline."""

import json
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

from projects.dch_perf.orchestration import ci, target
from projects.dch_perf.toolbox import CRDS, DCS, OWNER
from projects.dch_perf.toolbox.cleanup import main as cleanup
from projects.dch_perf.toolbox.prepare import main as prepare

ROOT = Path(__file__).resolve().parents[3]


def test_target_verification_fails_closed_on_failed_oc(monkeypatch, tmp_path):
    kube = tmp_path / "kubeconfig"
    kube.touch()
    monkeypatch.setenv("KUBECONFIG", str(kube))
    monkeypatch.setattr(target, "oc", Mock(side_effect=RuntimeError("unreachable")))
    with pytest.raises(RuntimeError, match="unreachable"):
        with target.selected_cluster(dict(kubeconfig=None, context=None, expected_api_server=None)):
            pytest.fail("unverified target")


def test_existing_unowned_backend_namespace_is_not_accepted(monkeypatch):
    command = Mock(return_value=SimpleNamespace(stdout=CRDS[0]))
    monkeypatch.setattr(prepare, "oc", command)
    with pytest.raises(RuntimeError, match="already installed"):
        prepare.install_controller.original_func(SimpleNamespace(source_commit="a" * 40), None)
    command.assert_called_once()


@pytest.mark.parametrize("owner", ["dch-this", "dch-other"])
def test_cleanup_deletes_only_the_current_runs_dcs(monkeypatch, owner):
    ns = "dch-this"
    command = Mock(return_value=SimpleNamespace(stdout=CRDS[0]))
    monkeypatch.setattr(cleanup, "oc", command)
    monkeypatch.setattr(
        cleanup, "oc_get_json", lambda *a, **kw: {"metadata": {"labels": {OWNER: owner}}}
    )
    with nullcontext() if owner == ns else pytest.raises(RuntimeError, match="another run"):
        cleanup.remove_service.original_func(SimpleNamespace(namespace=ns), SimpleNamespace())
    deletes = [c.args for c in command.call_args_list if "delete" in c.args]
    assert deletes == (
        [("-n", ns, "delete", CRDS[0], DCS, "--timeout=180s")] if owner == ns else []
    )


def test_controller_cleanup_preserves_operator_with_remaining_custom_resources(monkeypatch):
    command = Mock(return_value=SimpleNamespace(stdout="example"))
    monkeypatch.setattr(cleanup, "oc", command)
    monkeypatch.setattr(cleanup, "owned", lambda *a: True)
    with pytest.raises(RuntimeError, match="still in use"):
        cleanup.remove_installation.original_func(
            SimpleNamespace(namespace="dch-this"), SimpleNamespace(crds=CRDS)
        )
    assert all("delete" not in c.args for c in command.call_args_list)


def test_database_provision_keeps_generated_password_out_of_artifacts(monkeypatch, tmp_path):
    command = Mock()
    monkeypatch.setattr(prepare, "oc", command)
    prepare.provision_storage.original_func(
        SimpleNamespace(namespace="dch-this", artifact_dir=tmp_path), None
    )
    _, postgres, dch = command.call_args_list
    assert postgres.kwargs["handled_secretly"] and dch.kwargs["handled_secretly"]
    password = json.loads(postgres.kwargs["input_text"])["stringData"]["password"]
    assert password in dch.kwargs["input_text"]
    assert not list(tmp_path.iterdir())


def test_readiness_preflight_only_calls_readiness_tool(monkeypatch):
    monkeypatch.setenv("FJOB_NAME", "example")
    check = Mock()
    monkeypatch.setattr(ci.readiness, "run", check)
    ci.preflight.callback.__wrapped__()
    check.assert_called_once_with(namespace=ci.namespace(), create=False)


def test_source_checkout_requires_a_pinned_commit():
    with pytest.raises(ValueError, match="full commit"):
        prepare.install_controller.original_func(SimpleNamespace(source_commit="main"), None)


def test_prepare_preset_uses_existing_full_pipeline() -> None:
    presets = yaml.safe_load(
        (ROOT / "projects/dch_perf/orchestration/presets.d/presets.yaml").read_text()
    )
    assert presets["prepare-cleanup"]["ci_job.pipeline"] == "forge-full"

    config = yaml.safe_load((ROOT / "projects/dch_perf/orchestration/config.yaml").read_text())
    mlflow = config["caliper"]["export"]["backend"]["mlflow"]
    assert mlflow["enabled"] is True
    assert mlflow["config"]["workspace"] == "aharush"
    assert mlflow["secrets"]["vault"]["name"] == "psap-forge-mlflow-export"
    assert mlflow["secrets"]["vault"]["mlflow_secret"] == "mlflow-secret.yaml"

    workflow = yaml.safe_load(
        (ROOT / "fournos/gitops/base/workflows/pipeline-full.yaml").read_text()
    )
    steps = [
        parameter["value"]
        for task in [*workflow["spec"]["tasks"], *workflow["spec"]["finally"]]
        for parameter in task["params"]
        if parameter["name"] == "job-step"
    ]
    assert presets["__multiple"] and presets["prepare-cleanup"]["skip.test"]
    assert steps == [
        "pre-cleanup",
        "prepare",
        "preflight",
        "test",
        "post-cleanup",
        "export-artifacts",
    ]

    ci_source = (ROOT / "projects/dch_perf/orchestration/ci.py").read_text()
    assert "def prepare(" in ci_source
    assert "def preflight(" in ci_source
    assert "ibmcloud" not in ci_source
    assert "caliper_export_entrypoint" in ci_source
    assert "caliper_export_list_vaults" in ci_source
