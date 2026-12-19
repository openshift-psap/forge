"""Tests for the per-endpoint praxis toggling in the ag_praxis test phase."""

from __future__ import annotations

import pytest

MAAS_CFG = {
    "tenant_namespace": "models-as-a-service",
    "operator_namespace": "redhat-ods-applications",
    "rhoai_operator_namespace": "redhat-ods-operator",
    "gateway": {"name": "maas-default-gateway", "namespace": "openshift-ingress"},
}


def test_maas_default_endpoint_does_not_toggle_praxis(monkeypatch) -> None:
    """maas/default must not toggle anything, only ensure the default state."""
    from projects.ag_praxis.orchestration import test_phase
    from projects.ag_praxis.toolbox.enable_maas_praxis import main as enable_maas_praxis_main
    from projects.ag_praxis.toolbox.ensure_maas_default import main as ensure_maas_default_main

    def fail_run(**kwargs):
        raise AssertionError(f"enable_maas_praxis must not run for maas/default: {kwargs}")

    ensured = {}

    def fake_ensure_run(**kwargs):
        ensured.update(kwargs)
        return 0

    monkeypatch.setattr(enable_maas_praxis_main, "run", fail_run)
    monkeypatch.setattr(ensure_maas_default_main, "run", fake_ensure_run)

    test_phase._toggle_praxis_for_endpoint("maas/default", MAAS_CFG)

    assert ensured["tenant_namespace"] == MAAS_CFG["tenant_namespace"]
    assert ensured["gateway_name"] == MAAS_CFG["gateway"]["name"]
    assert ensured["ingress_namespace"] == MAAS_CFG["gateway"]["namespace"]


def test_maas_default_endpoint_fails_when_ensure_fails(monkeypatch) -> None:
    """A knob that cannot be reset must fail the endpoint."""
    from projects.ag_praxis.orchestration import test_phase
    from projects.ag_praxis.toolbox.ensure_maas_default import main as ensure_maas_default_main

    def rejecting_ensure_run(**kwargs):
        raise RuntimeError("MaasTenantConfig still carries active knobs after the reset")

    monkeypatch.setattr(ensure_maas_default_main, "run", rejecting_ensure_run)

    with pytest.raises(RuntimeError, match="after the reset"):
        test_phase._toggle_praxis_for_endpoint("maas/default", MAAS_CFG)


def test_maas_ipp_endpoint_deactivates_praxis(monkeypatch) -> None:
    """maas/ipp must still toggle, deactivating praxis."""
    from projects.ag_praxis.orchestration import test_phase
    from projects.ag_praxis.toolbox.enable_maas_praxis import main as enable_maas_praxis_main

    captured = {}

    def fake_run(**kwargs):
        captured.update(kwargs)
        return 0

    monkeypatch.setattr(enable_maas_praxis_main, "run", fake_run)

    test_phase._toggle_praxis_for_endpoint("maas/ipp", MAAS_CFG)

    assert captured["activate"] is False
    assert captured["tenant_namespace"] == MAAS_CFG["tenant_namespace"]
