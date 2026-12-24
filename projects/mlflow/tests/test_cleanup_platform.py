import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from projects.mlflow.toolbox import infra
from projects.mlflow.toolbox.cleanup_platform import main as cleanup


@pytest.fixture
def cluster(monkeypatch):
    resources = {}
    oc = Mock()

    def get(kind, **kw):
        return resources.get((kind, kw.get("namespace"), kw.get("name")))

    for module in (cleanup, infra):
        monkeypatch.setattr(module, "oc", oc)
        monkeypatch.setattr(module, "oc_get_json", get)
    return resources, oc


def test_standalone_cleanup(cluster):
    resources, oc = cluster
    ns = infra.APPLICATIONS["standalone"]
    args = SimpleNamespace(mode="standalone")
    ctx = SimpleNamespace()
    controller = ("deployment", ns, infra.CONTROLLER)
    resources[controller] = {"metadata": {}}
    with pytest.raises(RuntimeError, match="unrelated"):
        cleanup.remove_operator(args, ctx)
    oc.assert_not_called()
    resources[controller]["metadata"]["labels"] = {infra.PLATFORM_OWNER: "standalone"}
    cleanup.remove_operator(args, ctx)
    assert cleanup.wait_for_operator_removal(args, ctx)[0] is False
    del resources[controller]
    resources["pods", ns, None] = {"items": []}
    assert isinstance(cleanup.wait_for_operator_removal(args, ctx), str)
    cleanup.remove_supporting_resources(args, ctx)
    assert len(oc.call_args_list) == 3
    for command in oc.call_args_list:
        assert command.args[0] == "delete"
        assert f"{infra.PLATFORM_OWNER}=standalone" in command.args
        assert "crd" not in command.args[1] and "namespace" not in command.args[1]


def test_rhoai_cleanup(cluster):
    resources, oc = cluster
    args = SimpleNamespace(mode="rhoai", dsc="mine")
    ctx = SimpleNamespace()
    resources["crd", None, infra.DSC_CRD] = {"kind": "CustomResourceDefinition"}
    component = {"managementState": "Managed"}
    resources["datasciencecluster", None, None] = {
        "items": [
            {"metadata": {"name": "mine"}, "spec": {"components": {"mlflowoperator": component}}}
        ]
    }
    cleanup.remove_operator(args, ctx)
    cleanup.remove_supporting_resources(args, ctx)
    assert oc.call_args.args[:3] == ("patch", "datasciencecluster", "mine")
    assert json.loads(oc.call_args.args[-1]) == {
        "spec": {"components": {"mlflowoperator": {"managementState": "Removed"}}}
    }
    component["managementState"] = "Removed"
    cleanup.remove_operator(args, ctx)
    oc.assert_called_once()


def test_active_instance_blocks_platform_removal(cluster):
    resources, oc = cluster
    resources["crd", None, infra.CRD] = {"kind": "CustomResourceDefinition"}
    resources[infra.CRD, None, None] = {"items": [{"kind": "MLflow"}]}
    with pytest.raises(RuntimeError, match="cleanup_test_resources"):
        cleanup.remove_operator(SimpleNamespace(mode="rhoai"), SimpleNamespace())
    oc.assert_not_called()
