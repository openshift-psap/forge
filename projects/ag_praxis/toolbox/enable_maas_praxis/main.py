from __future__ import annotations

import json
import logging
import re

from projects.core.dsl import always, entrypoint, execute_tasks, retry, task
from projects.core.dsl.utils.k8s import oc, oc_get_json

logger = logging.getLogger("DSL")

ANNOTATION_KEY = "maas.opendatahub.io/payload-processing-type"
PRAXIS_ANNOTATION_VALUE = "praxis"
IPP_ANNOTATION_VALUE = "ipp"
DEPLOYMENTS_TO_CHECK = ["payload-processing", "payload-pre-processing"]

# Controller ceiling (MaxExtProcMaxRequests). Values above it are REJECTED by the
# controller with a silent fallback to the default 8 -- not clamped -- so budgets
# within the range are annotated, and budgets above it take the hard path: the
# operator chain below is scaled to zero and the rendered EnvoyFilter is patched
# directly (see scale_extproc_operators / patch_extproc_envoyfilter).
MAX_EXTPROC_MAX_REQUESTS = 1024

# Label carried by the EnvoyFilter ai-gateway-controller renders from its
# praxis-extproc overlay: the ext_proc circuit breakers live in its CLUSTER
# patches. The CR name is tenant-suffixed, so the patch task matches by label.
EXTPROC_ENVOYFILTER_MANAGED_BY = "app.kubernetes.io/managed-by=ai-gateway-controller"

# The operator chain that must be down for a hand-applied budget, outermost
# reverter first: the RHOAI operator (rhods-operator) reconciles the Platform
# CR that owns ai-gateway-operator, ai-gateway-operator re-asserts the
# controller's replicas: 1 on reconcile, and ai-gateway-controller re-asserts
# its render on a 5-minute drift resync. Scaling the CSV-owned rhods-operator
# Deployment is not reverted by OLM: it re-applies the spec only on CSV
# install/upgrade. Nothing above the chain re-creates it while it is gone
# (verified on kpouget-llmd, 2026-12-19: 10+ minutes, no restore).
RHOAI_OPERATOR_DEPLOYMENT = "rhods-operator"
EXTPROC_OPERATOR_DEPLOYMENTS = ("ai-gateway-operator", "ai-gateway-controller")

# Snapshot of the chain's replica counts (rhods-operator runs 3, the pair runs
# 1), recorded on the MaasTenantConfig before scaling down and restored
# verbatim on the way back up -- a plain scale-to-1 would silently drop the
# RHOAI operator's leader-elected HA for every later run.
EXTPROC_OPERATOR_REPLICAS_ANNOTATION_KEY = "praxis.forge/extproc-operator-replicas"

# Envoy h2 stream cap the controller renders alongside the circuit breakers
# (configureExtProcConcurrency); the hard-budget patch mirrors the layout.
EXTPROC_H2_PROTOCOL_OPTIONS_KEY = "envoy.extensions.upstreams.http.v3.HttpProtocolOptions"

# Envoy duration format accepted for the wasm shim auth-service timeout
# (e.g. "500ms", "2s", "1m"). RHCL configures the kuadrant wasm shim with a
# 200ms default (RHOAIENG-71638); Red Hat's documented workaround value is 2s.
AUTH_TIMEOUT_PATTERN = re.compile(r"^\d+(ms|s|m)$")

# Kuadrant operator env var backing the wasm shim's auth-service timeout: the
# operator bakes it into every wasm-shim EnvoyFilter it generates. No CR
# exposes the timeout, so this is the only lever -- and the operator Deployment
# is itself OLM-reconciled, so the env var must be set on the governing
# Subscription's spec.config.env (OLM propagates it to the Deployment). Every
# level stays reconcile-safe, unlike patching the generated EnvoyFilter, which
# any kuadrant reconcile reverts.
AUTH_SERVICE_TIMEOUT = "AUTH_SERVICE_TIMEOUT"

# Benign, forge-owned annotation bumped to trigger the kuadrant reconcile that
# regenerates the wasm-shim EnvoyFilter after an AUTH_SERVICE_TIMEOUT change:
# the operator only rewrites the EnvoyFilter on reconcile, not on its own
# restart. The Gateway owns the EnvoyFilter, so touching it is the trigger.
RECONCILE_TRIGGER_ANNOTATION = "praxis.forge/auth-timeout-reconcile"

# PodMonitor making otherwise-unscraped gateway metrics visible to the system
# Prometheus (openshift-ingress is a platform namespace: the system Prometheus
# takes every PodMonitor there, UWM excludes it — see apply_podmonitors).
GATEWAY_PODMONITOR_NAME = "praxis-gateway-envoy"


def _deployment_env_entry(deployment: dict, name: str):
    """The env entry with this name on any container of the deployment, else None."""
    containers = (
        deployment.get("spec", {}).get("template", {}).get("spec", {}).get("containers", [])
    )
    for container in containers:
        for entry in container.get("env") or []:
            if entry.get("name") == name:
                return entry
    return None


def find_kuadrant_operator(namespace):
    """The kuadrant operator Deployment manifest (a dict).

    The strongest signal is a container already defining AUTH_SERVICE_TIMEOUT;
    otherwise the operator is matched by deployment name. Anything ambiguous or
    missing raises: silently benchmarking with the wrong timeout is worse.
    """
    result = oc(
        "get",
        "deployment",
        "-n",
        namespace,
        "-o",
        "json",
        log_stdout=False,  # parsed for env vars only: don't log the JSON blob
    )
    items = json.loads(result.stdout).get("items", [])

    defining = [
        item for item in items if _deployment_env_entry(item, AUTH_SERVICE_TIMEOUT) is not None
    ]
    if len(defining) == 1:
        return defining[0]
    if len(defining) > 1:
        raise RuntimeError(
            f"Several deployments define {AUTH_SERVICE_TIMEOUT} in {namespace}: "
            f"{[item['metadata']['name'] for item in defining]} -- cannot pick the kuadrant operator"
        )

    named = [item for item in items if "kuadrant-operator" in item["metadata"]["name"]]
    if len(named) == 1:
        return named[0]
    if len(named) > 1:
        raise RuntimeError(
            f"Several kuadrant-operator deployments in {namespace}: "
            f"{[item['metadata']['name'] for item in named]} -- cannot pick one"
        )
    raise RuntimeError(
        f"No kuadrant operator deployment found in {namespace} (deployments: "
        f"{[item['metadata']['name'] for item in items]}) -- cannot set "
        f"{AUTH_SERVICE_TIMEOUT}"
    )


def find_operator_subscription(deployment: dict) -> dict:
    """The OLM Subscription governing the operator deployment, as a dict.

    The Deployment is OLM-reconciled: patching its env directly would be
    reverted on the next Subscription/CSV reconcile. The Subscription is the
    object to configure -- OLM propagates spec.config.env into the Deployment.

    It is matched through the ClusterServiceVersion owning the deployment
    (status.installedCSV), falling back to OLM's operators.coreos.com label.
    Anything ambiguous or missing raises.
    """
    csv_name = None
    for owner in deployment.get("metadata", {}).get("ownerReferences", []):
        if owner.get("kind") == "ClusterServiceVersion":
            csv_name = owner.get("name")
            break

    result = oc(
        "get",
        "subscription",
        "-A",
        "-o",
        "json",
        log_stdout=False,  # parsed for installedCSV/labels only: don't log the JSON blob
    )
    items = json.loads(result.stdout).get("items", [])

    if csv_name:
        matches = [sub for sub in items if sub.get("status", {}).get("installedCSV") == csv_name]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise RuntimeError(
                f"Several Subscriptions report installedCSV {csv_name}: "
                f"{[s['metadata']['name'] for s in matches]} -- cannot pick one"
            )

    # Fallback: OLM labels the operand with operators.coreos.com/<subscription>.<namespace>
    for label in deployment.get("metadata", {}).get("labels", {}):
        if not label.startswith("operators.coreos.com/"):
            continue
        sub_name, _, sub_namespace = label.removeprefix("operators.coreos.com/").rpartition(".")
        matches = [
            sub
            for sub in items
            if sub["metadata"]["name"] == sub_name and sub["metadata"]["namespace"] == sub_namespace
        ]
        if len(matches) == 1:
            return matches[0]

    raise RuntimeError(
        f"No OLM Subscription found governing the kuadrant operator deployment "
        f"{deployment['metadata']['name']} (CSV owner: {csv_name or 'none'}) -- the "
        "Deployment cannot be patched directly, it is OLM-reconciled"
    )


def _patch_subscription_auth_timeout(subscription: dict, desired) -> None:
    """Add, replace or remove AUTH_SERVICE_TIMEOUT in the Subscription's spec.config.env."""
    spec = subscription.get("spec", {})
    env = (spec.get("config") or {}).get("env")
    index = next(
        (i for i, entry in enumerate(env or []) if entry.get("name") == AUTH_SERVICE_TIMEOUT), None
    )

    if desired is None:
        ops = [{"op": "remove", "path": f"/spec/config/env/{index}"}]
    elif env is None:
        if spec.get("config") is None:
            ops = [
                {
                    "op": "add",
                    "path": "/spec/config",
                    "value": {"env": [{"name": AUTH_SERVICE_TIMEOUT, "value": desired}]},
                }
            ]
        else:
            ops = [
                {
                    "op": "add",
                    "path": "/spec/config/env",
                    "value": [{"name": AUTH_SERVICE_TIMEOUT, "value": desired}],
                }
            ]
    elif index is None:
        ops = [
            {
                "op": "add",
                "path": "/spec/config/env/-",
                "value": {"name": AUTH_SERVICE_TIMEOUT, "value": desired},
            }
        ]
    else:
        ops = [{"op": "replace", "path": f"/spec/config/env/{index}/value", "value": desired}]

    oc(
        "patch",
        "subscription",
        subscription["metadata"]["name"],
        "-n",
        subscription["metadata"]["namespace"],
        "--type",
        "json",
        "-p",
        json.dumps(ops),
    )


def is_hard_extproc_budget(args) -> bool:
    """True when this run applies an ExtProc budget above the controller ceiling.

    Such budgets cannot be annotated (out-of-range values are silently rejected
    by the controller, falling back to the default 8): the operator chain is
    scaled down and the rendered EnvoyFilter is patched directly instead.
    """
    return (
        args.activate
        and args.extproc_max_requests is not None
        and args.extproc_max_requests > MAX_EXTPROC_MAX_REQUESTS
    )


def extproc_reconcile_chain(args) -> list[tuple[str, str]]:
    """The (namespace, deployment) pairs to scale, outermost reverter first.

    The RHOAI operator reconciles the Platform CR that owns ai-gateway-operator,
    which reconciles the AIGateway CR that owns ai-gateway-controller: stopping
    only part of the chain leaves a live reconciler above it that re-asserts
    what was scaled down.
    """
    return [
        (args.rhoai_operator_namespace, RHOAI_OPERATOR_DEPLOYMENT),
        *[(args.operator_namespace, name) for name in EXTPROC_OPERATOR_DEPLOYMENTS],
    ]


def extproc_operator_state(chain) -> dict[tuple[str, str], dict]:
    """Live replica state of the chain: {(namespace, name): {replicas, ready}}.

    Raises when a deployment is missing: benchmarking against a half-installed
    MaaS (or silently skipping the chain reconciliation) is worse than failing.
    """
    state = {}
    for namespace, name in chain:
        deploy = oc_get_json("deployment", name=name, namespace=namespace, ignore_not_found=True)
        if deploy is None:
            raise RuntimeError(
                f"Deployment {name} not found in {namespace} -- the ext_proc "
                "operator chain is part of the MaaS deployment and must exist"
            )
        state[(namespace, name)] = {
            "replicas": deploy.get("spec", {}).get("replicas") or 0,
            "ready": deploy.get("status", {}).get("readyReplicas") or 0,
        }
    return state


def reconcile_extproc_operators(chain, *, running: bool, target_replicas=None):
    """Converge the ext_proc operator chain to running (or scaled to zero).

    Shared by enable_maas_praxis (annotation-path restore, hard-budget
    scale-down) and ensure_maas_default (leftover-knob hygiene). On restore,
    target_replicas ({(namespace, name): replicas}, from the snapshot recorded
    before scaling down) decides the target; a deployment with NO snapshot
    entry was never scaled down by this harness and is left at its current
    replica count (only readiness is required) -- scaling a healthy
    rhods-operator to 1 would silently drop its leader-elected HA. Returns a
    result string, or (False, message) while a change is still propagating --
    the callers are @retry tasks that poll on it.
    """
    state = extproc_operator_state(chain)
    pending = []
    for (namespace, name), info in state.items():
        if running:
            target = (target_replicas or {}).get((namespace, name))
            if target is None:
                if info["ready"] <= 0:
                    pending.append(f"{namespace}/{name}")
                continue
        else:
            target = 0
        if info["replicas"] != target:
            oc(
                "scale",
                f"deployment/{name}",
                "-n",
                namespace,
                f"--replicas={target}",
            )
            pending.append(f"{namespace}/{name}")
        elif (info["ready"] > 0) != running:
            pending.append(f"{namespace}/{name}")

    if pending:
        action = "up" if running else "to zero"
        return False, f"Waiting for {', '.join(pending)} to scale {action}"

    names = ", ".join(f"{namespace}/{name}" for namespace, name in state)
    if running:
        return f"ext_proc operator chain running: {names}"
    return f"ext_proc operator chain scaled to zero: {names}"


def record_extproc_operator_replicas(chain, tenant_namespace: str, tenant_name: str) -> str:
    """Snapshot the chain's replica counts on the MaasTenantConfig (idempotent).

    Recorded before scaling down and restored verbatim: a plain scale-to-1 on
    the way back up would silently drop rhods-operator's leader-elected HA.
    An existing snapshot is never overwritten, so a re-run after a crash
    mid-scale-down does not record the already-zeroed counts.
    """
    tenant = oc_get_json("maastenantconfig", name=tenant_name, namespace=tenant_namespace)
    annotations = (tenant or {}).get("metadata", {}).get("annotations") or {}
    if EXTPROC_OPERATOR_REPLICAS_ANNOTATION_KEY in annotations:
        return "operator replica snapshot already recorded"

    state = extproc_operator_state(chain)
    snapshot = {
        f"{namespace}/{name}": info["replicas"] or 1 for (namespace, name), info in state.items()
    }
    oc(
        "annotate",
        "maastenantconfig",
        tenant_name,
        "-n",
        tenant_namespace,
        f"{EXTPROC_OPERATOR_REPLICAS_ANNOTATION_KEY}={json.dumps(snapshot)}",
        "--overwrite",
    )
    return f"Recorded operator replica snapshot: {json.dumps(snapshot)}"


def extproc_operator_restore_targets(
    tenant_namespace: str, tenant_name: str, chain
) -> dict[tuple[str, str], int | None]:
    """Per-deployment replica targets for the restore, from the snapshot annotation.

    Deployments absent from the snapshot map to None: the harness never scaled
    them down, so their replica count must be left alone. Raises on an
    unparseable snapshot: restoring silently degraded replica counts is exactly
    the failure the snapshot exists to prevent.
    """
    tenant = oc_get_json("maastenantconfig", name=tenant_name, namespace=tenant_namespace)
    annotations = (tenant or {}).get("metadata", {}).get("annotations") or {}
    raw = annotations.get(EXTPROC_OPERATOR_REPLICAS_ANNOTATION_KEY)
    snapshot = {}
    if raw is not None:
        try:
            snapshot = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"Unparseable {EXTPROC_OPERATOR_REPLICAS_ANNOTATION_KEY} on "
                f"{tenant_name}: {raw!r} ({exc}) -- remove it manually after "
                "checking the operator replica counts"
            ) from exc
    targets = {}
    for namespace, name in chain:
        recorded = snapshot.get(f"{namespace}/{name}")
        targets[(namespace, name)] = int(recorded) or 1 if recorded is not None else None
    return targets


def clear_extproc_operator_replicas(tenant_namespace: str, tenant_name: str) -> str:
    """Remove the operator replica snapshot if present (idempotent)."""
    tenant = oc_get_json("maastenantconfig", name=tenant_name, namespace=tenant_namespace)
    annotations = (tenant or {}).get("metadata", {}).get("annotations") or {}
    if EXTPROC_OPERATOR_REPLICAS_ANNOTATION_KEY not in annotations:
        return "no operator replica snapshot to remove"

    oc(
        "annotate",
        "maastenantconfig",
        tenant_name,
        "-n",
        tenant_namespace,
        f"{EXTPROC_OPERATOR_REPLICAS_ANNOTATION_KEY}-",
    )
    return f"removed {EXTPROC_OPERATOR_REPLICAS_ANNOTATION_KEY} from {tenant_name}"


def restore_extproc_operator_chain(args):
    """Shared restore: scale the chain back to its snapshotted replicas, clear markers.

    Used by enable_maas_praxis's ensure_extproc_operators and ensure_maas_default's
    restore_extproc_operators. Returns a result string, or (False, message)
    while a change is still propagating.
    """
    chain = extproc_reconcile_chain(args)
    targets = extproc_operator_restore_targets(args.tenant_namespace, args.tenant_name, chain)
    result = reconcile_extproc_operators(chain, running=True, target_replicas=targets)
    if isinstance(result, tuple):
        return result

    return (
        result
        + "; "
        + clear_extproc_hard_budget(args.tenant_namespace, args.tenant_name)
        + "; "
        + clear_extproc_operator_replicas(args.tenant_namespace, args.tenant_name)
    )


def mark_extproc_hard_budget(tenant_namespace: str, tenant_name: str, budget: int) -> str:
    """Set the forge hard-budget marker on the MaasTenantConfig.

    The marker is what the capture reports compare the effective circuit
    breakers against while a hand-applied budget is in effect (the platform
    annotation is clamped to the controller ceiling by design).
    """
    from projects.ag_praxis.toolbox.capture_maas_praxis.main import (
        EXTPROC_HARD_BUDGET_ANNOTATION_KEY,
    )

    oc(
        "annotate",
        "maastenantconfig",
        tenant_name,
        "-n",
        tenant_namespace,
        f"{EXTPROC_HARD_BUDGET_ANNOTATION_KEY}={budget}",
        "--overwrite",
    )
    return f"Marked {EXTPROC_HARD_BUDGET_ANNOTATION_KEY}={budget} on {tenant_name}"


def clear_extproc_hard_budget(tenant_namespace: str, tenant_name: str) -> str:
    """Remove the forge hard-budget marker if present (idempotent).

    Called once the operator chain runs again: from then on the controller's
    render -- driven by the (clamped) platform annotation -- is the truth, and
    the marker would make the capture reports expect a stale hand override.
    """
    from projects.ag_praxis.toolbox.capture_maas_praxis.main import (
        EXTPROC_HARD_BUDGET_ANNOTATION_KEY,
    )

    tenant = oc_get_json("maastenantconfig", name=tenant_name, namespace=tenant_namespace)
    annotations = (tenant or {}).get("metadata", {}).get("annotations") or {}
    if EXTPROC_HARD_BUDGET_ANNOTATION_KEY not in annotations:
        return "no hard-budget marker to remove"

    oc(
        "annotate",
        "maastenantconfig",
        tenant_name,
        "-n",
        tenant_namespace,
        f"{EXTPROC_HARD_BUDGET_ANNOTATION_KEY}-",
    )
    return f"removed {EXTPROC_HARD_BUDGET_ANNOTATION_KEY} from {tenant_name}"


def find_extproc_envoyfilter(ingress_namespace: str) -> dict:
    """The EnvoyFilter ai-gateway-controller rendered for the praxis stack.

    Matched by its managed-by label (the name is tenant-suffixed). Absence or
    ambiguity raises: patching the wrong EnvoyFilter would silently leave the
    controller ceiling in force.
    """
    result = oc_get_json(
        "envoyfilter",
        namespace=ingress_namespace,
        selector=EXTPROC_ENVOYFILTER_MANAGED_BY,
    )
    items = (result or {}).get("items") or []
    if len(items) == 1:
        return items[0]
    names = [item.get("metadata", {}).get("name", "?") for item in items]
    raise RuntimeError(
        f"Expected exactly one EnvoyFilter labeled {EXTPROC_ENVOYFILTER_MANAGED_BY} in "
        f"{ingress_namespace}, found {len(items)}: {names} -- cannot pick the one to patch"
    )


def build_extproc_envoyfilter_patch(config_patches: list, budget: int) -> tuple[list, list]:
    """JSON-patch ops applying the budget to every ext_proc CLUSTER patch.

    Mirrors the controller's render (configureExtProcConcurrency): the budget
    goes into the three circuit_breakers threshold fields and into h2
    max_concurrent_streams, as a single thresholds entry. The CR itself is
    edited -- never a layered EnvoyFilter MERGE: thresholds is a repeated
    field, a MERGE appends a second entry and the original limits stay in
    force.

    Returns (ops, patched_cluster_names); raises ValueError when the EnvoyFilter
    carries no ext_proc CLUSTER patch (patching nothing would silently leave the
    ceiling in force).
    """
    ops = []
    clusters = []
    for index, patch in enumerate(config_patches or []):
        if not isinstance(patch, dict) or patch.get("applyTo") != "CLUSTER":
            continue
        value = (patch.get("patch") or {}).get("value") or {}
        cluster_name = value.get("name") or ""
        if "extproc" not in cluster_name:
            continue
        clusters.append(cluster_name)
        base = f"/spec/configPatches/{index}/patch/value"

        thresholds = (value.get("circuit_breakers") or {}).get("thresholds") or []
        if thresholds:
            for field in ("max_connections", "max_pending_requests", "max_requests"):
                ops.append(
                    {
                        "op": "replace",
                        "path": f"{base}/circuit_breakers/thresholds/0/{field}",
                        "value": budget,
                    }
                )
        else:
            ops.append(
                {
                    "op": "add",
                    "path": f"{base}/circuit_breakers",
                    "value": {
                        "thresholds": [
                            {
                                "max_connections": budget,
                                "max_pending_requests": budget,
                                "max_requests": budget,
                            }
                        ]
                    },
                }
            )

        ops.append(
            {
                "op": "replace",
                "path": (
                    f"{base}/typed_extension_protocol_options/"
                    f"{EXTPROC_H2_PROTOCOL_OPTIONS_KEY}/explicit_http_config/"
                    "http2_protocol_options/max_concurrent_streams"
                ),
                "value": budget,
            }
        )

    if not clusters:
        raise ValueError(
            "No ext_proc CLUSTER patches found in the EnvoyFilter -- it does not carry "
            "the circuit breakers the hard budget must raise"
        )
    return ops, clusters


@entrypoint
def run(
    *,
    activate: bool,
    tenant_namespace: str = "models-as-a-service",
    tenant_name: str = "default-tenant",
    ingress_namespace: str = "openshift-ingress",
    kuadrant_namespace: str = "kuadrant-system",
    gateway_name: str = "maas-default-gateway",
    payload_processing_config: dict | None = None,
    extproc_max_requests: int | None = None,
    auth_timeout: str | None = None,
    verify_podmonitors: bool = True,
    operator_namespace: str = "redhat-ods-applications",
    rhoai_operator_namespace: str = "redhat-ods-operator",
):
    """Activate or deactivate praxis payload processing on a MaasTenantConfig.

    Both directions annotate maas.opendatahub.io/payload-processing-type explicitly:
    activating sets it to praxis, deactivating opts back into ipp. Praxis is also the
    operator default when the annotation is absent.

    On every toggle (activate and deactivate), the pods of the gateway-side hot-path
    deployments (payload extprocs, gateway, authorino, limitador) are bumped so each
    benchmark endpoint starts from fresh pods.

    On activation, two PodMonitors are created in the ingress namespace so the
    system Prometheus scrapes the payload pods' praxis_extproc_* metrics
    (container port 9090) and the gateway pods' Envoy/kuadrant stats
    (istio-proxy port 15020) — both visible through thanos-querier; they are
    verified (verify_podmonitors) and removed on deactivation.

    The identity-metrics and auth-caching knobs (platform.praxis.identity_metrics,
    auth_cache_ttl, auth_evaluator_cache_size) are deliberately NOT applied here:
    model registration, which the orchestration runs right after activation,
    rewrites the gateway AuthPolicy within a second and would revert them before
    the benchmark. They are enforced by their own toolbox commands
    (ensure_identity_metrics, ensure_auth_caching), invoked by the orchestration
    after model registration -- right before the test.

    Args:
        activate: True to enable praxis, False to disable.
        tenant_namespace: Namespace of the MaasTenantConfig resource.
        tenant_name: Name of the MaasTenantConfig resource.
        ingress_namespace: Namespace where the gateway and payload-processing deployments live.
        kuadrant_namespace: Namespace where the authorino and limitador deployments live.
        gateway_name: Name of the MaaS Gateway resource.
        payload_processing_config: Scaling/resource config for payload-processing deployments
            (replicas, cpu_limit, memory_limit, cpu_request, memory_request).
            Applied identically via spec.payloadPreProcessing and spec.payloadProcessing
            on the CR.
        extproc_max_requests: ExtProc concurrency budget to annotate on the MaasTenantConfig
            (maas.opendatahub.io/experimental-extproc-max-requests). The operator default
            is 8 (ai-gateway-controller PR #217 hardening): above 8 concurrent in-flight
            ext_proc calls the gateway sheds requests with an empty HTTP 500 before auth.
            Valid annotation range 1-1024; values ABOVE 1024 take the hard path: the
            operator chain (rhods-operator, ai-gateway-operator, ai-gateway-controller)
            is scaled to zero once the praxis render is complete and the budget is
            hand-patched into the rendered EnvoyFilter (see scale_extproc_operators /
            patch_extproc_envoyfilter), with the annotation clamped to the ceiling so an
            operator restore degrades the budget to a known-good 1024 instead of the
            silent default 8. The effective limits are verified against the gateway's
            live Envoy config (see verify_extproc_limits).
        auth_timeout: Timeout of the kuadrant wasm shim's auth-service hop to
            authorino, in Envoy duration format (e.g. "200ms", "2s", "1m"). RHCL
            configures the shim with a 200ms default and failureMode deny
            (RHOAIENG-71638): under high concurrency, an auth call that overruns
            it is turned into an empty-details HTTP 500/503 (~14% of the 500s on
            the 2026-11-24 praxis/large run); Red Hat's documented workaround is
            AUTH_SERVICE_TIMEOUT=2s. The timeout is not exposed by any CR: it is
            set through AUTH_SERVICE_TIMEOUT on the kuadrant operator's OLM
            Subscription (spec.config.env -- the Deployment is OLM-reconciled,
            the Subscription is the source of truth; the operator bakes the
            value into every wasm-shim EnvoyFilter it generates, so it survives
            reconciles) and verified against the gateway's live listener config
            (see verify_auth_timeout). None removes forge's override, restoring
            the platform baseline (the RHCL 200ms) -- also on deactivation,
            since the env var is a cluster-wide change that must not outlive
            the praxis campaign.
        verify_podmonitors: Verify after activation that the gateway PodMonitor's
            series are actually scraped through thanos-querier. The check is a
            strict gate: its route lookup and token minting run without
            exception retry, so a transient API server error (e.g. a
            ServiceUnavailable on `oc get route thanos-querier`) fails the
            whole activation on the first attempt. False skips the check --
            the nightly pipeline does this, as an unattended run must not die
            on a control-plane blip.
        operator_namespace: Namespace of the ext_proc operator chain
            (ai-gateway-operator, ai-gateway-controller). The chain is restored
            on every non-hard-budget invocation and scaled to zero for budgets
            above the controller ceiling (see ensure_extproc_operators /
            scale_extproc_operators).
        rhoai_operator_namespace: Namespace of the RHOAI operator (rhods-operator),
            the outermost reverter of the chain: it reconciles the Platform CR
            that owns ai-gateway-operator. Scaled to zero and restored with the
            chain on hard-budget runs, at its snapshotted replica count.
    """
    if extproc_max_requests is not None and extproc_max_requests < 1:
        raise ValueError(f"Invalid extproc_max_requests: {extproc_max_requests!r}. Must be >= 1.")

    if extproc_max_requests is not None and extproc_max_requests > MAX_EXTPROC_MAX_REQUESTS:
        logger.info(
            "ExtProc budget %s exceeds the controller ceiling %s: applying the hard path "
            "(operator chain scaled down, EnvoyFilter patched directly)",
            extproc_max_requests,
            MAX_EXTPROC_MAX_REQUESTS,
        )

    if auth_timeout is not None and not AUTH_TIMEOUT_PATTERN.match(auth_timeout):
        raise ValueError(
            f"Invalid auth_timeout: {auth_timeout!r}. "
            f'Expected an Envoy duration (e.g. "500ms", "2s", "1m") matching '
            f"{AUTH_TIMEOUT_PATTERN.pattern}."
        )

    return execute_tasks(locals())


@retry(attempts=30, delay=10, backoff=1.0)
@task
def ensure_extproc_operators(args, ctx):
    """Ensure the ext_proc operator chain runs (annotation path, and restore).

    ai-gateway-controller renders the praxis stack (payload deployments,
    EnvoyFilter) and reconciles the annotated budget; ai-gateway-operator
    re-asserts the controller's replicas on reconcile; the RHOAI operator
    re-asserts ai-gateway-operator's. The whole chain must run for the
    annotation path to take effect, and it is restored here -- at its
    snapshotted replica counts -- after a hard-budget run, or an aborted one,
    scaled it down. Runs first, so the render every later task waits on is
    driven by a live controller.

    Once the chain runs again, the controller's drift resync re-asserts the
    annotated budget within ~5 minutes, so the hard-budget marker and the
    replica snapshot are removed from the MaasTenantConfig here: from this
    point the annotation is the truth again.

    Skipped on hard-budget activation: scale_extproc_operators takes the chain
    down once the praxis render is complete.
    """
    if is_hard_extproc_budget(args):
        return "Skipped: hard-budget run, the chain is scaled down after the render"

    return restore_extproc_operator_chain(args)


@task
def configure_payload_processing(args, ctx):
    """Patch MaasTenantConfig with payload processing scaling/resource config.

    Non-None values are set on the CR; None values are removed (null in merge patch).
    """
    if not args.activate:
        return "Skipped: praxis is being deactivated"

    cfg = args.payload_processing_config
    if not cfg:
        return "No payload processing config to apply"

    payload_processing = {}

    payload_processing["replicas"] = cfg.get("replicas")

    limits = {}
    if cfg.get("cpu_limit") is not None:
        limits["cpu"] = str(cfg["cpu_limit"])
    if cfg.get("memory_limit") is not None:
        limits["memory"] = str(cfg["memory_limit"])

    requests = {}
    if cfg.get("cpu_request") is not None:
        requests["cpu"] = str(cfg["cpu_request"])
    if cfg.get("memory_request") is not None:
        requests["memory"] = str(cfg["memory_request"])

    if limits or requests:
        resources = {}
        if limits:
            limits.setdefault("cpu", None)
            limits.setdefault("memory", None)
            resources["limits"] = limits
        else:
            resources["limits"] = None
        if requests:
            requests.setdefault("cpu", None)
            requests.setdefault("memory", None)
            resources["requests"] = requests
        else:
            resources["requests"] = None
        payload_processing["resources"] = resources
    else:
        payload_processing["resources"] = None

    # payloadPreProcessing and payloadProcessing share the same schema and must be
    # identically configured
    patch = json.dumps(
        {
            "spec": {
                "payloadPreProcessing": payload_processing,
                "payloadProcessing": payload_processing,
            }
        }
    )

    oc(
        "patch",
        "maastenantconfig",
        args.tenant_name,
        "-n",
        args.tenant_namespace,
        "--type=merge",
        "-p",
        patch,
    )

    return (
        f"Patched MaasTenantConfig {args.tenant_name} "
        f"payloadPreProcessing/payloadProcessing: {payload_processing}"
    )


@task
def toggle_annotation(args, ctx):
    """Annotate MaasTenantConfig with praxis or ipp payload-processing-type.

    Praxis is also the operator default when the annotation is absent; annotating
    with ipp opts back into the previous payload processing.
    """
    value = PRAXIS_ANNOTATION_VALUE if args.activate else IPP_ANNOTATION_VALUE
    oc(
        "annotate",
        "maastenantconfig",
        args.tenant_name,
        "-n",
        args.tenant_namespace,
        f"{ANNOTATION_KEY}={value}",
        "--overwrite",
    )
    return f"Set {ANNOTATION_KEY}={value} on {args.tenant_name}"


@task
def set_extproc_max_requests(args, ctx):
    """Annotate MaasTenantConfig with the ExtProc concurrency budget.

    The budget is enforced by Envoy circuit breakers on the ext_proc clusters:
    above it, requests are shed with an instant empty HTTP 500 *before* auth
    (ext_proc_error gRPC 14, reset_reason: overflow). With the default budget
    of 8, throughput is pinned at 8 / extproc_latency regardless of user count.

    The controller writes the annotated value into all four limits (max_requests,
    max_pending_requests, max_connections, max_concurrent_streams) on all ext_proc
    clusters. The annotation is only read on reconcile, which for annotation-only
    changes may wait for the controller resync -- verify_extproc_limits waits for
    the effective config to catch up.

    Hard-budget runs (values above the controller ceiling) annotate the ceiling
    instead: out-of-range values are silently rejected by the controller
    (fallback to the default 8), so an operator restore mid-run must find a
    valid annotation and degrade the budget to a known-good 1024, never to 8.
    The real budget is applied to the EnvoyFilter by patch_extproc_envoyfilter.
    """
    if not args.activate:
        return "Skipped: praxis is being deactivated (annotation left as-is)"
    if args.extproc_max_requests is None:
        return "Skipped: no extproc_max_requests configured, keeping operator default"

    from projects.ag_praxis.toolbox.capture_maas_praxis.main import (
        EXTPROC_MAX_REQUESTS_ANNOTATION_KEY,
    )

    annotation_value = args.extproc_max_requests
    if is_hard_extproc_budget(args):
        annotation_value = MAX_EXTPROC_MAX_REQUESTS

    oc(
        "annotate",
        "maastenantconfig",
        args.tenant_name,
        "-n",
        args.tenant_namespace,
        f"{EXTPROC_MAX_REQUESTS_ANNOTATION_KEY}={annotation_value}",
        "--overwrite",
    )
    return f"Set {EXTPROC_MAX_REQUESTS_ANNOTATION_KEY}={annotation_value} on {args.tenant_name}"


@task
def apply_podmonitors(args, ctx):
    """Create the PodMonitor that exposes the gateway Envoy metrics.

    One monitor, in the ingress namespace:

    - praxis-gateway-envoy: the gateway pods' istio-proxy serves its merged
      stats on container port 15020 ("metrics", /stats/prometheus) — Envoy
      stats (what Istio's stats_matcher lets through), istio_agent_* and the
      kuadrant wasm-shim counters (kuadrant_allowed/denied/errors — the
      auth-stage outcomes). The platform's own
      maas-default-gateway-metrics PodMonitor scrapes the same port but only
      the istio_* request families survive in Prometheus.

    It is picked up by the system Prometheus (prometheus-k8s):
    openshift-ingress is a platform namespace, so UWM cannot scrape it (it
    excludes openshift.io/cluster-monitoring-labeled namespaces) but the
    system Prometheus takes every PodMonitor there. The series then reach
    thanos-querier, which is what the kube-burner capture group
    (config.d/prom.yaml: gateway_envoy) queries.

    Without it those captures silently return nothing --
    verify_podmonitors fails the run instead if the series never appear.
    Removed on deactivation by delete_podmonitors.

    The former praxis-extproc-payload PodMonitor (payload pods' 9090
    praxis_extproc_* metrics) was dropped: its endpoints were never scrapable
    by the system Prometheus on OCP 4.21 (metrics_auth 401 on
    payload-pre-processing, blank Content-Type rejected by Prometheus 3 on
    payload-processing — Finding 6 of
    orchestration/poc/maas-praxis-500-ext-proc-overflow.md).
    """
    if not args.activate:
        return "Skipped: praxis is being deactivated"

    import yaml

    from projects.core.dsl.template import render_template
    from projects.core.dsl.utils.k8s import oc_apply

    src_dir = args.artifact_dir / "src"
    src_dir.mkdir(parents=True, exist_ok=True)

    template_name = "gateway-podmonitor.yaml.j2"
    manifest = yaml.safe_load(
        render_template(
            template_name,
            context={
                "namespace": args.ingress_namespace,
                "gateway_name": args.gateway_name,
            },
        )
    )
    oc_apply(src_dir / template_name.removesuffix(".j2"), manifest)

    return f"Applied PodMonitor {manifest['metadata']['name']} in {args.ingress_namespace}"


@task
def delete_podmonitors(args, ctx):
    """Remove the gateway PodMonitor when deactivating praxis."""
    if args.activate:
        return "Skipped: praxis is being activated (PodMonitor stays)"

    oc(
        "delete",
        "podmonitor",
        GATEWAY_PODMONITOR_NAME,
        "-n",
        args.ingress_namespace,
        "--ignore-not-found",
    )
    return f"Deleted PodMonitor {GATEWAY_PODMONITOR_NAME} from {args.ingress_namespace}"


def apply_auth_timeout(
    desired,
    *,
    kuadrant_namespace: str,
    gateway_name: str,
    ingress_namespace: str,
):
    """Set, replace or remove AUTH_SERVICE_TIMEOUT on the kuadrant operator's Subscription.

    The mechanics of set_auth_timeout (and of ensure_maas_default's reset),
    shared by both. Returns a result string, or (False, message) when a step
    is still in flight -- the callers are @retry tasks that poll on it.
    """
    deployment = find_kuadrant_operator(kuadrant_namespace)
    deploy_name = deployment["metadata"]["name"]

    subscription = find_operator_subscription(deployment)
    sub_ref = f"{subscription['metadata']['namespace']}/{subscription['metadata']['name']}"

    env = (subscription.get("spec", {}).get("config") or {}).get("env") or []
    sub_current = next(
        (entry.get("value") for entry in env if entry.get("name") == AUTH_SERVICE_TIMEOUT), None
    )

    if sub_current == desired and desired is None:
        return f"{AUTH_SERVICE_TIMEOUT} already unset on {sub_ref} (platform baseline in effect)"

    patched = sub_current != desired
    if patched:
        _patch_subscription_auth_timeout(subscription, desired)

    # Wait for OLM to propagate to the Deployment before firing the reconcile:
    # the old operator pod would regenerate the EnvoyFilter with the old value.
    # A removal waits for the Deployment to leave the overridden value -- it
    # either disappears or reverts to the platform (CSV) baseline.
    deployment = oc_get_json("deployment", name=deploy_name, namespace=kuadrant_namespace)
    entry = _deployment_env_entry(deployment, AUTH_SERVICE_TIMEOUT)
    effective = entry.get("value") if entry else None

    if desired is not None:
        propagated = effective == desired
        detail = f"expected {desired!r}, the Deployment still shows {effective!r}"
    else:
        propagated = effective != sub_current
        detail = f"the Deployment still shows the removed value {effective!r}"

    if not propagated:
        return False, (
            f"OLM has not propagated {AUTH_SERVICE_TIMEOUT} to {deploy_name} yet: {detail}"
        )

    result = oc(
        "rollout",
        "status",
        f"deployment/{deploy_name}",
        "-n",
        kuadrant_namespace,
        "--timeout=300s",
        check=False,
    )
    if result.returncode != 0:
        return False, (
            f"kuadrant operator rollout of {deploy_name} not finished: {result.stderr.strip()}"
        )

    # Trigger the kuadrant reconcile that regenerates the wasm-shim EnvoyFilter
    # (also fired without a patch, to recover a stale EnvoyFilter from an
    # earlier aborted run).
    from datetime import UTC, datetime

    oc(
        "annotate",
        "gateway",
        gateway_name,
        "-n",
        ingress_namespace,
        f"{RECONCILE_TRIGGER_ANNOTATION}={datetime.now(UTC).isoformat()}",
        "--overwrite",
    )

    change = (
        f"{sub_current or 'unset'} -> {desired or 'unset'}" if patched else f"already {desired}"
    )
    return (
        f"{AUTH_SERVICE_TIMEOUT} {change} on Subscription {sub_ref}, operator rolled out, "
        "gateway reconcile triggered"
    )


@retry(attempts=10, delay=20, backoff=1.0)
@task
def set_auth_timeout(args, ctx):
    """Set AUTH_SERVICE_TIMEOUT on the kuadrant operator's OLM Subscription.

    The kuadrant operator bakes the auth-service timeout (RHCL default 200ms,
    failureMode deny: an overrun becomes an empty-details HTTP 500/503,
    RHOAIENG-71638) into every wasm-shim EnvoyFilter it generates -- no CR
    exposes it. The env var is the only lever (Red Hat's documented workaround
    for the known issue sets it to 2s), and the operator Deployment is itself
    OLM-reconciled, so the value is set on the governing Subscription's
    spec.config.env: OLM propagates it to the Deployment and rolls the
    operator. Every level stays reconcile-safe (Subscription -> Deployment ->
    EnvoyFilter), unlike a manual EnvoyFilter patch, which any kuadrant
    reconcile reverts.

    After OLM propagation, the Gateway (the EnvoyFilter's owner) is annotated
    to trigger the kuadrant reconcile that regenerates the EnvoyFilter -- the
    operator only rewrites it on reconcile, not on its own restart.
    Deactivation and auth_timeout=None remove forge's override from the
    Subscription: the platform baseline applies again (the operator's built-in
    default, or the CSV-configured value when the product sets one). The
    effective value is verified against the gateway's live listener config
    (verify_auth_timeout).

    Retry-safe: a re-run finds the Subscription already configured, waits for
    the remaining OLM propagation, and only re-fires the reconcile trigger.
    """
    desired = args.auth_timeout if args.activate else None

    return apply_auth_timeout(
        desired,
        kuadrant_namespace=args.kuadrant_namespace,
        gateway_name=args.gateway_name,
        ingress_namespace=args.ingress_namespace,
    )


@retry(attempts=60, delay=10, backoff=1.0)
@task
def wait_for_deployment_images(args, ctx):
    """Wait for payload-processing deployments to reflect the praxis toggle."""
    for deploy_name in DEPLOYMENTS_TO_CHECK:
        deploy = oc_get_json(
            "deployment",
            name=deploy_name,
            namespace=args.ingress_namespace,
            ignore_not_found=True,
        )
        if deploy is None:
            if args.activate:
                return False, f"{deploy_name} does not exist yet"
            continue

        containers = (
            deploy.get("spec", {}).get("template", {}).get("spec", {}).get("containers", [])
        )
        images = [c.get("image", "") for c in containers]
        has_praxis = any("praxis" in img for img in images)

        if args.activate and not has_praxis:
            return False, f"{deploy_name} does not yet have praxis image: {images}"
        if not args.activate and has_praxis:
            return False, f"{deploy_name} still has praxis image: {images}"

        ready = deploy.get("status", {}).get("readyReplicas", 0)
        desired = deploy.get("spec", {}).get("replicas", 1)
        if ready < desired:
            return False, f"{deploy_name} not ready yet ({ready}/{desired} replicas)"

    action = "activated" if args.activate else "deactivated"
    return f"Praxis {action}: all deployments ready with expected images"


@retry(attempts=30, delay=10, backoff=1.0)
@task
def scale_extproc_operators(args, ctx):
    """Scale the ext_proc operator chain to zero (hard-budget runs only).

    A budget above the controller ceiling cannot be annotated: the controller
    silently rejects out-of-range values (fallback to the default 8). It is
    applied by patching the rendered EnvoyFilter directly -- but the controller
    re-asserts its render on a 5-minute drift resync, ai-gateway-operator
    re-asserts the controller's replicas on reconcile, and the RHOAI operator
    re-asserts ai-gateway-operator's, so the whole chain goes down first,
    outermost reverter first. Runs after wait_for_deployment_images:
    everything the activation needs from the controllers is rendered by then.
    Model registration later in the orchestration only needs maas-controller,
    which stays up -- but ExternalModel registration does need
    ai-gateway-controller and cannot run while the chain is down.

    Before scaling, the chain's replica counts are snapshotted on the
    MaasTenantConfig (see record_extproc_operator_replicas) so the restore
    brings rhods-operator back at its 3 leader-elected replicas, not 1. Once
    the chain is down, the hard budget is marked too
    (see mark_extproc_hard_budget) so the capture reports compare the effective
    circuit breakers against the hand-applied value, not the clamped annotation.

    The benchmark is unprotected against anything scaling the chain back up
    mid-run: the controller's drift resync would re-assert the annotated ceiling
    within ~5 minutes. The next non-hard invocation restores the chain
    (ensure_extproc_operators) and the controller re-asserts the annotation.
    """
    if not is_hard_extproc_budget(args):
        return "Skipped: budget within the annotation range, operators stay up"

    chain = extproc_reconcile_chain(args)
    record_extproc_operator_replicas(chain, args.tenant_namespace, args.tenant_name)

    result = reconcile_extproc_operators(chain, running=False)
    if isinstance(result, tuple):
        return result

    return (
        result
        + "; "
        + mark_extproc_hard_budget(
            args.tenant_namespace, args.tenant_name, args.extproc_max_requests
        )
    )


@task
def patch_extproc_envoyfilter(args, ctx):
    """Hand-apply the ExtProc budget to the rendered EnvoyFilter (hard-budget runs).

    With the operator chain down (scale_extproc_operators), the EnvoyFilter CR
    is inert YAML: patching the circuit breakers on its ext_proc CLUSTER
    entries is not fought by any reconcile. istiod only consumes EnvoyFilters
    -- it renders the patched CR into the gateway's live config and pushes
    within seconds; verify_extproc_limits confirms against the live config,
    which also catches a mid-run operator restore (the re-asserted ceiling
    would mismatch the expected budget).
    """
    if not is_hard_extproc_budget(args):
        return "Skipped: budget within the annotation range"

    manifest = find_extproc_envoyfilter(args.ingress_namespace)
    name = manifest["metadata"]["name"]
    ops, clusters = build_extproc_envoyfilter_patch(
        manifest.get("spec", {}).get("configPatches"), args.extproc_max_requests
    )
    oc(
        "patch",
        "envoyfilter",
        name,
        "-n",
        args.ingress_namespace,
        "--type",
        "json",
        "-p",
        json.dumps(ops),
    )
    return (
        f"Patched EnvoyFilter {name}: ExtProc budget {args.extproc_max_requests} "
        f"on {', '.join(clusters)}"
    )


@task
def bump_hot_path_pods(args, ctx):
    """Delete the pods of the gateway-side hot-path deployments.

    The deployments recreate their pods, so each benchmark endpoint starts from fresh
    pods (no leftover connection pools, auth caches or log windows from previous runs).
    Runs after wait_for_deployment_images so it does not race the operator's image roll.
    """
    from projects.ag_praxis.toolbox.capture_maas_praxis.main import build_hot_path_targets

    ctx.hot_path_targets = build_hot_path_targets(
        args.ingress_namespace, args.kuadrant_namespace, args.gateway_name
    )

    for target in ctx.hot_path_targets:
        oc(
            "delete",
            "pod",
            "-l",
            target.selector,
            "-n",
            target.namespace,
            "--ignore-not-found",
        )

    names = ", ".join(f"{t.name} ({t.namespace})" for t in ctx.hot_path_targets)
    return f"Bumped pods of: {names}"


@retry(attempts=60, delay=10, backoff=1.0)
@task
def wait_hot_path_deployments_ready(args, ctx):
    """Wait for all hot-path deployments to be ready after the bump."""
    not_ready = []
    for target in ctx.hot_path_targets:
        deploy = oc_get_json(
            "deployment",
            name=target.name,
            namespace=target.namespace,
            ignore_not_found=True,
        )
        if deploy is None:
            not_ready.append(f"{target.name} does not exist in {target.namespace}")
            continue

        ready = deploy.get("status", {}).get("readyReplicas", 0)
        desired = deploy.get("spec", {}).get("replicas", 1)
        if ready < desired:
            not_ready.append(f"{target.name} not ready yet ({ready}/{desired} replicas)")

    if not_ready:
        return False, "; ".join(not_ready)
    return "All hot-path deployments ready after bump"


@retry(attempts=60, delay=10, backoff=1.0)
@task
def wait_authorino_ready(args, ctx):
    """Wait for the Authorino CR to report Ready after the pod bump."""
    resource = oc_get_json(
        "authorino",
        name="authorino",
        namespace=args.kuadrant_namespace,
        ignore_not_found=True,
    )
    if resource is None:
        return False, "authorino CR not found"

    for condition in resource.get("status", {}).get("conditions", []):
        if condition.get("type") == "Ready" and condition.get("status") == "True":
            return "Authorino CR is Ready"

    return False, "authorino CR not Ready yet"


@retry(attempts=60, delay=10, backoff=1.0)
@task
def wait_limitador_ready(args, ctx):
    """Wait for the Limitador CR to report Ready after the pod bump."""
    resource = oc_get_json(
        "limitador",
        name="limitador",
        namespace=args.kuadrant_namespace,
        ignore_not_found=True,
    )
    if resource is None:
        return False, "limitador CR not found"

    for condition in resource.get("status", {}).get("conditions", []):
        if condition.get("type") == "Ready" and condition.get("status") == "True":
            return "Limitador CR is Ready"

    return False, "limitador CR not Ready yet"


@retry(attempts=60, delay=10, backoff=1.0)
@task
def verify_extproc_limits(args, ctx):
    """Verify the effective ExtProc circuit-breaker limits on the live gateway.

    Ground truth is the gateway pod's Envoy config_dump, not the CRs: an
    out-of-range annotation value silently falls back to the default 8, and
    annotation-only changes may wait for the controller resync before being
    reconciled into the EnvoyFilter. Fails the run if the budget never takes
    effect, instead of letting the benchmark silently run against a budget
    that sheds all traffic above 8 concurrent requests.

    Envoy stats must NOT be used for this check: Istio's stats_matcher means
    most stats are never instantiated, so "no output" is indistinguishable
    from "not configured". config_dump is unaffected.
    """
    if not args.activate or args.extproc_max_requests is None:
        return "Skipped: no extproc budget to verify"

    from projects.ag_praxis.toolbox.capture_maas_praxis.main import (
        EXTPROC_VERIFIED_FIELDS,
        extract_extproc_cluster_limits,
        fetch_gateway_config_dump,
    )

    try:
        config_dump = fetch_gateway_config_dump(args.ingress_namespace, args.gateway_name)
    except RuntimeError as exc:
        return False, str(exc)

    limits = extract_extproc_cluster_limits(config_dump)
    if not limits:
        return False, "No extproc clusters in the gateway Envoy config yet"

    expected = args.extproc_max_requests
    problems = []
    seen = []
    for name, data in sorted(limits.items()):
        entries = data["limits"]
        # A threshold_entries count greater than one means a botched MERGE
        # appended to the repeated field -- the original limits may still be
        # in force.
        if not entries:
            if "payload" in name:
                problems.append(f"{name}: no circuit_breakers thresholds")
            continue

        seen.append(name)
        cluster_problems = []
        for entry in entries:
            mismatched = {
                field: entry.get(field)
                for field in EXTPROC_VERIFIED_FIELDS
                if entry.get(field) is not None and entry[field] != expected
            }
            if mismatched:
                cluster_problems.append(f"limits={entries}")
                break
        if data["threshold_entries"] > 1:
            cluster_problems.append(f"threshold_entries={data['threshold_entries']}")

        # The h2 stream cap the controller renders alongside the thresholds
        # (and the hard-budget patch mirrors); None on configs without it.
        streams = data.get("max_concurrent_streams")
        if streams is not None and streams != expected:
            cluster_problems.append(f"max_concurrent_streams={streams}")

        if "payload" in name and cluster_problems:
            problems.append(f"{name}: {'; '.join(cluster_problems)}")

    if problems:
        return False, (
            f"ExtProc budget not in effect (expected {expected}): " + "; ".join(problems)
        )
    if not seen:
        return False, "No extproc cluster carries circuit_breakers thresholds yet"

    return f"ExtProc budget {expected} in effect on: {', '.join(sorted(seen))}"


@retry(attempts=30, delay=10, backoff=1.0)
@task
def verify_auth_timeout(args, ctx):
    """Verify the effective auth-service timeout on the live gateway.

    Ground truth is the gateway pod's listener config_dump, not the
    Subscription or the operator Deployment: after an AUTH_SERVICE_TIMEOUT
    change OLM must propagate and roll the operator, the wasm-shim EnvoyFilter
    must be regenerated (triggered by the Gateway annotation in
    set_auth_timeout) and istiod must push the new listeners -- all before the
    timeout takes effect. Fails the run if it never does, instead of silently
    benchmarking with the default.

    Envoy stats must NOT be used for this check: Istio's stats_matcher means
    most stats are never instantiated, so "no output" is indistinguishable
    from "not configured". The config_dump is unaffected.
    """
    if not args.activate or args.auth_timeout is None:
        return "Skipped: no auth timeout to verify"

    from projects.ag_praxis.toolbox.capture_maas_praxis.main import (
        WASM_SHIM_AUTH_SERVICE,
        extract_wasm_shim_services,
        fetch_gateway_config_dump,
    )

    try:
        config_dump = fetch_gateway_config_dump(
            args.ingress_namespace, args.gateway_name, resource="dynamic_listeners"
        )
    except RuntimeError as exc:
        return False, str(exc)

    services = extract_wasm_shim_services(config_dump)
    if not services:
        return False, "No kuadrant wasm shim configuration in the gateway listeners yet"

    service = services.get(WASM_SHIM_AUTH_SERVICE)
    if not isinstance(service, dict) or "timeout" not in service:
        return False, f"The shim has no {WASM_SHIM_AUTH_SERVICE} timeout: {service!r}"

    effective = service["timeout"]
    if effective != args.auth_timeout:
        return (
            False,
            f"auth-service timeout is {effective!r}, expected {args.auth_timeout!r} "
            "(EnvoyFilter not regenerated yet -- operator rollout, kuadrant reconcile "
            "or istiod push pending)",
        )

    return f"auth-service timeout {effective} in effect on the gateway"


def _query_thanos(promql: str) -> list[dict]:
    """Instant-query thanos-querier with a short-lived prometheus-k8s SA token.

    Resolves the querier's route, mints a 10-minute token for the
    prometheus-k8s service account, and curls the query API -- no kube-burner
    capture, no extra pod: the whole probe is two oc calls and one curl.

    A Bearer token is required even though the runner authenticates to the
    API server with client certificates: the thanos query API accepts only
    Bearer auth, and the API server's service proxy does not forward
    credentials (verified live on kpouget-llmd, 2026-11-24: /-/ready answers
    OK through the proxy but /api/v1/query returns 401 with the client-cert
    kubeconfig). The minted token reaches curl on stdin (-H @- reads header
    lines from stdin), so it never appears in command text or logs.

    Raises RuntimeError on any failure so callers decide the policy (the
    verification task retries, missing series are reported separately).
    """
    from projects.core.dsl import shell

    route = oc(
        "get",
        "route",
        "thanos-querier",
        "-n",
        "openshift-monitoring",
        "-o",
        "jsonpath={.spec.host}",
    )
    host = route.stdout.strip()
    if not host:
        raise RuntimeError("Failed to resolve the thanos-querier route")

    token = oc(
        "create",
        "token",
        "prometheus-k8s",
        "-n",
        "openshift-monitoring",
        "--duration=10m",
        log_stdout=False,  # the token is a credential: never log it
    ).stdout.strip()
    if not token:
        raise RuntimeError("Failed to mint a prometheus-k8s service-account token")

    result = shell.run(
        [
            "curl",
            "-sk",
            "--max-time",
            "30",
            "-H",
            "@-",
            f"https://{host}/api/v1/query",
            "--data-urlencode",
            f"query={promql}",
        ],
        shell=False,
        input_text=f"Authorization: Bearer {token}\n",
        timeout_seconds=60,
    )
    if result.returncode != 0:
        raise RuntimeError(f"thanos-querier query failed (rc={result.returncode})")

    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Unexpected response from thanos-querier: {exc}") from exc

    if payload.get("status") != "success":
        raise RuntimeError(f"thanos-querier query error: {payload.get('error', payload)}")
    return payload.get("data", {}).get("result", [])


@retry(attempts=8, delay=20, backoff=1.0)
@task
def verify_podmonitors(args, ctx):
    """Verify the gateway PodMonitor's series are being scraped (thanos query).

    One instant query against thanos-querier -- through its route,
    authenticated with a short-lived prometheus-k8s service-account token
    (see _query_thanos) -- requiring one live series: envoy_server_live.
    The check is strict: it catches wiring bugs -- PodMonitor not picked up,
    target port unreachable -- and an empty capture group at the end of the
    test would look like "no traffic" instead of "not scraped".

    The series are scraped by the system Prometheus (prometheus-k8s), not
    UWM: openshift-ingress is a platform namespace
    (openshift.io/cluster-monitoring label), which the system Prometheus
    requires and UWM excludes. The retry window covers the
    prometheus-operator picking up the PodMonitor, the config reload and
    the first scrapes -- but not exceptions raised by the thanos-querier
    route lookup itself (a transient API server error fails the task on
    the first attempt). The whole check can be skipped with the
    verify_podmonitors entrypoint parameter.
    """
    if not args.activate:
        return "Skipped: praxis is being deactivated"

    if not args.verify_podmonitors:
        return "Skipped: PodMonitor verification disabled (verify_podmonitors=False)"

    description = f"gateway envoy stats (PodMonitor {GATEWAY_PODMONITOR_NAME})"
    promql = (
        f'count(envoy_server_live{{namespace="{args.ingress_namespace}", container="istio-proxy"}})'
    )

    try:
        results = _query_thanos(promql)
    except RuntimeError as exc:
        return False, f"Cannot query thanos-querier: {exc}"
    if not results:
        return False, (
            "Series not visible in thanos-querier: "
            + description
            + " (PodMonitor not picked up by the system Prometheus, or the "
            "target port unreachable)"
        )

    return f"PodMonitor scraped and visible: {description}"


@task
def log_deployment_status(args, ctx):
    """Log the current status of payload-processing deployments."""
    oc(
        "get",
        "deployments",
        "-n",
        args.ingress_namespace,
        "-owide",
        log_stdout=True,
    )
    return "Logged deployment status"


@always
@task
def capture_state(args, ctx):
    """Capture MaaS praxis state for debugging (runs even on failure)."""
    from projects.ag_praxis.toolbox.capture_maas_praxis import main as capture_maas_praxis_command

    capture_maas_praxis_command.run(
        ingress_namespace=args.ingress_namespace,
        tenant_namespace=args.tenant_namespace,
        tenant_name=args.tenant_name,
        kuadrant_namespace=args.kuadrant_namespace,
        gateway_name=args.gateway_name,
    )
    return "Captured MaaS praxis state"


if __name__ == "__main__":
    run.main()
