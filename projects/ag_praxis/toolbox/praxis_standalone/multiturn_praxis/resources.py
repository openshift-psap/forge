"""Create-only resource operations shared by the standalone prerequisites and gateway."""

import json
from pathlib import Path

import yaml

from projects.core.dsl.utils import truncate_k8s_name, write_yaml
from projects.core.dsl.utils.k8s import matches_declared_fields, oc, oc_get_json

from .manifest_checks import check_existing_claim
from .settings import OWNER


def lookup(obj):
    meta = obj["metadata"]
    return oc_get_json(
        obj["kind"],
        name=meta["name"],
        namespace=meta.get("namespace"),
        ignore_not_found=True,
        handled_secretly=obj["kind"] == "Secret",
    )


def create(obj, *, artifact_dir: Path):
    # Build single-file ConfigMaps from the exact payload shown by offline render.
    if obj["kind"] == "ConfigMap" and len(obj.get("data", {})) == 1:
        filename, contents = next(iter(obj["data"].items()))
        metadata = obj["metadata"]
        result = oc(
            "create",
            "configmap",
            metadata["name"],
            "-n",
            metadata["namespace"],
            f"--from-file={filename}=/dev/stdin",
            "--dry-run=client",
            "-o",
            "json",
            input_text=contents,
            log_stdout=False,
        )
        obj = json.loads(result.stdout)
        obj["metadata"].update(metadata)

    # Record the final request even if the API rejects it. Secrets stay on stdin only.
    handled_secretly = obj["kind"] == "Secret"
    if not handled_secretly:
        name = obj["metadata"]["name"].replace("/", "_")
        stem = truncate_k8s_name(f"{obj['kind'].lower()}-{name}")
        write_yaml(artifact_dir / "src" / f"{stem}.yaml", obj)

    oc(
        "create",
        "-f",
        "-",
        "-o",
        "name",
        input_text=json.dumps(obj),
        handled_secretly=handled_secretly,
    )


def _canonical_policy(obj):
    # Ignore YAML presentation style while preserving tags, order and duplicate keys.
    key = "api-key-policy.yaml"
    text = obj.get("data", {}).get(key)
    if not isinstance(text, str) or not text.strip():
        raise ValueError("Missing file-backed API key policy")
    try:
        node = yaml.compose(text, Loader=yaml.SafeLoader)
        if not isinstance(node, yaml.MappingNode):
            raise ValueError("Expected a file-backed policy mapping")
        policy = yaml.serialize(node, canonical=True)
    except yaml.YAMLError:
        raise ValueError("Invalid file-backed API key policy") from None
    return obj | {"data": obj["data"] | {key: policy}}


def matches_existing(wanted, actual):
    """Whether a live resource still carries the reviewed manifest.

    Terminating, unowned and nonconforming claims raise. Content drift on other
    kinds returns False so the caller can either reject or replace the object.
    """
    kind, name = wanted["kind"], wanted["metadata"]["name"]
    if actual["metadata"].get("deletionTimestamp"):
        raise ValueError(f"{kind}/{name} is terminating")
    if kind == "Namespace":
        return True
    if kind == "PersistentVolumeClaim":
        check_existing_claim(wanted, actual)
        return True
    if not matches_declared_fields(OWNER, actual["metadata"].get("labels", {})):
        raise ValueError(
            f"Existing {kind}/{name} is not owned by this provisioner; use reuse for the live stack"
        )
    if kind == "ConfigMap" and name == "praxis-file-policy":
        wanted, actual = _canonical_policy(wanted), _canonical_policy(actual)
    return matches_declared_fields(wanted, actual)


def check_existing(wanted, actual):
    kind, name = wanted["kind"], wanted["metadata"]["name"]
    if not matches_existing(wanted, actual):
        raise ValueError(f"Existing {kind}/{name} differs from its reviewed manifest")


def delete(obj):
    """Remove a live object so a following create rewrites it from the reviewed manifest."""
    meta = obj["metadata"]
    if meta.get("namespace"):
        oc("delete", obj["kind"], meta["name"], "-n", meta["namespace"])
    else:
        oc("delete", obj["kind"], meta["name"])


def check_serving_certificate(namespace, service_name, live_service):
    """An existing serving Secret must belong to the current Service UID."""
    cert = lookup(
        {
            "kind": "Secret",
            "metadata": {"name": service_name + "-serving-cert", "namespace": namespace},
        }
    )
    if cert is None:
        return
    uid = (live_service or {}).get("metadata", {}).get("uid")
    meta = cert["metadata"]
    if not uid or not (
        any(
            owner.get("uid") == uid and owner.get("kind") == "Service"
            for owner in meta.get("ownerReferences", [])
        )
        or meta.get("annotations", {}).get("service.beta.openshift.io/originating-service-uid")
        == uid
    ):
        raise ValueError(f"Existing serving Secret does not belong to Service/{service_name}")
