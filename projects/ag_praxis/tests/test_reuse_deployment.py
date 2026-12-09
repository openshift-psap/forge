"""Tests for the test.reuse_deployment flag of the ag_praxis test phase."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

MAAS_CFG = {
    "tenant_namespace": "models-as-a-service",
    "llmisvc_name": "sim-llm-maas",
    "gateway": {"name": "maas-default-gateway", "namespace": "openshift-ingress"},
}

GW_CFG = {
    "name": "openshift-ai-inference",
    "namespace": "openshift-ingress",
    "status_address_name": "gateway-internal",
    "llmisvc_name": "sim-llm-gw",
}


def _set_config(monkeypatch, values):
    from projects.core.library import config

    monkeypatch.setattr(
        config,
        "project",
        SimpleNamespace(get_config=lambda key, default=None: values.get(key, default)),
    )


def _forbid_mutations(monkeypatch):
    """Make every deployment-mutating helper fail if called."""
    from projects.ag_praxis.orchestration import test_phase

    def fail(name):
        def _fail(*args, **kwargs):
            raise AssertionError(f"{name} must not run when test.reuse_deployment is set")

        return _fail

    monkeypatch.setattr(
        test_phase, "_toggle_praxis_for_endpoint", fail("_toggle_praxis_for_endpoint")
    )
    monkeypatch.setattr(test_phase, "_register_maas_model", fail("_register_maas_model"))
    monkeypatch.setattr(
        test_phase, "_reensure_identity_metrics", fail("_reensure_identity_metrics")
    )
    monkeypatch.setattr(test_phase, "_reensure_auth_caching", fail("_reensure_auth_caching"))
    monkeypatch.setattr(test_phase, "_deploy_maas_sim", fail("_deploy_maas_sim"))
    monkeypatch.setattr(test_phase, "_deploy_gw_sim", fail("_deploy_gw_sim"))


def test_prepare_endpoint_state_skipped_when_reusing(monkeypatch) -> None:
    """With reuse_deployment, no toggle, no registration, no re-ensure."""
    from projects.ag_praxis.orchestration import test_phase

    _set_config(monkeypatch, {"test.reuse_deployment": True})
    _forbid_mutations(monkeypatch)

    test_phase._prepare_endpoint_state("maas/praxis", "forge-praxis", MAAS_CFG, "simulated-model")


def test_prepare_endpoint_state_runs_when_not_reusing(monkeypatch) -> None:
    """Without reuse_deployment, maas/praxis toggles, registers and re-ensures."""
    from projects.ag_praxis.orchestration import test_phase

    _set_config(monkeypatch, {"test.reuse_deployment": False})

    called = []

    def record(name):
        def _run(*args, **kwargs):
            called.append(name)
            return None

        return _run

    monkeypatch.setattr(test_phase, "_toggle_praxis_for_endpoint", record("toggle"))
    monkeypatch.setattr(test_phase, "_register_maas_model", record("register"))
    monkeypatch.setattr(test_phase, "_reensure_identity_metrics", record("identity-metrics"))
    monkeypatch.setattr(test_phase, "_reensure_auth_caching", record("auth-caching"))

    test_phase._prepare_endpoint_state("maas/praxis", "forge-praxis", MAAS_CFG, "simulated-model")

    assert called == ["toggle", "register", "identity-metrics", "auth-caching"]


def test_prepare_endpoint_state_no_registration_for_non_maas(monkeypatch) -> None:
    """Non-maas endpoints only toggle (a no-op for svc/gw), never register."""
    from projects.ag_praxis.orchestration import test_phase

    _set_config(monkeypatch, {"test.reuse_deployment": False})

    called = []

    monkeypatch.setattr(
        test_phase, "_toggle_praxis_for_endpoint", lambda *a, **k: called.append("toggle")
    )
    monkeypatch.setattr(
        test_phase,
        "_register_maas_model",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not register for svc")),
    )

    test_phase._prepare_endpoint_state("svc", "forge-praxis", MAAS_CFG, "simulated-model")

    assert called == ["toggle"]


def test_prepare_test_endpoints_reuses_existing_sims(monkeypatch) -> None:
    """With reuse_deployment, endpoints are resolved from existing sims."""
    from projects.ag_praxis.orchestration import test_phase

    _set_config(
        monkeypatch,
        {
            "test.endpoints": ["svc", "gw", "maas/praxis"],
            "test.reuse_deployment": True,
            "platform.sim.model_name": "simulated-model",
            "platform.maas": MAAS_CFG,
            "platform.default_gateway": GW_CFG,
        },
    )
    _forbid_mutations(monkeypatch)

    monkeypatch.setattr(
        test_phase, "_resolve_maas_gateway_url", lambda: ("https://maas.apps.example", "connect-to")
    )
    monkeypatch.setattr(
        test_phase, "_ensure_existing_sim_ready", lambda ns, name: SimpleNamespace()
    )
    monkeypatch.setattr(
        "projects.kserve.toolbox.deploy_llmisvc.main.try_resolve_endpoint_url",
        lambda **kwargs: "https://gw.example/sim-llm-gw",
    )

    endpoints, model_name, maas_endpoint = test_phase._prepare_test_endpoints(
        "forge-praxis", MAAS_CFG
    )

    assert model_name == "simulated-model"
    assert maas_endpoint == "https://maas.apps.example/forge-praxis/sim-llm-maas"

    endpoint_map = {name: url for name, url, _ in endpoints}
    assert endpoint_map["svc"] == (
        "https://sim-llm-maas-kserve-workload-svc.forge-praxis.svc.cluster.local:8000"
    )
    assert endpoint_map["gw"] == "https://gw.example/sim-llm-gw"
    assert endpoint_map["maas/praxis"] == maas_endpoint


def test_ensure_existing_sim_ready_raises_when_missing(monkeypatch) -> None:
    """A missing sim is a config error, not a silent deploy."""
    from projects.ag_praxis.orchestration import test_phase

    monkeypatch.setattr(
        "projects.core.dsl.utils.k8s.oc_get_json",
        lambda *args, **kwargs: None,
    )

    with pytest.raises(RuntimeError, match="does not exist"):
        test_phase._ensure_existing_sim_ready("forge-praxis", "sim-llm-maas")


def test_ensure_existing_sim_ready_raises_when_not_ready(monkeypatch) -> None:
    """A not-Ready sim is a config error, not a silent redeploy."""
    from projects.ag_praxis.orchestration import test_phase

    monkeypatch.setattr(
        "projects.core.dsl.utils.k8s.oc_get_json",
        lambda *args, **kwargs: {"status": {"conditions": [{"type": "Ready", "status": "False"}]}},
    )

    with pytest.raises(RuntimeError, match="not Ready"):
        test_phase._ensure_existing_sim_ready("forge-praxis", "sim-llm-maas")


def test_ensure_existing_sim_ready_accepts_ready_sim(monkeypatch) -> None:
    from projects.ag_praxis.orchestration import test_phase

    llmisvc = {"status": {"conditions": [{"type": "Ready", "status": "True"}]}}

    monkeypatch.setattr(
        "projects.core.dsl.utils.k8s.oc_get_json",
        lambda *args, **kwargs: llmisvc,
    )

    assert test_phase._ensure_existing_sim_ready("forge-praxis", "sim-llm-maas") is llmisvc


def test_reuse_gw_sim_endpoint_raises_when_unresolvable(monkeypatch) -> None:
    """An existing GW sim without the expected address is an error."""
    from projects.ag_praxis.orchestration import test_phase

    _set_config(monkeypatch, {"platform.default_gateway": GW_CFG})
    monkeypatch.setattr(
        test_phase, "_ensure_existing_sim_ready", lambda ns, name: SimpleNamespace()
    )
    monkeypatch.setattr(
        "projects.kserve.toolbox.deploy_llmisvc.main.try_resolve_endpoint_url",
        lambda **kwargs: None,
    )

    with pytest.raises(RuntimeError, match="Could not resolve the endpoint"):
        test_phase._reuse_gw_sim_endpoint("forge-praxis")
