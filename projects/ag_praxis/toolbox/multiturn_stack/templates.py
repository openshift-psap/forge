"""Render a trusted set of public application templates for the standalone lifecycle."""

from pathlib import Path

import yaml

from projects.core.dsl.template import render_template


def render_group(group, namespace, connection, stack):
    directory = Path(stack.get("templates_dir") or Path(__file__).with_name("templates"))
    template = f"{group}.yaml.j2"
    context = {"namespace": namespace, "connection": connection, "stack": stack}
    objects = list(yaml.safe_load_all(render_template(template, context, templates_dir=directory)))
    # The provisioner owns these names, and waits for or verifies them by name.
    expected = {
        "postgres": {
            ("Service", "postgres"),
            ("ConfigMap", connection["ca_configmap"]),
            ("Pod", "postgres"),
        },
        "simulator": {("Deployment", "sim-llm"), ("Service", "sim-llm")},
        "file-auth": {("ConfigMap", "praxis-file-policy"), ("ConfigMap", "praxis-file-config")},
        "praxis": {("Deployment", "praxis"), ("Service", "praxis")},
    }[group]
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
        if kind in ("Deployment", "Pod"):
            pod = obj["spec"] if kind == "Pod" else obj["spec"]["template"]["spec"]
            name = {"postgres": "postgres", "simulator": "sim", "praxis": "praxis"}[group]
            images = [c.get("image") for c in pod["containers"] if c["name"] == name]
            if images != [stack[group + "_image"]]:
                raise ValueError(f"{template} must use the configured image for container {name}")
        if group == "file-auth":
            key = "praxis.yaml" if identity[1] == "praxis-file-config" else "api-key-policy.yaml"
            if not isinstance(obj.get("data", {}).get(key), str):
                raise ValueError(f"{template} must provide {key}")
        seen.add(identity)
    if seen != expected:
        raise ValueError(f"Missing required resource in {template}")
    return objects
