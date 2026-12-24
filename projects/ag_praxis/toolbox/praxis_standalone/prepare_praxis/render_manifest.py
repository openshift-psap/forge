"""Render the Service and Deployment owned by prepare-praxis."""

from pathlib import Path

import yaml

from projects.ag_praxis.toolbox.praxis_standalone.multiturn_praxis.settings import (
    OWNER,
    PRAXIS_PORT,
    PRAXIS_SERVICE,
    SERVICE_CA_KEY,
)
from projects.core.dsl.template import render_template


def render(*, namespace, image, ca_configmap):
    directory = Path(__file__).with_name("templates")
    template = "praxis.yaml.j2"
    context = {
        "namespace": namespace,
        "image": image,
        "praxis_service": PRAXIS_SERVICE,
        "praxis_port": PRAXIS_PORT,
        "connection": {"ca_configmap": ca_configmap},
        "service_ca_key": SERVICE_CA_KEY,
    }
    objects = list(yaml.safe_load_all(render_template(template, context, templates_dir=directory)))
    # The provisioner owns these names, and waits for or verifies them by name.
    expected = {("Deployment", "praxis"), ("Service", PRAXIS_SERVICE)}
    seen = set()
    for obj in objects:
        meta = obj.get("metadata", {}) if isinstance(obj, dict) else {}
        kind = obj.get("kind") if isinstance(obj, dict) else None
        identity = (kind, meta.get("name"))
        version = "apps/v1" if kind == "Deployment" else "v1"
        if (
            identity not in expected
            or identity in seen
            or meta.get("namespace") != namespace
            or obj.get("apiVersion") != version
        ):
            raise ValueError(f"Unexpected resource, API version or namespace in {template}")
        if identity == ("Service", PRAXIS_SERVICE) and not any(
            port.get("port") == PRAXIS_PORT for port in obj.get("spec", {}).get("ports", [])
        ):
            raise ValueError(f"Service/{PRAXIS_SERVICE} must expose port {PRAXIS_PORT}")
        if kind == "Deployment":
            pod = obj["spec"]["template"]["spec"]
            name = "praxis"
            images = [c.get("image") for c in pod["containers"] if c["name"] == name]
            if images != [context["image"]]:
                raise ValueError(f"{template} must use the configured image for container {name}")
        meta.setdefault("labels", {}).update(OWNER)
        seen.add(identity)
    if seen != expected:
        raise ValueError(f"Missing required resource in {template}")
    return objects
