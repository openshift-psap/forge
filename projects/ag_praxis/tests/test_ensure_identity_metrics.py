"""Tests for the self-healing identity-metrics enforcement (ensure_identity_metrics)."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest


def _identity_filter(metrics):
    """Minimal AuthPolicy/AuthConfig spec fragment with an identity response filter."""
    return {
        "defaults": {
            "rules": {
                "response": {
                    "success": {
                        "filters": {"identity": {"json": {"properties": {}}, "metrics": metrics}}
                    }
                }
            }
        }
    }


def _patch_ensure_module(monkeypatch, *, policy_metrics=True, authconfig_metrics=()):
    """Wire enforce_once to a fake cluster and return the recorded oc calls."""
    from projects.ag_praxis.toolbox.ensure_identity_metrics import main as ensure_main

    authconfigs = [{"spec": _identity_filter(metrics)} for metrics in authconfig_metrics]
    calls = {"patches": []}

    monkeypatch.setattr(ensure_main, "find_gateway_authpolicy", lambda *a: "maas-gateway-auth")
    monkeypatch.setattr(
        ensure_main, "oc_get_json", lambda *a, **k: {"spec": _identity_filter(policy_metrics)}
    )

    def fake_oc(*args, **kwargs):
        if args[0] == "patch":
            calls["patches"].append(json.loads(args[-1]))
            return SimpleNamespace(stdout="")
        assert args[0] == "get" and args[1] == "authconfig", args
        return SimpleNamespace(stdout=json.dumps({"items": authconfigs}))

    monkeypatch.setattr(ensure_main, "oc", fake_oc)
    return ensure_main, calls


def test_enforce_once_repatches_reverted_policy(monkeypatch) -> None:
    ensure_main, calls = _patch_ensure_module(monkeypatch, policy_metrics=True)

    ok, reason = ensure_main.enforce_once(
        "maas-default-gateway", "openshift-ingress", "kuadrant-system", False
    )

    assert ok is False
    assert "re-applied the patch" in reason
    assert calls["patches"] == [
        [
            {
                "op": "replace",
                "path": "/spec/defaults/rules/response/success/filters/identity/metrics",
                "value": False,
            }
        ]
    ]


def test_enforce_once_waits_for_authconfig_propagation(monkeypatch) -> None:
    ensure_main, calls = _patch_ensure_module(
        monkeypatch, policy_metrics=False, authconfig_metrics=(False, True)
    )

    ok, reason = ensure_main.enforce_once(
        "maas-default-gateway", "openshift-ingress", "kuadrant-system", False
    )

    assert ok is False
    assert "1/2 match False" in reason
    assert calls["patches"] == []


def test_enforce_once_succeeds_when_both_layers_match(monkeypatch) -> None:
    ensure_main, calls = _patch_ensure_module(
        monkeypatch, policy_metrics=False, authconfig_metrics=(False, False)
    )

    ok, reason = ensure_main.enforce_once(
        "maas-default-gateway", "openshift-ingress", "kuadrant-system", False
    )

    assert ok is True
    assert "2/2 AuthConfigs" in reason
    assert calls["patches"] == []


def test_enforce_once_no_authconfigs_yet(monkeypatch) -> None:
    ensure_main, _ = _patch_ensure_module(monkeypatch, policy_metrics=False, authconfig_metrics=())

    ok, reason = ensure_main.enforce_once(
        "maas-default-gateway", "openshift-ingress", "kuadrant-system", False
    )

    assert ok is False
    assert "No AuthConfigs" in reason


def test_enforce_once_no_gateway_authpolicy(monkeypatch) -> None:
    from projects.ag_praxis.toolbox.ensure_identity_metrics import main as ensure_main

    monkeypatch.setattr(ensure_main, "find_gateway_authpolicy", lambda *a: None)

    ok, reason = ensure_main.enforce_once(
        "maas-default-gateway", "openshift-ingress", "kuadrant-system", False
    )

    assert ok is False
    assert "No AuthPolicy owned by Gateway/maas-default-gateway" in reason


def test_reensure_identity_metrics_skipped_when_unset(monkeypatch) -> None:
    from projects.ag_praxis.orchestration import test_phase
    from projects.ag_praxis.toolbox.ensure_identity_metrics import main as ensure_main
    from projects.core.library import config

    monkeypatch.setattr(
        config,
        "project",
        SimpleNamespace(
            get_config=lambda key, default=None: (
                {"identity_metrics": None} if key == "platform.praxis" else default
            )
        ),
    )
    monkeypatch.setattr(ensure_main, "run", lambda **kwargs: pytest.fail("must not run"))

    test_phase._reensure_identity_metrics({"gateway": {"name": "gw", "namespace": "ns"}})


def test_capture_gateway_authpolicy_writes_yaml_and_reports_values(tmp_path, monkeypatch) -> None:
    from projects.ag_praxis.toolbox.ensure_identity_metrics import main as ensure_main

    policy = {"metadata": {"name": "maas-gateway-auth"}, "spec": _identity_filter(False)}

    monkeypatch.setattr(ensure_main, "find_gateway_authpolicy", lambda *a: "maas-gateway-auth")
    monkeypatch.setattr(ensure_main, "oc_get_json", lambda *a, **k: policy)

    message = ensure_main.capture_gateway_authpolicy(
        "maas-default-gateway", "openshift-ingress", tmp_path
    )

    dest = tmp_path / "artifacts" / "gateway_authpolicy.yaml"
    assert dest.exists()
    assert "maas-gateway-auth" in dest.read_text()
    assert (
        "identity metrics: {'/spec/defaults/rules/response/success/filters/identity/metrics': False}"
        in message
    )


def test_capture_gateway_authpolicy_no_policy(tmp_path, monkeypatch) -> None:
    from projects.ag_praxis.toolbox.ensure_identity_metrics import main as ensure_main

    monkeypatch.setattr(ensure_main, "find_gateway_authpolicy", lambda *a: None)

    message = ensure_main.capture_gateway_authpolicy(
        "maas-default-gateway", "openshift-ingress", tmp_path
    )

    assert "No AuthPolicy owned by Gateway/maas-default-gateway" in message
    assert not (tmp_path / "artifacts").exists()

    from projects.ag_praxis.orchestration import test_phase
    from projects.ag_praxis.toolbox.ensure_identity_metrics import main as ensure_main
    from projects.core.library import config

    monkeypatch.setattr(
        config,
        "project",
        SimpleNamespace(
            get_config=lambda key, default=None: (
                {"identity_metrics": False} if key == "platform.praxis" else default
            )
        ),
    )
    captured = {}
    monkeypatch.setattr(ensure_main, "run", lambda **kwargs: captured.update(kwargs))

    test_phase._reensure_identity_metrics({"gateway": {"name": "gw", "namespace": "ns"}})

    assert captured == {
        "gateway_name": "gw",
        "ingress_namespace": "ns",
        "desired": False,
    }
