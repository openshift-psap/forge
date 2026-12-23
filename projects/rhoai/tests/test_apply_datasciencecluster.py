from unittest.mock import Mock

import pytest

from projects.rhoai.toolbox.apply_datasciencecluster import utils


def _version(name, fields, served=True):
    spec = {"properties": {"components": {"properties": fields}}}
    return {
        "name": name,
        "served": served,
        "schema": {"openAPIV3Schema": {"properties": {"spec": spec}}},
    }


def _render(components):
    return utils.render_datasciencecluster(
        datasciencecluster_name="default-dsc",
        namespace="redhat-ods-applications",
        components=components,
        supported_components=utils.supported_dsc_components(),
    )["spec"]["components"]


def test_only_served_v2_fields_are_rendered(monkeypatch):
    versions = [
        _version("v1", {"mlflowoperator": {}}),
        _version("v2", {"kserve": {}, "dashboard": {}}),
    ]
    get = Mock(return_value={"spec": {"versions": versions}})
    monkeypatch.setattr(utils, "oc_get_json", get)
    components = _render(["kserve"])
    get.assert_called_once_with("crd", name="datascienceclusters.datasciencecluster.opendatahub.io")
    assert set(components) == {"kserve", "dashboard"}
    assert components["dashboard"] == {"managementState": "Removed"}
    assert components["kserve"]["serving"]["managementState"] == "Managed"


@pytest.mark.parametrize("component", ["mlflowoperator", "kserve", "aigateway.maas"])
def test_unsupported_requested_component_fails(monkeypatch, component):
    version = _version("v2", {"dashboard": {}, "aigateway": {}})
    monkeypatch.setattr(utils, "oc_get_json", Mock(return_value={"spec": {"versions": [version]}}))
    with pytest.raises(ValueError, match=component):
        _render([component])


def test_nested_maas_component(monkeypatch):
    version = _version("v2", {"aigateway": {"properties": {"modelsAsAService": {}}}})
    monkeypatch.setattr(utils, "oc_get_json", Mock(return_value={"spec": {"versions": [version]}}))
    assert (
        _render(["aigateway.maas"])["aigateway"]["modelsAsAService"]["managementState"] == "Managed"
    )


@pytest.mark.parametrize(
    "version", [_version("v2", {"kserve": {}}, served=False), _version("v2", {})]
)
def test_unavailable_schema_fails(monkeypatch, version):
    monkeypatch.setattr(utils, "oc_get_json", Mock(return_value={"spec": {"versions": [version]}}))
    with pytest.raises(RuntimeError, match="DataScienceCluster v2"):
        _render([])


def test_crd_read_error_propagates(monkeypatch):
    monkeypatch.setattr(utils, "oc_get_json", Mock(side_effect=RuntimeError("Forbidden")))
    with pytest.raises(RuntimeError, match="Forbidden"):
        _render(["kserve"])
