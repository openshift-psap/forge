"""Tests for the isolated administrator bootstrap stage."""

from __future__ import annotations

import argparse
import base64
import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from projects.agentic_performance_lab import bootstrap_admin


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

    with patch.object(bootstrap_admin.subprocess, "run", side_effect=fake_run):
        server, identity = bootstrap_admin._verify_target(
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

    with patch.object(bootstrap_admin.subprocess, "run", side_effect=fake_run):
        with pytest.raises(
            bootstrap_admin.AdminBootstrapError, match="refusing to reuse namespace"
        ):
            bootstrap_admin._verify_target(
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


def test_namespace_manifest_is_restricted_and_installation_owned() -> None:
    namespace = bootstrap_admin._make_namespace("aharush-tandem-lab01-os", "aharush-tandem-lab01")

    assert namespace["metadata"]["labels"] == {
        "forge.openshift.io/installation": "aharush-tandem-lab01",
        "pod-security.kubernetes.io/enforce": "restricted",
        "pod-security.kubernetes.io/audit": "restricted",
        "pod-security.kubernetes.io/warn": "restricted",
    }


def test_review_hash_is_required_for_standalone_apply_but_prepare_can_apply_its_render() -> None:
    with pytest.raises(bootstrap_admin.AdminBootstrapError, match="requires --review-sha256"):
        bootstrap_admin._verify_apply_review(
            apply=True,
            provided_sha256=None,
            rendered_sha256="rendered-hash",
            allow_auto_apply=False,
        )

    bootstrap_admin._verify_apply_review(
        apply=True,
        provided_sha256=None,
        rendered_sha256="rendered-hash",
        allow_auto_apply=True,
    )

    with pytest.raises(bootstrap_admin.AdminBootstrapError, match="changed after review"):
        bootstrap_admin._verify_apply_review(
            apply=True,
            provided_sha256="stale-hash",
            rendered_sha256="rendered-hash",
            allow_auto_apply=True,
        )


def test_cluster_scoped_install_requires_explicit_config_authorization(tmp_path: Path) -> None:
    arguments = argparse.Namespace(
        kubeconfig=tmp_path / "target.kubeconfig",
        context="explicit-target",
        expected_api_server="https://api.example.com:6443",
        assets_dir=tmp_path / "assets",
        output_dir=tmp_path / "output",
        apply=True,
        review_sha256=None,
    )
    configuration = {
        "deployment": {
            "id": "aharush-tandem-lab01",
            "namespaces": {
                "run": "aharush-tandem-lab01-run",
                "gateway": "aharush-tandem-lab01-os",
                "controller": "aharush-tandem-lab01-controller",
            },
            "cluster_scoped_install_authorized": False,
        }
    }

    with pytest.raises(bootstrap_admin.AdminBootstrapError, match="not authorized"):
        bootstrap_admin.bootstrap(arguments=arguments, configuration=configuration)


def test_gateway_tls_secret_validator_checks_ca_certificate_and_private_key() -> None:
    secret_data = {
        name: base64.b64encode(name.encode()).decode() for name in ("ca.crt", "tls.crt", "tls.key")
    }
    calls: list[tuple[list[str], bytes]] = []

    def fake_run(arguments, **kwargs):
        calls.append((arguments, kwargs["input"]))
        return subprocess.CompletedProcess(arguments, 0, "", "")

    with patch.object(bootstrap_admin.subprocess, "run", side_effect=fake_run):
        assert bootstrap_admin._validate_tls_secret(secret_data)

    assert [call[0][1] for call in calls] == ["x509", "x509", "pkey"]
    assert [call[1] for call in calls] == [b"ca.crt", b"tls.crt", b"tls.key"]
    assert not bootstrap_admin._validate_tls_secret({"tls.crt": "not base64!"})


def test_resolve_storage_class_requires_a_single_default() -> None:
    with patch.object(
        bootstrap_admin,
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
        assert bootstrap_admin._resolve_storage_class(["oc"], "auto") == "local-path"

    with patch.object(
        bootstrap_admin,
        "_run",
        return_value=json.dumps({"items": []}),
    ):
        with pytest.raises(bootstrap_admin.AdminBootstrapError, match="exactly one default"):
            bootstrap_admin._resolve_storage_class(["oc"], "auto")


def test_admin_bootstrap_dry_run_never_applies_resources(tmp_path: Path) -> None:
    assets = {
        name: tmp_path / name
        for name in (
            "agent-sandbox-v1.0.2.yaml",
            "helm-chart-0.1.8.tgz",
        )
    }
    for path in assets.values():
        path.write_text("placeholder", encoding="utf-8")

    def fake_render(**kwargs):
        output = kwargs["output_dir"]
        output.mkdir(parents=True, exist_ok=True)
        files = {}
        for name in (
            "cluster_scoped",
            "namespaced",
            "gateway_values",
            "gateway_rbac_values",
            "gateway_post_renderer",
            "patched_gateway_chart",
            "gateway_chart_patch_manifest",
        ):
            path = output / name
            if name == "patched_gateway_chart":
                path.mkdir()
            else:
                path.write_text("placeholder", encoding="utf-8")
            files[name] = str(path)
        return {
            "versions": {},
            "files": files,
        }

    arguments = argparse.Namespace(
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
            bootstrap_admin,
            "_verify_target",
            return_value=(arguments.expected_api_server, "system:admin"),
        ),
        patch.object(bootstrap_admin, "_resolve_storage_class", return_value="local-path"),
        patch.object(bootstrap_admin.installer, "fetch_pinned_install_assets", return_value=assets),
        patch.object(bootstrap_admin.installer, "prefix_agent_sandbox_manifest", return_value=[]),
        patch.object(bootstrap_admin.installer, "render_install_diff", side_effect=fake_render),
        patch.object(bootstrap_admin, "_apply_foundation") as apply_foundation,
    ):
        report = bootstrap_admin.bootstrap(arguments=arguments)

    assert report["status"] == "REVIEW_READY"
    assert report["apply_requested"] is False
    apply_foundation.assert_not_called()
