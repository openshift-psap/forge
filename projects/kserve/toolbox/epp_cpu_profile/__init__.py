"""Prepare a short-lived identity for profiling a KServe Endpoint Picker."""

from collections.abc import Iterator
from contextlib import contextmanager
from uuid import uuid4

import yaml

from projects.core.dsl.utils.k8s import best_effort_oc, oc, oc_get_json


@contextmanager
def epp_cpu_profile_target(
    *, namespace: str, llmisvc_name: str, seconds: int
) -> Iterator[dict[str, str | int] | None]:
    """Prepare access to an EPP metrics service, or yield None when there is no EPP."""
    selector = (
        f"app.kubernetes.io/name={llmisvc_name},"
        "app.kubernetes.io/component=llminferenceservice-router-scheduler"
    )
    services = oc_get_json("services", namespace=namespace, selector=selector)["items"]
    if not services:
        yield None
        return

    if seconds <= 0:
        raise ValueError("EPP CPU profile duration must be greater than zero")

    targets = [
        (service["metadata"]["name"], port["port"])
        for service in services
        for port in service["spec"]["ports"]
        if port["name"] == "metrics"
    ]
    if len(targets) != 1:
        raise RuntimeError(f"Expected one EPP metrics service for {llmisvc_name}, found {targets}")
    service_name, port = targets[0]

    deployments = oc_get_json("deployments", namespace=namespace, selector=selector)["items"]
    if len(deployments) != 1:
        raise RuntimeError(f"Expected one EPP deployment for {llmisvc_name}")
    pod_spec = deployments[0]["spec"]["template"]["spec"]
    container = next(item for item in pod_spec["containers"] if item["name"] == "main")
    tokens = container.get("command", []) + container.get("args", [])
    tls_dir = ""
    for index, token in enumerate(tokens):
        key, separator, value = token.partition("=")
        if key == "--metrics-cert-dir":
            if separator:
                tls_dir = value
            elif index + 1 < len(tokens):
                tls_dir = tokens[index + 1]
    tls_mount = next(
        (
            mount["name"]
            for mount in container.get("volumeMounts", [])
            if mount["mountPath"] == tls_dir
        ),
        None,
    )
    ca_secret = next(
        (
            volume["secret"]["secretName"]
            for volume in pod_spec.get("volumes", [])
            if volume["name"] == tls_mount and "secret" in volume
        ),
        None,
    )
    if ca_secret is None:
        raise RuntimeError(
            f"EPP metrics TLS certificate Secret could not be identified for {llmisvc_name}"
        )

    name = f"forge-epp-profiler-{uuid4().hex}"
    resources = [
        {
            "apiVersion": "v1",
            "kind": "ServiceAccount",
            "metadata": {"name": name, "namespace": namespace},
            "automountServiceAccountToken": False,
        },
        {
            "apiVersion": "rbac.authorization.k8s.io/v1",
            "kind": "ClusterRole",
            "metadata": {"name": name},
            "rules": [{"nonResourceURLs": ["/debug/pprof/profile"], "verbs": ["get"]}],
        },
        {
            "apiVersion": "rbac.authorization.k8s.io/v1",
            "kind": "ClusterRoleBinding",
            "metadata": {"name": name},
            "roleRef": {
                "apiGroup": "rbac.authorization.k8s.io",
                "kind": "ClusterRole",
                "name": name,
            },
            "subjects": [{"kind": "ServiceAccount", "name": name, "namespace": namespace}],
        },
    ]
    try:
        oc("create", "-f", "-", input_text=yaml.safe_dump_all(resources))
        yield {
            "url": f"https://{service_name}.{namespace}.svc:{port}/debug/pprof/profile",
            "service_account": name,
            "ca_secret": ca_secret,
            "seconds": seconds,
        }
    finally:
        best_effort_oc(
            "delete",
            "clusterrolebinding,clusterrole,serviceaccount",
            name,
            "-n",
            namespace,
            "--ignore-not-found",
            "--timeout=30s",
            description="remove the EPP profiler identity",
        )
