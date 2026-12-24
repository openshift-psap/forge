"""Tests for the explicit, reviewed foundation toolbox commands."""

from __future__ import annotations

import json
import shlex
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from projects.agentic_performance_lab.toolbox.configure_openshell_gateway_auth import (
    main as gateway_auth,
)
from projects.agentic_performance_lab.toolbox.install_openshell_gateway import main as gateway
from projects.agentic_performance_lab.toolbox.plan_admin_foundation import (
    approval,
    plan,
    validation,
)
from projects.agentic_performance_lab.toolbox.plan_admin_foundation import main as planner
from projects.agentic_performance_lab.toolbox.plan_admin_foundation.foundation import (
    AdminFoundationError,
    _sha256,
)
from projects.agentic_performance_lab.toolbox.verify_admin_foundation import main as verification
from projects.core.dsl import runtime
from projects.core.dsl.cli import create_dynamic_parser

INSTALLATION_ID = "aharush-tandem-lab01"
CONTEXT = "explicit-target"
SERVER = "https://api.example.com:6443"
IDENTITY = "system:admin"
NAMESPACES = {"controller": f"{INSTALLATION_ID}-controller", "gateway": f"{INSTALLATION_ID}-os"}


def test_reviewed_operation_rejects_a_changed_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = tmp_path / "controller-install.yaml"
    manifest.write_text("reviewed manifest\n", encoding="utf-8")
    files = {"controller_install": _sha256(manifest)}
    resource_names = {"controller_install": []}
    source_commit = "a" * 40
    digest = plan._review_digest(
        files=files,
        pinned_assets={},
        resource_names=resource_names,
        target_server=SERVER,
        target_identity=IDENTITY,
        target_context=CONTEXT,
        source_commit=source_commit,
        installation_id=INSTALLATION_ID,
        infrastructure_namespaces=NAMESPACES,
    )
    report = tmp_path / "admin-foundation-readiness.json"
    report.write_text(
        json.dumps(
            {
                "status": "INSTALLING",
                "apply_requested": True,
                "review_sha256": digest,
                "installation_id": INSTALLATION_ID,
                "infrastructure_namespaces": NAMESPACES,
                "target": {"api_server": SERVER, "context": CONTEXT, "identity": IDENTITY},
                "source": {"git_commit": source_commit},
                "pinned_assets": {},
                "resource_names": resource_names,
                "sha256": files,
                "diff_files": {"controller_install": str(manifest)},
            }
        ),
        encoding="utf-8",
    )
    cluster_check = Mock(return_value=(SERVER, IDENTITY))
    monkeypatch.setattr(approval, "_verify_target", cluster_check)
    kubeconfig = tmp_path / "target.kubeconfig"
    args = {
        "kubeconfig": kubeconfig,
        "target_context": CONTEXT,
        "expected_api_server": SERVER,
        "review_report": report,
        "review_sha256": digest,
        "namespace": NAMESPACES["controller"],
        "namespace_role": "controller",
        "inputs": {"controller_install": manifest},
    }
    oc, installation_id = approval.require_approved_inputs(**args)
    assert oc == ["oc", "--kubeconfig", str(kubeconfig), "--context", CONTEXT]
    assert installation_id == INSTALLATION_ID
    cluster_check.assert_called_once()

    cluster_check.reset_mock()
    manifest.write_text("changed after review\n", encoding="utf-8")
    with pytest.raises(AdminFoundationError, match="reviewed install input changed"):
        approval.require_approved_inputs(**args)
    cluster_check.assert_not_called()


def test_gateway_command_uses_only_the_explicit_target_and_helm_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kubeconfig = tmp_path / "target.kubeconfig"
    chart = tmp_path / "chart"
    values = tmp_path / "gateway-values.yaml"
    post_renderer = tmp_path / "post-renderer.py"
    report = tmp_path / "admin-foundation-readiness.json"
    oc = ["oc", "--kubeconfig", str(kubeconfig), "--context", CONTEXT]
    check = Mock(return_value=(oc, INSTALLATION_ID))
    command = Mock()
    monkeypatch.setattr(gateway, "require_approved_inputs", check)
    monkeypatch.setattr(gateway, "_run", command)

    def run_tasks(arguments):
        args = SimpleNamespace(**arguments, artifact_dir=tmp_path)
        ctx = SimpleNamespace()
        for task in (gateway.verify_review, gateway.install_gateway, gateway.wait_for_gateway):
            task.original_func(args, ctx)

    monkeypatch.setattr(gateway, "execute_tasks", run_tasks)
    namespace = NAMESPACES["gateway"]
    release = f"{INSTALLATION_ID}-os"

    parser = create_dynamic_parser(gateway.run, positional_args=[])
    arguments = parser.parse_args(
        [
            "--kubeconfig",
            str(kubeconfig),
            "--target-context",
            CONTEXT,
            "--expected-api-server",
            SERVER,
            "--namespace",
            namespace,
            "--release",
            release,
            "--chart",
            str(chart),
            "--values",
            str(values),
            "--post-renderer",
            str(post_renderer),
            "--review-report",
            str(report),
            "--review-sha256",
            "reviewed-hash",
        ]
    )
    gateway.run(**vars(arguments))

    assert check.call_args.kwargs["review_sha256"] == "reviewed-hash"
    assert check.call_args.kwargs["inputs"] == {
        "patched_gateway_chart": chart,
        "gateway_values": values,
        "gateway_post_renderer": post_renderer,
    }
    helm = command.call_args_list[0].args[0]
    assert helm[:5] == ["helm", "--kubeconfig", str(kubeconfig), "--kube-context", CONTEXT]
    assert helm[5:12] == [
        "upgrade",
        "--install",
        release,
        str(chart),
        "--namespace",
        namespace,
        "--values",
    ]
    assert helm[12:15] == [str(values), "--post-renderer", str(post_renderer)]
    assert command.call_args_list[1].args[0] == [
        *oc,
        "rollout",
        "status",
        f"statefulset/{release}-openshell",
        "-n",
        namespace,
        "--timeout=600s",
    ]
    evidence = json.loads((tmp_path / "helm-release.json").read_text())
    assert evidence == {
        "kind": "HelmRelease",
        "name": release,
        "namespace": namespace,
        "result": "installed",
    }


def test_planner_restart_command_round_trips_configuration_and_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    configuration = validation.validate_configuration(None)
    configuration["sandbox"]["workspace"]["size"] = "4Gi"
    kubeconfig = tmp_path / "kube config"
    assets_dir = tmp_path / "assets"
    output_dir = tmp_path / "review"
    mask = "b" * 64
    expected = {
        "kubeconfig": kubeconfig,
        "target_context": CONTEXT,
        "expected_api_server": SERVER,
        "assets_dir": assets_dir,
        "output_dir": output_dir,
        "configuration": configuration,
        "apply": True,
        "review_sha256": mask,
        "allow_auto_apply": False,
    }
    caller_frame = SimpleNamespace(f_code=SimpleNamespace(co_filename=planner.__file__))
    runtime._generate_restart_script(expected, caller_frame, tmp_path)
    restart = (tmp_path / "restart.sh.txt").read_text(encoding="utf-8")
    arguments = shlex.split(restart.replace("\\\n", ""), comments=True)
    parsed = create_dynamic_parser(planner.run, positional_args=[]).parse_args(arguments[2:])
    result = {"status": "INSTALLING"}
    execute = Mock(return_value=SimpleNamespace(plan=SimpleNamespace(report=result)))
    monkeypatch.setattr(planner, "execute_tasks", execute)

    assert planner.run(**vars(parsed)) == result
    execute.assert_called_once_with(expected)


@pytest.mark.parametrize("endpoint_appears", [True, False], ids=["eventual", "missing"])
def test_gateway_readiness_retries_until_endpoint_is_ready(
    monkeypatch: pytest.MonkeyPatch, endpoint_appears: bool
) -> None:
    endpoint_reads = 0

    def read_json(oc: list[str], verb: str, kind: str, *args: str, timeout: int) -> dict:
        nonlocal endpoint_reads
        assert verb == "get"
        assert timeout == 15
        if kind == "statefulset":
            return {"status": {"readyReplicas": 1}}
        endpoint_reads += 1
        if endpoint_appears and endpoint_reads == 2:
            return {"subsets": [{"addresses": [{"ip": "192.0.2.1"}]}]}
        return {}

    monkeypatch.setattr(time, "sleep", lambda _: None)
    monkeypatch.setattr(verification, "_read_json", read_json)
    args = SimpleNamespace(
        gateway_name=f"{INSTALLATION_ID}-os-openshell", gateway_namespace=NAMESPACES["gateway"]
    )
    context = SimpleNamespace(oc=["oc", "--context", CONTEXT])
    task = verification.check_gateway._task_info.copy()

    if endpoint_appears:
        runtime._execute_single_task(task, args, context)
        assert context.gateway["ready_endpoints"] == 1
        assert endpoint_reads == 2
    else:
        with pytest.raises(
            runtime.TaskExecutionError, match="no ready replica or Service endpoint"
        ):
            runtime._execute_single_task(task, args, context)
        assert endpoint_reads == 6
        assert not hasattr(context, "gateway")


def test_gateway_tls_readiness_uses_the_installation_client_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read = Mock(return_value={"data": {}})
    tls_check = Mock(return_value=True)
    monkeypatch.setattr(verification, "_read_json", read)
    monkeypatch.setattr(verification, "_validate_tls_secret", tls_check)
    args = SimpleNamespace(
        gateway_namespace=NAMESPACES["gateway"],
        client_tls_secret_name=f"{INSTALLATION_ID}-sandbox-client-tls",
    )
    context = SimpleNamespace(oc=["oc", "--context", CONTEXT], gateway={})

    verification.check_gateway_tls.original_func(args, context)

    assert [call.args[3] for call in read.call_args_list] == [
        args.client_tls_secret_name,
        "openshell-server-tls",
    ]
    assert context.gateway["tls_certificate_secret_names"] == [
        args.client_tls_secret_name,
        "openshell-server-tls",
    ]


def test_gateway_mtls_task_publishes_its_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    command = Mock()
    monkeypatch.setattr(gateway_auth, "_run", command)
    args = SimpleNamespace(
        kubeconfig=tmp_path / "target.kubeconfig",
        target_context=CONTEXT,
        namespace=NAMESPACES["gateway"],
        release=f"{INSTALLATION_ID}-os",
        chart=tmp_path / "gateway-chart",
        values=tmp_path / "gateway-values.yaml",
        post_renderer=tmp_path / "gateway-post-renderer.py",
        artifact_dir=tmp_path,
    )
    context = SimpleNamespace(
        secret_changed=False,
        oc=["oc", "--kubeconfig", str(args.kubeconfig), "--context", CONTEXT],
        operator_secret=f"{INSTALLATION_ID}-gateway-operator-tls",
        client_ca_secret=f"{INSTALLATION_ID}-gateway-client-ca",
        operator_valid_until=datetime(2026, 1, 1, tzinfo=UTC),
    )

    report = gateway_auth.enable_gateway_mtls.original_func(args, context)

    assert report == context.report
    assert report["status"] == "MTLS_OPERATOR_READY"
    assert len(command.call_args_list) == 2
