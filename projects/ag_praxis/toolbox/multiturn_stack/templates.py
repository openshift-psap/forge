"""Render a trusted set of public application templates for the standalone lifecycle."""

from pathlib import Path

from projects.cluster.toolbox import deploy_postgres
from projects.core.dsl.template import render_template
from projects.kserve.toolbox.deploy_k8s_vllm_sim import manifests as sim_manifests

from .settings import OWNER, PRAXIS_PORT, component_image


def praxis_configmaps(namespace, simulator_name):
    directory = Path(__file__).with_name("config")
    policy = (directory / "api-key-policy.yaml").read_text(encoding="utf-8")
    gateway = render_template(
        "praxis.yaml.j2",
        {
            "namespace": namespace,
            "praxis_port": PRAXIS_PORT,
            "postgres_port": deploy_postgres.POSTGRES_PORT,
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
        credential_secret_name="praxis-db",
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
    if group == "praxis":
        from projects.ag_praxis.toolbox.prepare_praxis import render

        return render(
            namespace=namespace,
            image=component_image(stack, "praxis"),
            ca_configmap=connection["ca_configmap"],
        )
    raise ValueError(f"Unknown standalone manifest group: {group}")
