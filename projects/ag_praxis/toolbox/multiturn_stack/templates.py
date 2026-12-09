"""Render a trusted set of public application templates for the standalone lifecycle."""

import re
from pathlib import Path

import yaml

from projects.cluster.toolbox import deploy_postgres
from projects.core.dsl.template import render_template
from projects.kserve.toolbox.deploy_k8s_vllm_sim import manifests as sim_manifests

PRAXIS_SERVICE = "praxis"
PRAXIS_PORT = 8080
OWNER = {"forge.openshift.io/component": "ag-praxis-multiturn"}
DEFAULT_POSTGRES_IMAGE = (
    "quay.io/sclorg/postgresql-18-c10s@"
    "sha256:4ed0ea7bc926897b096c542e1010d20ef5c77486b32f4819232121bf9287d9f4"
)
CLIENT_TOKEN_KEY = "token"
SERVICE_CA_KEY = "service-ca.crt"


def praxis_endpoint(namespace):
    return f"https://{PRAXIS_SERVICE}.{namespace}.svc:{PRAXIS_PORT}"


def component_image(stack, component):
    image = stack[component]["image"]
    if component == "postgres" and image is None:
        return DEFAULT_POSTGRES_IMAGE
    return image


def validate_settings(stack):
    for component, setting in (
        ("praxis", "multiturn.stack.praxis.image"),
        ("postgres", "multiturn.stack.postgres.image"),
        ("simulator", "platform.sim.image"),
    ):
        image = component_image(stack, component)
        if not isinstance(image, str) or not image.strip():
            raise ValueError(f"Set {setting} before prepare")
    name = stack["simulator"]["name"]
    if not isinstance(name, str) or not re.fullmatch(r"[a-z](?:[-a-z0-9]{0,61}[a-z0-9])?", name):
        raise ValueError("platform.sim.name must be a DNS Service name")
    if name in ("postgres", PRAXIS_SERVICE):
        raise ValueError("platform.sim.name conflicts with another benchmark Service")
    latency = stack["simulator"]["inter_token_latency"]
    # The simulator's --inter-token-latency flag accepts Go duration strings.
    duration = r"\+?(?:0|(?:(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:ns|us|µs|μs|ms|s|m|h))+)"
    if not isinstance(latency, str) or not re.fullmatch(duration, latency):
        raise ValueError(
            "platform.sim.inter_token_latency must be a nonnegative duration, e.g. 15ms"
        )


def praxis_configmaps(namespace, simulator_name):
    directory = Path(__file__).with_name("config")
    policy = (directory / "api-key-policy.yaml").read_text(encoding="utf-8")
    gateway = render_template(
        "praxis.yaml.j2",
        {
            "namespace": namespace,
            "praxis_port": PRAXIS_PORT,
            "simulator_host": f"{simulator_name}.{namespace}.svc",
        },
        templates_dir=directory,
    )
    return [
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": name, "namespace": namespace},
            "data": {filename: contents},
        }
        for name, filename, contents in (
            ("praxis-file-policy", "api-key-policy.yaml", policy),
            ("praxis-file-config", "praxis.yaml", gateway),
        )
    ]


def postgres_settings(namespace, connection, stack):
    return dict(
        namespace=namespace,
        image=component_image(stack, "postgres"),
        pvc="postgres-data",
        credential_secret="praxis-db",
        ca_configmap=connection["ca_configmap"],
        username="praxis",
        database="praxis",
        resource_labels=OWNER,
    )


def render_group(group, namespace, connection, stack):
    if group == "postgres":
        return deploy_postgres.render(**postgres_settings(namespace, connection, stack))
    if group == "file-auth":
        return praxis_configmaps(namespace, stack["simulator"]["name"])
    if group == "simulator":
        sim = stack["simulator"]
        return [
            sim_manifests.deployment(namespace=namespace, model_name=connection["model"], **sim),
            sim_manifests.service(namespace=namespace, name=sim["name"]),
        ]
    directory = Path(__file__).with_name("templates")
    template = f"{group}.yaml.j2"
    context = {
        "namespace": namespace,
        "stack": stack,
        "image": component_image(stack, group),
        "praxis_service": PRAXIS_SERVICE,
        "praxis_port": PRAXIS_PORT,
        "connection": connection,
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
        if kind in ("Deployment", "Pod"):
            pod = obj["spec"] if kind == "Pod" else obj["spec"]["template"]["spec"]
            name = "praxis"
            images = [c.get("image") for c in pod["containers"] if c["name"] == name]
            if images != [context["image"]]:
                raise ValueError(f"{template} must use the configured image for container {name}")
        seen.add(identity)
    if seen != expected:
        raise ValueError(f"Missing required resource in {template}")
    return objects
