"""Source adapters for operator-managed and upstream MLflow deployments.

The benchmark lifecycle is shared. This module owns the differences in server
lifecycle, connection security, namespace placement, and platform integration.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import yaml

from projects.core.dsl.template import render_template
from projects.core.dsl.utils.k8s import condition_status, oc_apply, oc_get_json
from projects.mlflow.toolbox.infra import (
    APPLICATIONS,
    CONTROLLER,
    CRD,
    deployment_ready,
    get_mlflow_deployment,
    mlflow_role_binding,
    owned,
)


@dataclass(frozen=True)
class BackendAdapter:
    """Connection and lifecycle contract consumed by shared MLflow tools."""

    mode: str
    benchmark_namespace: str
    applications_namespace: str
    operator_managed: bool
    tracking_uri: str
    trace_endpoint: str
    auth_enabled: bool
    workspace_header: bool
    metrics_port: str
    metrics_scheme: str
    metrics_tls: bool
    upstream_ref: str = ""
    runtime_image: str = ""
    deployment: dict | None = None

    @property
    def gateway_managed(self) -> bool:
        return self.mode == "rhoai"

    def grant_workspace_access(
        self, namespace: str, artifact_dir: Path, *, role="integration", name=None
    ) -> str:
        """Grant the benchmark namespace access when the backend uses MLflow RBAC."""
        if not self.auth_enabled:
            return "The backend does not require MLflow workspace access bindings"
        oc_apply(
            artifact_dir / f"mlflow-{role}-access.yaml",
            mlflow_role_binding(
                namespace,
                self.applications_namespace,
                role,
                name or f"{namespace}-access",
            ),
        )
        return f"Granted {namespace}/default MLflow {role} access"

    def apply_server(self, args, ctx) -> str:
        """Create the server resource appropriate for this source."""
        if self.operator_managed:
            owned(CRD, "mlflow", args.namespace)
            manifest = yaml.safe_load(
                render_template(
                    "mlflow.yaml.j2",
                    context={
                        "namespace": args.namespace,
                        "image": args.mlflow_image,
                        "replicas": args.replicas,
                        "workers": args.workers,
                        "hosts": list(ctx.mlflow_workers),
                    },
                    templates_dir=Path(__file__).parent / "deploy_mlflow" / "templates",
                )
            )
            oc_apply(ctx.src_dir / "mlflow.yaml", manifest)
            return f"Applied MLflow with {args.mlflow_image or 'the RHOAI image'}"

        rendered = render_template(
            "upstream.yaml.j2",
            context={
                "namespace": args.namespace,
                "image": args.upstream_image,
                "ref": args.upstream_ref,
                "replicas": args.replicas,
                "workers": args.workers,
                "hosts": list(ctx.mlflow_workers),
            },
            templates_dir=Path(__file__).parent / "deploy_mlflow" / "templates",
        )
        for manifest in yaml.safe_load_all(rendered):
            oc_apply(ctx.src_dir / f"upstream-{manifest['kind']}.yaml", manifest)
        return f"Applied upstream MLflow ref {args.upstream_ref}"

    def wait_for_server(self, args, ctx):
        """Wait for the backend server and ensure replicas are balanced on workers."""
        if self.operator_managed:
            instance = oc_get_json(CRD, name="mlflow")
            if condition_status(instance, "Available") != "True":
                return False, "Waiting for the MLflow instance"
            image = args.mlflow_image
        else:
            image = args.upstream_image

        if not deployment_ready("mlflow", self.applications_namespace, "mlflow", image):
            return False, "Waiting for the MLflow tracking server"

        pods = oc_get_json("pods", namespace=self.applications_namespace, selector="app=mlflow")[
            "items"
        ]
        counts = Counter(
            pod["spec"].get("nodeName")
            for pod in pods
            if not pod["metadata"].get("deletionTimestamp")
            and condition_status(pod, "Ready") == "True"
        )
        if sum(counts.values()) != args.replicas:
            return False, f"Waiting for {args.replicas} ready MLflow replicas"

        distribution = [counts[name] for name in ctx.mlflow_workers.values()]
        if sum(distribution) != args.replicas or max(distribution) - min(distribution) > 1:
            raise RuntimeError(f"Uneven MLflow placement on {ctx.mlflow_workers}: {dict(counts)}")

        if self.operator_managed:
            distribution_by_node = {
                node: counts.get(node, 0) for node in ctx.mlflow_workers.values()
            }
            pod_summary = ", ".join(
                f"{pod['metadata']['name']}={condition_status(pod, 'Ready')}@{pod['spec'].get('nodeName', '?')}"
                for pod in pods
            )
            return (
                f"{self.tracking_uri}; ready replicas={sum(counts.values())}/{args.replicas}; "
                f"readyByWorker={distribution_by_node}; pods=[{pod_summary}]"
            )
        return f"{self.tracking_uri}; ready replicas={sum(counts.values())}/{args.replicas}"

    def smoke_server(self, args) -> tuple[str, str]:
        """Return the image and source ref used by the disposable smoke client."""
        if not self.operator_managed:
            return args.upstream_image, args.upstream_ref
        deployment = self.deployment or get_mlflow_deployment()
        image = next(
            container["image"]
            for container in deployment["spec"]["template"]["spec"]["containers"]
            if container["name"] == "mlflow"
        )
        return image, ""

    def prepare_platform(self, cfg) -> int:
        """Prepare the platform operator, if this backend is operator-managed."""
        if not self.operator_managed:
            return 0
        from projects.mlflow.toolbox.install_platform import main as install_platform_command

        platform = cfg.platform
        images = cfg.images
        return install_platform_command.run(
            mode=platform["mode"],
            dsc=platform["datasciencecluster_name"],
            rhoai_channel=cfg.rhoai["channel"],
            rhoai_source=cfg.rhoai["source"],
            operator_repo_url=cfg.operator["repo_url"],
            operator_repo_ref=cfg.operator["repo_ref"],
            operator_overlay=cfg.operator["overlay"],
            operator_image=images["operator"],
        )

    def cleanup_platform(self, platform) -> int:
        """Remove platform components only when this backend installed them."""
        if not self.operator_managed:
            return 0
        from projects.mlflow.toolbox.cleanup_platform import main as cleanup_platform_command

        return cleanup_platform_command.run(
            mode=platform["mode"], dsc=platform["datasciencecluster_name"]
        )


def backend_for_mode(
    mode: str,
    benchmark_namespace: str,
    *,
    upstream_ref: str = "master",
    upstream_image: str = "python:3.12-slim",
    applications_namespace: str | None = None,
    deployment: dict | None = None,
) -> BackendAdapter:
    """Build an adapter from a configured mode or an operator deployment."""
    if mode == "auto":
        deployment = deployment or get_mlflow_deployment(CONTROLLER)
        applications_namespace = deployment["metadata"]["namespace"]
        mode = next(
            (
                name
                for name, namespace in APPLICATIONS.items()
                if namespace == applications_namespace
            ),
            "",
        )
    if mode == "upstream":
        return BackendAdapter(
            mode=mode,
            benchmark_namespace=benchmark_namespace,
            applications_namespace=benchmark_namespace,
            operator_managed=False,
            tracking_uri=f"http://mlflow.{benchmark_namespace}.svc:5000",
            trace_endpoint=f"http://mlflow.{benchmark_namespace}.svc:5000/v1/traces",
            auth_enabled=False,
            workspace_header=False,
            metrics_port="http",
            metrics_scheme="http",
            metrics_tls=False,
            upstream_ref=upstream_ref,
            runtime_image=upstream_image,
        )
    if mode not in APPLICATIONS:
        raise ValueError(f"Choose one of {', '.join((*APPLICATIONS, 'upstream', 'auto'))}")

    applications_namespace = applications_namespace or APPLICATIONS[mode]
    if applications_namespace != APPLICATIONS[mode]:
        raise ValueError(f"Mode {mode} does not serve MLflow from {applications_namespace}")
    return BackendAdapter(
        mode=mode,
        benchmark_namespace=benchmark_namespace,
        applications_namespace=applications_namespace,
        operator_managed=True,
        tracking_uri=f"https://mlflow.{applications_namespace}.svc:8443/mlflow",
        trace_endpoint=f"https://mlflow.{applications_namespace}.svc:8443/mlflow/v1/traces",
        auth_enabled=True,
        workspace_header=True,
        metrics_port="https",
        metrics_scheme="https",
        metrics_tls=True,
        deployment=deployment,
    )
