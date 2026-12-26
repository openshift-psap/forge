from __future__ import annotations

import json
import logging
import os
import uuid as _uuid_mod
from datetime import UTC, datetime
from pathlib import Path

import yaml

from projects.core.library import env
from projects.core.library.fournos_status import patch_fjob_relevant_deployments
from projects.core.library.postprocess import create_test_metadata, run_and_postprocess
from projects.guidellm.library import benchconf as benchconf_lib
from projects.guidellm.toolbox.run_guidellm_benchmark import build_guidellm_args
from projects.rhaiis.orchestration import runtime_config
from projects.rhaiis.postprocess.csv_dashboard import serialize_env_vars

logger = logging.getLogger(__name__)

_K8S_NAME_MAX = 63
_SCENARIO_OWNED_ARGS = {
    "data",
    "rate",
    "rate_type",
    "profile",
    "constraint",
    "max_seconds",
    "max_requests",
    "rampup",
    "warmup",
    "cooldown",
    "request_type",
    "request_format",
}
_warnings: list[str] = []


def _optional_phase_workload_keys(
    workload_keys: list[str], excluded_workloads: list[str]
) -> list[str]:
    """Return workload keys eligible for optional warmup and profiling phases."""
    excluded = set(excluded_workloads)
    return [key for key in workload_keys if key not in excluded]


def _effective_profiler_enabled(profiler_cfg: dict, workload_keys: list[str], engine: str) -> bool:
    """Profiler runs only with vLLM and at least one workload eligible for optional phases."""
    if not profiler_cfg.get("enabled", False) or engine != "vllm":
        return False

    from projects.core.library import config

    excluded_workloads = config.project.get_config("rhaiis.optional_phase.excluded_workloads", [])
    return bool(_optional_phase_workload_keys(workload_keys, excluded_workloads))


def _postprocess_enabled() -> bool:
    """Caliper postprocessing only has records to work on when the benchmark ran."""
    from projects.core.library import config

    return config.project.get_config("tests.rhaiis.run_benchmark", True)


def _resolve_benchconf_workloads(workloads: dict[str, dict]) -> None:
    """Resolve selected BenchConf scenarios and budget their total runtime."""
    benchconf_workloads = [workload for workload in workloads.values() if workload.get("benchconf")]
    if not benchconf_workloads:
        return

    for workload in benchconf_workloads:
        ref = workload["benchconf"]
        path = benchconf_lib.resolve_config_path(ref)
        scenario = yaml.safe_load(path.read_text())
        spec = scenario["spec"]
        profile = spec["profile"]
        if profile.get("kind") != "knee":
            raise ValueError(f"ConfigIQ BenchConf profile must be knee: {ref}")

        rates = profile["initial_streams"]
        duration = next(
            (item["seconds"] for item in spec["constraints"] if item["kind"] == "max_duration"),
            None,
        )
        if not rates or duration is None:
            raise ValueError(f"Missing initial_streams or max_duration in {ref}")

        # GuideLLM runs each initial stream count and may add one adaptive grid.
        # Its knee profile defaults to five refinement points on each side.
        stream_count = len(rates)
        if profile.get("adaptive", False):
            stream_count += 2 * profile.get("points_each_side", 5) + 1
        per_stream = (
            duration
            + profile.get("warmup", 0)
            + profile.get("rampup_duration", 0)
            + profile.get("cooldown", 0)
        )
        workload.update(
            config_path=path,
            rates=rates,
            max_seconds=duration,
            timeout_seconds=stream_count * per_stream + 600,
        )
    benchconf_lib.save_version()


def _write_manifest(manifest: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        yaml.dump(manifest, f, default_flow_style=False, sort_keys=False)


def _guidellm_job_name(prefix: str, workload_key: str, deployment_name: str) -> str:
    """Build a K8s-safe job name: {prefix}-{workload_key}-{model}, trimming model to fit."""
    base = f"{prefix}-{workload_key}-"
    available = _K8S_NAME_MAX - len(base)
    model = deployment_name[:available] if available > 0 else ""
    return f"{base}{model}".rstrip("-")


def _tracing_job_id() -> str:
    """Return the FORGE job / local invocation identity."""
    from projects.core.library import config as _cfg

    return os.environ.get("FJOB_NAME") or _cfg.project.get_config("ci_job.fjob_name", "") or "local"


def _start_trace_capture(*, deployment_name: str, namespace: str):
    """Start a deployment capture when tracing is enabled; return the session or None."""
    from projects.rhaiis.orchestration import tracing_adapter

    settings = tracing_adapter.resolve_tracing()
    if not settings.enabled:
        return None

    from projects.cluster.library.tracing import lifecycle
    from projects.cluster.library.tracing.instrumentation import build_capture_id

    job_id = _tracing_job_id()
    return lifecycle.start_capture(
        job_id=job_id,
        capture_id=build_capture_id(job_id, namespace),
        project="rhaiis",
        namespace=namespace,
        deployment_id=deployment_name,
        settings=settings,
        # Only standard vLLM is validated end-to-end for this project.
        roles=["vllm"],
    )


def _record_trace_window(capture_session, *, artifact_dir: Path, start, end) -> None:
    """Record a per-workload benchmark window when tracing is enabled."""
    if capture_session is None:
        return
    from projects.cluster.library.tracing import lifecycle

    lifecycle.record_window(
        capture_session,
        test_id=Path(artifact_dir).name,
        start=start,
        end=end,
        artifact_dir=Path(artifact_dir),
    )


def _finalize_trace_capture(capture_session) -> None:
    """Capture then clean up the collector for a started capture.

    Capture failures are surfaced through a notification. The collector and
    spool are always removed afterwards, since nothing recovers a preserved
    collector. Never raises: the benchmark outcome is preserved.
    """
    if capture_session is None:
        return

    from projects.cluster.library.tracing import lifecycle

    if not capture_session.windows:
        logger.info("No benchmark window recorded; removing the trace collector")
        _cleanup_trace_collector(capture_session)
        return

    try:
        status = lifecycle.capture(capture_session)
    except Exception:
        from projects.core.library.ci import add_notification_file

        add_notification_file(
            "tracing-capture-failed",
            "Requested trace collection failed for this test; see the test logs. "
            "The trace collector was removed.",
        )
        _warnings.append("Trace collection failed")
        logger.exception("Trace collection failed")
        _cleanup_trace_collector(capture_session)
        return

    # Any published bundles are already in the artifacts.
    _cleanup_trace_collector(capture_session)

    # An empty capture is expected at low sampling or for a tiny workload, but
    # at full sampling it means instrumentation or the collector endpoint is
    # misconfigured and the trace evidence must not pass silently.
    empty_at_full_sampling = (
        status.value == "empty" and capture_session.settings.sample_ratio >= 1.0
    )
    if status.value in ("failed", "incomplete") or empty_at_full_sampling:
        from projects.core.library.ci import add_notification_file

        reason = "empty-at-full-sampling" if empty_at_full_sampling else status.value
        add_notification_file(
            f"tracing-collection-{reason}",
            "Requested trace collection did not complete successfully; partial "
            "bundles were retained in the artifacts.",
        )
        _warnings.append(f"Trace collection {reason}")


def _cleanup_trace_collector(capture_session) -> None:
    """Remove the collector, notifying when its resources may be left behind."""
    from projects.cluster.library.tracing import lifecycle

    try:
        lifecycle.cleanup(capture_session)
    except Exception:
        from projects.core.library.ci import add_notification_file

        logger.exception("Trace collector cleanup failed")
        add_notification_file(
            "tracing-cleanup-failed",
            "Trace collector cleanup failed; its resources may remain in the namespace.",
        )
        _warnings.append("Trace collector cleanup failed")


def run(
    *,
    model_key: str,
    workload_keys: list[str],
    namespace: str,
    deployment_name: str | None = None,
) -> int:
    from projects.core.library import config

    postprocess_enabled = _postprocess_enabled()
    if not postprocess_enabled:
        # no Caliper-parsable artifacts are produced, so postprocessing would
        # only fail the run; disable it before wrapping the test
        config.project.set_config("caliper.postprocess.enabled", False)

    ret = run_and_postprocess(
        do_test,
        model_key=model_key,
        workload_keys=workload_keys,
        namespace=namespace,
        deployment_name=deployment_name,
    )

    if not postprocess_enabled:
        # no postprocessing ran, so any *__postprocessing directory in the
        # artifact tree is stale — don't sync it to the consolidated dashboard
        logger.info("Postprocessing was skipped: not syncing the dashboard CSV")
        return ret

    try:
        _sync_postprocessed_dashboard_csv(model_key, workload_keys)
    except Exception:
        logger.exception("Dashboard CSV S3 sync after postprocessing failed")
        ret = 1

    return ret


def do_test(
    *,
    model_key: str,
    workload_keys: list[str],
    namespace: str,
    deployment_name: str | None = None,
) -> int:
    dir_name = f"test_{model_key}_{'_'.join(workload_keys)}"
    with env.NextArtifactDir(dir_name):
        return _run_test(
            model_key=model_key,
            workload_keys=workload_keys,
            namespace=namespace,
            deployment_name=deployment_name,
        )


def _run_test(
    *,
    model_key: str,
    workload_keys: list[str],
    namespace: str,
    deployment_name: str | None = None,
) -> int:
    _warnings.clear()
    workloads = {key: runtime_config.get_workload(key) for key in workload_keys}
    model_cfg = runtime_config.get_model(model_key)
    accelerator = runtime_config.get_accelerator()
    gpu_type = runtime_config.get_gpu_type(accelerator) or accelerator
    from projects.core.library import config as _cfg

    cluster_tag = _cfg.project.get_config("rhaiis.cluster_tag", "")
    accelerator_key = f"{gpu_type}_{cluster_tag}".upper() if cluster_tag else gpu_type.upper()
    deploy_cfg = runtime_config.get_deploy_config()
    benchmark_cfg = runtime_config.get_benchmark_config(model_key)

    if not deployment_name:
        base_name = runtime_config.derive_deployment_name(model_cfg["hf_model_id"])
        fjob = os.environ.get("FJOB_NAME", "")
        suffix = fjob.rsplit("-", 1)[-1] if fjob else ""
        if suffix:
            # KServe hostname: {name}-predictor-{namespace} must be <= 63 chars
            ns = runtime_config.get_namespace()
            max_base = 63 - len(f"-predictor-{ns}") - len(suffix) - 1
            truncated_base = base_name[:max_base].rstrip("-")
            deployment_name = f"{truncated_base}-{suffix}"
        else:
            deployment_name = base_name

    engine = runtime_config.get_engine()
    serving_image = runtime_config.get_serving_image(accelerator, engine)
    engine_defaults = runtime_config.get_engine_args(engine)
    engine_port = runtime_config.get_engine_port(engine)
    first_workload = workloads[workload_keys[0]]
    engine_args = runtime_config.merge_engine_args(
        engine_defaults, model_cfg, first_workload, engine
    )
    env_vars = runtime_config.merge_env_vars(accelerator, model_cfg)

    from projects.core.library import config as _cfg

    version = _cfg.project.get_config("tests.rhaiis.version", "")
    run_uuid = _cfg.project.get_config("tests.rhaiis.run_uuid", "", warn=False) or str(
        _uuid_mod.uuid4()
    )
    _cfg.project.set_config("tests.rhaiis.run_uuid", run_uuid)
    logger.info("Run UUID for this job: %s", run_uuid)

    import subprocess

    from projects.guidellm.toolbox.run_guidellm_benchmark.main import (
        wait_guidellm_benchmark_task,
    )
    from projects.rhaiis.orchestration.manifests import (
        build_inferenceservice,
        build_servingruntime,
    )
    from projects.rhaiis.toolbox.deploy_kserve_isvc.main import run as deploy_kserve_isvc
    from projects.rhaiis.toolbox.wait_isvc_ready.main import run as wait_isvc_ready

    fjob_name = os.environ.get("FJOB_NAME", "")
    fjob_ns = os.environ.get("FOURNOS_WORKLOAD_NAMESPACE", "psap-automation")
    if fjob_name:
        try:
            mgmt_env = {k: v for k, v in os.environ.items() if k != "KUBECONFIG"}
            subprocess.run(
                [
                    "oc",
                    "annotate",
                    "fournosjob",
                    fjob_name,
                    "-n",
                    fjob_ns,
                    f"rhaiis.run-uuid={run_uuid}",
                    "--overwrite",
                ],
                check=False,
                capture_output=True,
                timeout=10,
                env=mgmt_env,
            )
            logger.info("Annotated FournosJob %s with run-uuid=%s", fjob_name, run_uuid)
        except Exception:
            logger.warning("Failed to annotate FournosJob with UUID", exc_info=True)

    from projects.core.library import config

    profiler_cfg = runtime_config.get_profiler_config()
    profiler_requested = profiler_cfg.get("enabled", False)
    excluded_optional_phase_workloads = config.project.get_config(
        "rhaiis.optional_phase.excluded_workloads", []
    )
    optional_phase_workload_keys = _optional_phase_workload_keys(
        workload_keys, excluded_optional_phase_workloads
    )
    # Knee scenarios include their own warmup; separate warmup/profiler runs
    # would alter the intended ConfigIQ workload and may require huge contexts.
    optional_phase_workload_keys = [
        key for key in optional_phase_workload_keys if not workloads[key].get("benchconf")
    ]
    profiler_enabled = _effective_profiler_enabled(
        profiler_cfg, optional_phase_workload_keys, engine
    )
    if profiler_requested and engine != "vllm":
        logger.warning("Profiler is only supported with vLLM engine, skipping profiler")
    skipped_optional_phase_workloads = [
        key for key in workload_keys if key not in optional_phase_workload_keys
    ]
    if skipped_optional_phase_workloads:
        logger.info(
            "Skipping separate warmup and profiling for workload(s) %s "
            "(BenchConf knee scenario or optional-phase exclusion)",
            skipped_optional_phase_workloads,
        )
    run_benchmark = config.project.get_config("tests.rhaiis.run_benchmark", True)

    # Standalone analysis only — no deployment needed
    if not run_benchmark and not profiler_enabled:
        logger.info("run_benchmark=false and profiler=false, running standalone analysis only")
        try:
            from projects.rhaiis.orchestration.analysis import run_standalone_analysis

            run_standalone_analysis(
                model_cfg,
                accelerator_key,
                engine_args,
                run_uuid=_cfg.project.get_config("ci_job.fjob_name", ""),
                restrict_profiles=workload_keys or None,
            )
        except Exception:
            logger.warning("Standalone analysis failed", exc_info=True)
            _warnings.append("Standalone analysis failed")
        return 1 if _warnings else 0

    if run_benchmark:
        _resolve_benchconf_workloads(workloads)

    benchmark_timeout = benchmark_cfg.get("timeout", 14400)
    wait_timeout = max(
        benchmark_timeout,
        max((workload.get("timeout_seconds", 0) for workload in workloads.values()), default=0),
    )
    wait_retry = wait_guidellm_benchmark_task._retry_config
    original_attempts = wait_retry["attempts"]
    wait_retry["attempts"] = max(1, wait_timeout // 10)

    capture_session = None
    try:
        isvc_labels = {
            "opendatahub.io/dashboard": "true",
            "deployment_uuid": run_uuid,
        }
        profiler_ranges = None
        if profiler_enabled:
            isvc_labels["vllm-profiler/enabled"] = "true"
            profiler_ranges = profiler_cfg["ranges"]
            logger.info("Enabling PyTorch profiler for forward-pass range %s", profiler_ranges)

        logger.info("Deploying %s to %s/%s", model_cfg["hf_model_id"], namespace, deployment_name)
        ea = engine_args or {}
        gpu_count = int(
            ea.get("tensor-parallel-size") or ea.get("tp-size") or ea.get("tp_size") or 1
        )

        sr_manifest = build_servingruntime(
            deployment_name=deployment_name,
            namespace=namespace,
            model_id=model_cfg["hf_model_id"],
            serving_image=serving_image,
            engine=engine,
            engine_args=engine_args,
            engine_port=engine_port,
            storage_source=deploy_cfg.get("storage_source", "hf"),
            gpu_count=gpu_count,
            image_pull_secrets=deploy_cfg.get("image_pull_secrets") or [],
            env_vars=env_vars,
            trtllm_config=runtime_config.get_trtllm_config() if engine == "trtllm" else None,
        )
        # Apply tracing instrumentation to the vLLM ServingRuntime (off by
        # default; a no-op when disabled). Unsupported engines are rejected here,
        # before any resource is applied.
        from projects.rhaiis.orchestration import tracing_adapter

        tracing_settings = tracing_adapter.resolve_tracing()
        if tracing_settings.enabled:
            from projects.cluster.library.tracing.instrumentation import build_capture_id

            job_id = _tracing_job_id()
            tracing_identity = tracing_adapter.capture_identity_for_run(
                job_id=job_id,
                capture_id=build_capture_id(job_id, namespace),
                namespace=namespace,
                deployment_id=deployment_name,
            )
            tracing_adapter.instrument_servingruntime(
                sr_manifest,
                settings=tracing_settings,
                identity=tracing_identity,
                namespace=namespace,
                engine=engine,
            )

        isvc_manifest = build_inferenceservice(
            deployment_name=deployment_name,
            namespace=namespace,
            engine=engine,
            engine_port=engine_port,
            accelerator=accelerator,
            gpu_count=gpu_count,
            replicas=deploy_cfg.get("replicas", 1),
            cpu_request=deploy_cfg.get("cpu_request", "4"),
            memory_request=deploy_cfg.get("memory_request", "16Gi"),
            storage_source=deploy_cfg.get("storage_source", "hf"),
            storage_pvc=deploy_cfg.get("storage_pvc", ""),
            model_id=model_cfg["hf_model_id"],
            service_account_name=deploy_cfg.get("service_account_name", ""),
            supplemental_groups=deploy_cfg.get("supplemental_groups"),
            node_selector=deploy_cfg.get("node_selector"),
            labels=isvc_labels,
            profiler_ranges=profiler_ranges,
        )
        sr_file = env.ARTIFACT_DIR / "src" / "servingruntime.yaml"
        isvc_file = env.ARTIFACT_DIR / "src" / "inferenceservice.yaml"
        _write_manifest(sr_manifest, sr_file)
        _write_manifest(isvc_manifest, isvc_file)

        # Start the collector before the instrumented serving pods so no spans
        # are lost at startup. Tracing off is a no-op.
        capture_session = _start_trace_capture(deployment_name=deployment_name, namespace=namespace)

        deploy_kserve_isvc(
            namespace=namespace,
            servingruntime_file=str(sr_file),
            inferenceservice_file=str(isvc_file),
        )

        if fjob_name:
            _update_fjob_inference_reference(
                fjob_name,
                fjob_ns,
                {
                    "apiVersion": "serving.kserve.io/v1beta1",
                    "kind": "InferenceService",
                    "name": deployment_name,
                    "namespace": namespace,
                    "runUUID": run_uuid,
                },
            )

        logger.info("Waiting for InferenceService to be ready")
        wait_isvc_ready(
            name=deployment_name,
            namespace=namespace,
            timeout_seconds=deploy_cfg.get("ready_timeout", 3600),
            health_check_timeout=deploy_cfg.get("health_check_timeout", 120),
        )

        endpoint_url = (
            f"http://{deployment_name}-predictor.{namespace}.svc.cluster.local:{engine_port}"
        )

        warmup_enabled = (
            config.project.get_config("tests.rhaiis.warmup", True)
            and run_benchmark
            and not profiler_enabled
        )

        logger.info(
            "Running %d workload(s): %s",
            len(workload_keys),
            workload_keys,
        )

        # Phase 1: warmup or profiler for ALL workloads first
        for wl_key in workload_keys:
            step_kwargs = dict(
                deployment_name=deployment_name,
                namespace=namespace,
                endpoint_url=endpoint_url,
                benchmark_cfg=benchmark_cfg,
                model_cfg=model_cfg,
                workload=workloads[wl_key],
                workload_key=wl_key,
                benchmark_timeout=benchmark_timeout,
            )
            if profiler_enabled and wl_key in optional_phase_workload_keys:
                logger.info("Running profiler for workload=%s", wl_key)
                try:
                    trace_files = _run_profiler_step(**step_kwargs)
                    upload_result = _upload_profiler_traces(
                        model_cfg,
                        gpu_type,
                        engine_args,
                        profiler_cfg,
                        trace_files=trace_files,
                    )
                    if not upload_result.get("dry_run"):
                        for trace_file in trace_files:
                            trace_file.unlink()
                        logger.info("Removed local profiler traces after verified S3 upload")
                except Exception:
                    logger.exception("Profiler phase failed for workload=%s", wl_key)
                    _warnings.append(f"Profiler phase failed for {wl_key}")
                    from projects.core.library.ci import add_notification_file

                    if not add_notification_file(
                        f"profiler-{wl_key}-failed",
                        f"Profiler trace collection or upload failed for {wl_key}. "
                        "The pipeline will continue to the benchmark phase where enabled; "
                        "see the test logs.",
                    ):
                        logger.error(
                            "Could not create profiler failure notification for %s", wl_key
                        )
            elif warmup_enabled and wl_key in optional_phase_workload_keys:
                logger.info("Running warmup for workload=%s", wl_key)
                _run_warmup_step(**step_kwargs)

        # Phase 2: benchmark + post-processing for ALL workloads
        trtllm_cfg = runtime_config.get_trtllm_config() if engine == "trtllm" else None
        for wl_key in workload_keys:
            _run_workload_benchmark(
                model_key=model_key,
                workload_key=wl_key,
                workload=workloads[wl_key],
                model_cfg=model_cfg,
                accelerator=accelerator,
                accelerator_key=accelerator_key,
                gpu_type=gpu_type,
                serving_image=serving_image,
                engine_args=engine_args,
                env_vars=env_vars,
                benchmark_cfg=benchmark_cfg,
                deployment_name=deployment_name,
                namespace=namespace,
                endpoint_url=endpoint_url,
                benchmark_timeout=benchmark_timeout,
                run_uuid=run_uuid,
                version=version,
                cluster_tag=cluster_tag,
                trtllm_config=trtllm_cfg,
                capture_session=capture_session,
            )

        if not run_benchmark:
            # one comparison for the whole run, not one per workload
            logger.info(
                "run_benchmark=false: comparing existing S3 data for workloads %s", workload_keys
            )
            try:
                from projects.rhaiis.orchestration.analysis import run_standalone_analysis

                run_standalone_analysis(
                    model_cfg,
                    accelerator_key,
                    engine_args,
                    run_uuid=config.project.get_config("ci_job.fjob_name", ""),
                    restrict_profiles=workload_keys,
                )
            except Exception:
                logger.warning("Standalone analysis failed", exc_info=True)
                _warnings.append("Standalone analysis failed")

        try:
            first_workload = workloads[workload_keys[0]]
            first_rates = first_workload.get("rates", [1])
            first_max_seconds = first_workload.get("max_seconds", 180)
            _set_mlflow_metadata(
                model_key,
                ",".join(workload_keys),
                model_cfg,
                accelerator,
                serving_image,
                engine_args,
                benchmark_cfg,
                first_rates,
                first_max_seconds,
                namespace,
                deployment_name,
            )
        except Exception:
            logger.warning("Setting MLflow metadata failed; continuing", exc_info=True)
    finally:
        wait_retry["attempts"] = original_attempts
        # Reconcile traces before the collector and serving resources are removed.
        _finalize_trace_capture(capture_session)
        _capture_and_cleanup(deployment_name, namespace)
        if fjob_name:
            _update_fjob_inference_reference(fjob_name, fjob_ns, None)

    try:
        _upload_predictor_log(run_uuid)
    except Exception:
        logger.warning("Predictor log upload failed", exc_info=True)
        _warnings.append("Predictor log upload failed")

    if _warnings:
        logger.warning(
            "Test completed with %d warning(s): %s", len(_warnings), "; ".join(_warnings)
        )
        _warnings.clear()
        return 1

    return 0


def _run_workload_benchmark(
    *,
    model_key: str,
    workload_key: str,
    workload: dict,
    model_cfg: dict,
    accelerator: str,
    accelerator_key: str,
    gpu_type: str,
    serving_image: str,
    engine_args: dict,
    env_vars: dict[str, object],
    benchmark_cfg: dict,
    deployment_name: str,
    namespace: str,
    endpoint_url: str,
    benchmark_timeout: int,
    run_uuid: str,
    version: str,
    cluster_tag: str,
    trtllm_config: dict | None = None,
    capture_session=None,
) -> None:
    """Run benchmark and post-processing for a single workload.

    Each workload gets its own NextArtifactDir with per-workload test labels so
    the Caliper parser treats them as separate test nodes and produces one
    dashboard CSV row-set per profile.
    """
    logger.info("=== Benchmark %s (UUID: %s) ===", workload_key, run_uuid)

    rates = workload.get("rates", [1])
    max_seconds = workload.get("max_seconds", 180)
    rampup = workload.get("rampup")
    warmup = workload.get("warmup")

    from projects.core.library import config
    from projects.guidellm.toolbox.run_guidellm_benchmark.main import (
        run as run_guidellm_benchmark,
    )

    run_benchmark = config.project.get_config("tests.rhaiis.run_benchmark", True)

    with env.NextArtifactDir(f"benchmark_{workload_key}"):
        _create_test_labels(
            model_key,
            workload_key,
            accelerator,
            engine_args,
            hf_model_id=model_cfg["hf_model_id"],
            version=version,
            serving_image=serving_image,
            cluster_tag=cluster_tag,
            accelerator_chip=gpu_type.upper(),
            run_uuid=run_uuid,
            trtllm_config=trtllm_config,
            env_vars=env_vars,
        )

        if not run_benchmark:
            logger.info("run_benchmark=false, skipping main benchmark")
        else:
            config_path = workload.get("config_path")
            if config_path:
                logger.info(
                    "Running BenchConf scenario %s for workload=%s", config_path, workload_key
                )
                args = {
                    key: value
                    for key, value in benchmark_cfg.get("args", {}).items()
                    if key.replace("-", "_") not in _SCENARIO_OWNED_ARGS
                }
                args["model"] = model_cfg["hf_model_id"]
                guidellm_args = build_guidellm_args({"args": args})
            else:
                logger.info("Running benchmark at rates=%s for workload=%s", rates, workload_key)
                guidellm_args = runtime_config.build_guidellm_args(
                    benchmark_cfg=benchmark_cfg,
                    model_id=model_cfg["hf_model_id"],
                    data=workload["data"],
                    rates=rates,
                    max_seconds=max_seconds,
                    rampup=rampup,
                    warmup=warmup,
                )

            benchmark_start = datetime.now(UTC)
            try:
                run_guidellm_benchmark(
                    endpoint_url=f"{endpoint_url}/v1",
                    name=_guidellm_job_name("guidellm-bench", workload_key, deployment_name),
                    namespace=namespace,
                    image=benchmark_cfg.get("image"),
                    timeout=max(benchmark_timeout, workload.get("timeout_seconds", 0)),
                    pvc_size=benchmark_cfg.get("pvc_size", "5Gi"),
                    guidellm_args=guidellm_args,
                    config_path=config_path,
                    hf_token_secret=benchmark_cfg.get("hf_token_secret", ""),
                    fs_group=benchmark_cfg.get("fs_group"),
                    keep_full_benchmark_file=benchmark_cfg.get("keep_full_benchmark_file", False),
                )
            finally:
                # Record the measured window even when the benchmark fails, so a
                # failure still captures the traces it produced. Warmup/profiler
                # phases run in a different artifact dir and are never recorded.
                _record_trace_window(
                    capture_session,
                    artifact_dir=env.ARTIFACT_DIR,
                    start=benchmark_start,
                    end=datetime.now(UTC),
                )


def _create_test_labels(
    model_key: str,
    workload_key: str,
    accelerator: str,
    engine_args: dict,
    *,
    hf_model_id: str = "",
    version: str = "",
    serving_image: str = "",
    cluster_tag: str = "",
    accelerator_chip: str = "",
    run_uuid: str = "",
    trtllm_config: dict | None = None,
    env_vars: dict[str, object] | None = None,
) -> None:
    _, image_tag = runtime_config.split_image_tag(serving_image) if serving_image else ("", "")
    parts = [f"{k}: {v}" for k, v in engine_args.items()]
    for key, value in (trtllm_config or {}).items():
        formatted_value = (
            json.dumps(value, separators=(",", ":")) if isinstance(value, dict | list) else value
        )
        parts.append(f"trtllm.{key}: {formatted_value}")
    runtime_args = "; ".join(parts)
    tp = (
        engine_args.get("tensor-parallel-size")
        or engine_args.get("tp-size")
        or engine_args.get("tp_size")
        or 1
    )
    labels = {
        "model_key": model_key,
        "workload_key": workload_key,
        "accelerator": accelerator_chip or accelerator,
        "tensor_parallel_size": str(tp),
        "hf_model_id": hf_model_id,
        "version": version,
        "image_tag": image_tag,
        "cluster_tag": cluster_tag,
        "runtime_args": runtime_args,
        "env_vars": serialize_env_vars(env_vars),
        "run_uuid": run_uuid,
    }

    create_test_metadata(
        env.ARTIFACT_DIR,
        labels,
    )
    logger.info(
        "Created test labels: %s",
        {key: value for key, value in labels.items() if key != "env_vars"},
    )


def _set_mlflow_metadata(
    model_key: str,
    workload_key: str,
    model_cfg: dict,
    accelerator: str,
    serving_image: str,
    engine_args: dict,
    benchmark_cfg: dict,
    rates: list[int],
    max_seconds: int,
    namespace: str,
    deployment_name: str,
) -> None:
    from projects.core.library import config

    image_name, image_tag = runtime_config.split_image_tag(serving_image)
    guidellm_image = benchmark_cfg.get("image")
    benchmark_args = benchmark_cfg.get("args", {})
    tp = (
        engine_args.get("tensor-parallel-size")
        or engine_args.get("tp-size")
        or engine_args.get("tp_size")
        or 1
    )

    tags = {
        "project": "rhaiis",
        "model_key": model_key,
        "hf_model_id": model_cfg["hf_model_id"],
        "accelerator": accelerator,
        "tensor_parallel_size": str(tp),
        "serving_image": serving_image,
        "serving_version": image_tag,
        "workload_key": workload_key,
        "rates": ",".join(str(r) for r in rates),
        "max_seconds": str(max_seconds),
        "guidellm_image": guidellm_image,
        "namespace": namespace,
        "deployment_name": deployment_name,
    }
    for key, value in benchmark_args.items():
        if value is None:
            continue
        tags[f"guidellm_{key}"] = str(value)

    config.project.set_config("caliper.export.backend.mlflow.config.tags", tags)
    logger.info("Set MLflow tags: %s", list(tags.keys()))


def _sync_postprocessed_dashboard_csv(model_key: str, workload_keys: list[str]) -> None:
    """Find the dashboard CSV generated by Caliper dashboard_csv, sync to S3 if enabled, and run regression check."""
    from pathlib import Path

    from projects.core.library import config

    # Always locate the CSV — Caliper generates it regardless of S3 sync setting.
    postprocess_dirs = sorted(Path(env.ARTIFACT_DIR).glob("*__postprocessing"))
    if not postprocess_dirs:
        logger.info(
            "No postprocessing directory found, skipping dashboard CSV sync and regression check"
        )
        return

    dashboard_csv_output = config.project.get_config(
        "caliper.postprocess.kpi.dashboard_csv.output", "dashboard.csv"
    )
    csv_path = postprocess_dirs[-1] / dashboard_csv_output
    if not csv_path.exists():
        logger.info("Dashboard CSV not found at %s, skipping", csv_path)
        return

    # S3 sync — only when csv_dashboard.enabled is true.
    csv_dashboard_cfg = config.project.get_config("caliper.postprocess.csv_dashboard", {})
    if csv_dashboard_cfg and csv_dashboard_cfg.get("enabled", False):
        logger.info("Found postprocessed dashboard CSV: %s", csv_path)

        from projects.rhaiis.postprocess.s3_dashboard import sync_csv_to_s3

        s3_cfg = config.project.get_config("rhaiis.s3", {})
        sync_result = sync_csv_to_s3(
            csv_path,
            s3_bucket=s3_cfg.get("bucket", ""),
            s3_key=csv_dashboard_cfg.get("s3_key", ""),
            vault_name=s3_cfg.get("vault", ""),
            credentials_file=s3_cfg.get("credentials_file", "aws.credentials"),
            dry_run=config.project.get_config("caliper.export.dry_run", False),
        )
        logger.info("Dashboard CSV sync result: %s", sync_result)
    else:
        logger.info("Dashboard CSV S3 sync not enabled")

    # Regression check — runs regardless of csv_dashboard.enabled, except for
    # standalone-only runs, where run_standalone_analysis already owns it.
    version = config.project.get_config("tests.rhaiis.version", "")
    compare_version = config.project.get_config("tests.rhaiis.compare_version", "")

    if not config.project.get_config("tests.rhaiis.run_benchmark", True):
        logger.info(
            "run_benchmark=false: standalone analysis owns the regression check, skipping here"
        )
        return

    if compare_version and version:
        model_cfg = runtime_config.get_model(model_key)
        accelerator = runtime_config.get_accelerator()
        gpu_type = runtime_config.get_gpu_type(accelerator) or accelerator
        engine = runtime_config.get_engine()
        engine_defaults = runtime_config.get_engine_args(engine)
        first_workload = runtime_config.get_workload(workload_keys[0])
        ea = runtime_config.merge_engine_args(engine_defaults, model_cfg, first_workload, engine)

        from projects.rhaiis.orchestration.analysis import run_regression_check

        run_regression_check(
            csv_path,
            compare_version,
            version,
            model_cfg,
            gpu_type.upper(),
            run_uuid=config.project.get_config("ci_job.fjob_name", ""),
            engine_args=ea,
        )


def _upload_predictor_log(run_uuid: str) -> None:
    """Upload the captured predictor pod log to S3 as ``logs/{run_uuid}.log``."""
    from pathlib import Path

    from projects.core.library import config
    from projects.rhaiis.postprocess.s3_dashboard import upload_predictor_log_to_s3

    matches = sorted(
        Path(env.ARTIFACT_DIR).glob("*__capture_isvc_state/artifacts/inferenceservice.pods.log")
    )
    log_path = matches[-1] if matches else None
    if not log_path or not log_path.exists():
        logger.info("No predictor pod log found under %s, skipping upload", env.ARTIFACT_DIR)
        return

    s3_cfg = config.project.get_config("rhaiis.s3", {})

    result = upload_predictor_log_to_s3(
        log_path,
        run_uuid=run_uuid,
        s3_bucket=s3_cfg.get("bucket", ""),
        vault_name=s3_cfg.get("vault", ""),
        credentials_file=s3_cfg.get("credentials_file", "aws.credentials"),
        dry_run=config.project.get_config("caliper.export.dry_run", False),
    )
    logger.info("Predictor log upload result: %s", result)


def _run_warmup_step(
    *,
    deployment_name: str,
    namespace: str,
    endpoint_url: str,
    benchmark_cfg: dict,
    model_cfg: dict,
    workload: dict,
    workload_key: str,
    benchmark_timeout: int,
) -> None:
    """Run a short warmup benchmark to prime KV cache and CUDA kernels."""
    from projects.core.library import config
    from projects.guidellm.toolbox.run_guidellm_benchmark.main import (
        run as run_guidellm_benchmark,
    )

    warmup_cfg = config.project.get_config("rhaiis.warmup", {})
    warmup_rate = warmup_cfg.get("rate", 200)
    warmup_max_seconds = int(workload.get("warmup", warmup_cfg.get("max_seconds", 60)))

    guidellm_args = runtime_config.build_guidellm_args(
        benchmark_cfg=benchmark_cfg,
        model_id=model_cfg["hf_model_id"],
        data=workload["data"],
        rates=[warmup_rate],
        max_seconds=warmup_max_seconds,
    )

    logger.info("Running warmup (concurrency=%d, duration=%ds)", warmup_rate, warmup_max_seconds)
    try:
        run_guidellm_benchmark(
            endpoint_url=f"{endpoint_url}/v1",
            name=_guidellm_job_name("guidellm-warmup", workload_key, deployment_name),
            namespace=namespace,
            image=benchmark_cfg.get("image"),
            timeout=benchmark_timeout,
            pvc_size=benchmark_cfg.get("pvc_size", "5Gi"),
            guidellm_args=guidellm_args,
            hf_token_secret=benchmark_cfg.get("hf_token_secret", ""),
            fs_group=benchmark_cfg.get("fs_group"),
            keep_full_benchmark_file=benchmark_cfg.get("keep_full_benchmark_file", False),
        )
        logger.info("Warmup completed")
    except Exception:
        logger.warning("Warmup failed; continuing with benchmark", exc_info=True)


def _run_profiler_step(
    *,
    deployment_name: str,
    namespace: str,
    endpoint_url: str,
    benchmark_cfg: dict,
    model_cfg: dict,
    workload: dict,
    workload_key: str,
    benchmark_timeout: int,
) -> list[Path]:
    """Run profiler-gated benchmarks: verify prereqs → enable gate → benchmark → disable gate → copy traces."""
    from projects.guidellm.toolbox.run_guidellm_benchmark.main import (
        run as run_guidellm_benchmark,
    )
    from projects.kserve.toolbox.copy_profiler_traces.main import run as copy_profiler_traces
    from projects.kserve.toolbox.enable_profiler_gate.main import run as enable_profiler_gate
    from projects.kserve.toolbox.verify_profiler_prereqs.main import run as verify_profiler_prereqs

    logger.info("Verifying profiler prerequisites")
    verify_profiler_prereqs(namespace=namespace)

    profiler_cfg = runtime_config.get_profiler_config()
    labels = profiler_cfg.get("labels", [])
    if not labels:
        labels = [_derive_profiler_label(workload)]
        logger.info("Auto-generated profiler label from workload: %s", labels[0])

    profiler_max_seconds = profiler_cfg.get("max_seconds", 60)

    for label_index, label in enumerate(labels):
        logger.info("Profiling label=%s", label)

        gate_value = label if isinstance(label, str) else str(label)
        enable_profiler_gate(
            pod_selector=f"serving.kserve.io/inferenceservice={deployment_name}",
            namespace=namespace,
            gate_value=gate_value,
            clear_traces=label_index == 0,
        )

        profiler_rates = profiler_cfg.get("rates", [1])
        guidellm_args = runtime_config.build_guidellm_args(
            benchmark_cfg=benchmark_cfg,
            model_id=model_cfg["hf_model_id"],
            data=workload["data"],
            rates=profiler_rates,
            max_seconds=profiler_max_seconds,
        )

        try:
            run_guidellm_benchmark(
                endpoint_url=f"{endpoint_url}/v1",
                name=_guidellm_job_name("guidellm-profiler", workload_key, deployment_name),
                namespace=namespace,
                image=benchmark_cfg.get("image"),
                timeout=benchmark_timeout,
                pvc_size=benchmark_cfg.get("pvc_size", "5Gi"),
                guidellm_args=guidellm_args,
                hf_token_secret=benchmark_cfg.get("hf_token_secret", ""),
                fs_group=benchmark_cfg.get("fs_group"),
                keep_full_benchmark_file=benchmark_cfg.get("keep_full_benchmark_file", False),
            )
        finally:
            enable_profiler_gate(
                pod_selector=f"serving.kserve.io/inferenceservice={deployment_name}",
                namespace=namespace,
                disable=True,
            )

    logger.info("Copying profiler traces from pod")
    copy_result = copy_profiler_traces(
        pod_selector=f"serving.kserve.io/inferenceservice={deployment_name}",
        namespace=namespace,
        transfer_timeout_seconds=profiler_cfg.get("transfer_timeout_seconds", 300),
    )
    return [Path(path) for path in copy_result.copied_traces]


def _derive_profiler_label(workload: dict) -> str:
    """Auto-generate a profiler label like 'isl1000_osl1000' from the workload data string."""
    data = workload.get("data", "")
    params = dict(item.split("=", 1) for item in data.split(",") if "=" in item)
    isl = params.get("prompt_tokens", "0")
    osl = params.get("output_tokens", "0")
    return f"isl{isl}_osl{osl}"


def _infer_profile_labels_from_traces(trace_files: list) -> list[str]:
    """Extract unique profile labels from trace filenames.

    Filenames follow the pattern: trace_rank{R}_pid{P}_run{LABEL}_range{S}-{E}.json
    The {LABEL} portion is the gate value used during profiling (e.g. 'isl1000_osl1000').
    """
    import re

    pattern = re.compile(r"_run(.+?)_range\d+-\d+")
    labels: list[str] = []
    seen: set[str] = set()
    for f in trace_files:
        m = pattern.search(f.name)
        if m and m.group(1) not in seen:
            seen.add(m.group(1))
            labels.append(m.group(1))
    return labels


def _upload_profiler_traces(
    model_cfg: dict,
    accelerator: str,
    engine_args: dict,
    profiler_cfg: dict,
    *,
    trace_files: list[Path],
) -> dict:
    from projects.core.library import config
    from projects.rhaiis.postprocess.s3_dashboard import (
        upload_profiler_traces_to_s3,
    )

    if not trace_files:
        raise RuntimeError("No rank-0 profiler traces found to upload")

    logger.info("Found %d rank-0 profiler trace files across profiler captures", len(trace_files))

    version = config.project.get_config("tests.rhaiis.version", "")
    if not version:
        raise ValueError("tests.rhaiis.version is required to upload profiler traces")

    profile_labels = profiler_cfg.get("labels", [])
    if not profile_labels:
        profile_labels = _infer_profile_labels_from_traces(trace_files)
        logger.info("Inferred profile labels from trace filenames: %s", profile_labels)

    s3_cfg = config.project.get_config("rhaiis.s3", {})
    result = upload_profiler_traces_to_s3(
        trace_files,
        model_name=model_cfg.get("hf_model_id", ""),
        accelerator=accelerator,
        tp_size=int(
            engine_args.get("tensor-parallel-size")
            or engine_args.get("tp-size")
            or engine_args.get("tp_size")
            or 1
        ),
        version=version,
        profile_labels=profile_labels,
        s3_bucket=s3_cfg.get("bucket", ""),
        s3_prefix=profiler_cfg.get("s3_prefix", ""),
        vault_name=s3_cfg.get("vault", ""),
        credentials_file=s3_cfg.get("credentials_file", "aws.credentials"),
        dry_run=config.project.get_config("caliper.export.dry_run", False),
    )
    logger.info("Profiler trace upload result: %s", result)
    if result.get("status") != "success":
        raise RuntimeError("Profiler trace upload did not complete successfully")
    if not result.get("dry_run") and result.get("uploaded") != len(trace_files):
        raise RuntimeError(
            f"Profiler trace upload incomplete: {result.get('uploaded', 0)} "
            f"of {len(trace_files)} files uploaded"
        )
    return result


def _update_fjob_inference_reference(job_name: str, namespace: str, reference: dict | None) -> None:
    """Keep live-log status failures visible without failing the benchmark."""
    try:
        patch_fjob_relevant_deployments(job_name, namespace, reference)
    except Exception:
        action = "clear" if reference is None else "publish"
        logger.exception(
            "Could not %s active inference reference on FournosJob %s", action, job_name
        )
        from projects.core.library.ci import add_notification_file

        add_notification_file(
            "rhaiis-inference-reference",
            f"Could not {action} the active InferenceService reference on FournosJob "
            f"{job_name}; check Forge test logs.",
        )


def _capture_and_cleanup(deployment_name: str, namespace: str) -> bool:
    from projects.rhaiis.toolbox.capture_isvc_state.main import run as capture_isvc_state

    logger.info("Capturing state")
    try:
        capture_isvc_state(name=deployment_name, namespace=namespace)
    except Exception:
        logger.warning("Capture failed, continuing with cleanup", exc_info=True)

    from projects.rhaiis.toolbox.cleanup_isvc.main import run as cleanup_isvc

    logger.info("Cleaning up")
    try:
        cleanup_isvc(name=deployment_name, namespace=namespace)
        return True
    except Exception:
        logger.warning("Cleanup failed", exc_info=True)
        return False
