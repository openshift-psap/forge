from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import jinja2
import yaml

from projects.cluster.toolbox.deploy_custom_catalog import main as deploy_custom_catalog

TEMPLATES_DIR = Path(__file__).parents[1] / "toolbox" / "deploy_custom_catalog" / "templates"


def _render_catalog_source(**overrides) -> dict:
    values = {
        "catalog_source_name": "rhoai-catalog-dev",
        "catalog_namespace": "openshift-marketplace",
        "catalog_image": "quay.io/rhoai/rhoai-fbc-fragment@sha256:deadbeef",
        "display_name": "Red Hat OpenShift AI",
        "publisher": "",
    }
    values.update(overrides)
    args = SimpleNamespace(**values)
    environment = jinja2.Environment(
        loader=jinja2.FileSystemLoader(TEMPLATES_DIR),
        keep_trailing_newline=True,
    )
    rendered = environment.get_template("catalogsource.yaml.j2").render(args=args)
    return yaml.safe_load(rendered)


def test_catalog_source_is_marked_as_forge_managed() -> None:
    manifest = _render_catalog_source()

    assert manifest["metadata"]["labels"]["app.kubernetes.io/managed-by"] == "forge"


def test_catalog_source_metadata() -> None:
    manifest = _render_catalog_source()

    assert manifest["apiVersion"] == "operators.coreos.com/v1alpha1"
    assert manifest["kind"] == "CatalogSource"
    assert manifest["metadata"]["name"] == "rhoai-catalog-dev"
    assert manifest["metadata"]["namespace"] == "openshift-marketplace"
    assert manifest["spec"]["image"].startswith("quay.io/rhoai/")


def test_catalog_source_publisher_omitted_when_empty() -> None:
    manifest = _render_catalog_source()

    assert "publisher" not in manifest["spec"]

    manifest = _render_catalog_source(publisher="RHOAI Development Catalog")

    assert manifest["spec"]["publisher"] == "RHOAI Development Catalog"


def _args(tmp_path: Path) -> SimpleNamespace:
    return SimpleNamespace(
        catalog_source_name="rhoai-catalog-dev",
        catalog_namespace="openshift-marketplace",
        artifact_dir=tmp_path,
    )


def test_pod_failure_reasons() -> None:
    assert (
        deploy_custom_catalog._pod_failure(
            "rhoai-catalog-dev-qfdtb   0/1   ErrImagePull   0     5s"
        )
        == "image pull error"
    )
    assert (
        deploy_custom_catalog._pod_failure(
            "rhoai-catalog-dev-qfdtb   0/1   ImagePullBackOff   0     2m"
        )
        == "image pull back off"
    )
    assert (
        deploy_custom_catalog._pod_failure("rhoai-catalog-dev-qfdtb   0/1   Failed   0     1m")
        == "failed to start"
    )
    assert (
        deploy_custom_catalog._pod_failure("rhoai-catalog-dev-qfdtb   1/1   Running   0     30s")
        is None
    )
    assert deploy_custom_catalog._pod_failure("") is None


def test_capture_pod_status_describes_pods_by_label(monkeypatch, tmp_path) -> None:
    commands = []

    def fake_run(command, **kwargs):
        commands.append(command)
        stdout_dest = kwargs["stdout_dest"]
        stdout_dest.parent.mkdir(parents=True, exist_ok=True)
        stdout_dest.write_text(
            "Name: rhoai-catalog-dev-qfdtb\nEvents: unauthorized: authentication required"
        )
        return SimpleNamespace(success=True, stdout="", stderr="", returncode=0)

    monkeypatch.setattr(deploy_custom_catalog.shell, "run", fake_run)

    args = _args(tmp_path)
    status_file = deploy_custom_catalog._capture_pod_status(args)

    assert status_file == tmp_path / "artifacts" / "pod.status.txt"
    assert commands == [
        "oc describe pod -l olm.catalogSource=rhoai-catalog-dev -n openshift-marketplace"
    ]
    assert "unauthorized: authentication required" in status_file.read_text()
