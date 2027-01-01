from __future__ import annotations

import copy
import logging
import pathlib
import signal
from datetime import datetime

from projects.core.library import config, env, run
from projects.guidellm.toolbox.run_guidellm_benchmark import (
    build_guidellm_args as shared_build_guidellm_args,
)

logger = logging.getLogger(__name__)

CONFIG_DIR = pathlib.Path(__file__).resolve().parent


def init() -> None:
    env.init()
    run.init()
    run.register_signal_callback(_signal_callback)
    config.init(CONFIG_DIR)


def _signal_callback(sig, frame, log_file):
    env.reset_artifact_dir()

    sig_name = signal.Signals(sig).name
    logger.info(f"Signal callback: received {sig_name}")
    if not log_file:
        return

    with log_file.open("a") as f:
        f.write(
            f"{datetime.now()}: {__name__}.{_signal_callback.__qualname__} {sig_name} handler\n"
        )


def get_namespace() -> str:
    return config.project.get_config("rhaiis.namespace")


def get_accelerator() -> str:
    return config.project.get_config("rhaiis.accelerator")


def get_gpu_type(accelerator: str) -> str | None:
    gpu_types = config.project.get_config("rhaiis.gpu_types", None)
    if gpu_types and accelerator in gpu_types:
        return gpu_types[accelerator]
    return None


def get_deploy_config() -> dict:
    return dict(config.project.get_config("rhaiis.deploy"))


def _apply_defaults(base: object, defaults: object) -> object:
    """Fill missing or null entries in ``base`` from ``defaults``; ``base`` wins."""
    if not isinstance(base, dict) or not isinstance(defaults, dict):
        return copy.deepcopy(defaults if base is None else base)

    merged = copy.deepcopy(base)
    for key, default_value in defaults.items():
        current_value = merged.get(key)
        if current_value is None:
            merged[key] = copy.deepcopy(default_value)
        elif isinstance(current_value, dict) and isinstance(default_value, dict):
            merged[key] = _apply_defaults(current_value, default_value)
    return merged


def get_benchmark_config(model_key: str | None = None) -> dict:
    benchmark_cfg = dict(config.project.get_config("benchmarks.guidellm"))
    if not model_key:
        return benchmark_cfg

    model_defaults = get_model(model_key).get("benchmarks", {}).get("guidellm", {})
    if model_defaults:
        benchmark_cfg = _apply_defaults(benchmark_cfg, model_defaults)
    return benchmark_cfg


def get_engine() -> str:
    return config.project.get_config("rhaiis.engine", "vllm")


def get_serving_image(accelerator: str, engine: str | None = None) -> str:
    engine = engine or get_engine()
    try:
        return config.project.get_config(f"rhaiis.engines.{engine}.images.{accelerator}")
    except Exception:
        return config.project.get_config(f"rhaiis.images.{accelerator}")


def get_engine_args(engine: str | None = None) -> dict:
    engine = engine or get_engine()
    return dict(config.project.get_config(f"rhaiis.engines.{engine}.args", {}))


def get_engine_port(engine: str | None = None) -> int:
    engine = engine or get_engine()
    return int(config.project.get_config(f"rhaiis.engines.{engine}.port", 8080))


def get_trtllm_config() -> dict:
    return dict(config.project.get_config("rhaiis.engines.trtllm.trtllm_config", {}))


def get_model(model_key: str) -> dict:
    return dict(config.project.get_config(f"models.{model_key}"))


def get_workload(workload_key: str) -> dict:
    return dict(config.project.get_config(f"workloads.{workload_key}"))


def get_benchmark_workload_keys() -> list[str]:
    benchmark_keys = config.project.get_config("runtime.benchmark_key", [])
    if isinstance(benchmark_keys, str):
        benchmark_keys = [benchmark_keys]
    if not isinstance(benchmark_keys, list):
        raise ValueError("runtime.benchmark_key must be a string or list of strings")
    if not benchmark_keys:
        return []

    benchmarks = config.project.get_config("workloads.benchmarks", {})
    workload_keys = []
    for benchmark_key in benchmark_keys:
        if not isinstance(benchmark_key, str):
            raise ValueError("runtime.benchmark_key must contain only strings")
        benchmark = benchmarks.get(benchmark_key)
        if benchmark is None:
            raise ValueError(f"Unknown runtime.benchmark_key: {benchmark_key}")
        workload_keys.append(benchmark["workload_key"])
    return workload_keys


def get_test_workload_keys() -> list[str]:
    workload_keys = get_benchmark_workload_keys()
    if workload_keys:
        return workload_keys
    workload_keys = config.project.get_config("tests.rhaiis.workload_keys", [])
    if not workload_keys:
        workload_keys = get_test_workload_key()
    return [workload_keys] if isinstance(workload_keys, str) else list(workload_keys)


def get_vaults() -> list[str]:
    vaults = config.project.get_config("vaults")
    agent_analysis_enabled = config.project.get_config("rhaiis.agent_analysis.enabled", False)
    agent_vault = "psap-forge-rhaiis-agent-analysis"
    if agent_analysis_enabled and agent_vault not in vaults:
        return [*vaults, agent_vault]
    return vaults


def get_test_model_key() -> str:
    return config.project.get_config("tests.rhaiis.model_key")


def get_test_workload_key() -> str:
    return config.project.get_config("tests.rhaiis.workload_key")


def get_profiler_config() -> dict:
    return dict(config.project.get_config("rhaiis.profiler", {}) or {})


_COMMON_ARG_TRANSLATIONS: dict[str, dict[str, str]] = {
    "sglang": {
        "tensor-parallel-size": "tp-size",
        "data-parallel-size": "dp-size",
    },
    "trtllm": {
        "tensor-parallel-size": "tp_size",
        "data-parallel-size": "dp_size",
    },
}


def _translate_args(args: dict, engine: str) -> dict:
    """Translate vLLM-style args to another engine's arg naming.

    Only shared args (TP, DP) are translated; vLLM-specific args are dropped.
    """
    mapping = _COMMON_ARG_TRANSLATIONS.get(engine, {})
    translated = {}
    for key, val in args.items():
        if key in mapping:
            translated[mapping[key]] = val
        # Drop vLLM-only args that have no equivalent
    return translated


def _resolve_boolean_flag_conflicts(args: dict) -> dict:
    """If both "no-<flag>" and "<flag>" are set, drop the earlier one.

    A config override can add one without clearing the other's default.
    Keeping only the later-set key matches argparse's last-flag-wins
    behavior for these paired CLI flags.
    """
    keys_in_order = list(args.keys())
    losers = set()
    for key in keys_in_order:
        if not key.startswith("no-"):
            continue
        positive_key = key[len("no-") :]
        if positive_key not in args:
            continue
        earlier_key = (
            key if keys_in_order.index(key) < keys_in_order.index(positive_key) else positive_key
        )
        losers.add(earlier_key)
    return {key: value for key, value in args.items() if key not in losers}


def merge_engine_args(
    overrides: dict,
    model: dict,
    workload: dict,
    engine: str | None = None,
) -> dict:
    engine = engine or get_engine()
    engine_key = f"{engine}_args"

    # Use engine-specific block if present, otherwise fall back to vllm_args
    # and auto-translate common args when the engine isn't vLLM
    model_args = model.get(engine_key) if engine != "vllm" else None
    if model_args is None:
        base = dict(model.get("vllm_args", {}))
        if engine != "vllm":
            base = _translate_args(base, engine)
    else:
        base = dict(model_args)

    wl_args = workload.get(engine_key) if engine != "vllm" else None
    if wl_args is None:
        wl = dict(workload.get("vllm_args", {}))
        if engine != "vllm":
            wl = _translate_args(wl, engine)
    else:
        wl = dict(wl_args)

    base.update(wl)
    base.update(overrides)
    return _resolve_boolean_flag_conflicts(base)


def merge_env_vars(accelerator: str, model: dict) -> dict:
    base = dict(config.project.get_config("rhaiis.env_vars") or {})
    base.update(model.get("env_vars", {}))
    accel_vars = config.project.get_config(f"rhaiis.accelerator_env_vars.{accelerator}") or {}
    base.update(accel_vars)
    return base


def build_guidellm_args(
    *,
    benchmark_cfg: dict,
    model_id: str,
    data: str | None,
    rates: list[int] | None,
    max_seconds: int | None,
    rampup: int | None = None,
    warmup: int | None = None,
) -> list[str]:
    args = dict(benchmark_cfg.get("args", {}))
    args["model"] = model_id
    if data is not None:
        args["data"] = data
    if rates is not None:
        args["rate"] = rates
    if max_seconds is not None:
        args["max_seconds"] = max_seconds
    if rampup is not None:
        args["rampup"] = rampup
    if warmup is not None:
        args["warmup"] = warmup
    return shared_build_guidellm_args({"args": args})


def split_image_tag(full_image: str) -> tuple[str, str]:
    if ":" in full_image:
        parts = full_image.rsplit(":", 1)
        return parts[0], parts[1]
    return full_image, "latest"


def derive_deployment_name(hf_model_id: str) -> str:
    parts = hf_model_id.split("/")
    return (parts[1] if len(parts) > 1 else hf_model_id).lower().replace(".", "-")
