"""Tests for the praxis-standalone endpoint resolution in the ag_praxis test phase."""

from __future__ import annotations

from types import SimpleNamespace

import pytest


def project_stub(values):
    return SimpleNamespace(get_config=lambda key, default=None: values.get(key, default))


@pytest.fixture
def multiturn_config(monkeypatch):
    from projects.core.library import config

    values = {
        "test.endpoints": ["praxis-standalone"],
        "test.reuse_deployment": False,
        "multiturn.enabled": True,
        "multiturn.namespace": "praxis-multi-turn",
        "multiturn.connection": {"model": "simulated-model"},
        "platform.sim.model_name": "simulated-model",
    }
    monkeypatch.setattr(config, "project", project_stub(values))
    return values


def test_standalone_endpoint_resolves_service_url(multiturn_config) -> None:
    from projects.ag_praxis.orchestration import test_phase

    endpoints, model_name, maas_endpoint = test_phase._prepare_test_endpoints("forge-praxis", {})

    assert endpoints == [("praxis-standalone", "https://praxis.praxis-multi-turn.svc:8080", None)]
    assert model_name == "simulated-model"
    assert maas_endpoint is None


def test_standalone_endpoint_uses_configured_namespace(multiturn_config, monkeypatch) -> None:
    from projects.core.library import config

    multiturn_config["multiturn.namespace"] = "custom-praxis"
    monkeypatch.setattr(config, "project", project_stub(multiturn_config))

    from projects.ag_praxis.orchestration import test_phase

    endpoints, _, _ = test_phase._prepare_test_endpoints("forge-praxis", {})

    assert endpoints[0][1] == "https://praxis.custom-praxis.svc:8080"


def test_standalone_endpoint_requires_the_multiturn_stack(multiturn_config, monkeypatch) -> None:
    from projects.core.library import config

    multiturn_config["multiturn.enabled"] = False
    monkeypatch.setattr(config, "project", project_stub(multiturn_config))

    from projects.ag_praxis.orchestration import test_phase

    with pytest.raises(ValueError, match="requires the multiturn stack"):
        test_phase._prepare_test_endpoints("forge-praxis", {})


def test_unknown_endpoint_name_is_rejected(multiturn_config, monkeypatch) -> None:
    from projects.core.library import config

    multiturn_config["test.endpoints"] = ["svc", "typo"]
    monkeypatch.setattr(config, "project", project_stub(multiturn_config))

    from projects.ag_praxis.orchestration import test_phase

    with pytest.raises(ValueError, match="Unknown test.endpoints entries: typo"):
        test_phase._prepare_test_endpoints("forge-praxis", {})


def test_served_model_name_follows_the_selected_endpoint(multiturn_config, monkeypatch) -> None:
    from projects.core.library import config

    multiturn_config["multiturn.connection"] = {"model": "other-model"}
    multiturn_config["test.endpoints"] = ["praxis-standalone"]
    monkeypatch.setattr(config, "project", project_stub(multiturn_config))

    from projects.ag_praxis.orchestration import test_phase

    assert test_phase._served_model_name() == "other-model"

    multiturn_config["test.endpoints"] = ["maas/praxis"]
    monkeypatch.setattr(config, "project", project_stub(multiturn_config))

    assert test_phase._served_model_name() == "simulated-model"
