"""Tests for the admin-foundation Forge toolbox workflow."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from projects.agentic_performance_lab.toolbox.install_admin_foundation import (
    foundation,
    install,
    main,
    readiness,
    validation,
)
from projects.agentic_performance_lab.toolbox.install_admin_foundation import (
    plan as plan_tools,
)


def test_toolbox_runs_install_tasks_in_order(tmp_path: Path, monkeypatch) -> None:
    arguments = foundation.AdminInstallArguments(
        kubeconfig=Path("/secure/target.kubeconfig"),
        context="explicit-target",
        expected_api_server="https://api.example.com:6443",
        assets_dir=tmp_path / "assets",
        output_dir=tmp_path,
        apply=True,
    )
    target = foundation.FoundationTarget(
        arguments=arguments,
        configuration=validation.validate_configuration(None),
        installation_id="aharush-tandem-lab01",
        namespaces={
            "controller": "aharush-tandem-lab01-controller",
            "gateway": "aharush-tandem-lab01-os",
            "run": "aharush-tandem-lab01-run",
        },
        oc=["oc", "--kubeconfig", str(arguments.kubeconfig), "--context", arguments.context],
        helm=[
            "helm",
            "--kubeconfig",
            str(arguments.kubeconfig),
            "--kube-context",
            arguments.context,
        ],
        target_server=arguments.expected_api_server,
        target_identity="system:admin",
        source_commit="a" * 40,
        source_tree_clean=True,
        storage_class="local-path",
    )
    plan = foundation.FoundationPlan(
        target=target,
        output_dir=tmp_path,
        install_inventory={},
        report={"status": "INSTALLING", "review_sha256": "target-bound-hash"},
    )
    events: list[str] = []

    def preflight_target(**kwargs):
        assert kwargs["arguments"].context == "explicit-target"
        events.append("target-preflight")
        return target

    def render_install_plan(received_target):
        assert received_target is target
        events.append("render")
        return plan

    def verify_install_plan(received_plan, *, allow_auto_apply):
        assert received_plan is plan
        assert allow_auto_apply is True
        events.append("permissions-and-review")
        return plan

    monkeypatch.setattr(validation, "preflight_target", preflight_target)
    monkeypatch.setattr(plan_tools, "render_install_plan", render_install_plan)
    monkeypatch.setattr(plan_tools, "verify_install_plan", verify_install_plan)
    monkeypatch.setattr(
        install, "apply_controller", lambda received_plan: events.append("controller")
    )
    monkeypatch.setattr(
        install,
        "apply_foundation_namespaces",
        lambda received_plan: events.append("gateway-namespace"),
    )
    monkeypatch.setattr(install, "install_gateway", lambda received_plan: events.append("gateway"))
    monkeypatch.setattr(
        readiness,
        "verify_foundation_readiness",
        lambda received_plan: (
            events.append("verify")
            or {"controller": {"ready_replicas": 1}, "gateway": {"ready_replicas": 1}}
        ),
    )

    def run_registered_tasks(arguments):
        task_args = SimpleNamespace(**arguments)
        task_context = SimpleNamespace()
        for toolbox_task in (
            main.verify_target,
            main.render_install_plan,
            main.verify_install_permissions,
            main.install_controller,
            main.create_gateway_namespace,
            main.install_openshell_gateway,
            main.verify_admin_foundation,
        ):
            toolbox_task.original_func(task_args, task_context)
        return task_context

    monkeypatch.setattr(main, "execute_tasks", run_registered_tasks)
    result = main.run(
        kubeconfig=Path("/secure/target.kubeconfig"),
        target_context="explicit-target",
        expected_api_server="https://api.example.com:6443",
        assets_dir=tmp_path / "assets",
        output_dir=tmp_path,
        configuration=validation.validate_configuration(None),
        apply=True,
        allow_auto_apply=True,
    )

    assert events == [
        "target-preflight",
        "render",
        "permissions-and-review",
        "controller",
        "gateway-namespace",
        "gateway",
        "verify",
    ]
    assert result.report["status"] == "READY_ADMIN_FOUNDATION"
    assert result.report["readiness"]["controller"]["ready_replicas"] == 1
