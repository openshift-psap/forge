"""Unit tests for submit_and_wait toolbox (Fournos job launch/wait).

Regression coverage for Fournos integration used by RHAIIS CPU CI pipelines.
Does not introduce submit_and_wait behavior — it guards existing EarlyReturn,
status polling, and retry configuration.
"""

from __future__ import annotations

import types
from pathlib import Path

import pytest

from projects.core.dsl import shell
from projects.core.dsl.control_flow import EarlyReturn

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_result(stdout="", stderr="", returncode=0, command="oc"):
    return shell.CommandResult(stdout=stdout, stderr=stderr, returncode=returncode, command=command)


def _args(**kwargs):
    return types.SimpleNamespace(**kwargs)


def _ctx(**kwargs):
    return types.SimpleNamespace(**kwargs)


# ---------------------------------------------------------------------------
# wait_for_job_to_resolve – status polling logic
#
# Tasks are called directly (not via execute_tasks) because execute_tasks
# resolves tasks from the script-manager registry keyed by the *caller's*
# file, not from the dict passed to it.  Calling the @task wrapper directly
# exercises the same function body without the DSL pipeline machinery.
# ---------------------------------------------------------------------------


def test_resolve_returns_truthy_on_pending(monkeypatch):
    """wait_for_job_to_resolve returns truthy when job reaches Pending status."""
    monkeypatch.setattr(shell, "run", lambda *a, **kw: _make_result(stdout="Pending"))

    from projects.fournos_launcher.toolbox.submit_and_wait.main import wait_for_job_to_resolve

    result = wait_for_job_to_resolve(
        _args(namespace="fournos-jobs"), _ctx(final_job_name="test-job")
    )
    assert result


def test_resolve_raises_on_not_found(monkeypatch):
    """wait_for_job_to_resolve raises FournosJobFailureError immediately when job is not found."""
    monkeypatch.setattr(
        shell, "run", lambda *a, **kw: _make_result(stdout="", stderr="not found", returncode=1)
    )

    from projects.fournos_launcher.toolbox.submit_and_wait.main import (
        FournosJobFailureError,
        wait_for_job_to_resolve,
    )

    with pytest.raises(FournosJobFailureError):
        wait_for_job_to_resolve(_args(namespace="fournos-jobs"), _ctx(final_job_name="test-job"))


def test_resolve_raises_on_stopping(monkeypatch):
    """wait_for_job_to_resolve raises FournosJobFailureError when job enters Stopping."""
    monkeypatch.setattr(shell, "run", lambda *a, **kw: _make_result(stdout="Stopping"))

    from projects.fournos_launcher.toolbox.submit_and_wait.main import (
        FournosJobFailureError,
        wait_for_job_to_resolve,
    )

    with pytest.raises(FournosJobFailureError):
        wait_for_job_to_resolve(_args(namespace="fournos-jobs"), _ctx(final_job_name="test-job"))


def test_resolve_succeeds_immediately_when_already_running(monkeypatch):
    """If job is already Running/Admitted/Succeeded, wait_for_job_to_resolve returns immediately."""
    from projects.fournos_launcher.toolbox.submit_and_wait.main import wait_for_job_to_resolve

    for terminal_status in ["Running", "Admitted", "Succeeded"]:
        monkeypatch.setattr(
            shell, "run", lambda *a, status=terminal_status, **kw: _make_result(stdout=status)
        )
        result = wait_for_job_to_resolve(
            _args(namespace="fournos-jobs"), _ctx(final_job_name="test-job")
        )
        assert result, f"Expected truthy result for status={terminal_status}"


# ---------------------------------------------------------------------------
# wait_for_job_completion – delay changed from 10s to 30s (doc check)
# ---------------------------------------------------------------------------


def test_wait_for_job_completion_retry_config():
    """wait_for_job_completion should have 3000 attempts and 30s delay (not 10s)."""
    from projects.fournos_launcher.toolbox.submit_and_wait import main as m

    retry_cfg = m.wait_for_job_completion._retry_config
    assert retry_cfg["delay"] == 30
    assert retry_cfg["attempts"] == 3000


# ---------------------------------------------------------------------------
# capture_pod_logs – off by default, opt-in (the nightly launcher opts in)
# ---------------------------------------------------------------------------


def test_capture_pod_logs_defaults_to_off():
    """run() must default capture_pod_logs to False: the artifact directory is public."""
    import inspect

    from projects.fournos_launcher.toolbox.submit_and_wait.main import run

    default = inspect.signature(run).parameters["capture_pod_logs"].default
    assert default is False, "pod log capture must be opt-in, not the launcher default"


def test_capture_pod_information_skips_logs_when_disabled(monkeypatch):
    """capture_pod_information must not fetch pod logs when capture_pod_logs=False."""
    commands = []
    monkeypatch.setattr(
        shell, "run", lambda cmd, **kw: commands.append(cmd) or _make_result(stdout="")
    )

    from projects.fournos_launcher.toolbox.submit_and_wait.main import capture_pod_information

    result = capture_pod_information(
        _args(
            namespace="fournos-jobs",
            capture_pod_logs=False,
            status_dest=Path("/tmp/status"),
        ),
        _ctx(final_job_name="test-job"),
    )

    assert "task_logs" not in " ".join(commands)
    assert "Captured pod status" in result
    assert not any("oc logs" in cmd for cmd in commands)


def test_capture_pod_information_fetches_logs_when_enabled(monkeypatch):
    """capture_pod_information fetches pod logs into task_logs/ when capture_pod_logs=True."""
    monkeypatch.setattr(
        shell,
        "run",
        lambda cmd, **kw: (
            _make_result(stdout="test-pod-1 test-pod-2")
            if "jsonpath" in cmd
            else _make_result(stdout="pod log line")
        ),
    )
    monkeypatch.setattr(shell, "mkdir", lambda *a, **kw: None)

    from projects.fournos_launcher.toolbox.submit_and_wait.main import capture_pod_information

    result = capture_pod_information(
        _args(
            namespace="fournos-jobs",
            capture_pod_logs=True,
            status_dest=Path("/tmp/status"),
        ),
        _ctx(final_job_name="test-job"),
    )

    assert "2 pods" in result


# ---------------------------------------------------------------------------
# check_early_return – passthrough when wait=True
# ---------------------------------------------------------------------------


def test_check_early_return_noop_when_wait_true():
    """check_early_return returns a plain string (no EarlyReturn) when wait=True."""
    from projects.fournos_launcher.toolbox.submit_and_wait.main import check_early_return

    result = check_early_return(_args(wait=True), _ctx(final_job_name="test-job"))
    assert result
    assert not isinstance(result, EarlyReturn)


def test_job_template_renders_optional_priority():
    """job.yaml.j2 includes spec.priority only when args.priority is set."""
    import jinja2
    import yaml

    from projects.fournos_launcher.toolbox.submit_and_wait import main as m

    template_path = Path(m.__file__).parent / "templates" / "job.yaml.j2"
    env = jinja2.Environment()
    env.filters["toyaml"] = lambda v: yaml.safe_dump(v, default_flow_style=False).rstrip()
    tmpl = env.from_string(template_path.read_text())

    base_args = dict(
        namespace="psap-automation",
        ci_label=None,
        annotations={},
        ttl="24h",
        owner="Harshith-umesh",
        display_name="nightly job",
        clusterless=False,
        cluster_name="zeus",
        exclusive=False,
        pipeline_name="forge-full",
        gpu_count=2,
        gpu_type="h200",
        project="rhaiis",
        args=["nvidia", "vllm", "zeus", "llama-70b"],
        variables_overrides={"tests.rhaiis.version": "vLLM-0.35.0"},
        env={},
    )
    ctx = _ctx(final_job_name="rhaiis-nightly-test")

    with_priority = yaml.safe_load(
        tmpl.render(args=_args(**base_args, priority="nightly"), ctx=ctx)
    )
    assert with_priority["spec"]["priority"] == "nightly"
    assert with_priority["spec"]["exclusive"] is False
    assert with_priority["spec"]["hardware"] == {"gpuCount": 2, "gpuType": "h200"}

    numeric_priority = yaml.safe_load(tmpl.render(args=_args(**base_args, priority="123"), ctx=ctx))
    assert numeric_priority["spec"]["priority"] == "123"
    assert isinstance(numeric_priority["spec"]["priority"], str)

    without_priority = yaml.safe_load(tmpl.render(args=_args(**base_args, priority=""), ctx=ctx))
    assert "priority" not in without_priority["spec"]
    assert "annotations" not in without_priority["metadata"]

    with_annotations = yaml.safe_load(
        tmpl.render(
            args=_args(
                **{
                    **base_args,
                    "annotations": {
                        "fournos.dev/cpt-run-id": "run-123",
                        "fournos.dev/cpt-pipeline-key": "cpt-rhaiis-3.6-h200",
                        "fournos.dev/cpt-run-metadata": '{"version_label":"vLLM-0.35.0","workloads":["profile1"]}',
                    },
                },
                priority="nightly",
            ),
            ctx=ctx,
        )
    )
    assert with_annotations["metadata"]["annotations"] == {
        "fournos.dev/cpt-run-id": "run-123",
        "fournos.dev/cpt-pipeline-key": "cpt-rhaiis-3.6-h200",
        "fournos.dev/cpt-run-metadata": '{"version_label":"vLLM-0.35.0","workloads":["profile1"]}',
    }
