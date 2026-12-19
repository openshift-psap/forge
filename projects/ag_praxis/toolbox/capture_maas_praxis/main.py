from __future__ import annotations

import base64
import gzip
import json
import logging
from dataclasses import dataclass
from pathlib import Path

import yaml

from projects.core.dsl import entrypoint, execute_tasks, task
from projects.core.dsl.utils.k8s import oc, oc_get_json

logger = logging.getLogger("DSL")

GATEWAY_NAME_LABEL = "gateway.networking.k8s.io/gateway-name"

# ExtProc concurrency budget: the annotation read by ai-gateway-controller, the
# fields the controller writes into the Envoy circuit breakers, and the operator
# default applied when the annotation is absent or out of range (silently -- not
# clamped). Shared with enable_maas_praxis, which sets and verifies the budget.
EXTPROC_MAX_REQUESTS_ANNOTATION_KEY = "maas.opendatahub.io/experimental-extproc-max-requests"
OPERATOR_DEFAULT_EXTPROC_MAX_REQUESTS = 8
# Threshold fields the controller's render (configureExtProcConcurrency) writes
# into circuit_breakers.thresholds. The fourth limit it renders -- h2
# max_concurrent_streams -- lives under typed_extension_protocol_options in the
# live Envoy config, not in the thresholds, so it is captured and verified
# separately (see extract_extproc_cluster_limits / verify_extproc_limits).
EXTPROC_CIRCUIT_BREAKER_FIELDS = (
    "max_requests",
    "max_pending_requests",
    "max_connections",
)
EXTPROC_VERIFIED_FIELDS = EXTPROC_CIRCUIT_BREAKER_FIELDS

# Live-config path of the h2 stream cap, under the cluster's
# typed_extension_protocol_options.
EXTPROC_H2_STREAMS_PATH = (
    "typed_extension_protocol_options",
    "envoy.extensions.upstreams.http.v3.HttpProtocolOptions",
    "explicit_http_config",
    "http2_protocol_options",
    "max_concurrent_streams",
)

# Forge-owned marker for a hand-applied ExtProc budget above the controller
# ceiling (set by enable_maas_praxis while the operator chain is scaled down).
# It is what the effective limits are compared against while it is present:
# the platform annotation cannot carry the value (out-of-range values are
# silently rejected by the controller, falling back to the default 8), so it is
# clamped to the ceiling instead and the real budget lives here.
EXTPROC_HARD_BUDGET_ANNOTATION_KEY = "praxis.forge/extproc-hard-budget"

# The kuadrant wasm shim running on the gateway. Its configuration is a compact
# JSON string embedded in the EnvoyFilter CR the kuadrant operator generates
# and in the gateway's live listener config; the "services" key holds the
# auth/ratelimit hop settings (endpoint, failureMode, timeout). Shared with
# enable_maas_praxis, which sets the auth-service timeout through the kuadrant
# operator's AUTH_SERVICE_TIMEOUT env var and verifies it.
# Since rhcl-operator 1.5, the operator wraps that JSON string in a
# {"data": "<base64 gzip>", "encoding": "gzip+base64"} envelope -- the plain
# form is still emitted by earlier versions (see _decode_wasm_shim_config).
WASM_SHIM_AUTH_SERVICE = "auth-service"
WASM_SHIM_CONFIG_PREFIX = '{"actionSets":'
WASM_SHIM_WRAPPER_PREFIX = '{"data":'
WASM_SHIM_WRAPPER_ENCODING = "gzip+base64"


@dataclass(frozen=True)
class DeploymentTarget:
    """A deployment to capture: name, namespace, pod selector and dedicated artifact directory."""

    name: str
    namespace: str
    selector: str
    dirname: str
    # Cap on `oc logs --tail`: None captures everything (hot-path pods are
    # bumped fresh before each benchmark, so their logs are bounded by one
    # window); control-plane pods are not bumped, so their logs are capped.
    log_tail: int | None = None

    def artifact_dir(self, artifacts_root: Path) -> Path:
        """Return the dedicated artifact directory of this component."""
        return artifacts_root / self.dirname


def _capture(description: str, path, *command: str) -> str:
    try:
        result = oc(*command, check=False, log_stdout=False, log_stderr=False, stdout_dest=path)
    except Exception as exc:
        logger.warning("Failed to capture %s: %s", description, exc)
        return f"Failed to capture {description}"
    if result.returncode:
        logger.warning(
            "Failed to capture %s (oc exited with status %d)", description, result.returncode
        )
        return f"Failed to capture {description}"
    return f"Captured {description} to {path}"


def _resolve_gateway_deployment_name(gateway_name: str, namespace: str) -> str:
    """Resolve the deployment backing a Gateway (name is '{gateway}-{gatewayclass}')."""
    deployments = oc_get_json(
        "deployment",
        selector=f"{GATEWAY_NAME_LABEL}={gateway_name}",
        namespace=namespace,
        ignore_not_found=True,
    )
    items = (deployments or {}).get("items", [])
    if not items:
        logger.warning(
            "No deployment found for gateway %s in namespace %s, falling back to its name",
            gateway_name,
            namespace,
        )
        return gateway_name
    return items[0]["metadata"]["name"]


@entrypoint
def run(
    *,
    ingress_namespace: str = "openshift-ingress",
    tenant_namespace: str = "models-as-a-service",
    tenant_name: str = "default-tenant",
    aigateway_name: str = "default-aigateway",
    kuadrant_namespace: str = "kuadrant-system",
    gateway_name: str = "maas-default-gateway",
    applications_namespace: str = "redhat-ods-applications",
    infra_namespace: str = "redhat-ai-gateway-infra",
):
    """Capture the state of the inference hot-path deployments for debugging.

    Covers the payload-processing deployments, the MaaS gateway, and the kuadrant
    auth/ratelimiting backends (authorino, limitador), plus the MaaS control-plane
    (maas-controller, maas-api), the MaasTenantConfig, the AIGateway, the
    AuthPolicies/AuthConfigs, and the effective ExtProc circuit-breaker limits and
    kuadrant wasm shim service settings from the gateway's live Envoy config.
    The final task condenses the observed praxis configuration into
    artifacts/praxis_state_summary.json (ext_proc budget, identity-metrics flag,
    wasm shim services, authorino settings, control-plane images) -- the input of
    the 500-cliff postprocess report.

    Each component's files are saved in a dedicated directory under the artifacts
    directory (e.g. artifacts/authorino/deployment.yaml), with its pod logs under
    a logs/ subdirectory.

    Args:
        ingress_namespace: Namespace where the gateway and payload-processing deployments live.
        tenant_namespace: Namespace of the MaasTenantConfig resource.
        tenant_name: Name of the MaasTenantConfig resource.
        aigateway_name: Name of the cluster-scoped AIGateway resource.
        kuadrant_namespace: Namespace where the authorino and limitador deployments live.
        gateway_name: Name of the MaaS Gateway resource.
        applications_namespace: Namespace of the maas-controller deployment.
        infra_namespace: Namespace of the maas-api deployment.
    """
    return execute_tasks(locals())


def build_hot_path_targets(
    ingress_namespace: str, kuadrant_namespace: str, gateway_name: str
) -> list[DeploymentTarget]:
    """Build the list of inference hot-path deployments (payload extprocs, gateway, kuadrant backends)."""
    return [
        DeploymentTarget(
            name="payload-processing",
            namespace=ingress_namespace,
            selector="app=payload-processing",
            dirname="payload-processing",
        ),
        DeploymentTarget(
            name="payload-pre-processing",
            namespace=ingress_namespace,
            selector="app=payload-pre-processing",
            dirname="payload-pre-processing",
        ),
        DeploymentTarget(
            name=_resolve_gateway_deployment_name(gateway_name, ingress_namespace),
            namespace=ingress_namespace,
            selector=f"{GATEWAY_NAME_LABEL}={gateway_name}",
            dirname="gateway",
        ),
        DeploymentTarget(
            name="authorino",
            namespace=kuadrant_namespace,
            selector="authorino-resource=authorino",
            dirname="authorino",
        ),
        DeploymentTarget(
            name="limitador-limitador",
            namespace=kuadrant_namespace,
            selector="app=limitador",
            dirname="limitador",
        ),
    ]


def build_control_plane_targets(
    applications_namespace: str, infra_namespace: str
) -> list[DeploymentTarget]:
    """Build the list of MaaS control-plane deployments (maas-controller, maas-api).

    Not on the request hot path, but their deployment details are the provenance
    record of the run -- the one-off image overrides (poc/maas-image-override.sh)
    and any RHOAI upgrade are only visible here. Their pods are not bumped before
    the benchmark, so their logs are captured with a bounded tail.
    """
    return [
        DeploymentTarget(
            name="maas-controller",
            namespace=applications_namespace,
            selector="control-plane=maas-controller",
            dirname="maas-controller",
            log_tail=2000,
        ),
        DeploymentTarget(
            name="maas-api",
            namespace=infra_namespace,
            selector="app.kubernetes.io/name=maas-api",
            dirname="maas-api",
            log_tail=2000,
        ),
    ]


@task
def resolve_capture_targets(args, ctx):
    """Resolve the deployments to capture (gateway deployment name is discovered by label)."""
    ctx.hot_path_deployments = build_hot_path_targets(
        args.ingress_namespace, args.kuadrant_namespace, args.gateway_name
    )
    ctx.control_plane_deployments = build_control_plane_targets(
        args.applications_namespace, args.infra_namespace
    )
    targets = [*ctx.hot_path_deployments, *ctx.control_plane_deployments]
    names = ", ".join(f"{t.name} ({t.namespace})" for t in targets)
    return f"Deployments to capture: {names}"


@task
def capture_overview(args, ctx):
    """Capture wide listing of pods and deployments in the ingress and kuadrant namespaces."""
    artifacts = args.artifact_dir / "artifacts"

    namespaces = {
        "ingress": args.ingress_namespace,
        "kuadrant": args.kuadrant_namespace,
        "applications": args.applications_namespace,
        "infra": args.infra_namespace,
    }
    results = []
    for dirname, namespace in namespaces.items():
        namespace_dir = artifacts / dirname
        namespace_dir.mkdir(parents=True, exist_ok=True)
        results.append(
            _capture(
                f"deployments wide listing ({namespace})",
                namespace_dir / "deployments_wide.txt",
                "get",
                "deployments",
                "-n",
                namespace,
                "-owide",
            )
        )
        results.append(
            _capture(
                f"pods wide listing ({namespace})",
                namespace_dir / "pods_wide.txt",
                "get",
                "pods",
                "-n",
                namespace,
                "-owide",
            )
        )
    return "; ".join(results)


@task
def capture_deployments(args, ctx):
    """Capture YAML, wide listing and describe output for each captured deployment."""
    artifacts = args.artifact_dir / "artifacts"

    results = []
    for target in [*ctx.hot_path_deployments, *ctx.control_plane_deployments]:
        target_dir = target.artifact_dir(artifacts)
        target_dir.mkdir(parents=True, exist_ok=True)
        results.append(
            _capture(
                f"{target.name} yaml",
                target_dir / "deployment.yaml",
                "get",
                "deployment",
                target.name,
                "-n",
                target.namespace,
                "-o",
                "yaml",
            )
        )
        results.append(
            _capture(
                f"{target.name} wide listing",
                target_dir / "deployment_wide.txt",
                "get",
                "deployment",
                target.name,
                "-n",
                target.namespace,
                "-owide",
            )
        )
        results.append(
            _capture(
                f"{target.name} describe",
                target_dir / "deployment_describe.txt",
                "describe",
                "deployment",
                target.name,
                "-n",
                target.namespace,
            )
        )
    return "; ".join(results)


@task
def capture_pods(args, ctx):
    """Capture YAML, status and describe output for the captured deployment pods."""
    artifacts = args.artifact_dir / "artifacts"

    results = []
    for target in [*ctx.hot_path_deployments, *ctx.control_plane_deployments]:
        target_dir = target.artifact_dir(artifacts)
        target_dir.mkdir(parents=True, exist_ok=True)
        results.append(
            _capture(
                f"{target.name} pods yaml",
                target_dir / "pods.yaml",
                "get",
                "pods",
                "-l",
                target.selector,
                "-n",
                target.namespace,
                "-o",
                "yaml",
            )
        )
        results.append(
            _capture(
                f"{target.name} pods status",
                target_dir / "pods.txt",
                "get",
                "pods",
                "-l",
                target.selector,
                "-n",
                target.namespace,
                "-owide",
            )
        )
        results.append(
            _capture(
                f"{target.name} pods describe",
                target_dir / "pods_describe.txt",
                "describe",
                "pods",
                "-l",
                target.selector,
                "-n",
                target.namespace,
            )
        )
    return "; ".join(results)


@task
def capture_pod_logs(args, ctx):
    """Capture logs for the captured deployment pods.

    `--tail=-1` is mandatory for the hot path: `oc logs` defaults to only the
    last 10 lines when a selector is given, which would truncate the gateway's
    Envoy access log — the record of every request the gateway rejected, and the
    only place where the failing filter is named (`%RESPONSE_CODE_DETAILS%`).

    No tail cap is needed there: the hot-path pods are bumped fresh before each
    benchmark endpoint, so the logs are bounded by one benchmark window. The
    control-plane pods (maas-controller, maas-api) are NOT bumped, so their logs
    are captured with the bounded tail of their target.
    """
    artifacts = args.artifact_dir / "artifacts"

    results = []
    for target in [*ctx.hot_path_deployments, *ctx.control_plane_deployments]:
        tail = f"--tail={target.log_tail}" if target.log_tail is not None else "--tail=-1"
        logs_dir = target.artifact_dir(artifacts) / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        results.append(
            _capture(
                f"{target.name} logs",
                logs_dir / "pods.log",
                "logs",
                "-l",
                target.selector,
                "-n",
                target.namespace,
                "--all-containers",
                "--prefix",
                tail,
            )
        )
        results.append(
            _capture(
                f"{target.name} previous logs",
                logs_dir / "pods_previous.log",
                "logs",
                "-l",
                target.selector,
                "-n",
                target.namespace,
                "--all-containers",
                "--prefix",
                "--previous",
                tail,
            )
        )
    return "; ".join(results)


@task
def capture_maas_tenant_config(args, ctx):
    """Capture the MaasTenantConfig resource."""
    artifacts = args.artifact_dir / "artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)

    results = []
    results.append(
        _capture(
            "MaasTenantConfig yaml",
            artifacts / "maastenantconfig.yaml",
            "get",
            "maastenantconfig",
            args.tenant_name,
            "-n",
            args.tenant_namespace,
            "-o",
            "yaml",
        )
    )
    results.append(
        _capture(
            "MaasTenantConfig describe",
            artifacts / "maastenantconfig_describe.txt",
            "describe",
            "maastenantconfig",
            args.tenant_name,
            "-n",
            args.tenant_namespace,
        )
    )
    return "; ".join(results)


@task
def capture_aigateway(args, ctx):
    """Capture the cluster-scoped AIGateway resource.

    The AIGateway owns the maas-controller Deployment and records the module
    releases of the installed RHOAI version in its status -- the provenance
    anchor tying the captured control-plane images to the platform version
    (the RHOAI version annotation and status.releases are only visible here).
    No credentials in an AIGateway, safe for artifacts.
    """
    artifacts = args.artifact_dir / "artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)

    results = [
        _capture(
            "AIGateway yaml",
            artifacts / "aigateway.yaml",
            "get",
            "aigateway",
            args.aigateway_name,
            "-o",
            "yaml",
        ),
        _capture(
            "AIGateway describe",
            artifacts / "aigateway_describe.txt",
            "describe",
            "aigateway",
            args.aigateway_name,
        ),
    ]
    return "; ".join(results)


@task
def capture_auth_policies(args, ctx):
    """Capture the gateway AuthPolicies, including the identity-metrics value.

    The AuthPolicy yaml records whether the identity response filter had its
    metric-label evaluation on or off during the run (platform.praxis.
    identity_metrics / ensure_identity_metrics) -- without it, runs are not
    comparable. The summary file extracts just that flag; the yaml is the
    robust record (no credentials in AuthPolicies, safe for artifacts).
    """
    artifacts = args.artifact_dir / "artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)

    results = [
        _capture(
            "AuthPolicies yaml (includes the identity-metrics flag)",
            artifacts / "authpolicies.yaml",
            "get",
            "authpolicy",
            "-n",
            args.ingress_namespace,
            "-o",
            "yaml",
        ),
        _capture(
            "AuthPolicy identity-metrics summary",
            artifacts / "authpolicy_identity_metrics.txt",
            "get",
            "authpolicy",
            "-n",
            args.ingress_namespace,
            "-o",
            "jsonpath={range .items[*]}{.metadata.name}: "
            'identity.metrics={.spec.defaults.rules.response.success.filters.identity.metrics}{"\\n"}{end}',
        ),
    ]
    return "; ".join(results)


@task
def capture_kuadrant_crs(args, ctx):
    """Capture the Authorino and Limitador CRs from the kuadrant namespace."""
    artifacts = args.artifact_dir / "artifacts" / "kuadrant"
    artifacts.mkdir(parents=True, exist_ok=True)

    results = []
    for kind in ("authorino", "limitador"):
        results.append(
            _capture(
                f"{kind} CR yaml",
                artifacts / f"{kind}.yaml",
                "get",
                kind,
                kind,
                "-n",
                args.kuadrant_namespace,
                "-o",
                "yaml",
            )
        )
        results.append(
            _capture(
                f"{kind} CR describe",
                artifacts / f"{kind}_describe.txt",
                "describe",
                kind,
                kind,
                "-n",
                args.kuadrant_namespace,
            )
        )
    return "; ".join(results)


@task
def capture_extproc_limits(args, ctx):
    """Capture the effective ExtProc circuit-breaker limits from the live gateway.

    Ground truth for the ext_proc concurrency budget is the gateway pod's Envoy
    config_dump, not the CRs: out-of-range annotation values silently fall back
    to the operator default, and reconciles can revert patches. Only the
    extracted circuit-breaker section is persisted -- never the full config_dump.
    """
    artifacts = args.artifact_dir / "artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)

    try:
        config_dump = fetch_gateway_config_dump(args.ingress_namespace, args.gateway_name)
    except RuntimeError as exc:
        logger.warning("Failed to fetch the gateway config_dump: %s", exc)
        return f"Failed to capture ext_proc limits: {exc}"

    limits = extract_extproc_cluster_limits(config_dump)
    if not limits:
        return "No ext_proc clusters in the gateway Envoy config (praxis not active?)"

    dest = artifacts / "extproc_limits.json"
    dest.write_text(json.dumps(limits, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return f"Captured ext_proc circuit-breaker limits of {len(limits)} cluster(s) to {dest}"


@task
def capture_wasm_services(args, ctx):
    """Capture the kuadrant wasm shim's service settings from the live gateway.

    Ground truth for the auth-service timeout (platform.praxis.auth_timeout /
    enable_maas_praxis) is the gateway pod's listener config_dump, not the
    operator deployment or the EnvoyFilter CR. Only the extracted "services"
    mapping is persisted -- never the full config_dump.
    """
    artifacts = args.artifact_dir / "artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)

    try:
        config_dump = fetch_gateway_config_dump(
            args.ingress_namespace, args.gateway_name, resource="dynamic_listeners"
        )
    except RuntimeError as exc:
        logger.warning("Failed to fetch the gateway listener config_dump: %s", exc)
        return f"Failed to capture wasm services: {exc}"

    services = extract_wasm_shim_services(config_dump)
    if services is None:
        return "No kuadrant wasm shim configuration in the gateway listeners"

    dest = artifacts / "wasm_services.json"
    dest.write_text(json.dumps(services, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return f"Captured wasm shim services ({', '.join(sorted(services))}) to {dest}"


@task
def capture_authconfigs(args, ctx):
    """Capture the generated AuthConfigs (what authorino actually evaluates)."""
    artifacts = args.artifact_dir / "artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)

    return _capture(
        "AuthConfigs yaml (kuadrant-generated, evaluated by authorino)",
        artifacts / "authconfigs.yaml",
        "get",
        "authconfig",
        "-n",
        args.kuadrant_namespace,
        "-o",
        "yaml",
    )


@task
def write_state_summary(args, ctx):
    """Write praxis_state_summary.json: the observed praxis config of this capture.

    Everything is derived from the files captured by the earlier tasks of this
    command, so the summary is reproducible post-run and reports can state what
    the cluster actually ran with -- not what the harness configuration asked
    for. Missing inputs are recorded as null, never guessed.
    """
    artifacts = args.artifact_dir / "artifacts"
    summary = {
        "extproc_max_requests": summarize_extproc_budget(artifacts),
        "identity_metrics": summarize_identity_metrics(artifacts),
        "wasm_services": summarize_wasm_services(artifacts),
        "authorino": summarize_authorino(artifacts),
        "maas_control_plane": summarize_control_plane(artifacts),
    }
    dest = artifacts / "praxis_state_summary.json"
    dest.write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return f"Wrote praxis state summary to {dest}"


def fetch_gateway_config_dump(
    ingress_namespace: str, gateway_name: str, resource: str = "dynamic_active_clusters"
) -> dict:
    """Fetch a gateway pod's Envoy config section from the admin API.

    The default resource is the dynamic active clusters (the ext_proc
    circuit-breaker limits); "dynamic_listeners" carries the HTTP filter
    chains, where the kuadrant wasm shim configuration lives.

    Raises RuntimeError on failure so callers decide the policy: verification
    tasks retry, capture tasks record the gap.
    """
    deployment = _resolve_gateway_deployment_name(gateway_name, ingress_namespace)
    result = oc(
        "exec",
        "-n",
        ingress_namespace,
        f"deploy/{deployment}",
        "--",
        "pilot-agent",
        "request",
        "GET",
        f"config_dump?resource={resource}",
        check=False,
        log_stdout=False,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"config_dump fetch failed on deploy/{deployment}: rc={result.returncode}"
        )
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"config_dump from deploy/{deployment} is not valid JSON: {exc}"
        ) from exc


def _decode_wasm_shim_config(text: str) -> dict | None:
    """The parsed shim configuration carried by this string, None if it isn't one.

    Two formats exist, both emitted as the EnvoyFilter/configuration "value":
    - plain JSON: {"actionSets":..., "services":...} (pre-rhcl-operator-1.5)
    - a compression envelope: {"data": "<base64 gzip>", "encoding": "gzip+base64",
      "maxDecompressedBytes": N} whose decompressed payload is the plain JSON
      (rhcl-operator 1.5+)

    Returns the parsed document when it carries a "services" mapping, None
    otherwise (including on any decode failure).
    """
    try:
        config = json.loads(text)
    except json.JSONDecodeError:
        return None

    if not isinstance(config, dict):
        return None

    if config.get("encoding") == WASM_SHIM_WRAPPER_ENCODING:
        payload = config.get("data")
        if not isinstance(payload, str):
            return None
        try:
            config = json.loads(gzip.decompress(base64.b64decode(payload)))
        except (OSError, ValueError):  # bad base64 / bad gzip / bad inner JSON
            return None
        if not isinstance(config, dict):
            return None

    if isinstance(config.get("services"), dict):
        return config
    return None


def extract_wasm_shim_services(document: dict) -> dict | None:
    """The kuadrant wasm shim's "services" config from an EnvoyFilter spec or config_dump.

    The shim configuration is a compact JSON string -- plain, or gzip+base64
    wrapped since rhcl-operator 1.5 (see _decode_wasm_shim_config) -- embedded
    in both the EnvoyFilter CR and the gateway's live listener config. This
    walks every string, parses the shim config and returns its "services"
    mapping (service name -> {endpoint, failureMode, timeout, type}); None when
    absent.

    Walking by content instead of a fixed path keeps this working across
    EnvoyFilter layout changes (configPatches indices, typed_config nesting).
    """
    found = None

    def walk(node):
        nonlocal found
        if found is not None:
            return
        if isinstance(node, str):
            if not (
                node.startswith(WASM_SHIM_CONFIG_PREFIX)
                or node.startswith(WASM_SHIM_WRAPPER_PREFIX)
            ):
                return
            config = _decode_wasm_shim_config(node)
            if config is not None:
                found = config["services"]
            return
        if isinstance(node, dict):
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(document or {})
    return found


def extract_extproc_cluster_limits(config_dump: dict) -> dict[str, dict]:
    """Circuit-breaker limits of the ext_proc clusters in an Envoy config_dump.

    Returns {cluster_name: {"threshold_entries": int, "limits": [{field: value}],
    "max_concurrent_streams": int | None}}. A threshold_entries greater than one
    means a botched MERGE appended to the repeated field -- the original limits
    may still be in force. The h2 stream cap the controller renders alongside
    the thresholds is captured too (None when the config doesn't carry it).
    """
    limits = {}
    for config_entry in config_dump.get("configs", []):
        cluster = config_entry.get("cluster", {}) if isinstance(config_entry, dict) else {}
        name = cluster.get("name", "")
        if "extproc" not in name:
            continue
        thresholds = cluster.get("circuit_breakers", {}).get("thresholds") or []
        streams = cluster
        for key in EXTPROC_H2_STREAMS_PATH:
            streams = (streams or {}).get(key)
            if streams is None:
                break
        limits[name] = {
            "threshold_entries": len(thresholds),
            "limits": [
                {field: entry.get(field) for field in EXTPROC_CIRCUIT_BREAKER_FIELDS}
                for entry in thresholds
            ],
            "max_concurrent_streams": streams,
        }
    return limits


def identity_metrics_entries(spec) -> list[tuple[str, bool]]:
    """(json_patch_path, current_value) for identity response filters with a metrics field.

    Walks the whole spec so any AuthPolicy/AuthConfig layout works (rules under
    spec or under defaults/overrides). Shared with enable_maas_praxis, which
    patches and verifies the flag.
    """
    entries = []

    def walk(node, path):
        if isinstance(node, dict):
            if path and path[-1] == "identity" and "json" in node and "metrics" in node:
                entries.append(
                    ("/spec/" + "/".join(str(p) for p in path) + "/metrics", node["metrics"])
                )
                return
            for k, v in node.items():
                walk(v, path + [k])
        elif isinstance(node, list):
            for i, v in enumerate(node):
                walk(v, path + [i])

    walk(spec or {}, [])
    return entries


def _load_yaml_file(path: Path):
    """Load a YAML artifact captured by this command; None when absent/unparseable.

    A capture gap must surface as null in the summary (visible in the reports),
    not crash the whole capture -- hence warn-and-None rather than raising.
    """
    if not path.exists():
        return None
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        logger.warning("Failed to parse captured artifact %s: %s", path, exc)
        return None


def summarize_extproc_budget(artifacts: Path) -> dict:
    """Observed ExtProc budget: annotated value vs effective Envoy circuit breakers.

    While the forge hard-budget marker is present (enable_maas_praxis scales
    the operator chain down and hand-patches the EnvoyFilter), the effective
    limits are compared against the marker instead of the platform annotation:
    the annotation is clamped to the controller ceiling by design.
    """
    tenant = _load_yaml_file(artifacts / "maastenantconfig.yaml") or {}
    annotations = tenant.get("metadata", {}).get("annotations") or {}
    raw = annotations.get(EXTPROC_MAX_REQUESTS_ANNOTATION_KEY)

    annotation = None
    annotation_invalid = None
    if raw is not None:
        try:
            annotation = int(raw)
        except (TypeError, ValueError):
            annotation_invalid = str(raw)

    hard_override = None
    hard_override_invalid = None
    raw_hard = annotations.get(EXTPROC_HARD_BUDGET_ANNOTATION_KEY)
    if raw_hard is not None:
        try:
            hard_override = int(raw_hard)
        except (TypeError, ValueError):
            hard_override_invalid = str(raw_hard)

    effective = None
    limits_path = artifacts / "extproc_limits.json"
    if limits_path.exists():
        try:
            effective = json.loads(limits_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            logger.warning("Failed to parse %s: %s", limits_path, exc)

    consistent = None
    if effective:
        payload_values = {
            entry.get("max_requests")
            for name, data in effective.items()
            if "payload" in name
            for entry in data.get("limits", [])
        }
        if hard_override is not None:
            expected = hard_override
        elif annotation is not None:
            expected = annotation
        else:
            expected = OPERATOR_DEFAULT_EXTPROC_MAX_REQUESTS
        if payload_values:
            consistent = payload_values == {expected}

    summary = {
        "annotation": annotation,
        "hard_override": hard_override,
        "effective": effective,
        "consistent": consistent,
    }
    if annotation_invalid is not None:
        summary["annotation_invalid"] = annotation_invalid
    if hard_override_invalid is not None:
        summary["hard_override_invalid"] = hard_override_invalid
    return summary


def summarize_identity_metrics(artifacts: Path) -> dict:
    """Observed identity-metrics flag: AuthPolicy layer and generated AuthConfig layer."""
    policies = {}
    for item in (_load_yaml_file(artifacts / "authpolicies.yaml") or {}).get("items", []):
        name = item.get("metadata", {}).get("name", "?")
        entries = identity_metrics_entries(item.get("spec"))
        if entries:
            policies[name] = {"identity_metrics": entries[0][1], "filters": len(entries)}

    authconfigs = None
    authconfigs_doc = _load_yaml_file(artifacts / "authconfigs.yaml")
    if authconfigs_doc is not None:
        total = 0
        values = set()
        for item in authconfigs_doc.get("items", []):
            for _, value in identity_metrics_entries(item.get("spec")):
                total += 1
                values.add(value)
        authconfigs = {
            "total_filters": total,
            "identity_metrics": values.pop() if len(values) == 1 else None,
        }

    return {"policies": policies, "authconfigs": authconfigs}


def summarize_authorino(artifacts: Path) -> dict | None:
    """Observed authorino CR settings (replicas, evaluator cache size)."""
    doc = _load_yaml_file(artifacts / "kuadrant" / "authorino.yaml")
    if not doc:
        return None
    spec = doc.get("spec") or {}
    return {
        "replicas": spec.get("replicas"),
        "evaluator_cache_size": spec.get("evaluatorCacheSize"),
    }


def summarize_wasm_services(artifacts: Path) -> dict | None:
    """Observed kuadrant wasm shim service settings (auth/ratelimit timeouts)."""
    path = artifacts / "wasm_services.json"
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        logger.warning("Failed to parse %s: %s", path, exc)
        return None


def summarize_control_plane(artifacts: Path) -> dict:
    """Observed MaaS control-plane details: running images of maas-controller and maas-api.

    The images are the provenance record of the run: the one-off overrides
    (poc/maas-image-override.sh) and RHOAI upgrades are only visible here. For
    maas-controller, the RELATED_IMAGE_* env vars are also recorded -- an
    overridden RELATED_IMAGE_ODH_MAAS_API_IMAGE changes the image maas-controller
    deploys for maas-api. The deployment YAML artifacts are the robust record;
    this is the summary extraction.
    """
    summary = {}
    for dirname in ("maas-controller", "maas-api"):
        doc = _load_yaml_file(artifacts / dirname / "deployment.yaml")
        if not doc:
            summary[dirname] = None
            continue

        containers = (doc.get("spec") or {}).get("template", {}).get("spec", {}).get(
            "containers"
        ) or []
        entry = {"images": {c.get("name"): c.get("image") for c in containers}}
        if dirname == "maas-controller":
            related_images = {}
            for container in containers:
                for env in container.get("env") or []:
                    if str(env.get("name", "")).startswith("RELATED_IMAGE_"):
                        related_images[env["name"]] = env.get("value")
            entry["related_images"] = related_images
        summary[dirname] = entry
    return summary


if __name__ == "__main__":
    run.main()
