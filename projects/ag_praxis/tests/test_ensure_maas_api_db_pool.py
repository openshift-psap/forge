"""Tests for the maas-api DB pool reconciliation (ensure_maas_api_db_pool)."""

from __future__ import annotations

import json
from types import SimpleNamespace


def _deployment(env=None):
    return {
        "metadata": {"name": "maas-api"},
        "spec": {
            "selector": {"matchLabels": {"app": "maas-api"}},
            "template": {"spec": {"containers": [{"name": "api", "env": env or []}]}},
        },
    }


def _pod(env, name="maas-api-1", phase="Running"):
    return {
        "metadata": {"name": name},
        "spec": {"containers": [{"name": "api", "env": env}]},
        "status": {"phase": phase},
    }


def _patch_toolbox(monkeypatch, *, deployment, pods=None):
    from projects.ag_praxis.toolbox.ensure_maas_api_db_pool import main as pool_main

    calls = {"oc": []}

    def fake_oc_get_json(kind, *, name=None, namespace=None, selector=None, **kwargs):
        if kind == "deployment":
            return deployment
        if kind == "pod":
            return {"items": pods or []}
        raise AssertionError(f"unexpected oc_get_json: {kind} {name}")

    def fake_oc(*args, **kwargs):
        calls["oc"].append(args)
        if args[0] == "rollout":
            return SimpleNamespace(stdout="", stderr="", returncode=kwargs.get("check_rc", 0))
        return SimpleNamespace(stdout="", stderr="", returncode=0)

    monkeypatch.setattr(pool_main, "oc_get_json", fake_oc_get_json)
    monkeypatch.setattr(pool_main, "oc", fake_oc)
    return calls


# ── build_db_pool_patch ────────────────────────────────────────────────────


def test_patch_adds_missing_env_vars():
    from projects.ag_praxis.toolbox.ensure_maas_api_db_pool.main import build_db_pool_patch

    ops, changes = build_db_pool_patch(
        [{"name": "NAMESPACE", "value": "ns"}],
        {"DB_MAX_OPEN_CONNS": 100, "DB_MAX_IDLE_CONNS": 25},
    )

    assert len(ops) == 2
    assert all(op["op"] == "add" for op in ops)
    assert {op["value"]["name"]: op["value"]["value"] for op in ops} == {
        "DB_MAX_OPEN_CONNS": "100",
        "DB_MAX_IDLE_CONNS": "25",
    }
    assert len(changes) == 2


def test_patch_replaces_mismatched_values():
    from projects.ag_praxis.toolbox.ensure_maas_api_db_pool.main import build_db_pool_patch

    ops, changes = build_db_pool_patch(
        [{"name": "DB_MAX_OPEN_CONNS", "value": "25"}],
        {"DB_MAX_OPEN_CONNS": 100, "DB_MAX_IDLE_CONNS": None},
    )

    # replace the stale value, and the absent var with None desired is a no-op
    assert ops == [
        {
            "op": "replace",
            "path": "/spec/template/spec/containers/0/env/0/value",
            "value": "100",
        }
    ]
    assert changes == ["set DB_MAX_OPEN_CONNS=100 (was 25)"]


def test_patch_noop_when_values_match():
    from projects.ag_praxis.toolbox.ensure_maas_api_db_pool.main import build_db_pool_patch

    ops, changes = build_db_pool_patch(
        [
            {"name": "DB_MAX_OPEN_CONNS", "value": "100"},
            {"name": "DB_MAX_IDLE_CONNS", "value": "25"},
        ],
        {"DB_MAX_OPEN_CONNS": 100, "DB_MAX_IDLE_CONNS": 25},
    )

    assert ops == []
    assert changes == []


def test_patch_removes_in_descending_index_order():
    from projects.ag_praxis.toolbox.ensure_maas_api_db_pool.main import build_db_pool_patch

    ops, _ = build_db_pool_patch(
        [
            {"name": "DB_MAX_OPEN_CONNS", "value": "100"},
            {"name": "OTHER", "value": "x"},
            {"name": "DB_MAX_IDLE_CONNS", "value": "25"},
        ],
        {"DB_MAX_OPEN_CONNS": None, "DB_MAX_IDLE_CONNS": None},
    )

    # removing index 0 first would shift index 2; descending order keeps both valid
    assert [op["path"] for op in ops] == [
        "/spec/template/spec/containers/0/env/2",
        "/spec/template/spec/containers/0/env/0",
    ]


# ── reconcile task ─────────────────────────────────────────────────────────


def test_reconcile_noop_does_not_patch_nor_roll(monkeypatch):
    calls = _patch_toolbox(
        monkeypatch,
        deployment=_deployment(
            [
                {"name": "DB_MAX_OPEN_CONNS", "value": "100"},
                {"name": "DB_MAX_IDLE_CONNS", "value": "25"},
            ]
        ),
    )

    from projects.ag_praxis.toolbox.ensure_maas_api_db_pool import main as pool_main

    args = SimpleNamespace(infra_namespace="ns", max_open_conns=100, max_idle_conns=25)
    ctx = SimpleNamespace()

    result = pool_main.reconcile_db_pool_env.__wrapped__(args, ctx)

    assert "already as configured" in result
    assert ctx.db_pool_patched is False
    assert not [c for c in calls["oc"] if c[0] == "patch"]

    rollout = pool_main.wait_maas_api_rollout.__wrapped__(args, ctx)
    assert "Skipped" in rollout
    assert not [c for c in calls["oc"] if c[0] == "rollout"]


def test_reconcile_patches_and_waits_for_rollout(monkeypatch):
    calls = _patch_toolbox(monkeypatch, deployment=_deployment())

    from projects.ag_praxis.toolbox.ensure_maas_api_db_pool import main as pool_main

    args = SimpleNamespace(infra_namespace="ns", max_open_conns=100, max_idle_conns=25)
    ctx = SimpleNamespace()

    pool_main.reconcile_db_pool_env.__wrapped__(args, ctx)

    assert ctx.db_pool_patched is True
    patch = next(c for c in calls["oc"] if c[0] == "patch")
    ops = json.loads(patch[-1])
    assert len(ops) == 2

    rollout = pool_main.wait_maas_api_rollout.__wrapped__(args, ctx)
    assert rollout == "maas-api rollout complete"
    assert any(c[0] == "rollout" for c in calls["oc"])


def test_rollout_retry_while_in_progress(monkeypatch):
    _patch_toolbox(monkeypatch, deployment=_deployment())

    from projects.ag_praxis.toolbox.ensure_maas_api_db_pool import main as pool_main

    ctx = SimpleNamespace(db_pool_patched=True)
    args = SimpleNamespace(infra_namespace="ns", max_open_conns=100, max_idle_conns=25)

    monkeypatch.setattr(
        pool_main,
        "oc",
        lambda *a, **k: SimpleNamespace(stdout="", stderr="waiting", returncode=1),
    )
    result = pool_main.wait_maas_api_rollout.__wrapped__(args, ctx)

    assert result[0] is False
    assert "waiting" in result[1]


# ── verify task ────────────────────────────────────────────────────────────


def test_verify_passes_on_running_pod_with_matching_env(monkeypatch):
    _patch_toolbox(
        monkeypatch,
        deployment=_deployment(),
        pods=[
            _pod(
                [
                    {"name": "DB_MAX_OPEN_CONNS", "value": "100"},
                    {"name": "DB_MAX_IDLE_CONNS", "value": "25"},
                ]
            )
        ],
    )

    from projects.ag_praxis.toolbox.ensure_maas_api_db_pool import main as pool_main

    args = SimpleNamespace(infra_namespace="ns", max_open_conns=100, max_idle_conns=25)
    result = pool_main.verify_db_pool.__wrapped__(args, SimpleNamespace())

    assert "in effect" in result


def test_verify_flags_mismatched_env(monkeypatch):
    _patch_toolbox(
        monkeypatch,
        deployment=_deployment(),
        pods=[_pod([{"name": "DB_MAX_OPEN_CONNS", "value": "25"}])],
    )

    from projects.ag_praxis.toolbox.ensure_maas_api_db_pool import main as pool_main

    args = SimpleNamespace(infra_namespace="ns", max_open_conns=100, max_idle_conns=25)
    result = pool_main.verify_db_pool.__wrapped__(args, SimpleNamespace())

    assert result[0] is False
    assert "DB_MAX_IDLE_CONNS" in result[1]


def test_verify_expects_absence_when_unset(monkeypatch):
    """None restores the platform baseline: a leftover env entry must fail."""
    _patch_toolbox(
        monkeypatch,
        deployment=_deployment(),
        pods=[_pod([{"name": "DB_MAX_OPEN_CONNS", "value": "100"}])],
    )

    from projects.ag_praxis.toolbox.ensure_maas_api_db_pool import main as pool_main

    args = SimpleNamespace(infra_namespace="ns", max_open_conns=None, max_idle_conns=None)
    result = pool_main.verify_db_pool.__wrapped__(args, SimpleNamespace())

    assert result[0] is False


# ── orchestration reensure ─────────────────────────────────────────────────


def test_reensure_db_pool_passes_configured_values(monkeypatch):
    from projects.ag_praxis.orchestration import test_phase
    from projects.ag_praxis.toolbox.ensure_maas_api_db_pool import main as pool_main

    captured = {}
    monkeypatch.setattr(pool_main, "run", lambda **kwargs: captured.update(kwargs))

    test_phase._reensure_maas_api_db_pool(
        {
            "infra_namespace": "redhat-ai-gateway-infra",
            "api_db_max_open_conns": 100,
            "api_db_max_idle_conns": 25,
        }
    )

    assert captured == {
        "infra_namespace": "redhat-ai-gateway-infra",
        "max_open_conns": 100,
        "max_idle_conns": 25,
    }


def test_reensure_db_pool_restores_baseline_on_nulls(monkeypatch):
    """Unlike the other reensures, nulls still run: leftovers are removed."""
    from projects.ag_praxis.orchestration import test_phase
    from projects.ag_praxis.toolbox.ensure_maas_api_db_pool import main as pool_main

    captured = {}
    monkeypatch.setattr(pool_main, "run", lambda **kwargs: captured.update(kwargs))

    test_phase._reensure_maas_api_db_pool(
        {"infra_namespace": "redhat-ai-gateway-infra", "api_db_max_open_conns": None}
    )

    assert captured == {
        "infra_namespace": "redhat-ai-gateway-infra",
        "max_open_conns": None,
        "max_idle_conns": None,
    }
