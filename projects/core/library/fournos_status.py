"""Publish Forge updates on FournosJob status."""

from __future__ import annotations

import json
import logging
import os
import shlex

from projects.core.library import env, run

logger = logging.getLogger(__name__)


def relevant_deployments_status_patch(reference: dict | None) -> dict:
    """Build a narrow merge patch for Forge-owned FournosJob status."""
    deployments = [reference] if reference is not None else None
    return {
        "status": {
            "engineStatus": {
                "forge": {
                    "relevantDeployments": deployments,
                }
            }
        }
    }


def patch_fjob_relevant_deployments(
    job_name: str,
    namespace: str,
    reference: dict | None,
) -> None:
    """Patch only the Forge deployment reference in FournosJob status."""
    patch_fjob_status(
        job_name,
        namespace,
        relevant_deployments_status_patch(reference),
        action="clear" if reference is None else "publish",
    )


def patch_fjob_status(
    job_name: str,
    namespace: str,
    patch: dict,
    *,
    action: str,
    return_job: bool = False,
) -> dict | None:
    """Send a narrow status patch to the management cluster."""
    if not env.running_inside_fournos():
        return None

    if not job_name:
        raise ValueError("FournosJob name is required")

    command = [
        "oc",
        "patch",
        "fournosjob",
        job_name,
        "-n",
        namespace,
        "--type=merge",
        "--subresource=status",
        "-p",
        json.dumps(patch),
    ]
    if return_job:
        command.extend(["-o", "json"])
    management_env = {key: value for key, value in os.environ.items() if key != "KUBECONFIG"}
    result = run.run(
        shlex.join(command),
        check=False,
        capture_stdout=return_job,
        capture_stderr=True,
        timeout=10,
        env=management_env,
    )

    if result.returncode != 0:
        raise RuntimeError(
            f"Could not {action} status on FournosJob {job_name} "
            f"(exit={result.returncode}): {(result.stderr or '').strip()[:500]}"
        )

    logger.info("%s status on FournosJob %s", action.title(), job_name)
    return json.loads(result.stdout) if return_job else None
