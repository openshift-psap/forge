"""Recorded, reconciled GPU allocation for a tested Inference Playbooks deployment.

The recipe declares the configured whole-deployment total. This module derives the
same total from the complete tested serving topology and checks the run-owned Pods
before publishing a checksummed local ``allocation.json`` artifact. It is not node
inventory, an accelerator key, parallelism shorthand, or independent attestation.
"""

import hashlib
import json
from pathlib import Path

GPU_RESOURCE_SUFFIX = "/gpu"
SUPPORTED_KINDS = {"Deployment", "LeaderWorkerSet", "LLMInferenceService"}


def declared_gpu_allocation(deployment, overrides):
    """Return the effective positive declaration, preferring a platform override."""
    base = None
    if isinstance(deployment, dict) and "gpu_allocation" in deployment:
        base = _validated_declaration(deployment["gpu_allocation"])
    if isinstance(overrides, dict) and "gpu_allocation" in overrides:
        return {
            "total_gpus": _validated_declaration(overrides["gpu_allocation"]),
            "declared_by": "platform-override",
        }
    if base is None:
        return None
    return {"total_gpus": base, "declared_by": "recipe"}


def _validated_declaration(value):
    if (
        not isinstance(value, dict)
        or set(value) != {"total_gpus"}
        or type(value["total_gpus"]) is not int
        or value["total_gpus"] <= 0
    ):
        raise ValueError("deployment.gpu_allocation.total_gpus must be a positive integer")
    return value["total_gpus"]


def deployment_gpu_topology(primary):
    """Derive the configured whole-deployment total and every serving role."""
    if not isinstance(primary, dict) or primary.get("kind") not in SUPPORTED_KINDS:
        raise ValueError(
            "GPU allocation evidence supports Deployment, LeaderWorkerSet, and "
            "LLMInferenceService only"
        )
    kind = primary["kind"]
    metadata = primary.get("metadata")
    if not isinstance(metadata, dict) or not isinstance(metadata.get("name"), str):
        raise ValueError("GPU allocation evidence requires a named serving resource")
    if kind == "Deployment":
        roles = _deployment_roles(primary)
    elif kind == "LeaderWorkerSet":
        roles = _leader_worker_set_roles(primary)
    else:
        roles = _llminference_service_roles(primary)
    roles = [role for role in roles if role["replicas"] > 0]
    return {
        "kind": kind,
        "name": metadata["name"],
        "total_gpus": sum(role["total_gpus"] for role in roles),
        "roles": roles,
    }


def observed_gpu_topology(kind, pods):
    """Derive the observed total from run-owned serving Pods and their roles."""
    if kind not in SUPPORTED_KINDS:
        raise ValueError(f"Unsupported GPU allocation serving kind: {kind}")
    groups = {}
    for pod in pods:
        if not _is_active_pod(pod):
            continue
        gpus = _pod_gpu_count(pod.get("spec"))
        role = _pod_role(kind, pod)
        if role is None:
            if gpus:
                raise ValueError(
                    "Observed Pod requests GPUs but its serving role cannot be established"
                )
            continue
        groups.setdefault(role, []).append(gpus)
    if not groups:
        raise ValueError("Observed tested deployment has no run-owned serving Pods")
    roles = []
    for (role_name, component), values in sorted(groups.items()):
        if len(set(values)) != 1:
            raise ValueError(
                "Observed serving role has heterogeneous GPU requests; allocation is unknown"
            )
        gpus_per_replica = values[0]
        roles.append(
            {
                "role": role_name,
                "component": component,
                "replicas": len(values),
                "gpus_per_replica": gpus_per_replica,
                "total_gpus": len(values) * gpus_per_replica,
            }
        )
    return {
        "total_gpus": sum(role["total_gpus"] for role in roles),
        "roles": roles,
        "pods": sum(role["replicas"] for role in roles),
    }


def assert_observed_allocation(topology, observed):
    """Fail explicitly when observed run-owned Pods differ from the tested topology."""
    expected = _role_map(topology["roles"])
    actual = _role_map(observed["roles"])
    if topology["total_gpus"] != observed["total_gpus"] or expected != actual:
        raise ValueError(
            "Observed run-owned GPU allocation does not match the tested deployment topology"
        )


def allocation_record(context, observed):
    """Build the public allocation artifact with its exact evidence pointers."""
    topology = context["topology"]
    record = {
        "deployment": {
            "total_gpus": observed["total_gpus"],
            "scope": "deployment",
            "kind": topology["kind"],
            "name": topology["name"],
            "declared_total_gpus": context["declared"]["total_gpus"],
            "declared_by": context["declared"]["declared_by"],
            "reconciled": True,
            "pods": observed["pods"],
            "roles": observed["roles"],
        },
        "provenance": {
            "recipe_id": context["recipe_id"],
            "recipe_path": context["recipe_path"],
            "recipe_revision": context["recipe_revision"],
            "platform": {
                "stack": context["platform"]["stack"],
                "version": context["platform"]["version"],
            },
            "evidence": {
                "source_bundle": {
                    "path": "src/source-bundle.yaml",
                    "sha256": context["source_bundle_sha256"],
                },
                "submitted_bundle": {
                    "path": "src/submitted-bundle.yaml",
                    "sha256": context["submitted_bundle_sha256"],
                },
                "runtime_pods": context["runtime_pods"],
            },
            "method": (
                "Run-owned serving Pods grouped by controller role; GPU counts read from "
                "container resource requests/limits; every role replica reconciled with the "
                "authored tested bundle and its declared deployment total."
            ),
        },
    }
    return record


def write_gpu_allocation(context, kind, pods, pods_path, private=None):
    """Reconcile observed Pods and publish ``allocation.json`` at the run root."""
    observed = observed_gpu_topology(kind, pods)
    assert_observed_allocation(context["topology"], observed)
    test_dir = Path(context["test_dir"])
    runtime_pods = {
        "path": pods_path.relative_to(test_dir).as_posix(),
        "sha256": hashlib.sha256(pods_path.read_bytes()).hexdigest(),
    }
    record = allocation_record({**context, "runtime_pods": runtime_pods}, observed)
    if private is not None:
        private.assert_public(record)
    path = test_dir / "allocation.json"
    path.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if private is not None:
        private.publish(path)
    return record


def _deployment_roles(primary):
    spec = _mapping(primary.get("spec"), "Deployment spec")
    replicas = _positive_int(spec.get("replicas", 1), "Deployment spec.replicas")
    template = _mapping(spec.get("template"), "Deployment pod template")
    pod = _pod_spec(template, "Deployment pod template")
    gpus = _pod_gpu_count(pod)
    return [_role("decode", "serving", replicas, gpus)]


def _leader_worker_set_roles(primary):
    spec = _mapping(primary.get("spec"), "LeaderWorkerSet spec")
    replicas = _positive_int(spec.get("replicas", 1), "LeaderWorkerSet spec.replicas")
    template = _mapping(spec.get("leaderWorkerTemplate"), "leaderWorkerTemplate")
    size = _positive_int(template.get("size"), "leaderWorkerTemplate.size")
    leader = _pod_spec(_mapping(template.get("leaderTemplate"), "leaderTemplate"), "leaderTemplate")
    worker = _pod_spec(_mapping(template.get("workerTemplate"), "workerTemplate"), "workerTemplate")
    return [
        _role("decode", "leader", replicas, _pod_gpu_count(leader)),
        _role("decode", "worker", replicas * (size - 1), _pod_gpu_count(worker)),
    ]


def _llminference_service_roles(primary):
    spec = _mapping(primary.get("spec"), "LLMInferenceService spec")
    roles = _llminference_service_workload(spec, "decode")
    prefill = spec.get("prefill")
    if prefill is not None:
        roles.extend(
            _llminference_service_workload(
                _mapping(prefill, "LLMInferenceService prefill"), "prefill"
            )
        )
    return roles


def _llminference_service_workload(workload, role_name):
    if "scaling" in workload:
        raise ValueError(
            "Autoscaled LLMInferenceService workloads do not have a fixed tested GPU allocation"
        )
    replicas = _positive_int(workload.get("replicas", 1), f"{role_name} replicas")
    template = _pod_spec(
        _mapping(workload.get("template"), f"{role_name} template"), f"{role_name} template"
    )
    worker = workload.get("worker")
    if worker is None:
        return [_role(role_name, "serving", replicas, _pod_gpu_count(template))]
    size = _parallelism_size(workload.get("parallelism"), role_name)
    worker = _pod_spec(_mapping(worker, f"{role_name} worker"), f"{role_name} worker")
    return [
        _role(role_name, "leader", replicas, _pod_gpu_count(template)),
        _role(role_name, "worker", replicas * (size - 1), _pod_gpu_count(worker)),
    ]


def _parallelism_size(parallelism, role_name):
    if not isinstance(parallelism, dict):
        raise ValueError(
            f"{role_name} multi-node workload requires parallelism to establish its group size"
        )
    data = parallelism.get("data")
    data_local = parallelism.get("dataLocal")
    if data is not None or data_local is not None:
        data = 1 if data is None else _positive_int(data, f"{role_name} parallelism.data")
        data_local = (
            1
            if data_local is None
            else _positive_int(data_local, f"{role_name} parallelism.dataLocal")
        )
        return max(max(data, 1) // max(data_local, 1), 1)
    pipeline = parallelism.get("pipeline")
    if pipeline is None:
        raise ValueError(f"{role_name} multi-node workload requires pipeline or data parallelism")
    return _positive_int(pipeline, f"{role_name} parallelism.pipeline")


def _pod_role(kind, pod):
    labels = pod.get("metadata", {}).get("labels", {})
    if not isinstance(labels, dict):
        raise ValueError("Observed Pod labels are malformed")
    if kind == "Deployment":
        return ("decode", "serving")
    if kind == "LeaderWorkerSet":
        return _leader_worker_role(labels, "decode")
    role = labels.get("llm-d.ai/role", "decode")
    if role == "prefill":
        role = "prefill"
    elif role in {"decode", "both", "prefill-decode"}:
        role = "decode"
    else:
        raise ValueError("Observed Pod has an unsupported llm-d.ai/role label")
    component = labels.get("app.kubernetes.io/component")
    components = {
        "llminferenceservice-workload": ("decode", "serving"),
        "llminferenceservice-workload-leader": ("decode", "leader"),
        "llminferenceservice-workload-worker": ("decode", "worker"),
        "llminferenceservice-workload-prefill": ("prefill", "serving"),
        "llminferenceservice-workload-leader-prefill": ("prefill", "leader"),
        "llminferenceservice-workload-worker-prefill": ("prefill", "worker"),
    }
    if component in components:
        role_name, part = components[component]
        if role_name == "prefill" or role == "prefill":
            return ("prefill", part)
        return (role, part)
    if component is not None:
        # Router, scheduler, tokenizer and other controller sidecars hold no serving GPUs.
        return None
    if "leaderworkerset.sigs.k8s.io/worker-index" in labels:
        return _leader_worker_role(labels, role)
    raise ValueError("Observed Pod serving role cannot be established from its labels")


def _leader_worker_role(labels, role_name):
    index = labels.get("leaderworkerset.sigs.k8s.io/worker-index")
    if index == "0":
        return (role_name, "leader")
    if isinstance(index, str) and index.isdigit() and int(index) > 0:
        return (role_name, "worker")
    raise ValueError("Observed LeaderWorkerSet Pod is missing a valid worker-index label")


def _pod_gpu_count(pod):
    if not isinstance(pod, dict):
        raise ValueError("Serving Pod spec must be a mapping")
    if "resourceClaims" in pod:
        raise ValueError("DRA resource claims do not have a supported GPU allocation count")
    total = 0
    containers = pod.get("containers", [])
    if not isinstance(containers, list):
        raise ValueError("Serving Pod containers must be a list")
    for container in containers:
        if not isinstance(container, dict):
            raise ValueError("Serving Pod container must be a mapping")
        resources = container.get("resources", {})
        if not isinstance(resources, dict):
            raise ValueError("Serving container resources must be a mapping")
        if "claims" in resources:
            raise ValueError("DRA resource claims do not have a supported GPU allocation count")
        requests = resources.get("requests", {})
        limits = resources.get("limits", {})
        if not isinstance(requests, dict) or not isinstance(limits, dict):
            raise ValueError("Serving container GPU requests/limits must be mappings")
        keys = {key for key in (*requests, *limits) if _is_gpu_resource(key)}
        for key in keys:
            requested = _gpu_value(requests.get(key), key)
            limited = _gpu_value(limits.get(key), key)
            if requested is not None and limited is not None and requested != limited:
                raise ValueError("Serving container GPU requests and limits disagree")
            total += requested if requested is not None else limited
    return total


def _gpu_value(value, key):
    if value is None:
        return None
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and value.isascii() and value.isdigit():
        return int(value)
    raise ValueError(f"Serving container resource {key} must be a non-negative integer")


def _is_gpu_resource(key):
    return isinstance(key, str) and key.endswith(GPU_RESOURCE_SUFFIX)


def _role(role_name, component, replicas, gpus_per_replica):
    return {
        "role": role_name,
        "component": component,
        "replicas": replicas,
        "gpus_per_replica": gpus_per_replica,
        "total_gpus": replicas * gpus_per_replica,
    }


def _role_map(roles):
    return {
        (role["role"], role["component"]): (
            role["replicas"],
            role["gpus_per_replica"],
        )
        for role in roles
    }


def _is_active_pod(pod):
    metadata = pod.get("metadata", {})
    if metadata.get("deletionTimestamp"):
        return False
    return pod.get("status", {}).get("phase") not in {"Succeeded", "Failed"}


def _pod_spec(template, label):
    spec = template.get("spec", template)
    return _mapping(spec, f"{label} pod spec")


def _mapping(value, label):
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a mapping")
    return value


def _positive_int(value, label):
    if type(value) is not int or value <= 0:
        raise ValueError(f"{label} must be a positive integer")
    return value
