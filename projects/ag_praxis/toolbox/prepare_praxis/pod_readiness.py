"""Read-only progress checks for the two single-replica standalone Deployments."""

from projects.core.dsl.utils.k8s import oc_get_json


def _controller_uid(obj, kind):
    return next(
        (
            ref["uid"]
            for ref in obj["metadata"].get("ownerReferences", [])
            if ref.get("controller") and ref["kind"] == kind
        ),
        None,
    )


def _template_without_hash(obj):
    # The Deployment controller adds this label to its ReplicaSet's Pod template.
    template = obj["spec"]["template"]
    metadata = template.get("metadata", {})
    labels = dict(metadata.get("labels", {}))
    labels.pop("pod-template-hash", None)
    return {**template, "metadata": {**metadata, "labels": labels}}


def _reasons(conditions):
    return "; ".join(
        " ".join(filter(None, (c.get("reason"), c.get("message"))))
        for c in conditions
        if c.get("reason") or c.get("message")
    )


def deployment_pod_progress(namespace, name, container, ctx, *, ready):
    label = f"Deployment/{name}"
    deployment = oc_get_json("deployment", name=name, namespace=namespace)
    meta, status = deployment["metadata"], deployment.get("status", {})
    if meta.get("deletionTimestamp") or deployment["spec"].get("replicas", 1) != 1:
        raise RuntimeError(f"{label} must be an active single-replica Deployment")
    if not hasattr(ctx, "rollouts"):
        ctx.rollouts = {}
    identity = (meta["uid"], meta["generation"])
    tracked = ctx.rollouts.setdefault(name, {"deployment": identity})
    if tracked["deployment"] != identity:
        raise RuntimeError(f"{label} changed during startup")
    if status.get("observedGeneration", 0) < meta["generation"]:
        return False, f"{label} waiting for controller to observe generation {meta['generation']}"
    conditions = status.get("conditions", [])
    if any(c.get("reason") == "ProgressDeadlineExceeded" for c in conditions):
        raise RuntimeError(f"{label}: {_reasons(conditions)}")

    selector = f"app={name}"
    revisions = oc_get_json("replicasets", namespace=namespace, selector=selector)["items"]
    desired = _template_without_hash(deployment)
    current = [
        rs
        for rs in revisions
        if not rs["metadata"].get("deletionTimestamp")
        and _controller_uid(rs, "Deployment") == meta["uid"]
        and _template_without_hash(rs) == desired
    ]
    owners = {rs["metadata"]["uid"] for rs in current}
    pods = [
        p
        for p in oc_get_json("pods", namespace=namespace, selector=selector)["items"]
        if _controller_uid(p, "ReplicaSet") in owners
    ]
    if ready and not any(p["metadata"]["uid"] == tracked["pod"] for p in pods):
        raise RuntimeError(f"{label}: running Pod was replaced before readiness")
    if len(pods) != 1:
        reasons = _reasons(
            [c for rs in current for c in rs.get("status", {}).get("conditions", [])] + conditions
        )
        return False, f"{label}: {len(pods)} Pods for the current template. {reasons}"

    return _pod_progress(label, pods[0], container, tracked, status, ready)


def _pod_progress(label, pod, container, tracked, rollout_status, ready):
    pod_meta, pod_status = pod["metadata"], pod.get("status", {})
    label = f"{label} Pod/{pod_meta['name']}"
    phase = pod_status.get("phase", "Pending")
    if pod_meta.get("deletionTimestamp") or phase in ("Succeeded", "Failed"):
        raise RuntimeError(f"{label} is terminal or terminating ({phase})")
    states = pod_status.get("containerStatuses", [])
    all_states = pod_status.get("initContainerStatuses", []) + states
    for item in all_states:
        if item.get("restartCount", 0):
            raise RuntimeError(f"{label}: {item['name']} restarted {item['restartCount']} time(s)")
    target = next((item for item in states if item["name"] == container), {})
    running = phase == "Running" and "running" in target.get("state", {})
    if running and not ready:
        tracked["pod"] = pod_meta["uid"]
        return f"{label}: {container} Running"

    pod_conditions = pod_status.get("conditions", [])
    if (
        running
        and target.get("ready")
        and any(c["type"] == "Ready" and c["status"] == "True" for c in pod_conditions)
    ):
        if all(
            rollout_status.get(k, 0) == 1
            for k in ("updatedReplicas", "replicas", "availableReplicas")
        ):
            return f"{label}: Ready, rollout complete"
        return False, f"{label}: Ready, waiting for the selected Deployment rollout to complete"

    reasons = _reasons(
        [item.get("state", {}).get("waiting", {}) for item in all_states]
        + [c for c in pod_conditions if c["status"] != "True"]
    )
    return False, f"{label} {phase}: {reasons or 'waiting for ' + container}"
