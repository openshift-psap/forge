#!/usr/bin/env python3

from __future__ import annotations

import logging
import subprocess

from projects.core.dsl import entrypoint, execute_tasks, retry, shell, task
from projects.core.dsl.utils.k8s import oc, oc_get_json

logger = logging.getLogger("DSL")


@entrypoint
def run(
    *,
    namespace: str,
    inference_service_name: str,
    smoke_pod_name: str | None = None,
    benchmark_job_name: str | None = None,
    cleanup_all_llm_d_resources: bool = False,
    delete_inference_service: bool = True,
) -> int:
    """
    Clean up test resources including jobs, PVCs, and llminferenceservice.

    Args:
        namespace: Namespace containing the resources
        inference_service_name: Name of the LLM inference service
        smoke_pod_name: Name of the smoke test pod (optional)
        benchmark_job_name: Name of the benchmark job (optional)
        cleanup_all_llm_d_resources: Clean up all llm_d labeled resources
        delete_inference_service: Delete the inference service (and its Kueue
            workloads and pods). False keeps the deployment for a later test
            run reusing it; the smoke pod and benchmark resources are still
            cleaned up.
    """

    execute_tasks(locals())
    return 0


@task
def setup_directories(args, ctx):
    """Create artifact directories"""

    artifacts_dir = args.artifact_dir / "artifacts"
    artifacts_dir.mkdir(parents=True, exist_ok=True)

    ctx.benchmark_name = args.benchmark_job_name
    if not ctx.benchmark_name and not args.cleanup_all_llm_d_resources:
        ctx.benchmark_name = "guidellm-benchmark"

    return f"Prepared cleanup for namespace {args.namespace}"


@task
def delete_smoke_test_pod(args, ctx):
    """Delete smoke test pod if specified"""

    if not args.smoke_pod_name:
        return "No smoke pod specified, skipping"

    _best_effort_delete(
        "smoke helper pod",
        "delete",
        "pod",
        args.smoke_pod_name,
        "-n",
        args.namespace,
        "--ignore-not-found=true",
    )

    return f"Deleted smoke test pod {args.smoke_pod_name}"


@task
def delete_benchmark_resources(args, ctx):
    """Delete benchmark job, PVC and related resources"""

    if not ctx.benchmark_name:
        return "No benchmark resources specified, skipping"

    _best_effort_delete(
        "benchmark helper job and pvc",
        "delete",
        "job,pvc",
        ctx.benchmark_name,
        "-n",
        args.namespace,
        "--ignore-not-found=true",
    )
    _best_effort_delete(
        "benchmark helper copy pod",
        "delete",
        "pod",
        f"{ctx.benchmark_name}-copy",
        "-n",
        args.namespace,
        "--ignore-not-found=true",
    )

    # For runtime cleanup, also handle the default benchmark name
    if args.cleanup_all_llm_d_resources and ctx.benchmark_name != "guidellm-benchmark":
        _best_effort_delete(
            "default benchmark helper job and pvc",
            "delete",
            "job,pvc",
            "guidellm-benchmark",
            "-n",
            args.namespace,
            "--ignore-not-found=true",
        )
        _best_effort_delete(
            "default benchmark helper copy pod",
            "delete",
            "pod",
            "guidellm-benchmark-copy",
            "-n",
            args.namespace,
            "--ignore-not-found=true",
        )

    return f"Deleted benchmark resources for {ctx.benchmark_name}"


@task
def delete_llm_d_labeled_resources(args, ctx):
    """Delete all llm_d labeled resources when cleanup_all is enabled"""

    if not args.cleanup_all_llm_d_resources:
        return "Cleanup all llm_d resources disabled, skipping"

    if not args.delete_inference_service:
        return "Keeping the inference service for a later run, skipping labeled cleanup"

    _best_effort_delete(
        "llm_d jobs",
        "delete",
        "job",
        "-n",
        args.namespace,
        "-l",
        "forge.openshift.io/project=llm_d",
        "--ignore-not-found=true",
    )
    _best_effort_delete(
        "llm_d pods",
        "delete",
        "pod",
        "-n",
        args.namespace,
        "-l",
        "forge.openshift.io/project=llm_d",
        "--ignore-not-found=true",
    )
    _best_effort_delete(
        "llm_d inference services",
        "delete",
        "llminferenceservice",
        "-n",
        args.namespace,
        "-l",
        "forge.openshift.io/project=llm_d",
        "--ignore-not-found=true",
    )
    _best_effort_delete(
        "llm_d non-preserved pvcs",
        "delete",
        "pvc",
        "-n",
        args.namespace,
        "-l",
        "forge.openshift.io/project=llm_d,forge.openshift.io/preserve!=true",
        "--ignore-not-found=true",
    )

    return "Deleted all llm_d labeled resources"


@task
def delete_inference_service(args, ctx):
    """Delete the LLM inference service"""

    if not args.delete_inference_service:
        return (
            f"Keeping llminferenceservice {args.inference_service_name} "
            "for a later test run reusing it"
        )

    result = oc(
        "delete",
        "llminferenceservice",
        args.inference_service_name,
        "-n",
        args.namespace,
        "--ignore-not-found=true",
        "--timeout=30s",
        check=False,
    )
    if result.returncode != 0:
        logger.error(
            "Failed to delete llminferenceservice/%s (rc=%d), capturing describe",
            args.inference_service_name,
            result.returncode,
        )
        oc(
            "describe",
            "llminferenceservice",
            args.inference_service_name,
            "-n",
            args.namespace,
            check=False,
        )
        raise RuntimeError(
            f"Failed to delete llminferenceservice/{args.inference_service_name} "
            f"in {args.namespace} (rc={result.returncode})"
        )

    # Check if something was actually deleted by looking at the output
    if result.stdout.strip():
        return f"Deleted llminferenceservice {args.inference_service_name}"
    else:
        return (
            f"LLMInferenceService {args.inference_service_name} was not found (already cleaned up)"
        )


@task
def delete_workloads(args, ctx):
    """Delete Kueue workloads associated with the inference service"""

    if not args.delete_inference_service:
        return f"Keeping Kueue workloads of {args.inference_service_name} with the deployment"

    # Delete workloads that match the inference service name pattern
    result = oc(
        "delete",
        "workload.kueue.x-k8s.io",
        "-l",
        f"kueue.x-k8s.io/pod-group-name={args.inference_service_name}",
        "-n",
        args.namespace,
        "--ignore-not-found=true",
        "--timeout=30s",
        check=False,
    )

    if result.returncode != 0 and "the server doesn't have a resource type" in result.stderr:
        logger.info(
            "Kueue workload CRDs not available for %s, skipping workload cleanup",
            args.inference_service_name,
        )
        return f"Kueue not available for {args.inference_service_name}, skipped workload cleanup"

    if result.returncode != 0:
        logger.warning(
            "Failed to delete workloads for %s (rc=%d), continuing cleanup",
            args.inference_service_name,
            result.returncode,
        )
        return f"Failed to delete workloads for {args.inference_service_name}, continuing"

    # Check if something was actually deleted by looking at the output
    if not result.stdout.strip():
        return f"No Kueue workloads found for {args.inference_service_name} (already cleaned up)"

    return f"Deleted Kueue workloads for {args.inference_service_name}"


@retry(attempts=90, delay=10, backoff=1.0)
@task
def wait_for_workload_pods_deletion(args, ctx):
    """Wait for all llm-d workload pods to be deleted"""

    if not args.delete_inference_service:
        return f"Keeping the pods of {args.inference_service_name} with the deployment"

    # Show current pods in plain text with logs enabled
    shell.run(
        f"oc get pods -n {args.namespace} -l app.kubernetes.io/name={args.inference_service_name}",
        check=False,
        log_stdout=True,
    )

    shell.run(
        f"oc get pods -n {args.namespace} -l app.kubernetes.io/name={args.inference_service_name} -o json",
        check=False,
        log_stdout=False,
    )

    if _llm_d_pods_gone(args.namespace, args.inference_service_name):
        return f"All llm-d workload pods deleted from {args.namespace}"

    return (False, f"Waiting for llm-d workload pods deletion in {args.namespace}")


def _best_effort_delete(description: str, *oc_args: str) -> None:
    """Best effort deletion of Kubernetes resources with timeout."""
    try:
        result = oc(*oc_args, "--timeout=300s", check=False)
        if result.returncode != 0:
            logger.warning(
                "Failed to delete %s (rc=%d), capturing describe", description, result.returncode
            )
            describe_args = tuple(a for a in oc_args if a != "delete")
            oc("describe", *describe_args, check=False)
    except subprocess.TimeoutExpired:
        logger.warning("Timed out deleting %s: oc %s", description, " ".join(oc_args))


def _llm_d_pods_gone(namespace: str, inference_service_name: str) -> bool:
    """Check if all llm-d workload pods are gone"""
    payload = oc_get_json(
        "pods",
        namespace=namespace,
        selector=f"app.kubernetes.io/name={inference_service_name}",
        ignore_not_found=True,
    )
    return not payload or not payload.get("items")


if __name__ == "__main__":
    run.main()
