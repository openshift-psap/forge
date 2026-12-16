"""Focused tests for MCP Gateway platform installation helpers."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from projects.mcp_gateway.toolbox.install_platform import main as install_platform
from projects.mcp_gateway.toolbox.platform_helpers import patch_service_mesh_istio_version


def _write_service_mesh_manifests(directory: Path) -> list[Path]:
    manifests = []
    for filename, kind in (("istio.yaml", "Istio"), ("istiocni.yaml", "IstioCNI")):
        path = directory / filename
        path.write_text(
            "apiVersion: sailoperator.io/v1\n"
            f"kind: {kind}\n"
            "metadata:\n"
            "  name: default\n"
            "spec:\n"
            "  namespace: istio-system\n"
            "  version: v1.26-latest\n",
            encoding="utf-8",
        )
        manifests.append(path)
    return manifests


def test_auto_version_removes_upstream_pins_for_sail_default(tmp_path):
    manifests = _write_service_mesh_manifests(tmp_path)
    unrelated = tmp_path / "unrelated.yaml"
    unrelated.write_text("kind: Deployment\nspec:\n  version: v9\n", encoding="utf-8")

    changed = patch_service_mesh_istio_version(tmp_path)

    assert set(changed) == {str(path) for path in manifests}
    assert all("version:" not in path.read_text(encoding="utf-8") for path in manifests)
    assert "version: v9" in unrelated.read_text(encoding="utf-8")


def test_explicit_version_patches_both_service_mesh_manifests(tmp_path):
    manifests = _write_service_mesh_manifests(tmp_path)

    changed = patch_service_mesh_istio_version(tmp_path, "v1.29-latest")

    assert set(changed) == {str(path) for path in manifests}
    assert all("version: v1.29-latest" in path.read_text(encoding="utf-8") for path in manifests)
    assert all("v1.26-latest" not in path.read_text(encoding="utf-8") for path in manifests)


def test_validate_config_auto_defers_version_selection_to_operator(tmp_path, monkeypatch):
    wait_for_namespaces = Mock()
    monkeypatch.setattr(install_platform, "wait_for_namespace_termination", wait_for_namespaces)
    args = SimpleNamespace(
        platform_config={"kustomize_base": str(tmp_path), "istio_version": "auto"},
        scheduling_node_selector=None,
    )
    ctx = SimpleNamespace()

    install_platform.validate_config.__wrapped__(args, ctx)

    assert ctx.istio_version is None
    wait_for_namespaces.assert_called_once_with(["mcp-system", "gateway-system"])
