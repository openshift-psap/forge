"""Tests for the maas-deployer Job rendering (deploy_maas)."""

from __future__ import annotations

import shlex

import yaml

from projects.ag_praxis.toolbox.deploy_maas import main as deploy_maas_main

REPO_URL = "https://github.com/opendatahub-io/models-as-a-service.git"


def _render(**overrides):
    params = dict(
        namespace="default",
        name="maas-deployer",
        image="registry.redhat.io/openshift4/ose-cli:latest",
        secret_name="maas-deployer-kubeconfig",
        applications_namespace="redhat-ods-applications",
        active_deadline_seconds=deploy_maas_main.job_active_deadline_seconds(1800),
        repo_url=REPO_URL,
        repo_ref="main",
        operator_type="rhoai",
    )
    params.update(overrides)
    return deploy_maas_main.render_maas_deployer_job(**params)


def test_job_active_deadline_is_strictly_after_wait_deadline():
    assert deploy_maas_main.job_active_deadline_seconds(1800) == 1800 + 300
    # strictly after, for any timeout
    assert deploy_maas_main.job_active_deadline_seconds(1) > 1


def test_job_manifest_skeleton():
    manifest = _render()

    assert manifest["apiVersion"] == "batch/v1"
    assert manifest["kind"] == "Job"
    assert manifest["metadata"]["name"] == "maas-deployer"
    assert manifest["metadata"]["namespace"] == "default"

    spec = manifest["spec"]
    # one-shot deploy: no automatic retries, pods survive a failure for log capture
    assert spec["backoffLimit"] == 0
    assert spec["activeDeadlineSeconds"] == 2100

    pod_spec = spec["template"]["spec"]
    assert pod_spec["restartPolicy"] == "Never"

    container = pod_spec["containers"][0]
    assert container["command"] == ["/bin/sh", "-c"]
    assert len(container["args"]) == 1

    script = container["args"][0]
    steps = [
        "dnf install -y git jq gettext",
        "bash /tmp/install_kustomize.sh /usr/local/bin",
        "git clone",
        "git checkout",
        "./scripts/setup-database.sh",
        "./scripts/deploy.sh --operator-type",
    ]
    positions = [script.index(step) for step in steps]
    assert positions == sorted(positions), f"deploy steps out of order in:\n{script}"


def test_kubeconfig_secret_mount():
    manifest = _render()
    pod_spec = manifest["spec"]["template"]["spec"]

    container = pod_spec["containers"][0]
    assert container["volumeMounts"] == [
        {
            "name": "kubeconfig",
            "mountPath": "/tmp/kubeconfig",
            "subPath": "kubeconfig",
            "readOnly": True,
        }
    ]

    assert pod_spec["volumes"] == [
        {"name": "kubeconfig", "secret": {"secretName": "maas-deployer-kubeconfig"}}
    ]


def test_applications_namespace_env():
    container = _render()["spec"]["template"]["spec"]["containers"][0]
    assert container["env"] == [{"name": "NAMESPACE", "value": "redhat-ods-applications"}]


def test_manifest_holds_no_secret_data():
    manifest = _render()
    manifest_text = yaml.safe_dump(manifest)

    assert "stringData" not in manifest_text
    # the kubeconfig Secret is only referenced by name, never embedded
    # ('\ndata:' matches a top-level or mapping 'data:' key, not 'metadata:')
    assert "\ndata:" not in manifest_text
    assert "token" not in manifest_text


def test_job_script_quotes_dynamic_values():
    script = deploy_maas_main.deployer_job_script(
        repo_url="https://example.com/maas.git;rm -rf /",
        repo_ref="feature/x;y",
        applications_namespace="ns with space",
        operator_type="rhoai && echo pwned",
    )
    lines = script.splitlines()

    clone_line = next(line for line in lines if line.startswith("git clone"))
    assert shlex.split(clone_line)[2] == "https://example.com/maas.git;rm -rf /"
    assert shlex.split(clone_line)[3] == "/tmp/maas"

    checkout_line = next(line for line in lines if line.startswith("git checkout"))
    assert shlex.split(checkout_line)[2] == "feature/x;y"

    deploy_line = next(line for line in lines if "./scripts/deploy.sh" in line)
    assert shlex.split(deploy_line)[-1] == "rhoai && echo pwned"
