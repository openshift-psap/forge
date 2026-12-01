"""Exercise the deployed-image cleanup result emitted by the shared Tekton Task."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

FORGE_ROOT = Path(__file__).resolve().parents[2]
TASK_PATH = FORGE_ROOT / "fournos/gitops/base/workflows/task-forge-step.yaml"


@pytest.mark.parametrize(
    ("project", "test_started", "preflight_proof", "pod_remains", "expected_result"),
    [
        ("rhaiis", False, False, False, True),
        ("rhaiis", False, False, True, False),
        ("rhaiis", True, False, False, False),
        ("rhaiis", True, True, False, True),  # Interrupted before deploying resources.
        ("llm_d", False, False, True, False),
        (None, False, False, False, False),  # PR-checkout runs have no cleanup contract.
    ],
)
def test_shared_post_cleanup_result_requires_verified_rhaiis_resources(
    tmp_path: Path,
    project: str | None,
    test_started: bool,
    preflight_proof: bool,
    pod_remains: bool,
    expected_result: bool,
) -> None:
    task = yaml.safe_load(TASK_PATH.read_text())
    script = next(
        step["script"]
        for step in task["spec"]["steps"]
        if step["name"] == "verify-preemption-cleanup"
    )
    result_path = tmp_path / "cleanup-result"
    script = script.replace("$(results.preemption-cleanup-verified.path)", str(result_path))
    script = script.replace("$(workspaces.artifacts.path)", str(tmp_path))

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    annotations = {}
    if project:
        annotations = {
            "fournos.dev/preemption-cleanup-project": project,
            "fournos.dev/preemption-cleanup-task": "04-post-cleanup",
        }
    children = [{"kind": "TaskRun", "pipelineTaskName": "03-test"}] if test_started else []
    pipeline_run = {
        "metadata": {"annotations": annotations},
        "status": {"childReferences": children},
    }
    (tmp_path / "pipelinerun.json").write_text(json.dumps(pipeline_run), encoding="utf-8")
    if preflight_proof:
        (tmp_path / ".rhaiis-no-target-resources").touch()
    kubeconfig = tmp_path / "kubeconfig"
    kubeconfig.touch()
    fake_oc = fake_bin / "oc"
    fake_oc.write_text(
        """#!/bin/sh
case "$2" in
    pipelinerun/example-job) cat "$FAKE_PIPELINERUN_JSON" ;;
    pipelineruns.tekton.dev/example-job) exit 1 ;;
    pod)
        if [ "$FAKE_POD_REMAINS" = 1 ]; then
            printf 'pod/example-job-gpu\\n'
        fi
        ;;
esac
""",
        encoding="utf-8",
    )
    fake_oc.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{fake_bin}:{Path(sys.executable).parent}:{os.environ['PATH']}",
        "FAKE_PIPELINERUN_JSON": str(tmp_path / "pipelinerun.json"),
        "FAKE_POD_REMAINS": "1" if pod_remains else "0",
        "FOURNOS_STEP": "post-cleanup",
        "FJOB_NAME": "example-job",
        "FOURNOS_WORKLOAD_NAMESPACE": "fournos",
        "FORGE_HOME": str(FORGE_ROOT),
        "KUBECONFIG_SECRET_PARAM": "example-kubeconfig",
        "TARGET_KUBECONFIG": str(kubeconfig),
    }

    subprocess.run(["bash", "-c", script], env=env, check=True)

    assert result_path.exists() is expected_result
    if expected_result:
        assert result_path.read_text() == "true"
