"""Tests for the default-configuration convergence (ensure_maas_default)."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest


def _args():
    return SimpleNamespace(
        tenant_namespace="models-as-a-service",
        tenant_name="default-tenant",
        ingress_namespace="openshift-ingress",
        kuadrant_namespace="kuadrant-system",
        gateway_name="maas-default-gateway",
        authorino_replicas=1,
    )


def _tenant(annotations=None, spec=None):
    return {
        "metadata": {"name": "default-tenant", "annotations": annotations or {}},
        "spec": spec or {},
    }


def _subscription(env=None):
    return {
        "metadata": {"name": "kuadrant-operator", "namespace": "kuadrant-system"},
        "spec": {"config": {"env": env or []}},
    }


def _patch_module(monkeypatch, *, tenant, subscription=None, authorino_cr=None):
    """Wire the toolbox to a fake cluster; return the recorded oc mutations."""
    from projects.ag_praxis.toolbox.ensure_maas_default import main as ensure_main

    calls = {"oc": []}

    def fake_oc_get_json(kind, *, name=None, namespace=None, **kwargs):
        if kind == "maastenantconfig":
            return tenant
        raise AssertionError(f"unexpected oc_get_json: {kind} {name}")

    def fake_oc(*args, **kwargs):
        calls["oc"].append(args)
        return SimpleNamespace(stdout="", returncode=0)

    monkeypatch.setattr(ensure_main, "oc_get_json", fake_oc_get_json)
    monkeypatch.setattr(ensure_main, "oc", fake_oc)
    monkeypatch.setattr(
        ensure_main, "find_kuadrant_operator", lambda namespace: {"metadata": {"name": "k"}}
    )
    monkeypatch.setattr(
        ensure_main,
        "find_operator_subscription",
        lambda deployment: subscription or _subscription(),
    )
    monkeypatch.setattr(ensure_main, "find_authorino_cr", lambda namespace: authorino_cr)
    return calls


def test_reset_tenant_knobs_clean_is_noop(monkeypatch):
    calls = _patch_module(monkeypatch, tenant=_tenant())

    from projects.ag_praxis.toolbox.ensure_maas_default import main as ensure_main

    result = ensure_main.reset_tenant_knobs.__wrapped__(_args(), None)
    assert "already in its default configuration" in result
    assert calls["oc"] == []


def test_reset_tenant_knobs_removes_leftovers(monkeypatch):
    calls = _patch_module(
        monkeypatch,
        tenant=_tenant(
            annotations={
                "maas.opendatahub.io/payload-processing-type": "ipp",
                "maas.opendatahub.io/experimental-extproc-max-requests": "256",
            },
            spec={"payloadProcessing": {"replicas": 1}, "payloadPreProcessing": {"replicas": 1}},
        ),
    )

    from projects.ag_praxis.toolbox.ensure_maas_default import main as ensure_main

    result = ensure_main.reset_tenant_knobs.__wrapped__(_args(), None)

    annotate_removals = [c for c in calls["oc"] if c[0] == "annotate"]
    assert len(annotate_removals) == 2
    assert all(c[-1].endswith("-") for c in annotate_removals)

    patches = [c for c in calls["oc"] if c[0] == "patch"]
    assert len(patches) == 1
    assert json.loads(patches[0][-1]) == {
        "spec": {"payloadProcessing": None, "payloadPreProcessing": None}
    }
    assert "payload-processing-type" in result
    assert "spec.payloadProcessing" in result


def test_reset_auth_timeout_delegates_removal(monkeypatch):
    from projects.ag_praxis.toolbox.ensure_maas_default import main as ensure_main

    applied = {}

    def fake_apply_auth_timeout(desired, **kwargs):
        applied["desired"] = desired
        applied.update(kwargs)
        return "removed"

    monkeypatch.setattr(ensure_main, "apply_auth_timeout", fake_apply_auth_timeout)

    result = ensure_main.reset_auth_timeout.__wrapped__(_args(), None)

    assert applied["desired"] is None
    assert applied["kuadrant_namespace"] == "kuadrant-system"
    assert applied["gateway_name"] == "maas-default-gateway"
    assert result == "removed"


def test_wait_payload_deployments_settled(monkeypatch):
    from projects.ag_praxis.toolbox.ensure_maas_default import main as ensure_main

    def deploy(ready, desired=1, generation=1, observed=1):
        return {
            "metadata": {"generation": generation},
            "spec": {"replicas": desired},
            "status": {"readyReplicas": ready, "observedGeneration": observed},
        }

    monkeypatch.setattr(
        ensure_main,
        "oc_get_json",
        lambda kind, *, name, namespace, **kwargs: deploy(1),
    )
    assert ensure_main.wait_payload_deployments_settled.__wrapped__(_args(), None) == (
        "Payload deployments settled"
    )

    monkeypatch.setattr(
        ensure_main,
        "oc_get_json",
        lambda kind, *, name, namespace, **kwargs: deploy(0),
    )
    result = ensure_main.wait_payload_deployments_settled.__wrapped__(_args(), None)
    assert result[0] is False
    assert "not ready" in result[1]

    monkeypatch.setattr(
        ensure_main,
        "oc_get_json",
        lambda kind, *, name, namespace, **kwargs: deploy(1, generation=2, observed=1),
    )
    result = ensure_main.wait_payload_deployments_settled.__wrapped__(_args(), None)
    assert result[0] is False
    assert "not settled" in result[1]


def test_wait_payload_deployments_missing_is_fine(monkeypatch):
    from projects.ag_praxis.toolbox.ensure_maas_default import main as ensure_main

    monkeypatch.setattr(
        ensure_main,
        "oc_get_json",
        lambda kind, *, name, namespace, **kwargs: None,
    )
    assert ensure_main.wait_payload_deployments_settled.__wrapped__(_args(), None) == (
        "Payload deployments settled"
    )


def test_verify_default_state_clean_passes(monkeypatch):
    _patch_module(monkeypatch, tenant=_tenant(), subscription=_subscription())

    from projects.ag_praxis.toolbox.ensure_maas_default import main as ensure_main

    result = ensure_main.verify_default_state.__wrapped__(_args(), None)
    assert "default configuration" in result


def test_verify_default_state_leftover_fails(monkeypatch):
    _patch_module(
        monkeypatch,
        tenant=_tenant(annotations={"maas.opendatahub.io/payload-processing-type": "ipp"}),
        subscription=_subscription(),
    )

    from projects.ag_praxis.toolbox.ensure_maas_default import main as ensure_main

    with pytest.raises(RuntimeError, match="still carries active knobs"):
        ensure_main.verify_default_state.__wrapped__(_args(), None)


def test_verify_default_state_auth_timeout_fails(monkeypatch):
    _patch_module(
        monkeypatch,
        tenant=_tenant(),
        subscription=_subscription(env=[{"name": "AUTH_SERVICE_TIMEOUT", "value": "5s"}]),
    )

    from projects.ag_praxis.toolbox.ensure_maas_default import main as ensure_main

    with pytest.raises(RuntimeError, match="AUTH_SERVICE_TIMEOUT"):
        ensure_main.verify_default_state.__wrapped__(_args(), None)


def _authorino_cr(replicas=None):
    spec = {} if replicas is None else {"replicas": replicas}
    return {"metadata": {"name": "authorino"}, "spec": spec}


def test_verify_default_state_authorino_still_scaled_up_fails(monkeypatch):
    _patch_module(
        monkeypatch,
        tenant=_tenant(),
        subscription=_subscription(),
        authorino_cr=_authorino_cr(replicas=2),
    )

    from projects.ag_praxis.toolbox.ensure_maas_default import main as ensure_main

    with pytest.raises(RuntimeError, match="still carries replicas=2"):
        ensure_main.verify_default_state.__wrapped__(_args(), None)


def test_verify_default_state_accepts_authorino_at_the_baseline(monkeypatch):
    _patch_module(
        monkeypatch,
        tenant=_tenant(),
        subscription=_subscription(),
        authorino_cr=_authorino_cr(replicas=1),
    )

    from projects.ag_praxis.toolbox.ensure_maas_default import main as ensure_main

    result = ensure_main.verify_default_state.__wrapped__(_args(), None)
    assert "authorino at 1 replica(s)" in result


def test_verify_default_state_ignores_an_authorino_cr_without_replicas(monkeypatch):
    # spec.replicas unset means the operator default: forge never set it
    _patch_module(
        monkeypatch, tenant=_tenant(), subscription=_subscription(), authorino_cr=_authorino_cr()
    )

    from projects.ag_praxis.toolbox.ensure_maas_default import main as ensure_main

    assert "default configuration" in ensure_main.verify_default_state.__wrapped__(_args(), None)


def test_reset_authorino_replicas_delegates_to_the_shared_enforcement(monkeypatch):
    from projects.ag_praxis.toolbox.ensure_maas_default import main as ensure_main

    captured = {}

    def fake_enforce_once(*args):
        captured["args"] = args
        return True, "replicas 1 in effect (CR and Deployment)"

    monkeypatch.setattr(ensure_main, "enforce_once", fake_enforce_once)

    result = ensure_main.reset_authorino_replicas.__wrapped__(_args(), None)

    assert result == "replicas 1 in effect (CR and Deployment)"
    # no TTL, no cache size: the baseline only reverts the replica count
    assert captured["args"] == (
        "maas-default-gateway",
        "openshift-ingress",
        "kuadrant-system",
        None,
        None,
        1,
    )


def test_reset_authorino_replicas_keeps_polling_until_scaled_down(monkeypatch):
    from projects.ag_praxis.toolbox.ensure_maas_default import main as ensure_main

    monkeypatch.setattr(
        ensure_main,
        "enforce_once",
        lambda *a: (False, "authorino Deployment not ready yet (2/1 replicas)"),
    )

    result = ensure_main.reset_authorino_replicas.__wrapped__(_args(), None)

    assert result[0] is False
    assert "not ready yet" in result[1]
