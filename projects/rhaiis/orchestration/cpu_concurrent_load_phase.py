from __future__ import annotations

import logging

from projects.core.library import config, env
from projects.core.library.postprocess import run_and_postprocess
from projects.rhaiis.orchestration import runtime_config
from projects.rhaiis.orchestration.test_phase import _run_test

logger = logging.getLogger(__name__)

DEFAULT_MODEL_KEYS = ["tinyllama-cpu"]
DEFAULT_CPU_REQUESTS = ["8", "16", "32"]
DEFAULT_WORKLOAD_KEYS = ["cpu-balanced"]


def run(
    *,
    model_keys: list[str] | None = None,
    cpu_requests: list[str] | None = None,
    workload_keys: list[str] | None = None,
    namespace: str,
    continue_on_error: bool = False,
) -> int:
    return run_and_postprocess(
        do_test,
        model_keys=model_keys,
        cpu_requests=cpu_requests,
        workload_keys=workload_keys,
        namespace=namespace,
        continue_on_error=continue_on_error,
    )


def do_test(
    *,
    model_keys: list[str] | None = None,
    cpu_requests: list[str] | None = None,
    workload_keys: list[str] | None = None,
    namespace: str,
    continue_on_error: bool = False,
) -> int:
    config.project.set_config("rhaiis.accelerator", "cpu")

    resolved_models = model_keys or DEFAULT_MODEL_KEYS
    resolved_cpu_requests = cpu_requests or DEFAULT_CPU_REQUESTS
    resolved_workloads = workload_keys or DEFAULT_WORKLOAD_KEYS

    from projects.core.library import ci

    configured_memory = runtime_config.get_deploy_config().get("memory_request")
    total = len(resolved_models) * len(resolved_cpu_requests) * len(resolved_workloads)
    current = 0
    failed = 0
    failed_labels: list[str] = []

    def _record_cell_failure(*, label: str, error: Exception) -> None:
        nonlocal failed
        failed += 1
        failed_labels.append(label)
        ci.add_notification_file(
            f"concurrent-load-{label}",
            f"Concurrent load cell {label} failed: {error}",
        )

    for model_key in resolved_models:
        for cpu_request in resolved_cpu_requests:
            for workload_key in resolved_workloads:
                current += 1
                label = f"{model_key}_{cpu_request}cpu_{workload_key}"
                logger.info("[%d/%d] Running cell: %s", current, total, label)

                # Derive memory from the CPU request, but never below the memory the
                # preset configured: an 8-core cell of a 64 GiB preset must not
                # shrink to 32 GiB and lose the weights plus KV-cache headroom.
                cell_memory = runtime_config.memory_request_for_cpu(
                    cpu_request, floor=configured_memory
                )

                with env.NextArtifactDir(label):
                    try:
                        ret = _run_test(
                            model_key=model_key,
                            workload_keys=[workload_key],
                            namespace=namespace,
                            deploy_cfg_overrides={
                                "cpu_request": cpu_request,
                                "memory_request": cell_memory,
                            },
                        )
                        if ret != 0:
                            _record_cell_failure(
                                label=label,
                                error=RuntimeError(
                                    f"Concurrent load cell {label} failed (exit code {ret})"
                                ),
                            )
                            if not continue_on_error:
                                return 1
                    except Exception as exc:
                        logger.error("Cell %s failed", label, exc_info=True)
                        _record_cell_failure(label=label, error=exc)
                        if not continue_on_error:
                            raise

    if failed:
        summary = f"{failed}/{total} concurrent load cells failed: {', '.join(failed_labels)}"
        logger.error(summary)
        ci.add_notification_file("concurrent-load-summary", summary)
        return 1

    return 0
