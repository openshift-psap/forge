"""Tests for the self-healing auth caching enforcement (ensure_auth_caching)."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest


def _metadata_rules(ttls: dict[str, int]) -> dict:
    """Minimal AuthPolicy/AuthConfig spec fragment with cached metadata rules."""
    return {
        "defaults": {
            "rules": {
                "metadata": {
                    name: {"cache": {"ttl": ttl, "key": {"selector": "x"}}, "http": {}}
                    for name, ttl in ttls.items()
                },
                "authorization": {"auth-valid": {"opa": {}}},
            }
        }
    }


def _authorino_cr(cache_size=None, replicas=None) -> dict:
    spec = {"listener": {}}
    if cache_size is not None:
        spec["evaluatorCacheSize"] = cache_size
    if replicas is not None:
        spec["replicas"] = replicas
    return {"metadata": {"name": "authorino", "namespace": "kuadrant-system"}, "spec": spec}


def _authorino_deployment(cache_arg=None, ready=1, replicas=1) -> dict:
    args = [] if cache_arg is None else [f"--evaluator-cache-size={cache_arg}"]
    return {
        "spec": {
            "replicas": replicas,
            "template": {"spec": {"containers": [{"name": "authorino", "args": args}]}},
        },
        "status": {"readyReplicas": ready},
    }


def _patch_ensure_module(
    monkeypatch,
    *,
    policy_ttls: dict[str, int] | None = None,
    authconfig_ttls: list[dict[str, int]] | None = None,
    authorino_cr: dict | None = None,
    authorino_deployment: dict | None = None,
):
    """Wire enforce_once to a fake cluster and return the recorded oc calls."""
    from projects.ag_praxis.toolbox.ensure_auth_caching import main as ensure_main

    calls = {"patches": []}
    policy_spec = None if policy_ttls is None else _metadata_rules(policy_ttls)
    authconfigs = [{"spec": _metadata_rules(ttls)} for ttls in (authconfig_ttls or [])]

    def fake_oc_get_json(kind, *, name=None, namespace=None, **kwargs):
        if kind == "authpolicy":
            assert name == "maas-gateway-auth"
            return {"spec": policy_spec}
        if kind == "deployment":
            return authorino_deployment
        raise AssertionError(f"unexpected oc_get_json: {kind} {name}")

    def fake_oc(*args, **kwargs):
        if args[0] == "patch":
            calls["patches"].append(json.loads(args[-1]))
            return SimpleNamespace(stdout="")
        if args[0] == "get" and args[1] == "authconfig":
            assert args[args.index("-n") + 1] == "kuadrant-system"
            return SimpleNamespace(stdout=json.dumps({"items": authconfigs}))
        if args[0] == "get" and args[1] == "authorino":
            assert args[args.index("-n") + 1] == "kuadrant-system"
            items = [] if authorino_cr is None else [authorino_cr]
            return SimpleNamespace(stdout=json.dumps({"items": items}))
        raise AssertionError(f"unexpected oc call: {args}")

    monkeypatch.setattr(ensure_main, "find_gateway_authpolicy", lambda *a: "maas-gateway-auth")
    monkeypatch.setattr(ensure_main, "oc_get_json", fake_oc_get_json)
    monkeypatch.setattr(ensure_main, "oc", fake_oc)
    return ensure_main, calls


def test_cache_ttl_entries_walks_the_whole_spec() -> None:
    from projects.ag_praxis.toolbox.ensure_auth_caching.main import cache_ttl_entries

    entries = cache_ttl_entries(
        _metadata_rules({"apiKeyValidation": 60, "subscription-info": 3600})
    )

    assert sorted(entries) == [
        ("/spec/defaults/rules/metadata/apiKeyValidation/cache/ttl", 60),
        ("/spec/defaults/rules/metadata/subscription-info/cache/ttl", 3600),
    ]


def test_cache_ttl_entries_ignores_cache_without_ttl() -> None:
    from projects.ag_praxis.toolbox.ensure_auth_caching.main import cache_ttl_entries

    spec = {"rules": {"authorization": {"auth-valid": {"cache": {"key": {"selector": "x"}}}}}}

    assert cache_ttl_entries(spec) == []


def test_enforce_once_repatches_reverted_policy(monkeypatch) -> None:
    ensure_main, calls = _patch_ensure_module(
        monkeypatch, policy_ttls={"apiKeyValidation": 60, "subscription-info": 60}
    )

    ok, reason = ensure_main.enforce_once(
        "maas-default-gateway", "openshift-ingress", "kuadrant-system", 3600, None
    )

    assert ok is False
    assert "re-applied the patch" in reason
    assert calls["patches"] == [
        [
            {
                "op": "replace",
                "path": "/spec/defaults/rules/metadata/apiKeyValidation/cache/ttl",
                "value": 3600,
            },
            {
                "op": "replace",
                "path": "/spec/defaults/rules/metadata/subscription-info/cache/ttl",
                "value": 3600,
            },
        ]
    ]


def test_enforce_once_waits_for_authconfig_propagation(monkeypatch) -> None:
    ensure_main, calls = _patch_ensure_module(
        monkeypatch,
        policy_ttls={"apiKeyValidation": 3600},
        authconfig_ttls=[{"apiKeyValidation": 3600}, {"apiKeyValidation": 60}],
    )

    ok, reason = ensure_main.enforce_once(
        "maas-default-gateway", "openshift-ingress", "kuadrant-system", 3600, None
    )

    assert ok is False
    assert "1/2 cache stanzas" in reason
    assert calls["patches"] == []


def test_enforce_once_succeeds_when_ttl_holds_on_both_layers(monkeypatch) -> None:
    ensure_main, calls = _patch_ensure_module(
        monkeypatch,
        policy_ttls={"apiKeyValidation": 3600, "subscription-info": 3600},
        authconfig_ttls=[
            {"apiKeyValidation": 3600, "subscription-info": 3600},
            {"apiKeyValidation": 3600, "subscription-info": 3600},
        ],
    )

    ok, reason = ensure_main.enforce_once(
        "maas-default-gateway", "openshift-ingress", "kuadrant-system", 3600, None
    )

    assert ok is True
    assert "4/4 AuthConfig stanzas" in reason
    assert calls["patches"] == []


def test_enforce_once_fails_when_policy_has_no_cache_stanza(monkeypatch) -> None:
    ensure_main, _ = _patch_ensure_module(monkeypatch, policy_ttls={"apiKeyValidation": 60})
    # a policy with no cache stanza at all
    monkeypatch.setattr(
        ensure_main,
        "oc_get_json",
        lambda *a, **k: {
            "spec": {"defaults": {"rules": {"metadata": {"apiKeyValidation": {"http": {}}}}}}
        },
    )

    ok, reason = ensure_main.enforce_once(
        "maas-default-gateway", "openshift-ingress", "kuadrant-system", 3600, None
    )

    assert ok is False
    assert "no cache stanza" in reason


def test_enforce_once_patches_evaluator_cache_size(monkeypatch) -> None:
    ensure_main, calls = _patch_ensure_module(
        monkeypatch, authorino_cr=_authorino_cr(), authorino_deployment=_authorino_deployment(1)
    )

    ok, reason = ensure_main.enforce_once(
        "maas-default-gateway", "openshift-ingress", "kuadrant-system", None, 3
    )

    assert ok is False
    assert "authorino-operator roll" in reason
    assert calls["patches"] == [{"spec": {"evaluatorCacheSize": 3}}]


def test_enforce_once_waits_for_operator_roll(monkeypatch) -> None:
    ensure_main, calls = _patch_ensure_module(
        monkeypatch,
        authorino_cr=_authorino_cr(3),
        authorino_deployment=_authorino_deployment(None),
    )

    ok, reason = ensure_main.enforce_once(
        "maas-default-gateway", "openshift-ingress", "kuadrant-system", None, 3
    )

    assert ok is False
    assert "has not rolled" in reason
    assert calls["patches"] == []


def test_enforce_once_waits_for_deployment_readiness(monkeypatch) -> None:
    ensure_main, _ = _patch_ensure_module(
        monkeypatch,
        authorino_cr=_authorino_cr(3),
        authorino_deployment=_authorino_deployment(3, ready=0, replicas=2),
    )

    ok, reason = ensure_main.enforce_once(
        "maas-default-gateway", "openshift-ingress", "kuadrant-system", None, 3
    )

    assert ok is False
    assert "not ready" in reason


def test_enforce_once_succeeds_when_cache_size_in_effect(monkeypatch) -> None:
    ensure_main, calls = _patch_ensure_module(
        monkeypatch,
        authorino_cr=_authorino_cr(3),
        authorino_deployment=_authorino_deployment(3),
    )

    ok, reason = ensure_main.enforce_once(
        "maas-default-gateway", "openshift-ingress", "kuadrant-system", None, 3
    )

    assert ok is True
    assert "evaluatorCacheSize 3" in reason
    assert calls["patches"] == []


def test_enforce_once_patches_cache_size_and_replicas_in_one_roll(monkeypatch) -> None:
    ensure_main, calls = _patch_ensure_module(
        monkeypatch, authorino_cr=_authorino_cr(), authorino_deployment=_authorino_deployment(1)
    )

    ok, reason = ensure_main.enforce_once(
        "maas-default-gateway", "openshift-ingress", "kuadrant-system", None, 3, 2
    )

    assert ok is False
    assert "authorino-operator roll" in reason
    # one patch, so one authorino roll -- not one per field
    assert calls["patches"] == [{"spec": {"evaluatorCacheSize": 3, "replicas": 2}}]


def test_enforce_once_patches_only_the_outdated_field(monkeypatch) -> None:
    ensure_main, calls = _patch_ensure_module(
        monkeypatch,
        authorino_cr=_authorino_cr(3, replicas=1),
        authorino_deployment=_authorino_deployment(3, replicas=1),
    )

    ok, reason = ensure_main.enforce_once(
        "maas-default-gateway", "openshift-ingress", "kuadrant-system", None, 3, 2
    )

    assert ok is False
    assert calls["patches"] == [{"spec": {"replicas": 2}}]
    assert "replicas 1 -> 2" in reason


def test_enforce_once_waits_for_the_replica_roll(monkeypatch) -> None:
    ensure_main, calls = _patch_ensure_module(
        monkeypatch,
        authorino_cr=_authorino_cr(replicas=2),
        # the CR carries replicas 2, the operator has not rendered it yet
        authorino_deployment=_authorino_deployment(None, replicas=1),
    )

    ok, reason = ensure_main.enforce_once(
        "maas-default-gateway", "openshift-ingress", "kuadrant-system", None, None, 2
    )

    assert ok is False
    assert "spec.replicas 1, expected 2" in reason
    assert calls["patches"] == []


def test_enforce_once_waits_for_the_second_replica_to_be_ready(monkeypatch) -> None:
    ensure_main, _ = _patch_ensure_module(
        monkeypatch,
        authorino_cr=_authorino_cr(replicas=2),
        authorino_deployment=_authorino_deployment(None, ready=1, replicas=2),
    )

    ok, reason = ensure_main.enforce_once(
        "maas-default-gateway", "openshift-ingress", "kuadrant-system", None, None, 2
    )

    assert ok is False
    assert "not ready yet (1/2 replicas)" in reason


def test_enforce_once_succeeds_when_cache_size_and_replicas_in_effect(monkeypatch) -> None:
    ensure_main, calls = _patch_ensure_module(
        monkeypatch,
        authorino_cr=_authorino_cr(3, replicas=2),
        authorino_deployment=_authorino_deployment(3, ready=2, replicas=2),
    )

    ok, reason = ensure_main.enforce_once(
        "maas-default-gateway", "openshift-ingress", "kuadrant-system", None, 3, 2
    )

    assert ok is True
    assert "evaluatorCacheSize 3, replicas 2 in effect" in reason
    assert calls["patches"] == []


def test_run_rejects_a_non_positive_replica_count() -> None:
    from projects.ag_praxis.toolbox.ensure_auth_caching.main import run

    with pytest.raises(ValueError, match="Invalid authorino_replicas"):
        run(gateway_name="maas-default-gateway", authorino_replicas=0)


def test_enforce_once_no_authorino_cr(monkeypatch) -> None:
    ensure_main, _ = _patch_ensure_module(monkeypatch, authorino_cr=None)

    ok, reason = ensure_main.enforce_once(
        "maas-default-gateway", "openshift-ingress", "kuadrant-system", None, 3
    )

    assert ok is False
    assert "No Authorino CR" in reason


def test_enforce_once_nothing_configured(monkeypatch) -> None:
    ensure_main, _ = _patch_ensure_module(monkeypatch)

    ok, reason = ensure_main.enforce_once(
        "maas-default-gateway", "openshift-ingress", "kuadrant-system", None, None
    )

    assert ok is True
    assert "Nothing to enforce" in reason


def test_reensure_auth_caching_skipped_when_unset(monkeypatch) -> None:
    from projects.ag_praxis.orchestration import test_phase
    from projects.ag_praxis.toolbox.ensure_auth_caching import main as ensure_main
    from projects.core.library import config

    monkeypatch.setattr(
        config,
        "project",
        SimpleNamespace(
            get_config=lambda key, default=None: (
                {
                    "auth_cache_ttl": None,
                    "auth_evaluator_cache_size": None,
                    "auth_replicas": None,
                }
                if key == "platform.praxis"
                else default
            )
        ),
    )
    monkeypatch.setattr(ensure_main, "run", lambda **kwargs: pytest.fail("must not run"))

    test_phase._reensure_auth_caching({"gateway": {"name": "gw", "namespace": "ns"}})


def test_reensure_auth_caching_runs_with_configured_values(monkeypatch) -> None:
    from projects.ag_praxis.orchestration import test_phase
    from projects.ag_praxis.toolbox.ensure_auth_caching import main as ensure_main
    from projects.core.library import config

    monkeypatch.setattr(
        config,
        "project",
        SimpleNamespace(
            get_config=lambda key, default=None: (
                {
                    "auth_cache_ttl": 3600,
                    "auth_evaluator_cache_size": 3,
                    "auth_replicas": 2,
                }
                if key == "platform.praxis"
                else default
            )
        ),
    )
    captured = {}
    monkeypatch.setattr(ensure_main, "run", lambda **kwargs: captured.update(kwargs))

    test_phase._reensure_auth_caching({"gateway": {"name": "gw", "namespace": "ns"}})

    assert captured == {
        "gateway_name": "gw",
        "ingress_namespace": "ns",
        "auth_cache_ttl": 3600,
        "evaluator_cache_size": 3,
        "authorino_replicas": 2,
    }
