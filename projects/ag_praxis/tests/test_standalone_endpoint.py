"""Tests for the praxis-standalone endpoint resolution in the ag_praxis test phase."""

from __future__ import annotations

from types import SimpleNamespace

import pytest


def project_stub(values):
    return SimpleNamespace(get_config=lambda key, default=None: values.get(key, default))


def fail_if_called(*args, **kwargs):
    raise AssertionError(f"must not be called for the standalone endpoint: {args} {kwargs}")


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


def test_export_praxis_client_token_writes_decoded_token(multiturn_config, monkeypatch) -> None:
    import base64
    from pathlib import Path

    from projects.core.dsl.utils import k8s
    from projects.core.library import config

    multiturn_config["multiturn.connection"] = {
        "model": "simulated-model",
        "client_secret": "praxis-file-client",
    }
    monkeypatch.setattr(config, "project", project_stub(multiturn_config))
    monkeypatch.setattr(
        k8s,
        "oc_get_json",
        lambda *cmd, **kwargs: {"data": {"token": base64.b64encode(b"the-token").decode()}},
    )

    from projects.ag_praxis.orchestration import test_phase

    path = test_phase._export_praxis_client_token()

    token_file = Path(path)
    try:
        assert token_file.read_bytes() == b"the-token"
    finally:
        token_file.unlink(missing_ok=True)


def test_export_praxis_client_token_requires_the_token_entry(multiturn_config, monkeypatch) -> None:
    from projects.core.dsl.utils import k8s
    from projects.core.library import config

    multiturn_config["multiturn.connection"] = {
        "model": "simulated-model",
        "client_secret": "praxis-file-client",
    }
    monkeypatch.setattr(config, "project", project_stub(multiturn_config))
    monkeypatch.setattr(k8s, "oc_get_json", lambda *cmd, **kwargs: {"data": {}})

    from projects.ag_praxis.orchestration import test_phase

    with pytest.raises(ValueError, match="must contain a 'token' entry"):
        test_phase._export_praxis_client_token()


def test_standalone_endpoint_never_requests_the_maas_token(monkeypatch) -> None:

    from projects.ag_praxis.orchestration import test_phase
    from projects.core.library import config

    monkeypatch.setattr(
        config,
        "project",
        project_stub(
            {
                "test.payload": "default",
                "test.sweep": "smoke",
                "test.skip_finalizers": True,
                "test.reuse_deployment": False,
                "cpt.kpi.labels": {},
            }
        ),
    )
    monkeypatch.setattr(test_phase, "_resolve_maas_gateway_url", fail_if_called)
    monkeypatch.setattr(test_phase, "_create_maas_api_key", fail_if_called)
    monkeypatch.setattr(test_phase, "_prepare_endpoint_state", lambda *args: None)
    monkeypatch.setattr(test_phase, "create_test_metadata", lambda *args, **kwargs: None)
    monkeypatch.setattr(test_phase, "update_test_labels_with_timing", lambda *args, **kwargs: "now")
    monkeypatch.setattr(test_phase, "update_test_labels_with_status", lambda *args, **kwargs: None)

    token_path = "/tmp/praxis-client-token-test.key"
    monkeypatch.setattr(test_phase, "_export_praxis_client_token", lambda: token_path)

    smoke_kwargs = {}
    monkeypatch.setattr(
        test_phase,
        "_smoke_test",
        lambda *args, **kwargs: smoke_kwargs.update(kwargs),
    )

    completed = []
    test_phase._test_endpoint(
        "praxis-standalone",
        "https://praxis.praxis-multi-turn.svc:8080",
        None,
        "forge-praxis",
        {},
        "simulated-model",
        False,
        completed,
    )

    assert smoke_kwargs["api_key_file_path"] == token_path
    assert completed == []  # run_benchmark=False returns before recording the endpoint
