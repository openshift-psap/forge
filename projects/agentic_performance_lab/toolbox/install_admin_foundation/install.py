"""Apply the Agent Sandbox controller and OpenShell Gateway resources."""

from __future__ import annotations

from projects.agentic_performance_lab.toolbox.install_admin_foundation.foundation import (
    FoundationPlan,
    _run,
)


def apply_controller(plan: FoundationPlan) -> None:
    """Apply the controller resources and wait for its CRD and deployment."""
    controller_name = f"{plan.target.installation_id}-agent-sandbox-controller"
    _run([*plan.target.oc, "apply", "-f", str(plan.output_dir / "controller-install.yaml")])
    _run(
        [
            *plan.target.oc,
            "wait",
            "--for=condition=Established",
            "crd/sandboxes.agents.x-k8s.io",
            "--timeout=180s",
        ],
        timeout=240,
    )
    _run(
        [
            *plan.target.oc,
            "rollout",
            "status",
            f"deployment/{controller_name}",
            "-n",
            plan.target.namespaces["controller"],
            "--timeout=300s",
        ],
        timeout=360,
    )


def apply_foundation_namespaces(plan: FoundationPlan) -> None:
    """Create the Gateway namespace after the controller has established its CRD."""
    _run(
        [
            *plan.target.oc,
            "apply",
            "-f",
            str(plan.output_dir / "foundation-namespaces.yaml"),
        ]
    )


def install_gateway(plan: FoundationPlan) -> None:
    """Install OpenShell and wait for the Gateway StatefulSet."""
    files = plan.install_inventory["files"]
    gateway_namespace = plan.target.namespaces["gateway"]
    release = f"{plan.target.installation_id}-os"
    _run(
        [
            *plan.target.helm,
            "upgrade",
            "--install",
            release,
            files["patched_gateway_chart"],
            "--namespace",
            gateway_namespace,
            "--values",
            files["gateway_rbac_values"],
            "--post-renderer",
            files["gateway_post_renderer"],
            "--wait",
            "--timeout",
            "10m",
        ],
        timeout=720,
    )

    gateway_statefulset = f"{release}-openshell"
    _run(
        [
            *plan.target.oc,
            "rollout",
            "status",
            f"statefulset/{gateway_statefulset}",
            "-n",
            gateway_namespace,
            "--timeout=600s",
        ],
        timeout=660,
    )
