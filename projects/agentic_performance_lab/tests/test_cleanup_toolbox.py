"""Tests for target binding, ownership checks, and shared-CRD retention."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from projects.agentic_performance_lab.toolbox.cleanup_admin_foundation import approval
from projects.agentic_performance_lab.toolbox.delete_openshell_gateway_namespace import (
    main as gateway_namespace_cleanup,
)
from projects.agentic_performance_lab.toolbox.plan_admin_cleanup import main as cleanup_plan
from projects.agentic_performance_lab.toolbox.plan_admin_foundation import foundation
from projects.agentic_performance_lab.toolbox.plan_admin_foundation.plan import _review_digest
from projects.agentic_performance_lab.toolbox.plan_admin_foundation.validation import (
    AdminFoundationError,
)
from projects.agentic_performance_lab.toolbox.uninstall_agent_sandbox_controller import (
    main as controller_cleanup,
)
from projects.agentic_performance_lab.toolbox.uninstall_openshell_gateway import (
    main as gateway_cleanup,
)
from projects.agentic_performance_lab.toolbox.verify_admin_foundation_cleanup import (
    main as cleanup_verification,
)

INSTALLATION_ID = "aharush-tandem-lab01"
CONTEXT = "explicit-target"
SERVER = "https://api.example.com:6443"
IDENTITY = "system:admin"
NAMESPACES = {
    "controller": f"{INSTALLATION_ID}-controller",
    "gateway": f"{INSTALLATION_ID}-os",
    "run": f"{INSTALLATION_ID}-run",
}


def _approved_install_report(tmp_path: Path) -> tuple[Path, str, dict]:
    resource_names = {
        "controller_install": [
            {"kind": "Namespace", "namespace": "", "name": NAMESPACES["controller"]},
            {
                "kind": "Deployment",
                "namespace": NAMESPACES["controller"],
                "name": f"{INSTALLATION_ID}-agent-sandbox-controller",
            },
            {
                "kind": "ClusterRole",
                "namespace": "",
                "name": f"{INSTALLATION_ID}-controller",
            },
            {
                "kind": "CustomResourceDefinition",
                "namespace": "",
                "name": approval.CONTROLLER_CRD,
            },
        ],
        "cluster_scoped": [
            {"kind": "Namespace", "namespace": "", "name": NAMESPACES["gateway"]},
            {"kind": "Namespace", "namespace": "", "name": NAMESPACES["run"]},
            {"kind": "ClusterRole", "namespace": "", "name": f"{INSTALLATION_ID}-gateway"},
            {"kind": "ClusterRole", "namespace": "", "name": f"{INSTALLATION_ID}-controller"},
        ],
        "namespaced": [
            {"kind": "StatefulSet", "namespace": NAMESPACES["gateway"], "name": "gateway"}
        ],
    }
    source_commit = "a" * 40
    files: dict[str, str] = {}
    pinned_assets: dict[str, str] = {}
    digest = _review_digest(
        files=files,
        pinned_assets=pinned_assets,
        resource_names=resource_names,
        target_server=SERVER,
        target_identity=IDENTITY,
        target_context=CONTEXT,
        source_commit=source_commit,
        installation_id=INSTALLATION_ID,
        infrastructure_namespaces=NAMESPACES,
    )
    report = {
        "schema": approval.INSTALL_REPORT_SCHEMA,
        "status": "READY_ADMIN_FOUNDATION",
        "apply_requested": True,
        "review_sha256": digest,
        "installation_id": INSTALLATION_ID,
        "infrastructure_namespaces": NAMESPACES,
        "target": {"api_server": SERVER, "context": CONTEXT, "identity": IDENTITY},
        "source": {"git_commit": source_commit},
        "sha256": files,
        "pinned_assets": pinned_assets,
        "resource_names": resource_names,
    }
    path = tmp_path / "admin-foundation-readiness.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    return path, digest, report


def test_cleanup_accepts_a_valid_legacy_install_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_report, _, report = _approved_install_report(tmp_path)
    report.pop("infrastructure_namespaces")
    legacy_namespaces = {key: NAMESPACES[key] for key in ("controller", "gateway")}
    report["resource_names"]["cluster_scoped"] = [
        item
        for item in report["resource_names"]["cluster_scoped"]
        if item.get("name") != NAMESPACES["run"]
    ]
    legacy_payload = {
        "files": report["sha256"],
        "pinned_assets": report["pinned_assets"],
        "resource_names": report["resource_names"],
        "target": report["target"],
        "source_commit": report["source"]["git_commit"],
    }
    digest = hashlib.sha256(
        json.dumps(legacy_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    report["review_sha256"] = digest
    install_report.write_text(json.dumps(report), encoding="utf-8")
    monkeypatch.setattr(approval, "_verify_target", Mock(return_value=(SERVER, IDENTITY)))

    assert approval.report_namespaces(install_report) == legacy_namespaces
    _, loaded_report = approval.require_approved_installation(
        kubeconfig=tmp_path / "target.kubeconfig",
        target_context=CONTEXT,
        expected_api_server=SERVER,
        install_report=install_report,
        review_sha256=digest,
        namespaces=legacy_namespaces,
    )

    assert loaded_report == report


def test_cleanup_approval_binds_report_to_explicit_target_and_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_report, digest, report = _approved_install_report(tmp_path)
    kubeconfig = tmp_path / "target.kubeconfig"
    target_check = Mock(return_value=(SERVER, IDENTITY))
    monkeypatch.setattr(approval, "_verify_target", target_check)

    oc, loaded_report = approval.require_approved_installation(
        kubeconfig=kubeconfig,
        target_context=CONTEXT,
        expected_api_server=SERVER,
        install_report=install_report,
        review_sha256=digest,
        namespaces={"gateway": NAMESPACES["gateway"]},
    )

    assert oc == ["oc", "--kubeconfig", str(kubeconfig), "--context", CONTEXT]
    assert loaded_report == report
    target_check.assert_called_once()

    target_check.reset_mock()
    with pytest.raises(AdminFoundationError, match="successful reviewed install report"):
        approval.require_approved_installation(
            kubeconfig=kubeconfig,
            target_context=CONTEXT,
            expected_api_server=SERVER,
            install_report=install_report,
            review_sha256="b" * 64,
            namespaces=NAMESPACES,
        )
    target_check.assert_not_called()


def test_gateway_cluster_inventory_excludes_controller_resources_and_namespaces(
    tmp_path: Path,
) -> None:
    _, _, report = _approved_install_report(tmp_path)

    resources = approval.gateway_cluster_resources(report)

    assert resources == [
        {"kind": "ClusterRole", "namespace": "", "name": f"{INSTALLATION_ID}-gateway"}
    ]


def test_helm_release_ownership_requires_exact_release_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resource = {
        "metadata": {
            "name": "workspace-network-policy",
            "labels": {"app.kubernetes.io/managed-by": "Helm"},
            "annotations": {
                "meta.helm.sh/release-name": f"{INSTALLATION_ID}-workspace",
                "meta.helm.sh/release-namespace": NAMESPACES["run"],
            },
        }
    }
    monkeypatch.setattr(approval, "read_optional_resource", Mock(return_value=resource))

    assert (
        approval.require_helm_release_ownership(
            [],
            kind="NetworkPolicy",
            name="workspace-network-policy",
            namespace=NAMESPACES["run"],
            release=f"{INSTALLATION_ID}-workspace",
            release_namespace=NAMESPACES["run"],
        )
        == resource
    )

    resource["metadata"]["annotations"]["meta.helm.sh/release-name"] = "other-release"
    with pytest.raises(AdminFoundationError, match="outside Helm release"):
        approval.require_helm_release_ownership(
            [],
            kind="NetworkPolicy",
            name="workspace-network-policy",
            namespace=NAMESPACES["run"],
            release=f"{INSTALLATION_ID}-workspace",
            release_namespace=NAMESPACES["run"],
        )


def test_cleanup_plan_preflights_owned_objects_and_retains_shared_crd(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    install_report, digest, report = _approved_install_report(tmp_path)
    runtime_secret = {
        "kind": "Secret",
        "name": f"{INSTALLATION_ID}-sandbox-client-tls",
        "namespace": NAMESPACES["run"],
    }
    report["resource_names"]["runtime_managed"] = [runtime_secret]
    output_report = tmp_path / "cleanup-plan.json"
    kubeconfig = tmp_path / "target.kubeconfig"
    args = SimpleNamespace(
        kubeconfig=kubeconfig,
        target_context=CONTEXT,
        expected_api_server=SERVER,
        install_report=install_report,
        review_sha256=digest,
        output_report=output_report,
    )
    ctx = SimpleNamespace()
    monkeypatch.setattr(
        cleanup_plan, "require_approved_installation", Mock(return_value=([], report))
    )
    monkeypatch.setattr(
        cleanup_plan,
        "gateway_release_objects",
        Mock(
            return_value=[
                {"kind": "StatefulSet", "name": "gateway", "namespace": NAMESPACES["gateway"]}
            ]
        ),
    )
    monkeypatch.setattr(cleanup_plan, "require_installation_ownership", Mock())
    can_delete = Mock()
    monkeypatch.setattr(cleanup_plan, "can_delete", can_delete)

    for step in (
        cleanup_plan.verify_installation,
        cleanup_plan.inspect_gateway_release,
        cleanup_plan.inspect_workspace_release,
        cleanup_plan.check_controller_resources,
        cleanup_plan.record_cleanup_plan,
    ):
        step.original_func(args, ctx)

    saved = json.loads(output_report.read_text(encoding="utf-8"))
    assert saved["status"] == "CLEANUP_READY"
    assert saved["retained_cluster_resources"] == [
        {
            "kind": "CustomResourceDefinition",
            "name": approval.CONTROLLER_CRD,
            "reason": "shared cluster API",
        }
    ]
    assert saved["gateway_cluster_scoped_resources"] == approval.gateway_cluster_resources(report)
    assert saved["runtime_managed_secrets"] == [runtime_secret]
    assert saved["run_secret_scope"] == "removed with the dedicated run namespace"
    assert all(
        call.kwargs["kind"] != "CustomResourceDefinition" for call in can_delete.call_args_list
    )


def test_cleanup_verification_accepts_gateway_rbac_in_run_namespace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_report, digest, report = _approved_install_report(tmp_path)
    cleanup_plan_report = tmp_path / "cleanup-plan.json"
    gateway_resources = [
        {
            "kind": "Role",
            "name": f"{INSTALLATION_ID}-gateway-sandbox-reader",
            "namespace": NAMESPACES["run"],
        },
        {
            "kind": "RoleBinding",
            "name": f"{INSTALLATION_ID}-gateway-sandbox-reader",
            "namespace": NAMESPACES["run"],
        },
        {
            "kind": "StatefulSet",
            "name": "gateway",
            "namespace": NAMESPACES["gateway"],
        },
    ]
    cleanup_plan_report.write_text(
        json.dumps(
            {
                "schema": "aharush-tandem/admin-foundation-cleanup/v1",
                "status": "CLEANUP_READY",
                "installation_id": INSTALLATION_ID,
                "review_sha256": digest,
                "infrastructure_namespaces": NAMESPACES,
                "target": {"api_server": SERVER, "context": CONTEXT, "identity": IDENTITY},
                "gateway_release_resources": gateway_resources,
                "gateway_cluster_scoped_resources": [],
                "workspace_release_resources": [],
                "workspace_release": None,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        cleanup_verification,
        "require_approved_installation",
        Mock(return_value=([], report)),
    )
    args = SimpleNamespace(
        kubeconfig=tmp_path / "target.kubeconfig",
        target_context=CONTEXT,
        expected_api_server=SERVER,
        install_report=install_report,
        review_sha256=digest,
        cleanup_plan_report=cleanup_plan_report,
    )
    ctx = SimpleNamespace()

    cleanup_verification.verify_review.original_func(args, ctx)

    assert ctx.gateway_resources == gateway_resources


def test_gateway_inventory_parser_supports_cluster_scoped_helm_resources(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    commands = Mock(
        side_effect=[
            '[{"name":"aharush-tandem-lab01-os","namespace":"aharush-tandem-lab01-os"}]',
            """apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata:
  name: aharush-tandem-lab01-reader
  labels:
    forge.openshift.io/installation: aharush-tandem-lab01
---
apiVersion: apps/v1
kind: StatefulSet
metadata:
  name: gateway
  namespace: aharush-tandem-lab01-os
""",
        ]
    )
    monkeypatch.setattr(approval, "_run", commands)
    monkeypatch.setattr(
        approval,
        "read_optional_resource",
        lambda *_args, **_kwargs: {"metadata": {"name": NAMESPACES["gateway"]}},
    )

    resources = approval.gateway_release_objects(
        kubeconfig=tmp_path / "target.kubeconfig",
        target_context=CONTEXT,
        namespace=NAMESPACES["gateway"],
        release=f"{INSTALLATION_ID}-os",
    )

    assert resources == [
        {"kind": "ClusterRole", "name": f"{INSTALLATION_ID}-reader", "namespace": ""},
        {"kind": "StatefulSet", "name": "gateway", "namespace": NAMESPACES["gateway"]},
    ]


def test_gateway_inventory_allows_reviewed_sandbox_namespace_resources(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    commands = Mock(
        side_effect=[
            '[{"name":"aharush-tandem-lab01-os","namespace":"aharush-tandem-lab01-os"}]',
            f"""apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: {INSTALLATION_ID}-gateway-sandbox-reader
  namespace: {NAMESPACES["run"]}
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: {INSTALLATION_ID}-gateway-sandbox-reader
  namespace: {NAMESPACES["run"]}
subjects:
- kind: ServiceAccount
  name: {INSTALLATION_ID}-gateway
  namespace: {NAMESPACES["gateway"]}
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: Role
  name: {INSTALLATION_ID}-gateway-sandbox-reader
---
apiVersion: apps/v1
kind: StatefulSet
metadata:
  name: gateway
  namespace: {NAMESPACES["gateway"]}
""",
        ]
    )
    monkeypatch.setattr(approval, "_run", commands)
    monkeypatch.setattr(
        approval,
        "read_optional_resource",
        lambda *_args, **_kwargs: {"metadata": {"name": NAMESPACES["gateway"]}},
    )

    resources = approval.gateway_release_objects(
        kubeconfig=tmp_path / "target.kubeconfig",
        target_context=CONTEXT,
        namespace=NAMESPACES["gateway"],
        release=f"{INSTALLATION_ID}-os",
        allowed_namespaces=frozenset((NAMESPACES["gateway"], NAMESPACES["run"])),
    )

    assert [resource["namespace"] for resource in resources] == [
        NAMESPACES["run"],
        NAMESPACES["run"],
        NAMESPACES["gateway"],
    ]


def test_gateway_inventory_refuses_a_manifest_owned_shared_crd(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    commands = Mock(
        side_effect=[
            '[{"name":"aharush-tandem-lab01-os"}]',
            f"""apiVersion: apiextensions.k8s.io/v1
kind: CustomResourceDefinition
metadata:
  name: {approval.CONTROLLER_CRD}
""",
        ]
    )
    monkeypatch.setattr(approval, "_run", commands)
    monkeypatch.setattr(
        approval,
        "read_optional_resource",
        lambda *_args, **_kwargs: {"metadata": {"name": NAMESPACES["gateway"]}},
    )

    with pytest.raises(AdminFoundationError, match="risk deleting shared API"):
        approval.gateway_release_objects(
            kubeconfig=tmp_path / "target.kubeconfig",
            target_context=CONTEXT,
            namespace=NAMESPACES["gateway"],
            release=f"{INSTALLATION_ID}-os",
        )


def test_gateway_cleanup_removes_only_install_owned_cluster_resources(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resource = {
        "kind": "ClusterRole",
        "name": f"{INSTALLATION_ID}-gateway-reader",
        "namespace": "",
    }
    args = SimpleNamespace(artifact_dir=tmp_path)
    ctx = SimpleNamespace(
        oc=["oc", "--kubeconfig", "/secure/target", "--context", CONTEXT],
        install={"installation_id": INSTALLATION_ID},
        release=f"{INSTALLATION_ID}-os",
        resources=[],
        cluster_resources=[resource],
    )
    commands: list[list[str]] = []
    ownership = Mock(return_value={})
    monkeypatch.setattr(approval, "require_installation_ownership", ownership)
    monkeypatch.setattr(approval, "can_delete", Mock())
    monkeypatch.setattr(approval, "read_optional_resource", Mock(return_value=None))
    monkeypatch.setattr(
        approval,
        "_run",
        lambda command, **_: commands.append(command) or "",
    )

    result = gateway_cleanup.remove_gateway_cluster_resources.original_func(args, ctx)

    assert "1 reviewed Gateway cluster objects are absent" in result
    ownership.assert_called_once_with(
        ctx.oc,
        kind="ClusterRole",
        name=resource["name"],
        namespace=None,
        installation_id=INSTALLATION_ID,
    )
    assert commands == [
        [
            *ctx.oc,
            "delete",
            "ClusterRole",
            resource["name"],
            "--ignore-not-found=true",
            "--wait=true",
            "--timeout=180s",
        ]
    ]
    evidence = json.loads((tmp_path / "gateway-cluster-resources.json").read_text())
    assert evidence["resources"] == [{**resource, "namespace": None, "result": "deleted"}]


def test_gateway_cleanup_uninstalls_the_explicit_helm_release(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    args = SimpleNamespace(
        kubeconfig=Path("/secure/target"),
        target_context=CONTEXT,
        namespace=NAMESPACES["gateway"],
        artifact_dir=tmp_path,
    )
    ctx = SimpleNamespace(
        oc=["oc", "--kubeconfig", "/secure/target", "--context", CONTEXT],
        install={"installation_id": INSTALLATION_ID},
        release=f"{INSTALLATION_ID}-os",
        resources=[{"kind": "StatefulSet", "name": "gateway", "namespace": NAMESPACES["gateway"]}],
        cluster_resources=[],
    )
    commands: list[list[str]] = []
    monkeypatch.setattr(gateway_cleanup, "require_installation_ownership", Mock(return_value={}))
    monkeypatch.setattr(gateway_cleanup, "can_delete", Mock())
    monkeypatch.setattr(
        gateway_cleanup,
        "_run",
        lambda command, **_: commands.append(command) or "",
    )

    gateway_cleanup.verify_gateway_ownership.original_func(args, ctx)
    gateway_cleanup.uninstall_gateway.original_func(args, ctx)

    evidence = json.loads((tmp_path / "helm-release.json").read_text())
    assert evidence == {
        "kind": "HelmRelease",
        "name": f"{INSTALLATION_ID}-os",
        "namespace": NAMESPACES["gateway"],
        "result": "uninstalled",
    }
    assert commands == [
        [
            "helm",
            "--kubeconfig",
            "/secure/target",
            "--kube-context",
            CONTEXT,
            "uninstall",
            f"{INSTALLATION_ID}-os",
            "--namespace",
            NAMESPACES["gateway"],
            "--wait",
            "--timeout",
            "10m",
        ]
    ]


def test_gateway_namespace_delete_requires_installation_ownership(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    args = SimpleNamespace(namespace=NAMESPACES["gateway"])
    ctx = SimpleNamespace(
        oc=["oc", "--kubeconfig", "/secure/target", "--context", CONTEXT],
        install={"installation_id": INSTALLATION_ID},
    )
    foreign_namespace = {
        "metadata": {"labels": {"forge.openshift.io/installation": "another-install"}}
    }
    monkeypatch.setattr(
        approval,
        "read_optional_resource",
        lambda *_args, **_kwargs: foreign_namespace,
    )
    delete = Mock()
    monkeypatch.setattr(approval, "_run", delete)

    with pytest.raises(RuntimeError, match="unowned Namespace"):
        gateway_namespace_cleanup.delete_namespace.original_func(args, ctx)

    delete.assert_not_called()


def test_controller_cleanup_skips_shared_crd_and_deletes_namespace_last(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    installation_label = "forge.openshift.io/installation"
    namespace = NAMESPACES["controller"]
    args = SimpleNamespace(
        namespace=namespace,
        kubeconfig=tmp_path / "target.kubeconfig",
        target_context=CONTEXT,
        expected_api_server=SERVER,
        install_report=tmp_path / "install.json",
        review_sha256="a" * 64,
        artifact_dir=tmp_path,
    )
    inventory = {
        "controller_install": [
            {"kind": "ClusterRole", "namespace": "", "name": "controller-role"},
            {"kind": "Deployment", "namespace": namespace, "name": "controller"},
            {"kind": "CustomResourceDefinition", "namespace": "", "name": approval.CONTROLLER_CRD},
            {"kind": "Namespace", "namespace": "", "name": namespace},
        ]
    }
    oc = ["oc", "--kubeconfig", str(args.kubeconfig), "--context", CONTEXT]
    monkeypatch.setattr(controller_cleanup, "report_namespaces", Mock(return_value=NAMESPACES))
    monkeypatch.setattr(
        controller_cleanup,
        "require_approved_installation",
        Mock(return_value=(oc, {"installation_id": INSTALLATION_ID, "resource_names": inventory})),
    )
    ctx = SimpleNamespace()
    existing = {"metadata": {"labels": {installation_label: INSTALLATION_ID}}}
    commands: list[list[str]] = []
    removed = set()

    def delete(command, **_):
        commands.append(command)
        removed.add(command[command.index("delete") + 2])
        return ""

    monkeypatch.setattr(
        approval,
        "read_optional_resource",
        lambda *_args, **kw: None if kw["name"] in removed else existing,
    )
    monkeypatch.setattr(approval, "can_delete", Mock())
    monkeypatch.setattr(controller_cleanup, "can_delete", Mock())
    monkeypatch.setattr(approval, "_run", delete)

    controller_cleanup.verify_review.original_func(args, ctx)
    controller_cleanup.verify_controller_ownership.original_func(args, ctx)
    controller_cleanup.remove_controller_resources.original_func(args, ctx)
    assert removed == {"controller", "controller-role"}
    controller_cleanup.delete_controller_namespace.original_func(args, ctx)

    assert [command[command.index("delete") + 1] for command in commands] == [
        "Deployment",
        "ClusterRole",
        "Namespace",
    ]
    assert commands[-1][commands[-1].index("Namespace") + 1] == namespace
    assert all(approval.CONTROLLER_CRD not in command for command in commands)
    namespace_result = json.loads((tmp_path / "controller-namespace.json").read_text())
    assert namespace_result == {
        "kind": "Namespace",
        "name": namespace,
        "namespace": None,
        "result": "deleted",
    }


def test_controller_cleanup_refuses_foreign_namespace_before_deleting_resources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    args = SimpleNamespace(namespace=NAMESPACES["controller"])
    ctx = SimpleNamespace(
        oc=["oc", "--context", CONTEXT],
        install={"installation_id": INSTALLATION_ID},
        resources=[{"kind": "Namespace", "namespace": "", "name": NAMESPACES["controller"]}],
    )
    namespace = {"metadata": {"labels": {"forge.openshift.io/installation": "another-install"}}}
    monkeypatch.setattr(approval, "read_optional_resource", lambda *_args, **_kwargs: namespace)
    run_command = Mock()
    monkeypatch.setattr(approval, "_run", run_command)

    with pytest.raises(RuntimeError, match="unowned Namespace"):
        controller_cleanup.verify_controller_ownership.original_func(args, ctx)

    run_command.assert_not_called()


def test_delete_failure_names_the_resource_without_exposing_command_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(approval, "require_installation_ownership", Mock(return_value={}))
    monkeypatch.setattr(approval, "can_delete", Mock())
    monkeypatch.setattr(
        foundation.subprocess,
        "run",
        lambda command, **_: subprocess.CompletedProcess(
            command,
            1,
            stdout="private output",
            stderr="Error from server (Forbidden): dummy-secret",
        ),
    )

    with pytest.raises(AdminFoundationError) as failure:
        approval.delete_owned_resource(
            ["oc", "--context", CONTEXT],
            kind="Role",
            name="gateway-reader",
            namespace=NAMESPACES["gateway"],
            installation_id=INSTALLATION_ID,
        )

    assert str(failure.value) == (
        f"Delete Role/gateway-reader in namespace {NAMESPACES['gateway']} failed (forbidden)"
    )
