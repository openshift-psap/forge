"""Tests for the hard ExtProc budget path (values above the controller ceiling)."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
import yaml


def _cluster_patch(name, *, thresholds=True, h2_streams=1024):
    value = {
        "name": name,
        "circuit_breakers": {
            "thresholds": [
                {
                    "max_connections": 1024,
                    "max_pending_requests": 1024,
                    "max_requests": 1024,
                }
            ]
        }
        if thresholds
        else {},
        "typed_extension_protocol_options": {
            "envoy.extensions.upstreams.http.v3.HttpProtocolOptions": {
                "explicit_http_config": {
                    "http2_protocol_options": {"max_concurrent_streams": h2_streams}
                }
            }
        },
    }
    return {"applyTo": "CLUSTER", "patch": {"value": value}}


def _http_filter_patch():
    return {
        "applyTo": "HTTP_FILTER",
        "patch": {"value": {"name": "envoy.filters.http.ext_proc.ipp"}},
    }


def _envoyfilter(managed=True, config_patches=None):
    return {
        "metadata": {
            "name": "payload-processing",
            "labels": {"app.kubernetes.io/managed-by": "ai-gateway-controller"} if managed else {},
        },
        "spec": {"configPatches": config_patches or []},
    }


# ── build_extproc_envoyfilter_patch ────────────────────────────────────────


def test_envoyfilter_patch_replaces_all_fields_on_every_extproc_cluster():
    from projects.ag_praxis.toolbox.enable_maas_praxis.main import (
        build_extproc_envoyfilter_patch,
    )

    patches = [
        _http_filter_patch(),
        _cluster_patch("payload-pre-processing-extproc"),
        _cluster_patch("payload-processing-extproc"),
    ]

    ops, clusters = build_extproc_envoyfilter_patch(patches, 2048)

    assert clusters == [
        "payload-pre-processing-extproc",
        "payload-processing-extproc",
    ]
    assert len(ops) == 8  # 3 circuit-breaker fields + h2 streams, per cluster
    assert all(op["op"] == "replace" for op in ops)
    assert all(op["value"] == 2048 for op in ops)
    replaced = {op["path"] for op in ops}
    assert (
        "/spec/configPatches/1/patch/value/circuit_breakers/thresholds/0/max_requests" in replaced
    )
    assert (
        "/spec/configPatches/1/patch/value/circuit_breakers/thresholds/0/max_connections"
        in replaced
    )
    assert (
        "/spec/configPatches/1/patch/value/circuit_breakers/thresholds/0/max_pending_requests"
        in replaced
    )
    assert (
        "/spec/configPatches/2/patch/value/typed_extension_protocol_options/"
        "envoy.extensions.upstreams.http.v3.HttpProtocolOptions/explicit_http_config/"
        "http2_protocol_options/max_concurrent_streams" in replaced
    )


def test_envoyfilter_patch_adds_thresholds_when_missing():
    from projects.ag_praxis.toolbox.enable_maas_praxis.main import (
        build_extproc_envoyfilter_patch,
    )

    patches = [_cluster_patch("payload-processing-extproc", thresholds=False)]

    ops, clusters = build_extproc_envoyfilter_patch(patches, 4096)

    assert clusters == ["payload-processing-extproc"]
    add_ops = [op for op in ops if op["op"] == "add"]
    assert len(add_ops) == 1
    assert add_ops[0]["path"] == "/spec/configPatches/0/patch/value/circuit_breakers"
    assert add_ops[0]["value"]["thresholds"][0]["max_requests"] == 4096


def test_envoyfilter_patch_raises_without_extproc_clusters():
    from projects.ag_praxis.toolbox.enable_maas_praxis.main import (
        build_extproc_envoyfilter_patch,
    )

    with pytest.raises(ValueError, match="No ext_proc CLUSTER patches"):
        build_extproc_envoyfilter_patch([_http_filter_patch()], 2048)


# ── is_hard_extproc_budget ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("activate", "budget", "expected"),
    [
        (True, 2048, True),
        (True, 1024, False),
        (True, 256, False),
        (True, None, False),
        (False, 2048, False),
    ],
)
def test_is_hard_extproc_budget(activate, budget, expected):
    from projects.ag_praxis.toolbox.enable_maas_praxis.main import is_hard_extproc_budget

    args = SimpleNamespace(activate=activate, extproc_max_requests=budget)
    assert is_hard_extproc_budget(args) is expected


# ── set_extproc_max_requests: ceiling clamp on the annotation ──────────────


def _enable_args(**overrides):
    args = SimpleNamespace(
        activate=True,
        extproc_max_requests=1024,
        tenant_namespace="models-as-a-service",
        tenant_name="default-tenant",
    )
    for key, value in overrides.items():
        setattr(args, key, value)
    return args


def test_set_extproc_max_requests_annotates_value_within_range(monkeypatch):
    from projects.ag_praxis.toolbox.enable_maas_praxis import main as enable_main

    calls = []
    monkeypatch.setattr(
        enable_main,
        "oc",
        lambda *a, **k: calls.append(a) or SimpleNamespace(stdout=""),
    )

    result = enable_main.set_extproc_max_requests.__wrapped__(
        _enable_args(extproc_max_requests=512), None
    )

    assert "extproc-max-requests=512" in result
    annotate = next(c for c in calls if c[0] == "annotate")
    assert "maas.opendatahub.io/experimental-extproc-max-requests=512" in annotate


def test_set_extproc_max_requests_clamps_hard_budget_to_ceiling(monkeypatch):
    from projects.ag_praxis.toolbox.enable_maas_praxis import main as enable_main

    calls = []
    monkeypatch.setattr(
        enable_main,
        "oc",
        lambda *a, **k: calls.append(a) or SimpleNamespace(stdout=""),
    )

    result = enable_main.set_extproc_max_requests.__wrapped__(
        _enable_args(extproc_max_requests=2048), None
    )

    # the platform annotation carries the ceiling, never the hard value: an
    # operator restore mid-run must degrade to a known-good 1024, not the
    # silent default 8
    assert "extproc-max-requests=1024" in result
    annotate = next(c for c in calls if c[0] == "annotate")
    assert "maas.opendatahub.io/experimental-extproc-max-requests=1024" in annotate


# ── reconcile_extproc_operators ────────────────────────────────────────────

RHOAI_NS = "redhat-ods-operator"
CHAIN_NS = "redhat-ods-applications"
CHAIN = [
    (RHOAI_NS, "rhods-operator"),
    (CHAIN_NS, "ai-gateway-operator"),
    (CHAIN_NS, "ai-gateway-controller"),
]


def _deploy(name, replicas=1, ready=1):
    return {
        "metadata": {"name": name},
        "spec": {"replicas": replicas},
        "status": {"readyReplicas": ready},
    }


def _chain_deployments(overrides=None):
    deployments = {
        (RHOAI_NS, "rhods-operator"): _deploy("rhods-operator", replicas=3, ready=3),
        (CHAIN_NS, "ai-gateway-operator"): _deploy("ai-gateway-operator"),
        (CHAIN_NS, "ai-gateway-controller"): _deploy("ai-gateway-controller"),
    }
    deployments.update(overrides or {})
    return deployments


def _patch_enable_cluster(monkeypatch, deployments):
    from projects.ag_praxis.toolbox.enable_maas_praxis import main as enable_main

    calls = {"oc": []}

    def fake_oc_get_json(kind, *, name=None, namespace=None, **kwargs):
        assert kind == "deployment"
        return deployments.get((namespace, name))

    def fake_oc(*args, **kwargs):
        calls["oc"].append(args)
        return SimpleNamespace(stdout="")

    monkeypatch.setattr(enable_main, "oc_get_json", fake_oc_get_json)
    monkeypatch.setattr(enable_main, "oc", fake_oc)
    return calls


def test_reconcile_running_is_noop_when_chain_is_up(monkeypatch):
    """No snapshot: a healthy chain is left at its own replica counts."""
    calls = _patch_enable_cluster(monkeypatch, _chain_deployments())

    from projects.ag_praxis.toolbox.enable_maas_praxis.main import (
        reconcile_extproc_operators,
    )

    result = reconcile_extproc_operators(CHAIN, running=True)
    assert isinstance(result, str)
    assert calls["oc"] == []


def test_reconcile_running_requires_readiness_without_snapshot(monkeypatch):
    """Without a snapshot, a not-ready deployment is waited for, not scaled."""
    calls = _patch_enable_cluster(
        monkeypatch,
        _chain_deployments(
            {(CHAIN_NS, "ai-gateway-operator"): _deploy("ai-gateway-operator", replicas=0, ready=0)}
        ),
    )

    from projects.ag_praxis.toolbox.enable_maas_praxis.main import (
        reconcile_extproc_operators,
    )

    result = reconcile_extproc_operators(CHAIN, running=True)
    assert result[0] is False
    assert f"{CHAIN_NS}/ai-gateway-operator" in result[1]
    assert not [c for c in calls["oc"] if c[0] == "scale"]


def test_reconcile_running_scales_up_and_waits(monkeypatch):
    calls = _patch_enable_cluster(
        monkeypatch,
        _chain_deployments(
            {(CHAIN_NS, "ai-gateway-operator"): _deploy("ai-gateway-operator", replicas=0, ready=0)}
        ),
    )

    from projects.ag_praxis.toolbox.enable_maas_praxis.main import (
        reconcile_extproc_operators,
    )

    targets = {(CHAIN_NS, "ai-gateway-operator"): 1}
    result = reconcile_extproc_operators(CHAIN, running=True, target_replicas=targets)
    assert result[0] is False
    assert f"{CHAIN_NS}/ai-gateway-operator" in result[1]
    scale = next(c for c in calls["oc"] if c[0] == "scale")
    assert scale[1] == "deployment/ai-gateway-operator"
    assert scale[2] == "-n"
    assert scale[3] == CHAIN_NS
    assert "--replicas=1" in scale


def test_reconcile_restore_uses_snapshotted_replicas(monkeypatch):
    calls = _patch_enable_cluster(
        monkeypatch,
        _chain_deployments(
            {(RHOAI_NS, "rhods-operator"): _deploy("rhods-operator", replicas=0, ready=0)}
        ),
    )

    from projects.ag_praxis.toolbox.enable_maas_praxis.main import (
        reconcile_extproc_operators,
    )

    targets = {(RHOAI_NS, "rhods-operator"): 3}
    result = reconcile_extproc_operators(CHAIN, running=True, target_replicas=targets)
    assert result[0] is False  # rhods-operator still scaling up
    scale = next(c for c in calls["oc"] if c[0] == "scale" and c[1] == "deployment/rhods-operator")
    assert "--replicas=3" in scale


def test_reconcile_scaled_down_waits_for_pod_termination(monkeypatch):
    calls = _patch_enable_cluster(
        monkeypatch,
        _chain_deployments(
            {
                (CHAIN_NS, "ai-gateway-operator"): _deploy(
                    "ai-gateway-operator", replicas=0, ready=1
                ),
            },
        ),
    )

    from projects.ag_praxis.toolbox.enable_maas_praxis.main import (
        reconcile_extproc_operators,
    )

    result = reconcile_extproc_operators(CHAIN, running=False)
    assert result[0] is False
    # all three are pending: two to scale, one still terminating
    assert f"{RHOAI_NS}/rhods-operator" in result[1]
    assert f"{CHAIN_NS}/ai-gateway-controller" in result[1]
    scales = [c for c in calls["oc"] if c[0] == "scale"]
    assert len(scales) == 2  # the already-zero deployment is not re-scaled


def test_reconcile_raises_when_deployment_missing(monkeypatch):
    _patch_enable_cluster(
        monkeypatch,
        {
            (RHOAI_NS, "rhods-operator"): _deploy("rhods-operator", replicas=3, ready=3),
            (CHAIN_NS, "ai-gateway-operator"): _deploy("ai-gateway-operator"),
        },
    )

    from projects.ag_praxis.toolbox.enable_maas_praxis.main import (
        reconcile_extproc_operators,
    )

    with pytest.raises(RuntimeError, match="ai-gateway-controller.*not found"):
        reconcile_extproc_operators(CHAIN, running=True)


# ── capture: extract / verify the h2 stream cap ────────────────────────────


def _config_dump(max_requests=2048, max_concurrent_streams=2048):
    return {
        "configs": [
            {
                "cluster": {
                    "name": "payload-processing-extproc",
                    "circuit_breakers": {
                        "thresholds": [
                            {
                                "max_connections": max_requests,
                                "max_pending_requests": max_requests,
                                "max_requests": max_requests,
                            }
                        ]
                    },
                    "typed_extension_protocol_options": {
                        "envoy.extensions.upstreams.http.v3.HttpProtocolOptions": {
                            "explicit_http_config": {
                                "http2_protocol_options": {
                                    "max_concurrent_streams": max_concurrent_streams
                                }
                            }
                        }
                    },
                }
            }
        ]
    }


def test_extract_captures_stream_cap_separately_from_thresholds():
    from projects.ag_praxis.toolbox.capture_maas_praxis.main import (
        extract_extproc_cluster_limits,
    )

    limits = extract_extproc_cluster_limits(_config_dump(max_concurrent_streams=4096))

    data = limits["payload-processing-extproc"]
    assert data["threshold_entries"] == 1
    assert data["limits"] == [
        {
            "max_requests": 2048,
            "max_pending_requests": 2048,
            "max_connections": 2048,
        }
    ]
    assert data["max_concurrent_streams"] == 4096


def test_verify_extproc_limits_accepts_matching_hard_budget(monkeypatch):
    from projects.ag_praxis.toolbox.capture_maas_praxis import main as capture_main
    from projects.ag_praxis.toolbox.enable_maas_praxis import main as enable_main

    monkeypatch.setattr(
        capture_main,
        "fetch_gateway_config_dump",
        lambda ingress_namespace, gateway_name, resource="dynamic_active_clusters": _config_dump(),
    )

    args = SimpleNamespace(
        activate=True,
        extproc_max_requests=2048,
        ingress_namespace="openshift-ingress",
        gateway_name="maas-default-gateway",
    )

    result = enable_main.verify_extproc_limits.__wrapped__(args, None)

    assert "ExtProc budget 2048 in effect" in result


def test_verify_extproc_limits_flags_stream_cap_mismatch(monkeypatch):
    from projects.ag_praxis.toolbox.capture_maas_praxis import main as capture_main
    from projects.ag_praxis.toolbox.enable_maas_praxis import main as enable_main

    monkeypatch.setattr(
        capture_main,
        "fetch_gateway_config_dump",
        lambda ingress_namespace, gateway_name, resource="dynamic_active_clusters": _config_dump(
            max_concurrent_streams=1024
        ),
    )

    args = SimpleNamespace(
        activate=True,
        extproc_max_requests=2048,
        ingress_namespace="openshift-ingress",
        gateway_name="maas-default-gateway",
    )

    result = enable_main.verify_extproc_limits.__wrapped__(args, None)

    assert result[0] is False
    assert "max_concurrent_streams=1024" in result[1]


# ── capture: summarize_extproc_budget with a hard override ─────────────────


def _write_capture_artifacts(tmp_path, *, annotations, limits):
    tenant = {
        "metadata": {
            "name": "default-tenant",
            "annotations": annotations,
        },
        "spec": {},
    }
    (tmp_path / "maastenantconfig.yaml").write_text(yaml.safe_dump(tenant))
    (tmp_path / "extproc_limits.json").write_text(json.dumps(limits))


def _limits(max_requests):
    return {
        "payload-processing-extproc": {
            "threshold_entries": 1,
            "limits": [
                {
                    "max_requests": max_requests,
                    "max_pending_requests": max_requests,
                    "max_connections": max_requests,
                    "max_concurrent_streams": max_requests,
                }
            ],
        }
    }


def test_summarize_budget_hard_override_drives_consistency(tmp_path):
    from projects.ag_praxis.toolbox.capture_maas_praxis.main import summarize_extproc_budget

    _write_capture_artifacts(
        tmp_path,
        annotations={
            "maas.opendatahub.io/experimental-extproc-max-requests": "1024",
            "praxis.forge/extproc-hard-budget": "2048",
        },
        limits=_limits(2048),
    )

    summary = summarize_extproc_budget(tmp_path)

    assert summary["annotation"] == 1024
    assert summary["hard_override"] == 2048
    assert summary["consistent"] is True


def test_summarize_budget_hard_override_mismatch_is_inconsistent(tmp_path):
    from projects.ag_praxis.toolbox.capture_maas_praxis.main import summarize_extproc_budget

    _write_capture_artifacts(
        tmp_path,
        annotations={"praxis.forge/extproc-hard-budget": "2048"},
        limits=_limits(1024),
    )

    summary = summarize_extproc_budget(tmp_path)

    assert summary["hard_override"] == 2048
    assert summary["consistent"] is False


def test_summarize_budget_invalid_hard_override_is_recorded(tmp_path):
    from projects.ag_praxis.toolbox.capture_maas_praxis.main import summarize_extproc_budget

    _write_capture_artifacts(
        tmp_path,
        annotations={"praxis.forge/extproc-hard-budget": "not-a-number"},
        limits=_limits(1024),
    )

    summary = summarize_extproc_budget(tmp_path)

    assert summary["hard_override"] is None
    assert summary["hard_override_invalid"] == "not-a-number"


# ── operator replica snapshot (record / restore targets) ───────────────────


def _patch_enable_tenant(monkeypatch, *, deployments, tenant_annotations):
    """Patch enable_maas_praxis for snapshot tests: deployments + MTC fakes."""
    from projects.ag_praxis.toolbox.enable_maas_praxis import main as enable_main

    calls = {"oc": []}

    def fake_oc_get_json(kind, *, name=None, namespace=None, **kwargs):
        if kind == "deployment":
            return deployments.get((namespace, name))
        if kind == "maastenantconfig":
            return {"metadata": {"name": "default-tenant", "annotations": tenant_annotations}}
        raise AssertionError(f"unexpected oc_get_json: {kind} {name}")

    def fake_oc(*args, **kwargs):
        calls["oc"].append(args)
        return SimpleNamespace(stdout="")

    monkeypatch.setattr(enable_main, "oc_get_json", fake_oc_get_json)
    monkeypatch.setattr(enable_main, "oc", fake_oc)
    return calls


def test_record_replicas_snapshots_current_counts(monkeypatch):
    calls = _patch_enable_tenant(
        monkeypatch,
        deployments=_chain_deployments(),
        tenant_annotations={},
    )

    from projects.ag_praxis.toolbox.enable_maas_praxis.main import (
        record_extproc_operator_replicas,
    )

    result = record_extproc_operator_replicas(CHAIN, "models-as-a-service", "default-tenant")

    assert "Recorded operator replica snapshot" in result
    annotate = next(c for c in calls["oc"] if c[0] == "annotate")
    payload = next(a for a in annotate if a.startswith("praxis.forge/extproc-operator-replicas="))
    snapshot = json.loads(payload.split("=", 1)[1])
    assert snapshot == {
        "redhat-ods-operator/rhods-operator": 3,
        "redhat-ods-applications/ai-gateway-operator": 1,
        "redhat-ods-applications/ai-gateway-controller": 1,
    }


def test_record_replicas_is_idempotent_after_crash(monkeypatch):
    """A re-run after a crash mid-scale-down must not record zeroed counts."""
    existing = json.dumps({"redhat-ods-operator/rhods-operator": 3})
    calls = _patch_enable_tenant(
        monkeypatch,
        # rhods-operator already scaled to zero by the crashed attempt
        deployments=_chain_deployments(
            {(RHOAI_NS, "rhods-operator"): _deploy("rhods-operator", replicas=0, ready=0)}
        ),
        tenant_annotations={"praxis.forge/extproc-operator-replicas": existing},
    )

    from projects.ag_praxis.toolbox.enable_maas_praxis.main import (
        record_extproc_operator_replicas,
    )

    result = record_extproc_operator_replicas(CHAIN, "models-as-a-service", "default-tenant")

    assert "already recorded" in result
    assert not [c for c in calls["oc"] if c[0] == "annotate"]


def test_restore_targets_prefer_the_snapshot(monkeypatch):
    _patch_enable_tenant(
        monkeypatch,
        deployments=_chain_deployments(),
        tenant_annotations={
            "praxis.forge/extproc-operator-replicas": json.dumps(
                {"redhat-ods-operator/rhods-operator": 3}
            )
        },
    )

    from projects.ag_praxis.toolbox.enable_maas_praxis.main import (
        extproc_operator_restore_targets,
    )

    targets = extproc_operator_restore_targets("models-as-a-service", "default-tenant", CHAIN)

    assert targets[(RHOAI_NS, "rhods-operator")] == 3
    # entries missing from the snapshot are left alone (None), not forced to 1
    assert targets[(CHAIN_NS, "ai-gateway-operator")] is None


def test_restore_targets_raise_on_corrupt_snapshot(monkeypatch):
    _patch_enable_tenant(
        monkeypatch,
        deployments=_chain_deployments(),
        tenant_annotations={"praxis.forge/extproc-operator-replicas": "not-json{"},
    )

    from projects.ag_praxis.toolbox.enable_maas_praxis.main import (
        extproc_operator_restore_targets,
    )

    with pytest.raises(ValueError, match="Unparseable praxis.forge/extproc-operator-replicas"):
        extproc_operator_restore_targets("models-as-a-service", "default-tenant", CHAIN)


# ── ensure_maas_default: operator chain restore ────────────────────────────


def _restore_args():
    return SimpleNamespace(
        tenant_namespace="models-as-a-service",
        tenant_name="default-tenant",
        ingress_namespace="openshift-ingress",
        kuadrant_namespace="kuadrant-system",
        gateway_name="maas-default-gateway",
        operator_namespace="redhat-ods-applications",
        rhoai_operator_namespace="redhat-ods-operator",
    )


_SNAPSHOT = json.dumps(
    {
        "redhat-ods-operator/rhods-operator": 3,
        "redhat-ods-applications/ai-gateway-operator": 1,
        "redhat-ods-applications/ai-gateway-controller": 1,
    }
)
_HARD_MARKERS = {
    "praxis.forge/extproc-hard-budget": "2048",
    "praxis.forge/extproc-operator-replicas": _SNAPSHOT,
}


def test_ensure_maas_default_restores_chain_and_markers(monkeypatch):
    from projects.ag_praxis.toolbox.ensure_maas_default import main as ensure_main

    calls = _patch_enable_tenant(
        monkeypatch,
        deployments=_chain_deployments(
            {
                (RHOAI_NS, "rhods-operator"): _deploy("rhods-operator", replicas=0, ready=0),
                (CHAIN_NS, "ai-gateway-operator"): _deploy(
                    "ai-gateway-operator", replicas=0, ready=0
                ),
                (CHAIN_NS, "ai-gateway-controller"): _deploy(
                    "ai-gateway-controller", replicas=0, ready=0
                ),
            }
        ),
        tenant_annotations=dict(_HARD_MARKERS),
    )

    result = ensure_main.restore_extproc_operators.__wrapped__(_restore_args(), None)

    assert result[0] is False  # chain still scaling up: retry task keeps polling
    scales = [c for c in calls["oc"] if c[0] == "scale"]
    scale_targets = {s[1]: s[-1] for s in scales}
    # rhods-operator comes back at its snapshotted 3 replicas, the pair at 1
    assert scale_targets["deployment/rhods-operator"] == "--replicas=3"
    assert scale_targets["deployment/ai-gateway-operator"] == "--replicas=1"
    assert scale_targets["deployment/ai-gateway-controller"] == "--replicas=1"


def test_ensure_maas_default_clears_markers_once_chain_runs(monkeypatch):
    from projects.ag_praxis.toolbox.ensure_maas_default import main as ensure_main

    calls = _patch_enable_tenant(
        monkeypatch,
        deployments=_chain_deployments(),
        tenant_annotations=dict(_HARD_MARKERS),
    )

    result = ensure_main.restore_extproc_operators.__wrapped__(_restore_args(), None)

    assert isinstance(result, str)
    removals = [c for c in calls["oc"] if c[0] == "annotate"]
    assert any("praxis.forge/extproc-hard-budget-" in c for c in removals)
    assert any("praxis.forge/extproc-operator-replicas-" in c for c in removals)


# ── restart_extproc_operators toolbox (cleanup finalizer) ───────────────────


def _restart_args():
    return SimpleNamespace(
        tenant_namespace="models-as-a-service",
        tenant_name="default-tenant",
        ingress_namespace="openshift-ingress",
        kuadrant_namespace="kuadrant-system",
        gateway_name="maas-default-gateway",
        operator_namespace=CHAIN_NS,
        rhoai_operator_namespace=RHOAI_NS,
    )


def test_restart_toolbox_restores_chain_and_clears_markers(monkeypatch):
    """The cleanup-finalizer toolbox scales the chain back up at snapshotted replicas."""
    from projects.ag_praxis.toolbox.restart_extproc_operators import main as restart_main

    calls = _patch_enable_tenant(
        monkeypatch,
        deployments=_chain_deployments(
            {
                (RHOAI_NS, "rhods-operator"): _deploy("rhods-operator", replicas=0, ready=0),
                (CHAIN_NS, "ai-gateway-operator"): _deploy(
                    "ai-gateway-operator", replicas=0, ready=0
                ),
                (CHAIN_NS, "ai-gateway-controller"): _deploy(
                    "ai-gateway-controller", replicas=0, ready=0
                ),
            }
        ),
        tenant_annotations=dict(_HARD_MARKERS),
    )

    result = restart_main.restart_operators.__wrapped__(_restart_args(), None)

    # still scaling up: the @retry task keeps polling until the string result
    assert result[0] is False
    scales = [c for c in calls["oc"] if c[0] == "scale"]
    scale_targets = {s[1]: s[-1] for s in scales}
    assert scale_targets["deployment/rhods-operator"] == "--replicas=3"
    assert scale_targets["deployment/ai-gateway-operator"] == "--replicas=1"
    assert scale_targets["deployment/ai-gateway-controller"] == "--replicas=1"


def test_restart_toolbox_clears_markers_once_chain_runs(monkeypatch):
    from projects.ag_praxis.toolbox.restart_extproc_operators import main as restart_main

    calls = _patch_enable_tenant(
        monkeypatch,
        deployments=_chain_deployments(),
        tenant_annotations=dict(_HARD_MARKERS),
    )

    result = restart_main.restart_operators.__wrapped__(_restart_args(), None)

    assert isinstance(result, str)
    removals = [c for c in calls["oc"] if c[0] == "annotate"]
    assert any("praxis.forge/extproc-hard-budget-" in c for c in removals)
    assert any("praxis.forge/extproc-operator-replicas-" in c for c in removals)


def test_restart_toolbox_is_noop_without_markers(monkeypatch):
    """A run that never scaled the chain down: no scale, no marker removal."""
    from projects.ag_praxis.toolbox.restart_extproc_operators import main as restart_main

    calls = _patch_enable_tenant(
        monkeypatch,
        deployments=_chain_deployments(),
        tenant_annotations={},
    )

    result = restart_main.restart_operators.__wrapped__(_restart_args(), None)

    assert isinstance(result, str)
    assert not [c for c in calls["oc"] if c[0] == "scale"]
    assert not [c for c in calls["oc"] if c[0] == "annotate"]
