"""PyTorch and EPP CPU profiling for the llm_d project.

Runs the vLLM profiler against the deployed LLMInferenceService before the
main benchmark: verify the env-injector prerequisites, open the profiler
gate, drive a short GuideLLM run at the profiler rate, close the gate, and
transfer the rank-0 traces out of the pod into the test artifacts.

EPP CPU profiling has its own flag and GuideLLM job. When both profilers
are enabled, the EPP job runs after the PyTorch profiling workload.

The test phase only captures data: the S3 export of the profiling files
runs from the CI entrypoint after the tests (upload_captured_traces), like
the other post-test exports. Mirrors the rhaiis profiler phase, on top of
the shared kserve profiler toolbox. Failures are non-fatal: a notification
file is created and the benchmark phase proceeds.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import yaml

from projects.core.dsl.utils import slugify_identifier
from projects.core.library import config, env
from projects.guidellm.toolbox.run_guidellm_benchmark import build_guidellm_args
from projects.guidellm.toolbox.run_guidellm_benchmark.main import (
    EPP_CPU_PROFILE_RECORD,
    WORKLOAD_COMPLETED_MARKER,
    read_epp_cpu_profile_path,
)
from projects.guidellm.toolbox.run_guidellm_benchmark.main import run as run_guidellm_benchmark
from projects.kserve.library.profiler_upload import ProfilerArtifact, pytorch_profiler_artifacts
from projects.kserve.toolbox.copy_profiler_traces.main import run as copy_profiler_traces
from projects.kserve.toolbox.enable_profiler_gate.main import run as enable_profiler_gate
from projects.kserve.toolbox.epp_cpu_profile import epp_cpu_profile_target
from projects.kserve.toolbox.verify_profiler_prereqs.main import run as verify_profiler_prereqs
from projects.llm_d.orchestration import runtime_config
from projects.llm_d.orchestration.runtime_config import get_model_name

logger = logging.getLogger(__name__)

# The LLMISVC workload pods carry these labels (set by the KServe controller).
WORKLOAD_COMPONENT_LABEL = "app.kubernetes.io/component=llminferenceservice-workload"
SERVING_CONTAINER = "main"


def is_enabled() -> bool:
    """Return whether the profiler phase is enabled."""
    return bool(config.project.get_config("profiler.enabled", default_value=False))


def validate_config() -> None:
    """Fail fast on missing upload prerequisites, before anything is deployed."""
    if not config.project.get_config("profiler.version", default_value=""):
        raise ValueError(
            "profiler.version is required to upload profiler traces "
            "(e.g. 'vLLM-0.24.0'); set it in the profiler config or via /var"
        )


def _pod_selector(llmisvc_name: str) -> str:
    return f"app.kubernetes.io/name={llmisvc_name},{WORKLOAD_COMPONENT_LABEL}"


def _benchconf_spec(benchmark_cfg: dict[str, Any]) -> dict[str, Any] | None:
    """Resolve and parse the benchconf config referenced by the benchmark."""
    benchconf_ref = benchmark_cfg.get("benchconf")
    if not benchconf_ref:
        return None

    from projects.guidellm.library import benchconf as benchconf_lib

    if not benchconf_lib._is_enabled():
        return None
    config_path = benchconf_lib.resolve_config_path(benchconf_ref)
    with open(config_path) as f:
        return yaml.safe_load(f)


def derive_gate_label(benchconf_spec: dict[str, Any]) -> str:
    """Derive the profiler gate label (islN_oslM) from the benchconf data spec."""
    data = benchconf_spec.get("spec", {}).get("data", [])
    if not data:
        raise ValueError(
            "benchconf spec has no data entries; cannot derive the profiler gate label"
        )
    first = data[0]
    isl = first.get("prompt_tokens")
    osl = first.get("output_tokens")
    if isl is None or osl is None:
        raise ValueError(
            f"benchconf data entry has no prompt_tokens/output_tokens: {first}; "
            "set profiler.labels explicitly instead"
        )
    return f"isl{isl}_osl{osl}"


def _data_arg(benchconf_spec: dict[str, Any]) -> str:
    """Build the GuideLLM --data argument from the benchconf data spec.

    Scalar fields are passed through; nested structures (e.g. prefix_buckets)
    are flattened with the [i].key syntax GuideLLM understands. Only the
    prompt/output token counts matter for gate matching.
    """
    data = benchconf_spec["spec"]["data"][0]
    parts: list[str] = [f"kind={data.get('kind', 'synthetic_text')}"]

    def _flatten(value: Any, prefix: str = "") -> None:
        for key, item in value.items():
            if key == "kind":
                continue
            name = f"{prefix}.{key}" if prefix else key
            if isinstance(item, dict):
                _flatten(item, name)
            elif isinstance(item, list):
                for index, element in enumerate(item):
                    if isinstance(element, dict):
                        _flatten(element, f"{name}[{index}]")
                    else:
                        parts.append(f"{name}[{index}]={element}")
            else:
                parts.append(f"{name}={item}")

    _flatten(data)
    return ",".join(parts)


def build_profiler_args(
    benchmark_cfg: dict[str, Any], benchconf_spec: dict[str, Any] | None
) -> list[str]:
    """Build the GuideLLM arguments for the short profiler run.

    benchconf_spec may be None when profiler.labels are configured
    explicitly: the benchmark's own --backend/--data arguments are then
    used as-is, and a value that cannot be derived fails with a clear
    error instead of a None dereference.
    """
    profiler_cfg = config.project.get_config("profiler", print=False)

    args = build_guidellm_args(benchmark_cfg)
    if not any(arg.startswith("--backend=") for arg in args):
        if benchconf_spec is None:
            raise ValueError(
                "Cannot derive the profiler --backend argument: the benchmark "
                "has no benchconf reference and no explicit --backend argument"
            )
        backend = benchconf_spec.get("spec", {}).get("backend", {})
        backend_parts = [f"kind={backend.get('kind', 'openai_http')}"]
        if backend.get("request_format"):
            backend_parts.append(f"request_format={backend['request_format']}")
        args.append("--backend=" + ",".join(backend_parts))

    if not any(arg.startswith("--data=") for arg in args):
        if benchconf_spec is None:
            raise ValueError(
                "Cannot derive the profiler --data argument: the benchmark "
                "has no benchconf reference and no explicit --data argument"
            )
        args.append(f"--data={_data_arg(benchconf_spec)}")

    rates = profiler_cfg.get("rates", [1])
    rendered_rates = ",".join(str(rate) for rate in rates)
    args.append(f"--rate={rendered_rates}")
    args.append(f"--max-seconds={profiler_cfg.get('max_seconds', 60)}")

    if not any(arg.startswith(("--tokenizer=", "--processor=")) for arg in args):
        args.append(f"--tokenizer=kind=huggingface_auto,model={get_model_name()}")

    return args


# Whether the profiler phase drove the model in this process. Burn-in is
# redundant only when the workload actually ran, not merely when it was
# configured: a prerequisite failure leaves the model cold and burn-in
# must still prime it.
_profiler_workload_completed = False


def workload_completed() -> bool:
    """Return whether the profiler phase drove the model in this process."""
    return _profiler_workload_completed


def run_profiler_phase(*, endpoint_url: str, llmisvc_name: str, namespace: str) -> None:
    """Run the profiler phase; failures are reported and do not stop the test.

    No-op when both profilers are disabled: do_test calls this unconditionally.
    """
    # Reset per run_spec: run_all_tests drives several do_test calls in this
    # process, and a workload-completed flag left over from a previous
    # run_spec would skip this run_spec's burn-in even when its own profiler
    # phase failed before driving the (different, cold) model.
    global _profiler_workload_completed
    _profiler_workload_completed = False

    pytorch_enabled = is_enabled()
    epp_enabled = config.project.get_config("profiler.epp_enabled")
    if not (pytorch_enabled or epp_enabled):
        return

    from projects.core.library.ci import add_notification_file

    profiles = []
    try:
        try:
            if pytorch_enabled:
                profiles.extend(
                    _run_profiler_phase(
                        endpoint_url=endpoint_url, llmisvc_name=llmisvc_name, namespace=namespace
                    )
                )
            if epp_enabled:
                profiles.extend(
                    _run_epp_profiler(
                        endpoint_url=endpoint_url, llmisvc_name=llmisvc_name, namespace=namespace
                    )
                )
        finally:
            # A failed EPP capture must not lose already collected PyTorch traces.
            if profiles:
                _write_upload_metadata(profiles)
    except Exception:
        logger.exception("Profiler phase failed")
        add_notification_file(
            "profiler-failed",
            "Profiler trace collection or upload failed; the benchmark phase "
            "continues. See the profiler task logs.",
        )


def _run_profiler_phase(
    *, endpoint_url: str, llmisvc_name: str, namespace: str
) -> list[ProfilerArtifact]:
    global _profiler_workload_completed
    profiler_cfg = config.project.get_config("profiler", print=False)
    benchmark_cfg = runtime_config.get_benchmark_config() or {}
    benchmark_key = runtime_config.get_benchmark_keys()[0]

    logger.info("Verifying profiler prerequisites")
    verify_profiler_prereqs(namespace=namespace)

    benchconf_spec = _benchconf_spec(benchmark_cfg)
    labels = list(profiler_cfg.get("labels") or [])
    if not labels:
        if benchconf_spec is None:
            raise ValueError(
                "Cannot derive the profiler gate label: the benchmark has no "
                "benchconf reference; set profiler.labels explicitly"
            )
        labels = [derive_gate_label(benchconf_spec)]
        logger.info("Derived profiler gate label from benchconf: %s", labels[0])

    guidellm_args = build_profiler_args(benchmark_cfg, benchconf_spec)
    pod_selector = _pod_selector(llmisvc_name)

    with env.NextArtifactDir(f"profiler_{benchmark_key}"):
        for label_index, gate_value in enumerate(labels):
            logger.info("Profiling label=%s", gate_value)
            enable_profiler_gate(
                pod_selector=pod_selector,
                namespace=namespace,
                container=SERVING_CONTAINER,
                gate_value=gate_value,
                clear_traces=label_index == 0,
            )
            try:
                run_guidellm_benchmark(
                    endpoint_url=endpoint_url,
                    name=f"guidellm-profiler-{llmisvc_name}",
                    namespace=namespace,
                    image=benchmark_cfg.get("image"),
                    timeout=profiler_cfg.get("max_seconds", 60) * 10,
                    guidellm_args=guidellm_args,
                    # The profiler run drives the model to fill the profiling
                    # window; its results must not be ingested as benchmark
                    # measurements (same treatment as the burn-in run).
                    skip_from_postprocessing=True,
                )
            finally:
                enable_profiler_gate(
                    pod_selector=pod_selector,
                    namespace=namespace,
                    container=SERVING_CONTAINER,
                    disable=True,
                )

        # The workload ran; a later trace-copy or metadata failure must not
        # un-prime the model for the benchmark (burn-in stays skipped).
        _profiler_workload_completed = True

        logger.info("Copying profiler traces from pod")
        copy_result = copy_profiler_traces(
            pod_selector=pod_selector,
            namespace=namespace,
            container=SERVING_CONTAINER,
            transfer_timeout_seconds=profiler_cfg.get("transfer_timeout_seconds", 300),
        )
        profiles = pytorch_profiler_artifacts(copy_result.copied_traces, labels)

    if not profiles:
        raise RuntimeError("No rank-0 PyTorch traces captured to upload")
    return profiles


def _run_epp_profiler(
    *, endpoint_url: str, llmisvc_name: str, namespace: str
) -> list[ProfilerArtifact]:
    global _profiler_workload_completed
    profiler_cfg = config.project.get_config("profiler", print=False)
    with epp_cpu_profile_target(
        namespace=namespace,
        llmisvc_name=llmisvc_name,
        seconds=profiler_cfg["epp_capture_seconds"],
    ) as target:
        if target is None:
            logger.info("Skipping EPP CPU profiling: no EPP service found for %s", llmisvc_name)
            return []
        benchmark_cfg = runtime_config.get_benchmark_config() or {}
        benchmark_key = runtime_config.get_benchmark_keys()[0]
        benchconf_spec = _benchconf_spec(benchmark_cfg)
        guidellm_args = build_profiler_args(benchmark_cfg, benchconf_spec)
        # Keep profiling traffic distinct from the measured benchmark prompts.
        burnin_seed = runtime_config.get_burnin_config()["seed"]
        guidellm_args = [arg for arg in guidellm_args if not arg.startswith("--seed=")]
        guidellm_args.append(f"--seed=kind=static,value={burnin_seed}")
        with env.NextArtifactDir(f"epp_profiler_{benchmark_key}"):
            try:
                run_guidellm_benchmark(
                    endpoint_url=endpoint_url,
                    name=slugify_identifier(f"guidellm-epp-profiler-{llmisvc_name}"),
                    namespace=namespace,
                    image=benchmark_cfg.get("image"),
                    timeout=profiler_cfg["max_seconds"] * 10,
                    guidellm_args=guidellm_args,
                    skip_from_postprocessing=True,
                    epp_cpu_profile=target,
                )
            finally:
                if any(env.ARTIFACT_DIR.glob(f"*/{WORKLOAD_COMPLETED_MARKER}")):
                    _profiler_workload_completed = True
            records = list(env.ARTIFACT_DIR.glob(f"*/{EPP_CPU_PROFILE_RECORD}"))
            if len(records) != 1:
                raise RuntimeError(f"Expected one EPP CPU capture record, found {len(records)}")
            profile_path = read_epp_cpu_profile_path(records[0])

    label = benchmark_key
    if profiler_cfg["labels"]:
        label = profiler_cfg["labels"][0]
    elif benchconf_spec is not None:
        try:
            label = derive_gate_label(benchconf_spec)
        except ValueError:
            logger.info("Using benchmark key %s as the EPP CPU profile label", benchmark_key)
    return [ProfilerArtifact(profile_path, "epp", label)]


# One record per benchmark run, read back by the post-test exporter.
UPLOAD_METADATA_FILENAME = "profiler_upload.yaml"
EPP_S3_WARNING_NOTIFICATION = "epp-profile-s3-upload-warning"


def _profile_records(run_dir: Path, profiles: list[ProfilerArtifact]) -> list[dict[str, Any]]:
    return [
        {
            "path": profile.path.relative_to(run_dir).as_posix(),
            "kind": profile.kind,
            "label": profile.label,
        }
        for profile in profiles
    ]


def _write_upload_metadata(profiles: list[ProfilerArtifact]) -> None:
    """Save the captures and their S3 settings while the run spec is active."""
    profiler_cfg = config.project.get_config("profiler", print=False)
    run_dir = env.ARTIFACT_DIR
    deployment_profile = runtime_config.get_deployment_profile()
    metadata = {
        "model_name": get_model_name(),
        "accelerator": profiler_cfg.get("accelerator") or "unknown",
        "tp_size": int(deployment_profile.get("tensor_parallelism", 1)),
        "version": profiler_cfg["version"] or "unversioned",
        "profiles": _profile_records(run_dir, profiles),
        "s3_bucket": profiler_cfg.get("s3_bucket", ""),
        "s3_prefix": profiler_cfg.get("s3_prefix", ""),
        "vault": profiler_cfg.get("vault", ""),
        "credentials_file": profiler_cfg.get("credentials_file", "aws.credentials"),
    }
    if epp_digest := config.project.get_config("runtime.requested_epp_digest"):
        metadata["epp_image_digest"] = epp_digest
    metadata_path = run_dir / UPLOAD_METADATA_FILENAME
    metadata_path.write_text(yaml.safe_dump(metadata, sort_keys=False))
    logger.info("Wrote profiler upload metadata: %s", metadata_path)


def upload_captured_traces(base_artifact_dir: Path) -> None:
    """Upload each benchmark run's PyTorch traces and EPP CPU profile together."""
    metadata_files = sorted(base_artifact_dir.rglob(UPLOAD_METADATA_FILENAME))
    if not metadata_files:
        return

    from projects.core.library.ci import add_notification_file
    from projects.kserve.library.profiler_upload import upload_profiler_traces_to_s3

    dry_run = config.project.get_config("caliper.export.dry_run", False)
    failures = []
    warnings = []

    for metadata_path in metadata_files:
        epp_digest = None
        pending = {}
        uploaded_files = []
        try:
            metadata = yaml.safe_load(metadata_path.read_text(encoding="utf-8"))
            epp_digest = metadata.get("epp_image_digest")
            run_dir = metadata_path.parent
            # Earlier PyTorch-only records were written next to the traces.
            if "profiles" not in metadata:
                traces = pytorch_profiler_artifacts(run_dir.iterdir(), metadata["profile_labels"])
                metadata["profiles"] = _profile_records(run_dir, traces)
            pending = {
                _capture_path(run_dir, record["path"]): record
                for record in metadata["profiles"]
                if not record.get("uploaded")
            }
            if not pending:
                continue

            result = upload_profiler_traces_to_s3(
                [
                    ProfilerArtifact(path, record["kind"], record["label"])
                    for path, record in pending.items()
                ],
                model_name=metadata["model_name"],
                accelerator=metadata["accelerator"],
                tp_size=int(metadata["tp_size"]),
                version=metadata["version"],
                s3_bucket=metadata["s3_bucket"],
                s3_prefix=metadata["s3_prefix"],
                vault_name=metadata["vault"],
                credentials_file=metadata["credentials_file"],
                dry_run=dry_run,
                epp_image_digest=epp_digest,
            )
            if result.get("dry_run"):
                continue

            uploaded_files = result.get("uploaded_files", [])
            if uploaded_files:
                for path in uploaded_files:
                    pending[path]["uploaded"] = True
                temporary = metadata_path.with_suffix(".tmp")
                temporary.write_text(yaml.safe_dump(metadata, sort_keys=False))
                temporary.replace(metadata_path)
                for path in uploaded_files:
                    if pending[path]["kind"] == "pytorch":
                        path.unlink()
            if result.get("status") == "success":
                continue
            failure = result.get("error", f"Profiler upload did not complete for {metadata_path}")
        except Exception as exc:
            logger.exception("Profiler export failed for %s", metadata_path)
            failure = str(exc)

        # A nightly can still export the captured EPP files with its MLflow run.
        failed_paths = pending.keys() - uploaded_files
        if (
            epp_digest
            and failed_paths
            and all(pending[path]["kind"] == "epp" and path.is_file() for path in failed_paths)
        ):
            warnings.append(failure)
        else:
            failures.append(failure)

    if warnings:
        add_notification_file(
            EPP_S3_WARNING_NOTIFICATION,
            "EPP CPU profile S3 upload failed. The profile remains in the run artifacts.\n"
            + "\n".join(warnings),
            base_ci_dir=base_artifact_dir,
        )
    if failures:
        add_notification_file(
            "profiler-trace-upload-failed",
            "Profiler S3 upload failed. Files that could not be uploaded remain in the test artifacts.\n"
            + "\n".join(failures),
        )
        # Slack shows only the first line of the test step's exit reason.
        details = " | ".join(" ".join(failure.splitlines()) for failure in failures)
        raise RuntimeError(
            f"Profiler S3 upload failed for {len(failures)} benchmark run(s): {details}"
        )


def _capture_path(run_dir: Path, name: str) -> Path:
    path = run_dir / name
    if not path.resolve().is_relative_to(run_dir.resolve()):
        raise ValueError(f"Profiler file is outside its benchmark artifact directory: {name}")
    return path
