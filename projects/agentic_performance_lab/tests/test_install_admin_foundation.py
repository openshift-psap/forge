"""Tests for the admin-foundation installation helpers."""

from __future__ import annotations

import base64
import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
import yaml
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from projects.agentic_performance_lab.toolbox.plan_admin_foundation import (
    foundation as admin_foundation,
)
from projects.agentic_performance_lab.toolbox.plan_admin_foundation import (
    plan as plan_tools,
)
from projects.agentic_performance_lab.toolbox.plan_admin_foundation import (
    validation,
)
from projects.agentic_performance_lab.toolbox.plan_admin_foundation import (
    workspace as workspace_tools,
)
from projects.agentic_performance_lab.toolbox.plan_admin_foundation.assets import (
    AGENT_SANDBOX_ASSET,
    OPENSHELL_CHART_ASSET,
    OPENSHELL_WORKSPACE_CHART_ASSET,
)
from projects.agentic_performance_lab.toolbox.plan_admin_foundation.gateway import (
    RenderedGateway,
)
from projects.agentic_performance_lab.toolbox.plan_admin_foundation.manifests import (
    namespace_manifest,
)
from projects.agentic_performance_lab.toolbox.plan_admin_foundation.workspace import (
    RenderedWorkspace,
    gateway_network_policy_selector,
    openshell_backend_sandbox_name,
    openshell_sandbox_service_account_name,
    openshell_workspace_name,
    render_workspace,
)
from projects.agentic_performance_lab.toolbox.verify_admin_foundation import checks as readiness


def test_configuration_validation_checks_deployment_types_and_excludes_secrets() -> None:
    configuration = yaml.safe_load(
        (admin_foundation.PROJECT_ROOT / "orchestration" / "config.yaml").read_text(
            encoding="utf-8"
        )
    )
    assert validation.validate_configuration(configuration) == configuration

    configuration["deployment"]["apply"] = "true"
    with pytest.raises(admin_foundation.AdminFoundationError, match="deployment.apply"):
        validation.validate_configuration(configuration)

    configuration["deployment"]["apply"] = True
    configuration["gateway_auth"] = {"client_secret": "must-not-be-logged"}
    with pytest.raises(
        admin_foundation.AdminFoundationError, match="temporary Gateway mTLS identity"
    ):
        validation.validate_configuration(configuration)


def test_source_revision_reports_commit_and_worktree_state() -> None:
    commit, clean = admin_foundation._source_revision()

    assert len(commit) in {40, 64}
    assert all(character in "0123456789abcdef" for character in commit)
    assert isinstance(clean, bool)


def test_verify_target_pins_every_oc_command_and_checks_namespace_ownership() -> None:
    calls: list[list[str]] = []
    namespace = "aharush-tandem-lab01-os"

    def fake_run(arguments, **kwargs):
        calls.append(arguments)
        if "config" in arguments:
            output = "https://api.example.com:6443"
        elif "whoami" in arguments:
            output = "system:admin"
        elif "can-i" in arguments:
            output = "yes"
        else:
            output = ""
        return subprocess.CompletedProcess(arguments, 0, output, "")

    with patch.object(validation.subprocess, "run", side_effect=fake_run):
        server, identity = validation._verify_target(
            oc=["oc", "--kubeconfig", "/secure/target.kubeconfig", "--context", "target"],
            expected_api_server="https://api.example.com:6443",
            namespaces={
                "controller": "aharush-tandem-lab01-controller",
                "gateway": namespace,
                "run": "aharush-tandem-lab01-run",
            },
            installation_id="aharush-tandem-lab01",
        )

    assert server == "https://api.example.com:6443"
    assert identity == "system:admin"
    assert calls
    assert all("--kubeconfig" in call and "--context" in call for call in calls)


def test_verify_target_rejects_namespace_not_owned_by_installation() -> None:
    calls = 0

    def fake_run(arguments, **kwargs):
        nonlocal calls
        calls += 1
        if "config" in arguments:
            output = "https://api.example.com:6443"
        elif "whoami" in arguments:
            output = "system:admin"
        elif "can-i" in arguments:
            output = "yes"
        else:
            output = json.dumps({"metadata": {"labels": {}}})
        return subprocess.CompletedProcess(arguments, 0, output, "")

    with patch.object(validation.subprocess, "run", side_effect=fake_run):
        with pytest.raises(
            admin_foundation.AdminFoundationError, match="refusing to reuse namespace"
        ):
            validation._verify_target(
                oc=["oc", "--kubeconfig", "/secure/target.kubeconfig", "--context", "target"],
                expected_api_server="https://api.example.com:6443",
                namespaces={
                    "controller": "aharush-tandem-lab01-controller",
                    "gateway": "aharush-tandem-lab01-os",
                    "run": "aharush-tandem-lab01-run",
                },
                installation_id="aharush-tandem-lab01",
            )
    assert calls > 1


def test_verify_install_permissions_checks_all_rendered_resource_operations() -> None:
    calls: list[list[str]] = []

    def fake_run(arguments: list[str], *, timeout: int = 600) -> str:
        calls.append(arguments)
        return "yes"

    resources = [
        {"kind": "CustomResourceDefinition", "name": "sandboxes.agents.x-k8s.io"},
        {"kind": "ClusterRole", "name": "aharush-tandem-node-reader"},
        {"kind": "ClusterRoleBinding", "name": "aharush-tandem-node-reader"},
        {
            "kind": "Deployment",
            "namespace": "aharush-tandem-controller",
            "name": "aharush-tandem-controller",
        },
        {
            "kind": "StatefulSet",
            "namespace": "aharush-tandem-gateway",
            "name": "aharush-tandem-openshell",
        },
        {"kind": "Job", "namespace": "aharush-tandem-gateway", "name": "certgen"},
        *[
            {
                "kind": kind,
                "namespace": "aharush-tandem-gateway",
                "name": "certgen",
                "helm_hook": "pre-install",
            }
            for kind in ("ServiceAccount", "Role", "RoleBinding")
        ],
        {"kind": "Role", "namespace": "aharush-tandem-controller", "name": "regular-role"},
        {"kind": "Secret", "namespace": "aharush-tandem-gateway", "name": "gateway-tls"},
    ]

    with patch.object(validation, "_run", side_effect=fake_run):
        validation._verify_install_permissions(
            oc=["oc", "--kubeconfig", "/secure/target.kubeconfig", "--context", "target"],
            resources=resources,
            gateway_namespace="aharush-tandem-gateway",
        )

    assert calls
    assert all("--kubeconfig" in call and "--context" in call for call in calls)
    permissions = {(call[call.index("can-i") + 1], call[call.index("can-i") + 2]) for call in calls}
    assert ("create", "customresourcedefinitions.apiextensions.k8s.io") in permissions
    assert ("patch", "deployments.apps") in permissions
    assert ("list", "deployments.apps") in permissions
    assert ("watch", "statefulsets.apps") in permissions
    assert ("delete", "jobs.batch") in permissions
    for resource in (
        "serviceaccounts",
        "roles.rbac.authorization.k8s.io",
        "rolebindings.rbac.authorization.k8s.io",
    ):
        assert ["auth", "can-i", "delete", resource, "-n", "aharush-tandem-gateway"] in [
            call[5:] for call in calls
        ]
    assert [
        "auth",
        "can-i",
        "delete",
        "roles.rbac.authorization.k8s.io",
        "-n",
        "aharush-tandem-controller",
    ] not in [call[5:] for call in calls]
    assert ("list", "storageclasses.storage.k8s.io") in permissions
    assert ("bind", "clusterroles.rbac.authorization.k8s.io") in permissions
    assert ("escalate", "clusterroles.rbac.authorization.k8s.io") in permissions


def test_verify_install_permissions_fails_before_apply_when_required_verb_is_missing() -> None:
    def fake_run(arguments: list[str], *, timeout: int = 600) -> str:
        permission_index = arguments.index("can-i")
        requested = arguments[permission_index + 1 : permission_index + 3]
        return "no" if requested == ["patch", "statefulsets.apps"] else "yes"

    with patch.object(validation, "_run", side_effect=fake_run):
        with pytest.raises(
            admin_foundation.AdminFoundationError,
            match="lacks required permission: patch statefulsets.apps in namespace",
        ):
            validation._verify_install_permissions(
                oc=["oc", "--kubeconfig", "/secure/target.kubeconfig", "--context", "target"],
                resources=[
                    {
                        "kind": "StatefulSet",
                        "namespace": "aharush-tandem-gateway",
                        "name": "aharush-tandem-openshell",
                    }
                ],
                gateway_namespace="aharush-tandem-gateway",
            )


def test_namespace_manifest_is_restricted_and_installation_owned() -> None:
    namespace = namespace_manifest("aharush-tandem-lab01-os", "aharush-tandem-lab01")

    assert namespace["metadata"]["labels"] == {
        "forge.openshift.io/installation": "aharush-tandem-lab01",
        "pod-security.kubernetes.io/enforce": "restricted",
        "pod-security.kubernetes.io/audit": "restricted",
        "pod-security.kubernetes.io/warn": "restricted",
    }


def test_review_hash_is_required_for_standalone_apply_but_prepare_can_apply_its_render() -> None:
    with pytest.raises(admin_foundation.AdminFoundationError, match="requires --review-sha256"):
        plan_tools._verify_apply_review(
            apply=True,
            provided_sha256=None,
            rendered_sha256="rendered-hash",
            allow_auto_apply=False,
        )

    plan_tools._verify_apply_review(
        apply=True,
        provided_sha256=None,
        rendered_sha256="rendered-hash",
        allow_auto_apply=True,
    )

    with pytest.raises(admin_foundation.AdminFoundationError, match="changed after review"):
        plan_tools._verify_apply_review(
            apply=True,
            provided_sha256="stale-hash",
            rendered_sha256="rendered-hash",
            allow_auto_apply=True,
        )


def test_review_hash_is_bound_to_api_server_context_and_identity() -> None:
    common = {
        "files": {"controller_install": "file-hash"},
        "pinned_assets": {"agent_sandbox": "asset-hash"},
        "resource_names": {"controller_install": []},
        "source_commit": "a" * 40,
        "installation_id": "aharush-tandem-lab01",
        "infrastructure_namespaces": {
            "controller": "aharush-tandem-lab01-controller",
            "gateway": "aharush-tandem-lab01-os",
        },
    }
    reviewed = plan_tools._review_digest(
        **common,
        target_server="https://api-one.example.com:6443",
        target_identity="cluster-admin",
        target_context="cluster-one",
    )
    other_server = plan_tools._review_digest(
        **common,
        target_server="https://api-two.example.com:6443",
        target_identity="cluster-admin",
        target_context="cluster-one",
    )
    other_identity = plan_tools._review_digest(
        **common,
        target_server="https://api-one.example.com:6443",
        target_identity="different-admin",
        target_context="cluster-one",
    )
    other_context = plan_tools._review_digest(
        **common,
        target_server="https://api-one.example.com:6443",
        target_identity="cluster-admin",
        target_context="other-context",
    )
    other_source = plan_tools._review_digest(
        **{**common, "source_commit": "b" * 40},
        target_server="https://api-one.example.com:6443",
        target_identity="cluster-admin",
        target_context="cluster-one",
    )

    assert reviewed != other_server
    assert reviewed != other_identity
    assert reviewed != other_context
    assert reviewed != other_source


def test_cluster_scoped_install_requires_explicit_config_authorization(tmp_path: Path) -> None:
    arguments = admin_foundation.AdminInstallArguments(
        kubeconfig=tmp_path / "target.kubeconfig",
        context="explicit-target",
        expected_api_server="https://api.example.com:6443",
        assets_dir=tmp_path / "assets",
        output_dir=tmp_path / "output",
        apply=True,
        review_sha256=None,
    )
    configuration = yaml.safe_load(
        (admin_foundation.PROJECT_ROOT / "orchestration" / "config.yaml").read_text(
            encoding="utf-8"
        )
    )
    configuration["deployment"]["cluster_scoped_install_authorized"] = False

    with pytest.raises(admin_foundation.AdminFoundationError, match="not authorized"):
        validation.preflight_target(arguments=arguments, configuration=configuration)


def _make_tls_secret_data() -> tuple[dict[str, str], bytes, bytes]:
    now = datetime.now(UTC)
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "aharush-tandem-test-ca")])
    ca_certificate = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(ca_key, hashes.SHA256())
    )
    tls_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    tls_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "gateway.example.com")])
    tls_certificate = (
        x509.CertificateBuilder()
        .subject_name(tls_name)
        .issuer_name(ca_certificate.subject)
        .public_key(tls_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(ca_key, hashes.SHA256())
    )

    def encode(value: bytes) -> str:
        return base64.b64encode(value).decode("ascii")

    secret_data = {
        "ca.crt": encode(ca_certificate.public_bytes(serialization.Encoding.PEM)),
        "tls.crt": encode(tls_certificate.public_bytes(serialization.Encoding.PEM)),
        "tls.key": encode(
            tls_key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        ),
    }
    mismatched_key = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    untrusted_ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    untrusted_ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "untrusted-test-ca")])
    untrusted_ca_certificate = (
        x509.CertificateBuilder()
        .subject_name(untrusted_ca_name)
        .issuer_name(untrusted_ca_name)
        .public_key(untrusted_ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(untrusted_ca_key, hashes.SHA256())
        .public_bytes(serialization.Encoding.PEM)
    )
    return secret_data, mismatched_key, untrusted_ca_certificate


def test_gateway_tls_secret_validator_checks_chain_and_matching_key() -> None:
    secret_data, mismatched_key, untrusted_ca = _make_tls_secret_data()

    assert readiness._validate_tls_secret(secret_data)

    mismatched_secret_data = {
        **secret_data,
        "tls.key": base64.b64encode(mismatched_key).decode("ascii"),
    }
    assert not readiness._validate_tls_secret(mismatched_secret_data)

    untrusted_secret_data = {
        **secret_data,
        "ca.crt": base64.b64encode(untrusted_ca).decode("ascii"),
    }
    assert not readiness._validate_tls_secret(untrusted_secret_data)
    assert not readiness._validate_tls_secret({"tls.crt": "not base64!"})


def test_resolve_storage_class_requires_a_single_default() -> None:
    with patch.object(
        admin_foundation,
        "_run",
        return_value=json.dumps(
            {
                "items": [
                    {
                        "metadata": {
                            "name": "local-path",
                            "annotations": {"storageclass.kubernetes.io/is-default-class": "true"},
                        }
                    }
                ]
            }
        ),
    ):
        assert validation._resolve_storage_class(["oc"], "auto") == "local-path"

    with patch.object(
        admin_foundation,
        "_run",
        return_value=json.dumps({"items": []}),
    ):
        with pytest.raises(admin_foundation.AdminFoundationError, match="exactly one default"):
            validation._resolve_storage_class(["oc"], "auto")


def _pinned_assets_fixture(directory: Path) -> dict[str, Path]:
    assets = {
        name: directory / name
        for name in (
            AGENT_SANDBOX_ASSET,
            OPENSHELL_CHART_ASSET,
            OPENSHELL_WORKSPACE_CHART_ASSET,
        )
    }
    for path in assets.values():
        path.write_text("pinned input", encoding="utf-8")
    return assets


def _gateway_fixture(output_dir: Path, namespace: str, installation_id: str) -> RenderedGateway:
    chart = output_dir / "patched-gateway-chart" / "helm-chart"
    chart.mkdir(parents=True)
    (chart.parent / "forge-patch.json").write_text("{}", encoding="utf-8")
    values = output_dir / "gateway-values.yaml"
    operator_values = output_dir / "gateway-operator-values.yaml"
    post_renderer = output_dir / "gateway-post-renderer.py"
    for path in (values, operator_values, post_renderer):
        path.write_text("reviewed", encoding="utf-8")
    return RenderedGateway(
        chart=chart,
        values=values,
        operator_values=operator_values,
        post_renderer=post_renderer,
        documents=(
            {
                "kind": "StatefulSet",
                "metadata": {"name": f"{installation_id}-os-openshell", "namespace": namespace},
                "spec": {
                    "template": {
                        "metadata": {
                            "labels": {
                                "app.kubernetes.io/name": "openshell",
                                "app.kubernetes.io/instance": f"{installation_id}-os",
                            }
                        }
                    }
                },
            },
            {"kind": "Service", "metadata": {"name": "gateway", "namespace": namespace}},
            {
                "kind": "Secret",
                "metadata": {"name": "openshell-server-tls", "namespace": namespace},
            },
        ),
    )


def _fake_render_gateway(**kwargs) -> RenderedGateway:
    return _gateway_fixture(kwargs["output_dir"], kwargs["namespace"], kwargs["installation_id"])


def _fake_render_workspace(**kwargs) -> RenderedWorkspace:
    output_dir = kwargs["output_dir"]
    output_dir.mkdir(parents=True)
    values = output_dir / "workspace-values.yaml"
    values.write_text(
        yaml.safe_dump(
            {
                "gateway": {
                    "serviceAccount": {
                        "name": kwargs["gateway_service_account"],
                        "namespace": kwargs["gateway_namespace"],
                    },
                    "networkPolicy": {"podSelector": kwargs["gateway_pod_selector"]},
                },
                "sandboxServiceAccount": {
                    "create": True,
                    "name": kwargs["sandbox_service_account"],
                },
            },
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    return RenderedWorkspace(chart=kwargs["chart"], values=values, documents=())


def test_admin_foundation_dry_run_never_applies_resources(tmp_path: Path) -> None:
    assets = _pinned_assets_fixture(tmp_path)
    arguments = admin_foundation.AdminInstallArguments(
        kubeconfig=Path("/secure/target.kubeconfig"),
        context="target",
        expected_api_server="https://api.example.com:6443",
        assets_dir=tmp_path / "assets",
        output_dir=tmp_path / "output",
        apply=False,
        review_sha256=None,
    )
    with (
        patch.object(
            validation,
            "_verify_target",
            return_value=(arguments.expected_api_server, "system:admin"),
        ),
        patch.object(validation, "_verify_install_permissions"),
        patch.object(validation, "_resolve_storage_class", return_value="local-path"),
        patch.object(plan_tools, "fetch_pinned_install_assets", return_value=assets),
        patch.object(plan_tools, "prefix_agent_sandbox_manifest", return_value=[]),
        patch.object(plan_tools, "render_gateway", side_effect=_fake_render_gateway),
        patch.object(plan_tools, "render_workspace", side_effect=_fake_render_workspace),
    ):
        target = validation.preflight_target(arguments=arguments)
        plan = plan_tools.render_install_plan(target)
        plan = plan_tools.verify_install_plan(plan)

    report = plan.report
    assert report["status"] == "REVIEW_READY"
    assert report["apply_requested"] is False
    workspace_name = report["gateway_client_config"]["workspace"]
    assert workspace_name == openshell_workspace_name("aharush-tandem-lab01")
    assert workspace_name.startswith("aharush-tandem-")
    assert len(workspace_name) <= 19
    assert report["runtime_workloads"]["backend_sandbox"]["workspace"] == workspace_name
    sandbox_name = report["gateway_client_config"]["sandbox"]
    assert sandbox_name == openshell_backend_sandbox_name("aharush-tandem-lab01")
    assert sandbox_name.startswith("aharush-tandem-")
    assert len(sandbox_name) <= 19
    assert report["runtime_workloads"]["backend_sandbox"]["name"] == sandbox_name
    sandbox_service_account = openshell_sandbox_service_account_name("aharush-tandem-lab01-os")
    assert report["gateway_client_config"]["sandbox_service_account"] == sandbox_service_account
    assert (
        report["runtime_workloads"]["backend_sandbox"]["service_account"] == sandbox_service_account
    )
    sandbox_client_tls_secret = "aharush-tandem-lab01-sandbox-client-tls"
    assert report["gateway_client_config"]["sandbox_client_tls_secret"] == (
        sandbox_client_tls_secret
    )
    workspace_values = yaml.safe_load(
        Path(report["diff_files"]["workspace_values"]).read_text(encoding="utf-8")
    )
    assert workspace_values["gateway"]["networkPolicy"]["podSelector"] == {
        "app.kubernetes.io/name": "openshell",
        "app.kubernetes.io/instance": "aharush-tandem-lab01-os",
    }
    assert workspace_values["sandboxServiceAccount"]["name"] == sandbox_service_account
    runtime_secrets = report["resource_names"]["runtime_managed"]
    assert {
        "kind": "Secret",
        "namespace": "aharush-tandem-lab01-run",
        "name": sandbox_client_tls_secret,
    } in runtime_secrets
    assert {
        "kind": "Secret",
        "namespace": "aharush-tandem-lab01-os",
        "name": sandbox_client_tls_secret,
    } in runtime_secrets


def test_openshell_resource_names_are_stable_and_installation_specific() -> None:
    first = openshell_workspace_name("aharush-tandem-lab01")
    second = openshell_workspace_name("aharush-tandem-lab02")
    backend_first = openshell_backend_sandbox_name("aharush-tandem-lab01")
    backend_second = openshell_backend_sandbox_name("aharush-tandem-lab02")

    assert first == openshell_workspace_name("aharush-tandem-lab01")
    assert first != second
    assert backend_first == openshell_backend_sandbox_name("aharush-tandem-lab01")
    assert backend_first != backend_second
    assert backend_first != first
    assert len(backend_first) <= 19


def test_workspace_chart_creates_gateway_sandbox_service_account(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    gateway_service_account = "aharush-tandem-lab01-gateway"
    sandbox_service_account = "aharush-tandem-lab01-os-openshell-sandbox"
    monkeypatch.setattr(
        workspace_tools,
        "_run",
        Mock(
            return_value=("apiVersion: v1\nkind: ServiceAccount\nmetadata:\n  name: test-sandbox\n")
        ),
    )

    rendered = render_workspace(
        chart=tmp_path / "workspace-chart",
        output_dir=tmp_path / "workspace-output",
        release="aharush-tandem-lab01-workspace",
        namespace="aharush-tandem-lab01-run",
        gateway_namespace="aharush-tandem-lab01-os",
        gateway_service_account=gateway_service_account,
        sandbox_service_account=sandbox_service_account,
        gateway_pod_selector={
            "app.kubernetes.io/name": "openshell",
            "app.kubernetes.io/instance": "aharush-tandem-lab01-os",
        },
    )

    values = yaml.safe_load(rendered.values.read_text(encoding="utf-8"))
    assert values["gateway"]["serviceAccount"] == {
        "name": gateway_service_account,
        "namespace": "aharush-tandem-lab01-os",
    }
    assert values["sandboxServiceAccount"] == {
        "create": True,
        "name": sandbox_service_account,
    }
    assert values["gateway"]["networkPolicy"]["podSelector"] == {
        "app.kubernetes.io/name": "openshell",
        "app.kubernetes.io/instance": "aharush-tandem-lab01-os",
    }
    assert rendered.documents[0]["metadata"]["namespace"] == "aharush-tandem-lab01-run"


def test_gateway_network_policy_selector_uses_rendered_pod_labels() -> None:
    documents = [
        {
            "kind": "StatefulSet",
            "metadata": {"name": "aharush-tandem-lab01-os-openshell"},
            "spec": {
                "template": {
                    "metadata": {
                        "labels": {
                            "app.kubernetes.io/name": "openshell",
                            "app.kubernetes.io/instance": "aharush-tandem-lab01-os",
                            "extra": "ignored",
                        }
                    }
                }
            },
        }
    ]

    assert gateway_network_policy_selector(
        documents,
        gateway_statefulset="aharush-tandem-lab01-os-openshell",
    ) == {
        "app.kubernetes.io/name": "openshell",
        "app.kubernetes.io/instance": "aharush-tandem-lab01-os",
    }


def test_admin_foundation_preflights_permissions_before_applying(tmp_path: Path) -> None:
    configuration = yaml.safe_load(
        (admin_foundation.PROJECT_ROOT / "orchestration" / "config.yaml").read_text(
            encoding="utf-8"
        )
    )
    configuration["deployment"]["network_policy_enforcement_confirmed"] = True
    configuration["sandbox"]["workspace_chart_sha256"] = "a" * 64
    assets = _pinned_assets_fixture(tmp_path)

    controller_documents = [
        {
            "apiVersion": "v1",
            "kind": "Namespace",
            "metadata": {"name": "aharush-tandem-lab01-controller"},
        },
        {
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "metadata": {
                "name": "aharush-tandem-lab01-agent-sandbox-controller",
                "namespace": "aharush-tandem-lab01-controller",
            },
        },
    ]
    arguments = admin_foundation.AdminInstallArguments(
        kubeconfig=Path("/secure/target.kubeconfig"),
        context="explicit-target",
        expected_api_server="https://api.example.com:6443",
        assets_dir=tmp_path / "assets",
        output_dir=tmp_path / "output",
        apply=True,
        review_sha256=None,
    )
    events: list[str] = []

    with (
        patch.object(
            validation,
            "_verify_target",
            return_value=(arguments.expected_api_server, "system:admin"),
        ),
        patch.object(validation, "_resolve_storage_class", return_value="local-path"),
        patch.object(plan_tools, "fetch_pinned_install_assets", return_value=assets),
        patch.object(
            plan_tools,
            "prefix_agent_sandbox_manifest",
            return_value=controller_documents,
        ) as render_controller,
        patch.object(plan_tools, "render_gateway", side_effect=_fake_render_gateway),
        patch.object(plan_tools, "render_workspace", side_effect=_fake_render_workspace),
        patch.object(
            plan_tools,
            "_verify_install_permissions",
            side_effect=lambda **kwargs: events.append("permissions"),
        ),
    ):
        target = validation.preflight_target(
            arguments=arguments,
            configuration=configuration,
        )
        plan = plan_tools.render_install_plan(target)
        plan = plan_tools.verify_install_plan(
            plan,
            allow_auto_apply=True,
        )

    render_controller.assert_called_once()
    assert events == ["permissions"]
    namespaced = plan.report["resource_names"]["namespaced"]
    assert any(
        item["kind"] == "Deployment" and item["name"].endswith("-controller") for item in namespaced
    )
    assert all(item["kind"] != "Secret" for item in namespaced)
    assert plan.report["status"] == "INSTALLING"
    assert plan.report["target"]["context"] == "explicit-target"
