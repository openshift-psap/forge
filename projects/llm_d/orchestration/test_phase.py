from __future__ import annotations

import json
import logging
import shutil
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from projects.caliper.engine.kpi.dataclasses import TimingData
from projects.cluster.library.prom.collection import (
    capture_prometheus,
    prepare_user_workload_monitoring,
    validate_user_workload_monitoring,
)
from projects.core.ci_entrypoint.prepare_ci import CI_METADATA_DIRNAME
from projects.core.dsl import shell
from projects.core.dsl.utils import slugify_identifier
from projects.core.dsl.utils.k8s import oc
from projects.core.library import config, env
from projects.core.library.postprocess import (
    create_test_metadata,
    run_and_postprocess,
    update_test_labels_with_status,
    update_test_labels_with_timing,
)
from projects.core.library.run import SignalInterrupt
from projects.core.orchestration.utils.k8s import ensure_namespace
from projects.gpu_operator.toolbox.validate_gpu_operator_dcgm import (
    main as validate_gpu_operator_dcgm,
)
from projects.guidellm.library import benchconf as benchconf_lib  # noqa: F401
from projects.guidellm.toolbox.run_guidellm_benchmark import build_guidellm_args
from projects.guidellm.toolbox.run_guidellm_benchmark import main as run_guidellm_benchmark_command
from projects.guidellm.toolbox.run_smoke_request import main as run_smoke_request_command
from projects.kserve.toolbox.capture_llmisvc_state import main as capture_llmisvc_state
from projects.kserve.toolbox.deploy_llmisvc import main as deploy_llmisvc
from projects.kserve.toolbox.deploy_sim_llmisvc import main as deploy_sim_llmisvc_command
from projects.kserve.toolbox.wait_kserve_ready import main as wait_kserve_ready
from projects.llm_d.orchestration import profiler_phase, runtime_config
from projects.llm_d.orchestration.prepare_phase import prepare_model_cache
from projects.llm_d.orchestration.render_inference_service import (
    render_inference_service_from_parts,
)
from projects.llm_d.orchestration.utils import load_yaml, write_yaml
from projects.llm_d.toolbox.cleanup_test_resources import main as cleanup_test_resources_command

logger = logging.getLogger(__name__)

# Deployments retained by a do_test finalizer because a later run_spec
# reuses them, as (namespace, llmisvc_name). run_all_tests clears the list
# when it starts and removes the recorded deployments when the run exits
# before their group finished (e.g. stop_on_error): a retained GPU-backed
# deployment must not outlive the run.
_kept_deployments: list[tuple[str, str]] = []


def _delete_resources_by_type(resource_type: str, namespace: str, description: str) -> None:
    """Delete all resources of a given type in the namespace.

    Args:
        resource_type: Kubernetes resource type (e.g., 'llminferenceservice', 'workload')
        namespace: Target namespace
        description: Human-readable description for logging
    """
    logger.info("Deleting all %s in namespace %s", description, namespace)

    result = oc(
        "get",
        resource_type,
        "-n",
        namespace,
        "--no-headers",
        "-o",
        "name",
        check=False,
    )

    if result.returncode == 0 and result.stdout.strip():
        resource_names = result.stdout.strip().split("\n")
        logger.info(
            "Found %d %s to delete: %s",
            len(resource_names),
            description,
            ", ".join(resource_names),
        )

        # Delete all found resources
        for resource_name in resource_names:
            logger.info("Deleting %s", resource_name)
            oc("delete", resource_name, "-n", namespace, check=False)

        logger.info("Successfully deleted all existing %s", description)
    else:
        logger.info("No existing %s found in namespace %s", description, namespace)


def cleanup_existing_resources(namespace: str) -> None:
    """Delete all existing LLMInferenceServices and Kueue workloads if configured.

    Args:
        namespace: Target namespace for cleanup
    """
    delete_all_on_start = config.project.get_config("runtime.kserve.delete_all_on_start", False)
    reuse_existing = config.project.get_config("runtime.kserve.reuse_existing", False)

    if not delete_all_on_start:
        return

    if reuse_existing:
        logger.info("Skipping cleanup - reuse_existing is enabled")
        return

    logger.info("Starting cleanup of existing resources in namespace %s", namespace)

    try:
        # Delete LLMInferenceServices
        _delete_resources_by_type("llminferenceservice", namespace, "LLMInferenceServices")

        # Also delete Kueue workloads if Kueue is enabled
        enable_kueue = config.project.get_config("runtime.kueue.enabled", False)
        if enable_kueue:
            _delete_resources_by_type("workload", namespace, "Kueue workloads")

    except Exception as e:
        logger.warning("Failed to delete existing resources: %s, continuing with test", e)


def ensure_kueue_local_queue() -> None:
    """Create LocalQueue when kueue is enabled."""
    enable_kueue = config.project.get_config("runtime.kueue.enabled")
    if not enable_kueue:
        return

    queue_name = config.project.get_config("runtime.kueue.queue_name")
    manifest_path = config.project.get_config("runtime.kueue.local_queue_manifest")
    namespace = runtime_config.get_namespace()

    logger.info("Creating LocalQueue: %s", queue_name)

    # Read and parse the YAML template
    config_dir = runtime_config.get_config_dir()
    template_file = config_dir / manifest_path

    with template_file.open(encoding="utf-8") as f:
        local_queue_manifest = yaml.safe_load(f)

    # Update the fields
    local_queue_manifest["metadata"]["name"] = queue_name
    local_queue_manifest["metadata"]["namespace"] = namespace
    local_queue_manifest["spec"]["clusterQueue"] = queue_name

    # Write manifest to manifests directory and apply
    manifests_dir = env.ARTIFACT_DIR / "manifests"
    manifests_dir.mkdir(parents=True, exist_ok=True)
    manifest_file = manifests_dir / f"{queue_name}-localqueue.yaml"

    write_yaml(manifest_file, local_queue_manifest)

    # Apply the manifest
    oc("apply", "-f", str(manifest_file))
    logger.info("LocalQueue %s created successfully", queue_name)


def extract_kpi_labels_from_config() -> dict[str, str]:
    """Extract kpi_labels from project configuration.

    Returns:
        Dictionary of kpi_labels for system context
    """
    kpi_labels = {}

    kpi_labels.update(config.project.get_config("cpt.kpi.labels"))

    for k, v in list(kpi_labels.items()):
        if v is None:
            del kpi_labels[k]

    # Ensure critical labels are present (fail fast if missing)
    model_name = runtime_config.get_model_name()
    if not model_name:
        raise ValueError("model_name is required but not configured in runtime config")
    kpi_labels["model_name"] = model_name

    # Simulated latencies must stay filterable out of dashboards and regression
    # analysis, which compare real-model series.
    if runtime_config.is_sim_deployment():
        kpi_labels["simulated"] = "true"

    # Validate that essential labels are configured
    essential_label_configs = [
        ("platform", "cpt.kpi.labels.platform"),
    ]

    for label_name, config_path in essential_label_configs:
        if label_name not in kpi_labels:  # Not already set by cpt.kpi.labels
            value = config.project.get_config(config_path)
            if not value:
                raise ValueError(f"{label_name} is required but not configured at {config_path}")
            kpi_labels[label_name] = value

    return kpi_labels


def get_iso_timestamp() -> str:
    """Get current timestamp in ISO format with Z timezone."""
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def get_run_uuid() -> str:
    """Return the UUID shared by all the tests of this Forge job.

    The configured ``runtime.run_uuid`` is used when set; otherwise one is generated
    on the first call and stored in the config, so the next tests reuse it.
    """
    run_uuid = config.project.get_config("runtime.run_uuid")
    if run_uuid:
        return run_uuid

    run_uuid = str(uuid.uuid4())
    config.project.set_config("runtime.run_uuid", run_uuid)
    logger.info("Run UUID for this job: %s", run_uuid)
    return run_uuid


def create_test_labels() -> None:
    """Create caliper metadata file with model name, guidellm configuration, and test start time."""

    model_name = runtime_config.get_model_name()
    deployment_profile = runtime_config.get_deployment_profile_name()
    benchmark_keys = runtime_config.get_benchmark_keys()

    labels = {
        "model_name": model_name,
        "deployment_profile": deployment_profile,
        "run_uuid": get_run_uuid(),
    }

    if benchmark_keys:
        labels["guidellm_loadshape"] = benchmark_keys[0]

    # Extract kpi_labels from config
    kpi_labels = extract_kpi_labels_from_config()

    timing_data = TimingData()
    timing_data.set_phase("test", get_iso_timestamp())

    create_test_metadata(
        env.ARTIFACT_DIR,
        labels,
        kpi_labels=kpi_labels if kpi_labels else None,
        timing=timing_data,
    )
    logger.info("Created test labels with start time: %s", labels)

    # Dump config.project to config.yaml
    config_path = env.ARTIFACT_DIR / "config.yaml"
    try:
        with config_path.open("w", encoding="utf-8") as f:
            yaml.safe_dump(config.project.config, f, sort_keys=False)
        logger.info("Saved project configuration to: %s", config_path)
    except Exception as e:
        logger.warning("Failed to save project configuration: %s", e)

    # Copy fournos_fjob.yaml if available
    fournos_source = env.ARTIFACT_DIR / CI_METADATA_DIRNAME / "fournos_fjob.yaml"
    if fournos_source.exists():
        fournos_dest = env.ARTIFACT_DIR / "fournos_fjob.yaml"
        try:
            shutil.copy2(fournos_source, fournos_dest)
            logger.info("Copied fournos job file: %s -> %s", fournos_source, fournos_dest)
        except Exception as e:
            logger.warning("Failed to copy fournos job file: %s", e)
    else:
        logger.debug("No fournos job file found at: %s", fournos_source)


def run_all_tests(stop_on_error: bool = False) -> int:
    """Run tests for all run specifications without post-processing.

    Args:
        stop_on_error: If True, stop on the first test failure

    Returns:
        Maximum exit code from all tests
    """
    from projects.llm_d.orchestration import runtime_config

    max_exit_code = 0
    run_specs = runtime_config.get_run_specs()

    # Deployments can be shared between run_specs with the same model,
    # deployment profile and namespace: the first spec deploys, later specs
    # reuse it, and only the last spec of each group removes it. This is
    # what makes a multi-workload (rhaiis-style) job pay the deployment
    # cost once. Off by default: per-workload deployment isolation is the
    # llm_d methodology (docs/benchmark-isolation.md), and stateful
    # deployment shapes (EPP prefix-cache learning, P/D KV transfer, KV
    # offload) must not silently carry one workload's state into the next
    # one's measurements. Benchmarks configuring their own serving settings
    # (deployment_overrides, or benchmark vllm_args — including the
    # benchmark default) share only with run_specs whose effective settings
    # are identical, so a reused deployment serves the configuration the
    # benchmark asked for.
    share_deployments = config.project.get_config(
        "runtime.share_deployment_between_run_specs", False
    )
    deployment_keys = []
    for run_index, run_spec in enumerate(run_specs):
        with runtime_config.activate_run_spec(run_spec):
            key = (run_spec.model_name, run_spec.deployment_profile_name, run_spec.namespace)
            try:
                overrides = runtime_config.get_benchmark_deployment_overrides() or None
                workload = runtime_config.get_workload_config() or {}
                serving_args = workload.get("vllm_args") or None
            except Exception:
                # An unresolvable benchmark must not block the other entries
                # from running (stop_on_error=False semantics): give it a
                # unique key and let its own do_test report the failure.
                key = (*key, run_index)
            else:
                if not share_deployments:
                    # Isolation default: every occurrence deploys on its own
                    # (duplicate benchmark list entries never share).
                    key = (*key, run_index)
                elif overrides or serving_args:
                    # The benchmark configures serving settings: include them
                    # in the key so only identical settings share.
                    key = (
                        *key,
                        json.dumps(overrides, sort_keys=True, default=str),
                        json.dumps(serving_args, sort_keys=True, default=str),
                    )
        deployment_keys.append(key)

    succeeded_keys: set = set()
    completed = False
    _kept_deployments.clear()
    try:
        for run_index, run_spec in enumerate(run_specs):
            with runtime_config.activate_run_spec(run_spec):
                with env.NextArtifactDir(run_spec.artifact_dirname):
                    deployment_key = deployment_keys[run_index]
                    # Reuse only after a successful spec deployed the shared
                    # service: a failed predecessor must not skip this
                    # spec's cluster-level setup (UWM/DCGM validation,
                    # start-of-run cleanup) while no deployment exists.
                    reuse_deployment = deployment_key in succeeded_keys
                    keep_deployment = deployment_key in deployment_keys[run_index + 1 :]
                    if reuse_deployment or keep_deployment:
                        logger.info(
                            "Deployment %s shared with %s run_spec(s): reuse=%s keep=%s",
                            deployment_key,
                            deployment_keys.count(deployment_key) - 1,
                            reuse_deployment,
                            keep_deployment,
                        )
                    try:
                        exit_code = do_test(
                            reuse_deployment=reuse_deployment,
                            keep_deployment=keep_deployment,
                        )
                        max_exit_code = max(max_exit_code, exit_code)
                        if exit_code == 0:
                            succeeded_keys.add(deployment_key)

                        if exit_code != 0 and stop_on_error:
                            logger.error(
                                f"Test failed with exit code {exit_code}, stopping due to stop_on_error"
                            )
                            return exit_code
                    except Exception as e:
                        logger.exception(f"Test failed with exception: {e}")
                        # Note: Status update already handled by do_test() exception handler
                        max_exit_code = 1
                        if stop_on_error:
                            logger.error("Stopping due to stop_on_error")
                            return 1
        completed = True
    finally:
        if not completed:
            # The run exits before some sharing groups finished: remove the
            # deployments their specs retained for later run_specs.
            _remove_kept_deployments()
        # After every run_spec: the injector is shared across them, removing
        # it between specs would break the next spec's injection.
        teardown_profiler_injector_after_all_tests()

    return max_exit_code


def _remove_kept_deployments() -> None:
    """Remove the deployments retained for later run_specs.

    Called when run_all_tests exits before a sharing group finished (early
    return or exception): the retained GPU-backed deployments must not
    outlive the run. Uses the cleanup toolbox, per the orchestration rules;
    the deletion is idempotent when the group's last spec already removed
    the deployment.
    """
    if not _kept_deployments:
        return

    logger.info("Removing %d deployment(s) retained for later run_specs", len(_kept_deployments))
    for namespace, llmisvc_name in _kept_deployments:
        try:
            cleanup_test_resources_command.run(
                namespace=namespace,
                inference_service_name=llmisvc_name,
                delete_inference_service=True,
            )
        except Exception:
            logger.exception("Failed to remove retained deployment %s/%s", namespace, llmisvc_name)
    _kept_deployments.clear()


def run() -> int:
    """Main test function that wraps do_test() with outcome postprocessing."""

    dry_run = config.project.get_config("runtime.kserve.dry_run", False)
    try:
        if dry_run:
            ret = do_test()
            logger.info("Kserve dry-run mode enabled - Skipping caliper post-processing")
            return ret

        return run_and_postprocess(do_test)
    finally:
        teardown_profiler_injector_after_all_tests()


def run_finalizers(
    endpoint_url: str | None,
    llmisvc_name: str | None,
    primary_exc: tuple[type[BaseException], BaseException, Any] | None,
    finalizer_exc: tuple[type[BaseException], BaseException, Any] | None,
    benchmark_times: tuple[datetime, datetime] | None = None,
    test_start_time: datetime | None = None,
    capture_session: Any = None,
    keep_deployment: bool = False,
) -> tuple[type[BaseException], BaseException, Any] | None:
    def _run_finalizer(
        description: str,
        callback,
        **kwargs,
    ):
        try:
            # with MuteStdOut(reason=f"Finalizer: {description}"):
            callback(**kwargs)
        except Exception:
            if primary_exc is None:
                logger.exception("Finalizer failed: %s", description)
                return finalizer_exc or sys.exc_info()
            logger.exception("Ignoring %s failure after primary test failure", description)
        return finalizer_exc

    namespace = runtime_config.get_namespace()
    platform = runtime_config.get_platform_config()
    capture_namespace_events = platform["artifacts"]["capture_namespace_events"]

    # Only capture service state if we have the llmisvc_name
    if llmisvc_name:
        finalizer_exc = _run_finalizer(
            "capturing inference-service state",
            capture_inference_service_state,
            llmisvc_name=llmisvc_name,
            since_time=test_start_time.isoformat() if test_start_time else "",
        )
    else:
        logging.warning("No llmisvc name received, cannot capture the llmisvc state")

    finalizer_exc = _run_finalizer(
        "writing endpoint URL",
        write_endpoint_url,
        artifact_dir=env.ARTIFACT_DIR,
        endpoint_url=endpoint_url,
    )
    finalizer_exc = _run_finalizer(
        "capturing namespace events",
        capture_namespace_events_after_test,
        artifact_dir=env.ARTIFACT_DIR,
        namespace=namespace,
        capture_namespace_events=capture_namespace_events,
    )

    if benchmark_times:
        if not llmisvc_name:
            logging.warning("No llmisvc name received. Some metrics will be empty ...")

        start_time, end_time = benchmark_times
        runtime_params = {"llmisvc_name": llmisvc_name or "llmisvc-name-not-available"}

        def _capture_prom():
            with env.NextArtifactDir("prometheus_metrics"):
                capture_prometheus(start_time, end_time, runtime_params=runtime_params)

        finalizer_exc = _run_finalizer("capturing Prometheus metrics", _capture_prom)
    else:
        logging.error("No benchmark times received, cannot capture the Prometheus metrics.")

    # Reconcile a started collector before cleanup removes the serving
    # resources, including when the test failed before the benchmark.
    if capture_session is not None:
        finalizer_exc = _run_finalizer(
            "capturing traces",
            _capture_traces_finalizer,
            benchmark_times=benchmark_times,
            capture_session=capture_session,
        )

    finalizer_exc = _run_finalizer(
        "cleaning up runtime resources",
        cleanup_test_resources,
        llmisvc_name=llmisvc_name or "llmisvc-name-not-available",
        keep_deployment=keep_deployment,
    )

    return primary_exc, finalizer_exc


def _start_trace_capture(
    deployment_id: str, *, manifest_path: Path, reuse_deployment: bool = False
):
    """Deploy the trace collector for this capture, or return None when disabled.

    A startup failure raises: requested tracing must fail setup rather than run
    without collecting.
    """
    from projects.llm_d.orchestration import tracing_adapter

    settings = tracing_adapter.resolve_tracing()
    if not settings.enabled:
        return None

    from projects.cluster.library.tracing import lifecycle
    from projects.cluster.library.tracing.instrumentation import build_capture_id
    from projects.cluster.library.tracing.models import TracingConfigError

    if reuse_deployment or config.project.get_config("runtime.kserve.reuse_existing"):
        # A reused service keeps its original, untraced manifest, so it would
        # send nothing to the new collector.
        raise TracingConfigError(
            "tracing requires a fresh deployment, but the deployment is being reused "
            "(runtime.kserve.reuse_existing, or an earlier run_spec deployed it); "
            "disable one of them"
        )

    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))

    job_id = _tracing_job_id()
    namespace = runtime_config.get_namespace()
    session = lifecycle.start_capture(
        job_id=job_id,
        capture_id=build_capture_id(job_id, namespace),
        project="llm_d",
        namespace=namespace,
        deployment_id=deployment_id,
        settings=settings,
        roles=tracing_adapter.instrumentation_roles(manifest),
    )
    return session


def _tracing_job_id() -> str:
    """Return the FournosJob name, or the local job name outside CI."""
    return config.project.get_config("ci_job.fjob_name", None) or runtime_config.get_job_name()


def _capture_traces_finalizer(
    benchmark_times: tuple[datetime, datetime] | None,
    capture_session: Any,
) -> None:
    """Record the benchmark window, capture trace bundles, and clean up.

    Runs before cleanup so the collector spool is still available. A capture
    failure is surfaced through a notification and re-raised so the finalizer
    reports it, while the primary test exception is preserved by the caller.
    The collector and spool are always removed afterwards; without a benchmark
    window there is nothing to capture, so the collector is removed directly.
    """
    from projects.cluster.library.tracing import lifecycle

    if benchmark_times is None:
        logger.info("No benchmark window recorded; removing the trace collector")
        lifecycle.cleanup(capture_session)
        return

    settings = capture_session.settings
    session = capture_session
    start_time, end_time = benchmark_times
    try:
        lifecycle.record_window(
            session,
            test_id=_current_test_id(),
            start=start_time,
            end=end_time,
        )
        status = lifecycle.capture(session)
    except Exception as exc:
        from projects.core.library.ci import add_notification_file

        add_notification_file(
            "tracing-capture-failed",
            "Requested trace collection failed for this test; see the test logs. "
            "The trace collector was removed.",
        )
        lifecycle.cleanup_after_failure(session)
        raise RuntimeError("requested trace collection failed") from exc

    # Nothing recovers a preserved collector, so it is removed whatever the
    # capture outcome; any published bundles are already in the artifacts.
    lifecycle.cleanup(session)

    # An empty capture is expected at low sampling or for a tiny workload, but
    # at full sampling it means instrumentation or the collector endpoint is
    # misconfigured and the trace evidence must not pass silently.
    empty_at_full_sampling = status.value == "empty" and settings.sample_ratio >= 1.0
    if status.value in ("failed", "incomplete") or empty_at_full_sampling:
        # A drain timeout still yields a valid partial bundle, but requested
        # tracing is not successful and must be reported as such.
        from projects.core.library.ci import add_notification_file

        reason = "empty-at-full-sampling" if empty_at_full_sampling else status.value
        add_notification_file(
            f"tracing-collection-{reason}",
            "Requested trace collection did not complete successfully; partial "
            "bundles were retained in the artifacts.",
        )
        raise RuntimeError(f"requested trace collection {reason}")


def _remove_trace_collector_without_capture(capture_session: Any) -> None:
    """Remove the collector when the test finalizers, and so trace capture, are skipped.

    Nothing else removes a collector (the namespace cleanups only delete
    inference services), so skipping this would leak it and its PVC. A cleanup
    failure is notified rather than raised, so an interrupt stays the reported
    error.
    """
    from projects.cluster.library.tracing import lifecycle

    logger.warning("Test finalizers skipped; removing the trace collector without capturing")
    lifecycle.cleanup_after_failure(capture_session)


def _current_test_id() -> str:
    """Return a stable test identifier from the current artifact directory name."""
    return env.ARTIFACT_DIR.name


PROFILER_INJECTOR_LABELS_CONFIG_KEY = "profiler.injector_labels"

# Injector usage accumulated across the run_specs of this process. The
# teardown runs once after every run_spec (from the test-phase entrypoints),
# not from the per-test finalizers: with several run_specs, a per-test
# teardown would remove the shared injector between specs and the next
# spec's deploy would race the still-terminating injector namespace.
_injector_deployed_by_this_run = False
_injector_namespaces: list[str] = []


def _injector_labels() -> dict[str, str]:
    """Ownership labels for the injector resources (deploy and teardown).

    Defined in the profiler config so both sides share one value: only
    resources carrying every label are removed by the teardown.
    """
    return dict(config.project.get_config(PROFILER_INJECTOR_LABELS_CONFIG_KEY))


def _record_injector_usage(namespace: str, deployed_by_this_run: bool) -> None:
    """Accumulate injector usage for the end-of-phase teardown."""
    global _injector_deployed_by_this_run
    if namespace not in _injector_namespaces:
        _injector_namespaces.append(namespace)
    _injector_deployed_by_this_run = _injector_deployed_by_this_run or deployed_by_this_run


def teardown_profiler_injector_after_all_tests() -> None:
    """Remove the env-injector once, after every run_spec has finished.

    Runs from the test-phase entrypoints (run/run_all_tests). No-op unless
    profiler.teardown_after_run is set AND a run_spec of this run deployed
    the injector — a run that reused a pre-existing injector must not
    remove it. Each target namespace gets its ConfigMap removed; the
    shared injector resources (webhook, injector namespace) are removed
    once, idempotently.
    """
    if not _injector_deployed_by_this_run:
        logger.info("Injector was not deployed by this run, skipping teardown")
        return

    if not config.project.get_config("profiler.teardown_after_run"):
        return

    for namespace in _injector_namespaces:
        teardown_profiler_injector_if_configured(namespace, deployed_by_this_run=True)


def _injector_already_deployed() -> bool:
    """Check whether the env-injector webhook already exists on the cluster."""
    from projects.core.dsl import shell as dsl_shell
    from projects.kserve.toolbox.deploy_profiler_injector.main import WEBHOOK_NAME

    result = dsl_shell.run(
        f"oc get mutatingwebhookconfiguration {WEBHOOK_NAME} -o name", check=False
    )
    return result.returncode == 0


def deploy_profiler_injector_if_enabled(namespace: str) -> bool:
    """Deploy the vLLM profiler env-injector for the test namespace.

    Runs from the test phase (not prepare): the injector is per-run test
    machinery in the come-and-go model, so its deploy must share the test
    phase's frequency with its teardown. On clusters where only prepare ran
    (the owner-installed-operators pattern), the first test run deploys it;
    subsequent runs reuse it idempotently.

    Records the usage for teardown_profiler_injector_after_all_tests.
    Returns True when this run created the injector (it did not pre-exist),
    False when the profiler is disabled or the injector was reused.
    """
    if not config.project.get_config("profiler.enabled"):
        return False

    if runtime_config.is_sim_deployment():
        raise ValueError(
            "profiler.enabled is not supported with a simulator deployment: "
            "the injector instruments vLLM serving pods, not llm-d-inference-sim"
        )

    injector_pre_existed = _injector_already_deployed()

    from projects.kserve.toolbox.deploy_profiler_injector.main import (
        run as deploy_profiler_injector,
    )

    deploy_profiler_injector(
        namespace=namespace,
        profiling_ranges=config.project.get_config("profiler.ranges"),
        labels=_injector_labels(),
    )

    _record_injector_usage(namespace, deployed_by_this_run=not injector_pre_existed)

    if injector_pre_existed:
        logger.info("Profiler injector pre-existed; this run reused it")
        return False
    return True


def teardown_profiler_injector_if_configured(
    namespace: str, *, deployed_by_this_run: bool = False
) -> None:
    """Remove the env-injector resources targeting this namespace.

    Called by teardown_profiler_injector_after_all_tests once per target
    namespace after every run_spec has finished. No-op unless
    profiler.teardown_after_run is set AND this run actually deployed the
    injector — a run that reused a pre-existing injector must not remove
    it. Only touches resources carrying the injector ownership labels.
    """
    if not deployed_by_this_run:
        logger.info("Injector was not deployed by this run, skipping teardown")
        return

    if not config.project.get_config("profiler.teardown_after_run"):
        return

    from projects.kserve.toolbox.teardown_profiler_injector.main import run as teardown

    teardown(namespace=namespace, labels=_injector_labels())


def do_test(*, reuse_deployment: bool = False, keep_deployment: bool = False) -> int:
    """Run one test (one run_spec): deploy, benchmark, capture, clean up.

    Args:
        reuse_deployment: An earlier run_spec already deployed (and set up the
            cluster for) this model/profile/namespace: reuse the existing
            LLMInferenceService instead of deploying a fresh one.
        keep_deployment: A later run_spec reuses this deployment: the
            finalizers must not delete the LLMInferenceService (per-run_spec
            resources — smoke pod, benchmark job — are still cleaned up).
    """
    # Load minimal config needed for orchestration flow

    namespace = runtime_config.get_namespace()
    dry_run = config.project.get_config("runtime.kserve.dry_run", False)

    # Fail fast on missing profiler upload prerequisites, before deploying.
    if profiler_phase.is_enabled():
        profiler_phase.validate_config()

    if not dry_run:
        # Ensure namespace exists before starting any deployments
        ensure_namespace(
            namespace, labels=config.project.get_config("platform.cluster.namespace.labels")
        )

        # Ensure LocalQueue exists when kueue is enabled
        ensure_kueue_local_queue()

        if reuse_deployment:
            # The cluster-level setup and the deployment itself were prepared
            # by an earlier run_spec sharing them: re-validating here would
            # only repeat work, and the start-of-run cleanup would destroy
            # the deployment the earlier spec left for this one.
            logger.info("Reusing the deployment prepared by an earlier run_spec")
        else:
            # Delete all existing resources if configured
            cleanup_existing_resources(namespace)

            # validate before prepare: fail_if_not_enabled is a safeguard against
            # accidentally enabling UWM, so it must run before prepare gets a chance to.
            validate_user_workload_monitoring()
            # The prepare phase honors skip_gpu_readiness for the GPU operator
            # bootstrap; the DCGM validation must honor it too (GPU-less clusters,
            # e.g. simulator runs, have no ClusterPolicy to validate).
            if not config.project.get_config("platform.cluster.skip_gpu_readiness"):
                validate_gpu_operator_dcgm.run()
            prepare_user_workload_monitoring(during="test")

        # Deploy the profiler injector before any pods are created: the
        # webhook must be active to inject into labelled serving pods. The
        # usage is recorded for the end-of-phase teardown (after every
        # run_spec), not the per-test finalizers.
        deploy_profiler_injector_if_enabled(namespace)
    endpoint_url: str | None = None
    benchmark_times: tuple[datetime, datetime] | None = None
    primary_exc: tuple[type[BaseException], BaseException, Any] | None = None
    finalizer_exc: tuple[type[BaseException], BaseException, Any] | None = None
    test_start_time: datetime | None = None

    # Initialize before the deploy above: a reset here would wipe the deploy
    # result on every run and the teardown guard would always see False.
    actual_llmisvc_name = "llmisvc-na-not-computed"
    capture_session = None
    test_dir = env.ARTIFACT_DIR
    try:
        # Create test labels with actual model and profile information
        create_test_labels()
        test_start_time = update_test_labels_with_timing(test_dir, "test", "start")

        if runtime_config.is_sim_deployment():
            # Simulator path: no manifest is rendered in llm_d — the kserve
            # deploy_sim_llmisvc toolbox owns the sim LLMInferenceService. The
            # name comes from the sim config so the finalizers can capture
            # state even if the deploy fails.
            sim_cfg = runtime_config.get_sim_config()
            actual_llmisvc_name = sim_cfg["name"]
            if not dry_run:
                endpoint_url = _deploy_sim_llmisvc(sim_cfg)
        else:
            # Generate the LLMInferenceService name before deployment
            # so we have it available even if deployment fails
            from projects.core.dsl.utils import slugify_identifier

            platform = runtime_config.get_platform_config()
            inference_service = platform["inference_service"]
            base_name = inference_service["name"]
            deployment_profile_name = runtime_config.get_deployment_profile_name()
            # Step 1: Build manifest and get actual truncated name
            initial_llmisvc_name = (
                f"{base_name}-{deployment_profile_name}" if deployment_profile_name else base_name
            )
            initial_llmisvc_name = slugify_identifier(initial_llmisvc_name)

            manifest_path, actual_llmisvc_name = build_inference_service_manifest(
                initial_llmisvc_name
            )

            # Start the trace collector before the instrumented serving pods, so no
            # spans are lost at startup. Tracing off is a no-op.
            if not dry_run:
                capture_session = _start_trace_capture(
                    actual_llmisvc_name,
                    manifest_path=manifest_path,
                    reuse_deployment=reuse_deployment,
                )

            # Step 2: Deploy using the actual name from the manifest
            endpoint_url = deploy_inference_service_from_manifest(
                manifest_path, actual_llmisvc_name, reuse_deployment=reuse_deployment
            )

        if dry_run:
            logging.warning("Running in dry-run mode, skipping the rest of the test steps")
            update_test_labels_with_timing(test_dir, "test", "end")
            update_test_labels_with_status(test_dir, True, "Dry-run completed successfully")
            return 0

        if not endpoint_url:
            raise ValueError("Failed to extract the endpoint_url from the LLMISVC deployment")

        run_smoke_request(endpoint_url=endpoint_url)

        # Run the PyTorch profiler phase if enabled (collects traces before
        # the benchmark; failures are non-fatal and only notify).
        profiler_phase.run_profiler_phase(
            endpoint_url=endpoint_url,
            llmisvc_name=actual_llmisvc_name,
            namespace=namespace,
        )

        # Run burn-in phase if enabled (primes KV cache and CUDA kernels).
        # Skipped when the profiler ran: the profiler drive already primed
        # the model, mirroring the rhaiis warmup/profiler interplay.
        _run_burnin_if_enabled(endpoint_url=endpoint_url)

        benchmark_start = datetime.now(UTC)
        try:
            benchmark_times = run_guidellm_benchmark(test_dir, endpoint_url=endpoint_url)
        except Exception:
            benchmark_times = (benchmark_start, datetime.now(UTC))
            raise
    except Exception as e:
        primary_exc = sys.exc_info()

        update_test_labels_with_status(test_dir, False, f"Test failed with exception: {str(e)}")
        logger.exception("Test failed with exception")
    except SignalInterrupt as e:
        primary_exc = sys.exc_info()

        update_test_labels_with_status(test_dir, False, f"Test interrupted: {str(e)}")
        logger.error("Test interrupted")
    finally:
        update_test_labels_with_timing(test_dir, "test", "end")

        do_finalizers = config.project.get_config("runtime.run_test_finalizers")
        if primary_exc and isinstance(primary_exc[1], SignalInterrupt):
            logging.warning("Caught a SignalInterrupt, skipping the finalizers")
            do_finalizers = False

        if dry_run:
            do_finalizers = False

        if do_finalizers:
            primary_exc, finalizer_exc = run_finalizers(
                endpoint_url,
                actual_llmisvc_name,
                primary_exc,
                finalizer_exc,
                benchmark_times=benchmark_times,
                test_start_time=test_start_time,
                capture_session=capture_session,
                keep_deployment=keep_deployment,
            )
        elif capture_session is not None:
            _remove_trace_collector_without_capture(capture_session)

    if primary_exc is not None:
        raise primary_exc[1].with_traceback(primary_exc[2])

    if finalizer_exc is not None:
        update_test_labels_with_status(
            test_dir, False, f"Test finalizers failed with exception: {str(finalizer_exc[1])}"
        )

        raise finalizer_exc[1].with_traceback(finalizer_exc[2])

    # Update test labels with success status
    update_test_labels_with_status(test_dir, True, "Test completed successfully")

    return 0


def _try_reuse_existing_service(
    namespace: str, llmisvc_name: str, gateway: dict[str, str], reuse_existing: bool, dry_run: bool
) -> str | None:
    """Try to reuse an existing LLMInferenceService if enabled and available.

    Args:
        namespace: Target namespace
        llmisvc_name: Name of the LLMInferenceService
        gateway: Gateway configuration
        reuse_existing: Whether to attempt reuse
        dry_run: Whether in dry-run mode

    Returns:
        Endpoint URL if reuse successful, None otherwise
    """
    # Check if we should reuse existing LLMInferenceService
    if reuse_existing and not dry_run:
        logger.info(f"Checking if LLMInferenceService {llmisvc_name} already exists")

        # Check if the service already exists
        try:
            existing_llmisvc = oc(
                "get",
                "llminferenceservice",
                llmisvc_name,
                "-n",
                namespace,
                check=False,
            )

            if existing_llmisvc.returncode == 0:
                logger.info(
                    f"Found existing LLMInferenceService {llmisvc_name}, attempting to reuse"
                )

                # Import and use the toolbox function to extract URL
                # Check if the existing service has a scheduler to determine gateway address
                from projects.core.dsl.utils.k8s import oc_get_json
                from projects.kserve.toolbox.deploy_llmisvc import try_resolve_endpoint_url

                existing_service = oc_get_json(
                    "llminferenceservice", name=llmisvc_name, namespace=namespace
                )
                has_scheduler = (
                    existing_service.get("spec", {}).get("router", {}).get("scheduler") is not None
                )

                # Use None for status_address_name when existing service has no scheduler
                gateway_status_address_name = (
                    gateway["status_address_name"] if has_scheduler else None
                )

                endpoint_url = try_resolve_endpoint_url(
                    namespace=namespace,
                    inference_service_name=llmisvc_name,
                    gateway_status_address_name=gateway_status_address_name,
                )

                if endpoint_url:
                    logger.info(f"Successfully reused existing LLMInferenceService: {endpoint_url}")
                    return endpoint_url
                else:
                    logger.warning(
                        "Existing LLMInferenceService found but no endpoint URL could be resolved, proceeding with new deployment"
                    )
            else:
                logger.info(
                    f"LLMInferenceService {llmisvc_name} does not exist, proceeding with new deployment"
                )

        except Exception as e:
            logger.warning(
                f"Error checking for existing LLMInferenceService: {e}, proceeding with new deployment"
            )

    return None


def build_inference_service_manifest(llmisvc_name: str) -> tuple[Path, str]:
    """Build inference service manifest and return path and actual service name.

    Args:
        llmisvc_name: The initial name for the LLMInferenceService

    Returns:
        Tuple of (manifest_path, actual_llmisvc_name) where actual_llmisvc_name may be truncated
    """
    # Step 1: Build and write inference service manifest
    manifest_path = _build_inference_service_manifest()

    # Step 2: Extract the actual deployed name from the manifest (may be truncated)
    import yaml

    with manifest_path.open(encoding="utf-8") as f:
        manifest = yaml.safe_load(f)

    # Get the actual deployed name from the manifest (may be truncated)
    actual_llmisvc_name = manifest["metadata"]["name"]

    logger.info(
        "Built LLMInferenceService manifest: %s (actual name: %s)",
        manifest_path,
        actual_llmisvc_name,
    )
    return manifest_path, actual_llmisvc_name


def deploy_inference_service_from_manifest(
    manifest_path: Path,
    actual_llmisvc_name: str,
    *,
    reuse_deployment: bool = False,
) -> str:
    """Deploy LLMInferenceService from pre-built manifest and return endpoint URL.

    Args:
        manifest_path: Path to the pre-built manifest
        actual_llmisvc_name: The actual name of the LLMInferenceService from the manifest
        reuse_deployment: Reuse the LLMInferenceService deployed by an earlier
            run_spec (same model, profile and namespace) instead of deploying
            a fresh one; falls back to a fresh deployment when it is absent.

    Returns:
        Gateway endpoint URL
    """
    logger.info("Starting LLMInferenceService deployment from manifest")

    # Load config where it's consumed
    namespace = runtime_config.get_namespace()
    platform = runtime_config.get_platform_config()
    gateway = platform["gateway"]

    dry_run = config.project.get_config("runtime.kserve.dry_run")
    wait_readiness = config.project.get_config("runtime.kserve.wait_readiness")
    reuse_existing = config.project.get_config("runtime.kserve.reuse_existing", False)

    # Try to reuse existing LLMInferenceService if enabled
    endpoint_url = _try_reuse_existing_service(
        namespace=namespace,
        llmisvc_name=actual_llmisvc_name,
        gateway=gateway,
        reuse_existing=reuse_existing or reuse_deployment,
        dry_run=dry_run,
    )
    if endpoint_url:
        return endpoint_url

    # Step 1: Ensure model cache is ready (skip in dry-run)
    if not dry_run:
        _prepare_model_cache()
    else:
        logger.info("Skipping model cache preparation - dry-run mode enabled")

    # Step 2: Wait for the serving control plane to settle before creating the service.
    if not dry_run and wait_readiness:
        rhoai_namespace = platform["rhoai"]["namespace"]
        wait_kserve_ready.run(namespace=rhoai_namespace)

    # Step 3: Check manifest for scheduler to determine gateway status address name
    import yaml

    with manifest_path.open(encoding="utf-8") as f:
        manifest = yaml.safe_load(f)

    has_scheduler = (
        "spec" in manifest
        and "router" in manifest["spec"]
        and "scheduler" in manifest["spec"]["router"]
    )

    # Use None for status_address_name when deploying without a scheduler
    gateway_status_address_name = gateway["status_address_name"] if has_scheduler else None

    # Step 4: Deploy the service and wait for endpoint
    logger.info("Deploying LLMInferenceService from manifest: %s", manifest_path)

    # Get scheduling wait configuration
    wait_long_scheduling = config.project.get_config("runtime.kserve.wait_long_scheduling")

    # Get monitoring configuration
    deploy_monitor = config.project.get_config("deployments.defaults.enable_monitors")

    endpoint_url = deploy_llmisvc.run(
        namespace=namespace,
        inference_service_manifest_path=str(manifest_path),
        gateway_status_address_name=gateway_status_address_name,
        dry_run=dry_run,
        wait_long_scheduling=wait_long_scheduling,
        deploy_monitor=deploy_monitor,
    )

    if dry_run:
        logger.info("Dry-run completed: LLMInferenceService manifest prepared: %s", manifest_path)
        return str(manifest_path)

    logger.info("LLMInferenceService deployed successfully, endpoint: %s", endpoint_url)
    return endpoint_url


def _deploy_sim_llmisvc(sim_cfg: dict[str, Any]) -> str:
    """Deploy the llm-d simulator as an LLMInferenceService via the kserve
    deploy_sim_llmisvc toolbox, behind the llm-d router/scheduler.

    Returns the gateway endpoint URL.
    """
    if config.project.get_config("runtime.kserve.reuse_existing", False):
        raise ValueError(
            "runtime.kserve.reuse_existing is not supported with a simulator deployment: "
            "the simulator is always deployed fresh by the kserve toolbox"
        )

    from projects.llm_d.orchestration import tracing_adapter

    if tracing_adapter.resolve_tracing().enabled:
        raise ValueError(
            "tracing is not supported with a simulator deployment: the "
            "instrumentation targets vLLM serving containers, not llm-d-inference-sim"
        )

    namespace = runtime_config.get_namespace()
    platform = runtime_config.get_platform_config()
    gateway = platform["gateway"]

    # Wait for the serving control plane to settle before creating the service:
    # the kserve/llmisvc controllers can briefly stop serving their admission
    # webhook after losing leader election (same reason as the non-sim path).
    if config.project.get_config("runtime.kserve.wait_readiness"):
        wait_kserve_ready.run(namespace=platform["rhoai"]["namespace"])

    # The toolbox always deploys spec.router.scheduler (skip_router=False), so
    # the gateway status address name is forwarded unconditionally — the same
    # branch the non-sim path takes for scheduler-bearing manifests.
    return deploy_sim_llmisvc_command.run(
        namespace=namespace,
        name=sim_cfg["name"],
        model_name=sim_cfg["model_name"],
        image=sim_cfg["image"],
        gateway_name=gateway["name"],
        gateway_namespace=gateway["namespace"],
        gateway_status_address_name=gateway["status_address_name"],
        max_num_seqs=sim_cfg["max_num_seqs"],
        max_model_len=sim_cfg["max_model_len"],
        time_to_first_token=sim_cfg["time_to_first_token"],
        inter_token_latency=sim_cfg["inter_token_latency"],
        mode=sim_cfg["mode"],
        replicas=runtime_config.get_deployment_profile()["replicas"],
        served_model_names=sim_cfg["served_model_names"],
        deploy_monitor=config.project.get_config("deployments.defaults.enable_monitors"),
        skip_router=False,
    )


def _prepare_model_cache() -> None:
    """Ensure model cache PVC is ready for deployment."""

    if runtime_config.is_sim_deployment():
        logger.info("Simulator deployment, no model cache to prepare")
        return

    model_name = runtime_config.get_model_name()
    logger.info("Preparing model cache for model: %s", model_name)

    # Use the same prepare_model_cache function as the prepare phase
    # This includes vault token handling and PVC existence checks
    prepare_model_cache()


def _build_inference_service_manifest() -> Path:
    """Build and write the LLMInferenceService manifest."""

    config_dir = runtime_config.get_config_dir()
    namespace = runtime_config.get_namespace()
    platform = runtime_config.get_platform_config()
    inference_service = platform["inference_service"]
    model_name = runtime_config.get_model_name()
    model_slug = runtime_config.get_model_slug(model_name)
    deployment_profile = runtime_config.get_deployment_profile()
    model_cache = runtime_config.get_model_cache_config()
    workload = runtime_config.get_workload_config()  # Get workload config with vllm_args

    benchmark_overrides = runtime_config.get_benchmark_deployment_overrides()
    if benchmark_overrides:
        deployment_profile = runtime_config.deep_merge(deployment_profile, benchmark_overrides)

    # Build the InferenceService manifest
    deployment_profile_name = runtime_config.get_deployment_profile_name()
    manifest = render_inference_service_from_parts(
        config_dir=config_dir,
        namespace=namespace,
        inference_service=inference_service,
        model_name=model_name,
        model_slug=model_slug,
        deployment_profile=deployment_profile,
        model_cache=model_cache,
        deployment_profile_name=deployment_profile_name,
        workload=workload,
    )

    # Apply tracing instrumentation (off by default; a no-op when disabled).
    from projects.llm_d.orchestration import tracing_adapter

    tracing_settings = tracing_adapter.resolve_tracing()
    if tracing_settings.enabled:
        from projects.cluster.library.tracing.instrumentation import build_capture_id

        engine = deployment_profile.get("engine", "vllm")
        job_id = _tracing_job_id()
        identity = tracing_adapter.capture_identity_for_run(
            job_id=job_id,
            capture_id=build_capture_id(job_id, namespace),
            namespace=namespace,
            deployment_id=manifest["metadata"]["name"],
        )
        tracing_adapter.instrument_manifest(
            manifest,
            settings=tracing_settings,
            identity=identity,
            namespace=namespace,
            engine=engine,
        )

    # Write the manifest to artifacts
    artifacts_dir = env.ARTIFACT_DIR / "artifacts"
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = artifacts_dir / "llminferenceservice.yaml"
    write_yaml(manifest_path, manifest)

    logger.info("Built LLMInferenceService manifest: %s", manifest_path)
    return manifest_path


def run_smoke_request(*, endpoint_url: str) -> dict[str, object]:
    # Load config where it's consumed

    namespace = runtime_config.get_namespace()
    platform = runtime_config.get_platform_config()
    smoke = platform["smoke"]
    smoke_request = runtime_config.get_smoke_request()

    return run_smoke_request_command.run(
        namespace=namespace,
        endpoint_url=endpoint_url,
        pod_name=smoke["pod_name"],
        client_image=smoke["client_image"],
        endpoint_path=smoke["endpoint_path"],
        request_timeout_seconds=smoke["request_timeout_seconds"],
        served_model_name=runtime_config.get_served_model_name(),
        prompt=smoke_request["prompt"],
        max_tokens=smoke_request["max_tokens"],
        temperature=smoke_request["temperature"],
    )


def _should_run_burnin() -> bool:
    """Determine if burn-in phase should run based on the burnin config."""
    burnin_cfg = runtime_config.get_burnin_config()
    if not burnin_cfg.get("enabled", False):
        return False

    if profiler_phase.workload_completed():
        logger.info("Burn-in phase skipped: the profiler phase already drove the model")
        return False

    return True


def _run_burnin_if_enabled(*, endpoint_url: str) -> None:
    """Run burn-in phase if enabled to prime KV cache and CUDA kernels.

    Creates a separate GuideLLM job with high concurrency for a short duration
    before the main benchmark to ensure stable, representative results.
    """
    if not _should_run_burnin():
        logger.info("Burn-in phase skipped (not enabled)")
        return

    burnin_cfg = runtime_config.get_burnin_config()
    namespace = runtime_config.get_namespace()
    benchmark = runtime_config.get_benchmark_config()

    burnin_rate = burnin_cfg.get("rate", 200)
    burnin_duration = burnin_cfg.get("max_seconds", 60)
    job_name_prefix = burnin_cfg.get("job_name_prefix", "guidellm-burnin")

    logger.info(
        "Running burn-in phase (rate=%d, duration=%ds) to prime KV cache and CUDA kernels",
        burnin_rate,
        burnin_duration,
    )

    burnin_args = []

    benchconf_ref = benchmark.get("benchconf")
    if not benchconf_ref:
        raise ValueError(
            "Burn-in is enabled but the benchmark has no 'benchconf' profile. "
            "Either disable burn-in or add a 'benchconf' entry to the benchmark configuration."
        )
    benchconf_lib.maybe_install_custom_version()
    source_config_path = benchconf_lib.resolve_config_path(benchconf_ref)
    source_config = load_yaml(source_config_path)

    try:
        burnin_data = source_config["spec"]["data"]
    except (KeyError, TypeError) as exc:
        raise ValueError(f"Benchconf scenario has no data for burn-in: {benchconf_ref}") from exc

    # Keep only the selected scenario's data. The burn-in profile and duration
    # are set separately below and should not inherit the benchmark matrix.
    burnin_config_path = env.ARTIFACT_DIR / "burnin-guidellm-config.yaml"
    write_yaml(burnin_config_path, {"spec": {"data": burnin_data}})
    logger.info("Using data from Benchconf scenario %s for burn-in", benchconf_ref)

    # Set burn-in profile: high concurrency, short duration
    burnin_args.append(f"--profile=kind=concurrent,streams={burnin_rate}")
    burnin_args.append(f"--constraint=kind=max_duration,seconds={burnin_duration}")
    burnin_args.append(f"--seed=kind=static,value={burnin_cfg['seed']}")

    # Add tokenizer for the model
    burnin_args.append(f"--tokenizer=kind=huggingface_auto,model={runtime_config.get_model_name()}")

    # Get fs_group from workload config
    workload = runtime_config.get_workload_config()
    fs_group = workload.get("fs_group") if workload else None

    with env.NextArtifactDir("burnin"):
        run_guidellm_benchmark_command.run(
            endpoint_url=endpoint_url,
            name=job_name_prefix,
            namespace=namespace,
            image=benchmark.get("image") if benchmark else None,
            timeout=burnin_duration + 300,  # Buffer for pod startup and result collection
            pvc_size=benchmark.get("pvc_size") if benchmark else "1Gi",
            guidellm_args=burnin_args,
            config_path=burnin_config_path,
            fs_group=fs_group,
            use_pvc=benchmark.get("use_pvc") if benchmark else False,
            skip_from_postprocessing=True,
        )
        logger.info("Burn-in phase completed successfully")


def run_guidellm_benchmark(test_dir, *, endpoint_url: str) -> tuple[datetime, datetime] | None:
    namespace = runtime_config.get_namespace()
    benchmark = runtime_config.get_benchmark_config()
    workload = runtime_config.get_workload_config()

    if benchmark is None:
        return None

    # Add benchmark start timing
    start_time = update_test_labels_with_timing(test_dir, "benchmark", "start")

    try:
        benchmark_key = runtime_config.get_benchmark_keys()[0]

        # Resolve benchconf config if enabled and the benchmark references one
        config_path = None
        benchconf_ref = benchmark.get("benchconf")
        if benchconf_ref and benchconf_lib._is_enabled():
            benchconf_lib.maybe_install_custom_version()
            config_path = benchconf_lib.resolve_config_path(benchconf_ref)
            benchconf_lib.save_version()

        guidellm_args = build_guidellm_args(benchmark)
        if not any(arg.startswith(("--tokenizer=", "--processor=")) for arg in guidellm_args):
            guidellm_args.append(
                f"--tokenizer=kind=huggingface_auto,model={runtime_config.get_model_name()}"
            )

        # Get fs_group from workload config
        fs_group = None
        if workload:
            fs_group = workload.get("fs_group")

        artifact_name = f"benchmark_{slugify_identifier(benchmark_key, max_length=48)}"
        with env.NextArtifactDir(artifact_name):
            run_guidellm_benchmark_command.run(
                endpoint_url=endpoint_url,
                name=benchmark.get("job_name"),
                namespace=namespace,
                image=benchmark.get("image"),
                timeout=benchmark.get("timeout_seconds"),
                pvc_size=benchmark.get("pvc_size"),
                pvc_storage_class=benchmark.get("pvc_storage_class"),
                guidellm_args=guidellm_args,
                config_path=config_path,
                fs_group=fs_group,
                use_pvc=benchmark.get("use_pvc"),
                keep_full_benchmark_file=config.project.get_config(
                    "workloads.keep_full_benchmark_file"
                ),
            )
    finally:
        end_time = update_test_labels_with_timing(test_dir, "benchmark", "end")

    return start_time, end_time


def capture_inference_service_state(llmisvc_name: str, since_time: str = "") -> None:
    """Capture inference service state for the given llmisvc name."""
    namespace = runtime_config.get_namespace()
    gateway = runtime_config.get_platform_config()["gateway"]

    capture_llmisvc_state.run(
        llmisvc_name=llmisvc_name,
        namespace=namespace,
        gateway_name=gateway["name"],
        gateway_namespace=gateway["namespace"],
        since_time=since_time,
    )


def write_endpoint_url(*, artifact_dir: Path, endpoint_url: str | None) -> None:
    if not endpoint_url:
        return

    endpoint_file = artifact_dir / "artifacts" / "endpoint.url"
    endpoint_file.parent.mkdir(parents=True, exist_ok=True)
    endpoint_file.write_text(f"{endpoint_url}\n", encoding="utf-8")


def cleanup_test_resources(llmisvc_name: str | None, *, keep_deployment: bool = False) -> None:
    """Cleanup test resources using the toolbox script

    Args:
        llmisvc_name: The actual LLMInferenceService name that was deployed, or None if deployment failed
        keep_deployment: Do not delete the LLMInferenceService: a later
            run_spec reuses this deployment. Per-run_spec resources (smoke
            pod, benchmark job) are still cleaned up.
    """

    # Skip cleanup when in dry-run mode
    dry_run = config.project.get_config("runtime.kserve.dry_run", False)
    if dry_run:
        logger.info("Skipping cleanup_test_resources - dry-run mode enabled")
        return

    if not llmisvc_name:
        logger.warning("No LLMInferenceService name provided, cleanup may be incomplete")
        return

    namespace = runtime_config.get_namespace()
    platform = runtime_config.get_platform_config()
    smoke = platform["smoke"]

    if keep_deployment:
        logger.info(
            "Keeping LLMInferenceService %s for a later run_spec reusing this deployment",
            llmisvc_name,
        )
        _kept_deployments.append((namespace, llmisvc_name))

    cleanup_test_resources_command.run(
        namespace=namespace,
        inference_service_name=llmisvc_name,
        smoke_pod_name=smoke["pod_name"],
        benchmark_job_name=runtime_config.get_benchmark_job_name(),
        delete_inference_service=not keep_deployment,
    )


def capture_namespace_events_after_test(
    *,
    artifact_dir: Path,
    namespace: str,
    capture_namespace_events: bool,
) -> None:
    if not capture_namespace_events:
        return

    shell.run(
        f"oc get events -n {namespace} --sort-by=.metadata.creationTimestamp",
        check=False,
        stdout_dest=artifact_dir / "artifacts" / "namespace.events.txt",
    )
