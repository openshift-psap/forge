from __future__ import annotations

import copy
import logging
import math
import pathlib
import signal
from datetime import datetime

from projects.core.library import config, env, run

logger = logging.getLogger(__name__)

CONFIG_DIR = pathlib.Path(__file__).resolve().parent
MEMORY_GIB_PER_CPU_CORE = 4

# Args shared between GPU and CPU vLLM builds; CLI overrides land under engines.<engine>.args.
_CPU_SHARED_ENGINE_ARG_KEYS = frozenset(
    {
        "tensor-parallel-size",
        "data-parallel-size",
    }
)


_MEMORY_UNIT_GIB = {
    "Ki": 1 / (1024 * 1024),
    "Mi": 1 / 1024,
    "Gi": 1,
    "Ti": 1024,
    "k": 1 / (1000 * 1000),
    "M": 1 / 1000,
    "G": 1,
    "T": 1000,
}


def parse_memory_gib(value: str) -> int:
    """Parse a Kubernetes memory quantity into whole GiB (rounded up)."""
    quantity = str(value).strip()
    for unit in sorted(_MEMORY_UNIT_GIB, key=len, reverse=True):
        if quantity.endswith(unit):
            return math.ceil(float(quantity[: -len(unit)]) * _MEMORY_UNIT_GIB[unit])
    return math.ceil(int(quantity) / (1024**3))


def memory_request_for_cpu(cpu_request: str, floor: str | None = None) -> str:
    """Derive memory request from CPU request (4 GiB/core), never below a floor.

    The sweep must not shrink the memory the preset configured for the model:
    an 8-core cell of a preset sized for 16 cores would otherwise drop below
    the weights plus KV-cache footprint.
    """
    derived_gib = int(cpu_request) * MEMORY_GIB_PER_CPU_CORE
    if floor:
        derived_gib = max(derived_gib, parse_memory_gib(floor))
    return f"{derived_gib}Gi"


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


def get_cpu_flavor() -> str:
    return config.project.get_config("rhaiis.cpu_flavor", "vanilla")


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
    if accelerator == "cpu":
        flavor = get_cpu_flavor()
        if flavor == "vanilla":
            return config.project.get_config("rhaiis.images.cpu-vanilla")
        return config.project.get_config("rhaiis.images.cpu")
    engine_image_key = f"rhaiis.engines.{engine}.images.{accelerator}"
    try:
        return config.project.get_config(engine_image_key)
    except KeyError:
        logger.debug(
            "Engine-scoped image missing at %s; falling back to rhaiis.images.%s",
            engine_image_key,
            accelerator,
        )
        return config.project.get_config(f"rhaiis.images.{accelerator}")


def get_engine_args(engine: str | None = None) -> dict:
    engine = engine or get_engine()
    if get_accelerator() == "cpu":
        cpu_args = config.project.get_config("rhaiis.vllm_args_cpu", None)
        args = dict(cpu_args) if cpu_args else {}
        # CLI overrides (e.g. --tensor-parallel) land under engines.<engine>.args.
        engine_overrides = config.project.get_config(f"rhaiis.engines.{engine}.args", None)
        if engine_overrides:
            for key in _CPU_SHARED_ENGINE_ARG_KEYS:
                if key in engine_overrides:
                    args[key] = engine_overrides[key]
        return args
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


def get_mandatory_vaults() -> list[str]:
    """Vaults validated strictly: automation fails when they are missing."""
    vaults = list(config.project.get_config("vaults") or [])
    agent_analysis_enabled = config.project.get_config("rhaiis.agent_analysis.enabled", False)
    agent_vault = "psap-forge-rhaiis-agent-analysis"
    if agent_analysis_enabled and agent_vault not in vaults:
        vaults.append(agent_vault)
    return vaults


def get_optional_vaults() -> list[str]:
    """Vaults validated non-strictly: a job runs without them when they are absent.

    CPU preflight only needs psap-forge-hf when it has to create the
    storage-config Secret itself, so a pre-provisioned Secret does not require
    the vault.
    """
    return list(config.project.get_config("vaults_optional", []) or [])


def get_vaults() -> list[str]:
    """All vaults the job needs mounted, mandatory first then optional."""
    return [*get_mandatory_vaults(), *get_optional_vaults()]


def get_cpu_images() -> tuple[str, str]:
    """Return the (rhaiis, vanilla) CPU serving images configured for the project."""
    return (
        config.project.get_config("rhaiis.images.cpu"),
        config.project.get_config("rhaiis.images.cpu-vanilla"),
    )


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
    if accelerator == "cpu":
        for key in ("cpu", f"cpu-{get_cpu_flavor()}"):
            accel_vars = config.project.get_config(f"rhaiis.accelerator_env_vars.{key}") or {}
            base.update(accel_vars)
        return base
    accel_vars = config.project.get_config(f"rhaiis.accelerator_env_vars.{accelerator}") or {}
    base.update(accel_vars)
    return base


def apply_cpu_omp_threads(env_vars: dict, deploy_cfg: dict) -> dict:
    """Pin OMP_NUM_THREADS to the requested CPU count for CPU predictors.

    vLLM sizes its OpenMP pool for every core visible to the container; inside a
    pod with a smaller CPU allocation this causes severe CFS throttling. vLLM
    0.25 no longer recognizes VLLM_CPU_OMP_THREADS, so OMP_NUM_THREADS must be
    set explicitly. An explicit OMP_NUM_THREADS in the merged env wins.
    """
    if "OMP_NUM_THREADS" in env_vars:
        return env_vars
    try:
        threads = int(str(deploy_cfg.get("cpu_request", "4")).strip())
    except ValueError:
        return env_vars
    if threads > 0:
        env_vars["OMP_NUM_THREADS"] = str(threads)
    return env_vars


def _format_arg_value(value: object) -> str:
    if isinstance(value, list):
        return ",".join(str(v) for v in value)
    return str(value)


def build_guidellm_args(
    *,
    benchmark_cfg: dict,
    model_id: str,
    data: str,
    rates: list[int],
    max_seconds: int,
    rampup: int | None = None,
    warmup: int | None = None,
) -> list[str]:
    guidellm_args = []
    for key, value in benchmark_cfg.get("args", {}).items():
        if value is None:
            continue
        cli_key = key.replace("_", "-")
        guidellm_args.append(f"--{cli_key}={_format_arg_value(value)}")

    guidellm_args.append(f"--model={model_id}")
    guidellm_args.append(f"--data={data}")
    guidellm_args.append(f"--rate={_format_arg_value(rates)}")
    guidellm_args.append(f"--max-seconds={max_seconds}")
    if rampup is not None:
        guidellm_args.append(f"--rampup={rampup}")
    if warmup is not None:
        guidellm_args.append(f"--warmup={warmup}")
    return guidellm_args


def split_image_tag(full_image: str) -> tuple[str, str]:
    if ":" in full_image:
        parts = full_image.rsplit(":", 1)
        return parts[0], parts[1]
    return full_image, "latest"


def derive_deployment_name(hf_model_id: str) -> str:
    parts = hf_model_id.split("/")
    return (parts[1] if len(parts) > 1 else hf_model_id).lower().replace(".", "-")
