"""Create missing simulator resources and verify existing ones without updating them."""

import json

from projects.core.dsl.utils.k8s import matches_declared_fields, oc, oc_get_json


def check_pair(deployment, service):
    if service is None:
        return
    if deployment is None:
        raise ValueError("Simulator Service exists without its Deployment")
    owners = service["metadata"].get("ownerReferences", [])
    if owners and not (
        len(owners) == 1
        and owners[0].get("kind") == "Deployment"
        and owners[0].get("apiVersion") == "apps/v1"
        and owners[0].get("name") == deployment["metadata"]["name"]
        and owners[0].get("uid") == deployment["metadata"]["uid"]
    ):
        raise ValueError("Simulator Service belongs to a different owner")


def create_or_verify(manifest, labels):
    meta = manifest["metadata"]
    if any(
        key in meta["labels"] and meta["labels"][key] != value
        for key, value in (labels or {}).items()
    ):
        raise ValueError("Resource labels conflict with the simulator labels")
    meta["labels"].update(labels or {})
    kind, name, namespace = manifest["kind"], meta["name"], meta["namespace"]
    live = oc_get_json(kind, name=name, namespace=namespace, ignore_not_found=True)
    if live is None:
        result = oc(
            "create",
            "-f",
            "-",
            "-o",
            "json",
            input_text=json.dumps(manifest),
            check=False,
            log_stdout=False,
        )
        if result.returncode == 0:
            return json.loads(result.stdout)["metadata"]["uid"]
        if "(AlreadyExists)" not in result.stderr:
            raise RuntimeError(f"Creating {kind}/{name} failed: {result.stderr}")
        live = oc_get_json(kind, name=name, namespace=namespace)
    # Older retained Services have no owner reference. When present it must match the
    # current Deployment UID just like every other declared field in the manifest.
    if kind == "Service" and not live["metadata"].get("ownerReferences"):
        meta.pop("ownerReferences")
    if live["metadata"].get("deletionTimestamp") or not matches_declared_fields(manifest, live):
        raise ValueError(f"Existing {kind}/{name} differs from the requested simulator")
    return live["metadata"]["uid"]
