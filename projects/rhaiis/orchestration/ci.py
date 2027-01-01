#!/usr/bin/env python3

import base64
import json
import logging
import os
import types
from pathlib import Path

import click
import prepare_rhaiis
import test_rhaiis

from projects.caliper.orchestration.export import ensure_mlflow_destination_marker
from projects.core.agentic_review.config_review import trigger_config_review_for_ci
from projects.core.agentic_review.failure_review import agent_review_on_failure
from projects.core.ci_entrypoint.fournos_resolve import create_fournos_resolve_entrypoint
from projects.core.dsl.utils.k8s import oc
from projects.core.library import ci as ci_lib
from projects.core.library import env, vault
from projects.core.library.ci import ensure_kubeconfig_works
from projects.core.library.export import caliper_export_entrypoint
from projects.rhaiis.orchestration import runtime_config

logger = logging.getLogger(__name__)


def list_vaults() -> list[str]:
    """Vaults referenced in the FournosJob ``spec.secretRefs``.

    Fournos fails with ``SecretRefNotFound`` when a referenced vault is missing
    from the hub, so only mandatory vaults are referenced. Optional vaults
    (``vaults_optional``) are mounted for local runs when present, and a job
    that needs one (e.g. psap-forge-hf to create ``storage-config``) must
    otherwise rely on a pre-provisioned Secret.
    """
    test_rhaiis.init()
    return runtime_config.get_mandatory_vaults()


def resolve_hardware_request(hardware_spec: dict) -> dict:
    test_rhaiis.init()

    if hardware_spec.get("gpuType"):
        return hardware_spec

    # CPU jobs never get a GPU reservation.
    accelerator = runtime_config.get_accelerator()
    if accelerator == "cpu":
        return {}

    # GPU job without an explicit hardware section (e.g. `/test` without `/gpu`):
    # infer the GPU type and count from the model and preset configuration.
    from projects.core.library import config as _cfg

    model_key = runtime_config.get_test_model_key()
    model = runtime_config.get_model(model_key)
    engine = runtime_config.get_engine()
    engine_defaults = _cfg.project.get_config(f"rhaiis.engines.{engine}.args") or {}
    ea = runtime_config.merge_engine_args(engine_defaults, model, {}, engine)
    tp_size = int(ea.get("tensor-parallel-size") or ea.get("tp-size") or ea.get("tp_size") or 1)

    gpu_type = runtime_config.get_gpu_type(accelerator)

    if not gpu_type:
        return {}

    hardware_spec["gpuCount"] = tp_size
    hardware_spec["gpuType"] = gpu_type

    return hardware_spec


@click.group()
@click.pass_context
@ci_lib.safe_ci_function
@agent_review_on_failure
def main(ctx):
    """RHAIIS Project CI Operations for FORGE."""
    ctx.ensure_object(types.SimpleNamespace)
    test_rhaiis.init()

    if ctx.invoked_subcommand == "resolve-fournos-config":
        return

    optional_vaults = runtime_config.get_optional_vaults()
    vault.init(
        mandatory_vaults=runtime_config.get_mandatory_vaults(),
        optional_vaults=optional_vaults,
    )
    ensure_mlflow_destination_marker()

    if ctx.invoked_subcommand == "export-artifacts":
        from projects.rhaiis.orchestration.slack_provider import RhaiisSlackProvider

        ctx.obj.notification_provider = RhaiisSlackProvider()
    else:
        ensure_kubeconfig_works()


@main.command()
@click.pass_context
@ci_lib.safe_ci_entrypoint
def prepare(ctx):
    """Prepare phase - Set up environment and dependencies."""
    return prepare_rhaiis.prepare()


@main.command()
@click.pass_context
@ci_lib.safe_ci_entrypoint
@agent_review_on_failure
def test(ctx):
    """Test phase - Deploy model, run benchmarks, capture results."""
    trigger_config_review_for_ci(env.BASE_ARTIFACT_DIR, async_mode=True)
    return test_rhaiis.test()


@main.command()
@click.pass_context
@ci_lib.safe_ci_entrypoint
def pre_cleanup(ctx):
    """Pre-cleanup phase - no-op to avoid cleaning up running resources."""
    return 0


_CPU_LABEL_STATE_FILE = "cpu_label_state.json"
_CPU_CREATED_SECRET_MARKER = "cpu_created_storage_config"


def _cpu_job_state_dir() -> Path:
    """Directory shared by every step of the job.

    ``BASE_ARTIFACT_DIR`` is the current step's directory, so preflight and
    post-cleanup would otherwise write and read different files. Fournos exports
    ``ARTIFACT_BASE_DIR`` as the job artifact root; outside Fournos the parent of
    the step (or run) directory holds the other phases.
    """
    configured_root = os.environ.get("ARTIFACT_BASE_DIR")
    if configured_root:
        return Path(configured_root)
    if env.BASE_ARTIFACT_DIR is None:
        raise RuntimeError("Cannot locate the CPU job state directory: BASE_ARTIFACT_DIR is unset")
    return Path(env.BASE_ARTIFACT_DIR).parent


def _cpu_label_state_path() -> Path:
    return _cpu_job_state_dir() / _CPU_LABEL_STATE_FILE


def _cpu_created_secret_marker() -> Path:
    return _cpu_job_state_dir() / _CPU_CREATED_SECRET_MARKER


def _secret_uid(namespace: str) -> str:
    """UID of the storage-config Secret, or an empty string when it is absent."""
    result = oc(
        "get",
        "secret",
        "storage-config",
        "-n",
        namespace,
        "-o",
        "jsonpath={.metadata.uid}",
        check=False,
        log_stdout=False,
    )
    if result.returncode == 0:
        return (result.stdout or "").strip()

    error = (result.stderr or result.stdout or "").strip()
    if "NotFound" in error or "not found" in error:
        return ""
    raise RuntimeError(f"Failed to look up storage-config in {namespace}: {error}")


def _read_secret_marker() -> tuple[str, str]:
    """Namespace and Secret UID recorded when preflight created the Secret."""
    lines = _cpu_created_secret_marker().read_text().splitlines()
    namespace = lines[0].strip() if lines else ""
    uid = lines[1].strip() if len(lines) > 1 else ""
    return namespace or runtime_config.get_namespace(), uid


def _drop_stale_secret_marker(namespace: str, uid: str) -> None:
    """Forget an ownership record that does not match the Secret now present.

    The marker lives at the job artifact root, which local runs share between
    invocations. A marker whose UID is not the UID of the current Secret belongs
    to a Secret that was replaced or pre-provisioned, so this job must not
    delete it.
    """
    marker = _cpu_created_secret_marker()
    if not marker.exists():
        return
    recorded_namespace, recorded_uid = _read_secret_marker()
    if recorded_namespace == namespace and recorded_uid == uid:
        return
    logger.info("Dropping stale storage-config ownership record")
    marker.unlink()


def _cleanup_cpu_resources() -> None:
    """Remove only the CPU resources preflight created.

    Preflight may reuse a pre-existing ``storage-config`` Secret or node labels
    applied by an operator. Removing those would break other benchmarks sharing
    the namespace or worker nodes, so cleanup is driven by the state preflight
    recorded (label ledger file, secret marker file).
    """
    label_state_path = _cpu_label_state_path()
    if label_state_path.exists():
        from projects.rhaiis.toolbox.diagnose_cpu_cluster.main import (
            run as diagnose_cpu_cluster,
        )

        diagnose_cpu_cluster(remove_labels=True, label_state_path=str(label_state_path))
    else:
        logger.info("No CPU labels recorded by preflight; leaving node labels in place")

    marker = _cpu_created_secret_marker()
    if not marker.exists():
        logger.info("storage-config secret was not created by preflight; leaving it in place")
        return

    namespace, recorded_uid = _read_secret_marker()
    current_uid = _secret_uid(namespace)
    if not recorded_uid or current_uid != recorded_uid:
        logger.info(
            "storage-config in %s is not the Secret preflight created; leaving it in place",
            namespace,
        )
        marker.unlink()
        return

    oc(
        "delete",
        "secret",
        "storage-config",
        "-n",
        namespace,
        "--ignore-not-found",
        check=False,
        log_stdout=False,
    )
    marker.unlink()


@main.command()
@click.pass_context
@ci_lib.safe_ci_entrypoint
def post_cleanup(ctx):
    """Post-cleanup phase - Clean up resources after test."""
    cleanup_result = None
    try:
        if runtime_config.get_accelerator() == "cpu":
            _cleanup_cpu_resources()
    finally:
        cleanup_result = prepare_rhaiis.cleanup()
    return cleanup_result


def _ensure_storage_config_secret(namespace: str) -> None:
    """Create storage-config secret with HF_TOKEN if it does not already exist.

    CPU-only helper: mirrors the secret GPU clusters pre-provision manually.
    """
    existing_uid = _secret_uid(namespace)
    if existing_uid:
        _drop_stale_secret_marker(namespace, existing_uid)
        logger.info("Secret storage-config already exists in %s", namespace)
        return

    token_path = vault.get_vault_content_path("psap-forge-hf", "hf_token")
    if token_path is None or not token_path.exists():
        raise RuntimeError(
            f"storage-config secret is missing in {namespace} and the "
            "psap-forge-hf vault has no hf_token. Create the Secret manually "
            f"(see CPU_TESTING.md) or provide the vault"
        )

    token_b64 = base64.b64encode(token_path.read_text().strip().encode()).decode()
    manifest = {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": "storage-config", "namespace": namespace},
        "type": "Opaque",
        "data": {"HF_TOKEN": token_b64},
    }
    oc("apply", "-f", "-", input_text=json.dumps(manifest), handled_secretly=True)
    logger.info("Created storage-config secret in %s", namespace)

    # Record ownership, including the UID, so post-cleanup deletes this Secret
    # and never a different one that replaced or pre-dated it.
    created_uid = _secret_uid(namespace)
    marker = _cpu_created_secret_marker()
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(f"{namespace}\n{created_uid}\n")


def _verify_model_pvc(namespace: str, pvc_name: str) -> None:
    """Warn when the model-cache PVC is missing (GPU clusters pre-provision it manually)."""
    result = oc("get", "pvc", pvc_name, "-n", namespace, check=False, log_stdout=False)
    if result.returncode == 0:
        logger.info("Model PVC %s exists in %s", pvc_name, namespace)
    else:
        logger.warning(
            "Model PVC %s not found in %s — create it manually before deploying "
            "(see CPU_TESTING.md)",
            pvc_name,
            namespace,
        )


@main.command()
@click.pass_context
@ci_lib.safe_ci_entrypoint
def preflight(ctx) -> int:
    """Preflight check phase - Validate that the cluster is ready for testing."""

    if runtime_config.get_accelerator() == "cpu":
        from projects.rhaiis.toolbox.diagnose_cpu_cluster.main import (
            run as diagnose_cpu_cluster,
        )

        namespace = runtime_config.get_namespace()
        rhaiis_cpu_image, vanilla_cpu_image = runtime_config.get_cpu_images()
        diagnose_cpu_cluster(
            apply_labels=True,
            strict=True,
            rhaiis_cpu_image=rhaiis_cpu_image,
            vanilla_cpu_image=vanilla_cpu_image,
            label_state_path=str(_cpu_label_state_path()),
        )

        _ensure_storage_config_secret(namespace)

        deploy_cfg = runtime_config.get_deploy_config()
        pvc_name = deploy_cfg.get("storage_pvc", "")
        if pvc_name:
            _verify_model_pvc(namespace, pvc_name)

    return 0


main.add_command(caliper_export_entrypoint)
main.add_command(
    create_fournos_resolve_entrypoint(
        vault_list_func=list_vaults,
        hardware_resolver_func=resolve_hardware_request,
    )
)

if __name__ == "__main__":
    main()
