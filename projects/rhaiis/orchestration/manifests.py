from __future__ import annotations

import logging
import shlex
from typing import Any

logger = logging.getLogger(__name__)


def build_servingruntime(
    *,
    deployment_name: str,
    namespace: str,
    model_id: str,
    serving_image: str,
    engine: str,
    engine_args: dict,
    engine_port: int,
    storage_source: str,
    gpu_count: int,
    image_pull_secrets: list[str] | None = None,
    env_vars: dict | None = None,
    trtllm_config: dict | None = None,
    router_config: dict | None = None,
) -> dict[str, Any]:
    """Build a KServe ServingRuntime manifest dict."""
    env_vars_list = [{"name": k, "value": str(v)} for k, v in (env_vars or {}).items()]

    manifest: dict[str, Any] = {
        "apiVersion": "serving.kserve.io/v1alpha1",
        "kind": "ServingRuntime",
        "metadata": {
            "annotations": {
                "opendatahub.io/template-display-name": f"ServingRuntime for {engine} | RHAIIS",
            },
            "labels": {"opendatahub.io/dashboard": "true"},
            "name": deployment_name,
            "namespace": namespace,
        },
        "spec": {
            "builtInAdapter": {"modelLoadingTimeoutMillis": 300000},
            "multiModel": False,
            "supportedModelFormats": [
                {"autoSelect": True, "name": _model_format_name(engine)},
            ],
        },
    }

    if image_pull_secrets:
        manifest["spec"]["imagePullSecrets"] = [{"name": s} for s in image_pull_secrets]

    if engine == "trtllm":
        container = _build_trtllm_container(
            model_id=model_id,
            serving_image=serving_image,
            engine_args=engine_args,
            engine_port=engine_port,
            env_vars_list=env_vars_list,
            trtllm_config=trtllm_config,
        )
        manifest["spec"]["volumes"] = [
            {"name": "shared-memory", "emptyDir": {"medium": "Memory", "sizeLimit": "128Gi"}},
        ]
    else:
        container = _build_vllm_sglang_container(
            model_id=model_id,
            serving_image=serving_image,
            engine=engine,
            engine_args=engine_args,
            engine_port=engine_port,
            storage_source=storage_source,
            gpu_count=gpu_count,
            env_vars_list=env_vars_list,
        )
        if gpu_count > 1:
            manifest["spec"]["volumes"] = [
                {"name": "shared-memory", "emptyDir": {"medium": "Memory", "sizeLimit": "64Gi"}},
            ]

    if router_config and router_config.get("enabled"):
        container = _wrap_container_with_router(
            container,
            engine_port=engine_port,
            router_config=router_config,
            engine_args=engine_args,
        )

    manifest["spec"]["containers"] = [container]
    return manifest


def build_inferenceservice(
    *,
    deployment_name: str,
    namespace: str,
    engine: str,
    engine_port: int,
    accelerator: str,
    gpu_count: int,
    replicas: int,
    cpu_request: str,
    memory_request: str,
    storage_source: str,
    storage_pvc: str,
    model_id: str,
    service_account_name: str = "",
    supplemental_groups: list[int] | None = None,
    node_selector: dict[str, str] | None = None,
    labels: dict | None = None,
    profiler_ranges: str | None = None,
) -> dict[str, Any]:
    """Build a KServe InferenceService manifest dict."""
    annotations: dict[str, str] = {
        "serving.kserve.io/deploymentMode": "RawDeployment",
        "storage.kserve.io/readonly": "false",
        "serving.kserve.io/enable-prometheus-scraping": "true",
        "prometheus.io/scrape": "true",
        "prometheus.io/path": "/metrics",
        "prometheus.io/port": str(engine_port),
    }
    if profiler_ranges is not None:
        annotations["vllm.profiler/ranges"] = profiler_ranges

    metadata: dict[str, Any] = {
        "annotations": annotations,
        "name": deployment_name,
        "namespace": namespace,
    }

    if labels:
        meta_labels = dict(labels)
        # SGLang now supports Prometheus metrics via --enable-metrics flag (PR #196)
        # Only TRT-LLM needs to be excluded from OpenDataHub monitoring
        if engine == "trtllm":
            meta_labels["monitoring.opendatahub.io/scrape"] = "false"
        metadata["labels"] = meta_labels

    resources = _build_resources(
        accelerator=accelerator,
        gpu_count=gpu_count,
        cpu_request=cpu_request,
        memory_request=memory_request,
        engine=engine,
    )

    model_spec: dict[str, Any] = {
        "modelFormat": {"name": _model_format_name(engine)},
        "runtime": deployment_name,
        "resources": resources,
    }

    if storage_source == "hf" and storage_pvc:
        model_spec["storageUri"] = f"pvc://{storage_pvc}/"
    elif storage_source != "hf":
        model_spec["storageUri"] = f"{storage_source}://{model_id}"

    predictor: dict[str, Any] = {
        "minReplicas": replicas,
        "maxReplicas": replicas,
        "model": model_spec,
    }

    if engine == "trtllm":
        predictor["terminationGracePeriodSeconds"] = 120

    if service_account_name:
        predictor["serviceAccountName"] = service_account_name

    if supplemental_groups:
        predictor["securityContext"] = {"supplementalGroups": supplemental_groups}

    if node_selector:
        predictor["nodeSelector"] = dict(node_selector)

    return {
        "apiVersion": "serving.kserve.io/v1beta1",
        "kind": "InferenceService",
        "metadata": metadata,
        "spec": {"predictor": predictor},
    }


# ---------------------------------------------------------------------------
# Private helpers
# ---------------------------------------------------------------------------


def _model_format_name(engine: str) -> str:
    if engine == "sglang":
        return "sglang"
    if engine == "trtllm":
        return "trtllm"
    return "vLLM"


def _build_resources(
    *,
    accelerator: str,
    gpu_count: int,
    cpu_request: str,
    memory_request: str,
    engine: str,
) -> dict[str, Any]:
    resources: dict[str, Any] = {}
    gpu_key = "nvidia.com/gpu" if accelerator == "nvidia" else "amd.com/gpu"

    if accelerator in ("nvidia", "amd"):
        limits: dict[str, str] = {gpu_key: str(gpu_count)}
        requests: dict[str, str] = {gpu_key: str(gpu_count)}

        if accelerator == "nvidia" and engine == "trtllm":
            limits["memory"] = memory_request
            limits["ephemeral-storage"] = "50Gi"
            requests["cpu"] = cpu_request
            requests["memory"] = memory_request
            requests["ephemeral-storage"] = "50Gi"

        resources["limits"] = limits
        resources["requests"] = requests

    if not (accelerator == "nvidia" and engine == "trtllm"):
        resources.setdefault("requests", {})
        resources["requests"]["cpu"] = cpu_request
        resources["requests"]["memory"] = memory_request

    return resources


def _build_vllm_sglang_container(
    *,
    model_id: str,
    serving_image: str,
    engine: str,
    engine_args: dict,
    engine_port: int,
    storage_source: str,
    gpu_count: int,
    env_vars_list: list[dict],
) -> dict[str, Any]:
    if engine == "sglang":
        command = ["sglang", "serve"]
        if storage_source == "hf":
            args = [f"--model-path={model_id}", f"--port={engine_port}", "--host=0.0.0.0"]
        else:
            args = ["--model-path=/mnt/models", f"--port={engine_port}", "--host=0.0.0.0"]
    else:
        command = ["python3", "-m", "vllm.entrypoints.cli.main", "serve"]
        if storage_source == "hf":
            args = [f"--model={model_id}", f"--port={engine_port}"]
        else:
            args = ["--model=/mnt/models", f"--served-model-name={model_id}", f"--port={engine_port}"]

    for key, val in (engine_args or {}).items():
        if isinstance(val, bool):
            if val:
                args.append(f"--{key}")
        else:
            args.append(f"--{key}={val}")

    env: list[dict[str, Any]] = [
        {"name": "USER", "value": engine},
        {"name": "XDG_CACHE_HOME", "value": "/tmp/.cache"},
        {"name": "XDG_CONFIG_HOME", "value": "/tmp/.config"},
    ]

    if gpu_count > 1:
        env.append({"name": "NCCL_DEBUG", "value": "WARN"})

    if storage_source == "hf":
        env.extend(
            [
                {"name": "HF_HUB_OFFLINE", "value": "0"},
                {"name": "HOME", "value": "/mnt/models"},
                {"name": "HF_HOME", "value": "/mnt/models"},
            ]
        )
        if engine != "sglang":
            env.append({"name": "VLLM_CACHE_DIR", "value": "/mnt/models/.cache/vllm"})
        env.extend(
            [
                {"name": "HF_DATASETS_CACHE", "value": "/mnt/models/.cache/huggingface/datasets"},
                {
                    "name": "HF_TOKEN",
                    "valueFrom": {
                        "secretKeyRef": {"name": "storage-config", "key": "HF_TOKEN"},
                    },
                },
            ]
        )
    else:
        env.append({"name": "HOME", "value": "/tmp"})

    env.extend(env_vars_list)

    container: dict[str, Any] = {
        "name": "kserve-container",
        "image": serving_image,
        "command": command,
        "args": args,
        "env": env,
        "ports": [{"containerPort": engine_port, "protocol": "TCP"}],
    }

    if gpu_count > 1:
        container["volumeMounts"] = [{"name": "shared-memory", "mountPath": "/dev/shm"}]

    return container


def _router_install_command(router_config: dict) -> str:
    configured = str(router_config.get("install_command") or "").strip()
    if configured:
        return configured
    return (
        'ROUTER_BIN=""; '
        "if command -v vllm-router >/dev/null 2>&1; then "
        'ROUTER_BIN="$(command -v vllm-router)"; '
        "fi; "
        'if [ -z "$ROUTER_BIN" ] && command -v uv >/dev/null 2>&1; then '
        'uv pip install --system "vllm-router>=0.1.17" 2>/dev/null || true; '
        "fi; "
        'if [ -z "$ROUTER_BIN" ] && command -v vllm-router >/dev/null 2>&1; then '
        'ROUTER_BIN="$(command -v vllm-router)"; '
        "fi; "
        'if [ -z "$ROUTER_BIN" ] && [ -x "$HOME/.local/bin/vllm-router" ]; then '
        'ROUTER_BIN="$HOME/.local/bin/vllm-router"; '
        "fi; "
        'if [ -z "$ROUTER_BIN" ]; then '
        "python3 -m venv /tmp/vllm-router-venv 2>/dev/null || true; "
        '/tmp/vllm-router-venv/bin/pip install --no-cache-dir "vllm-router>=0.1.17" 2>/dev/null || true; '
        "if [ -x /tmp/vllm-router-venv/bin/vllm-router ]; then "
        "ROUTER_BIN=/tmp/vllm-router-venv/bin/vllm-router; "
        "fi; "
        "fi; "
        'if [ -z "$ROUTER_BIN" ]; then '
        'echo "vllm-router installation failed" >&2; exit 1; '
        "fi; "
        'echo "Using vllm-router at $ROUTER_BIN" >&2'
    )


def _wrap_container_with_router(
    container: dict[str, Any],
    *,
    engine_port: int,
    router_config: dict,
    engine_args: dict,
) -> dict[str, Any]:
    """Run vLLM and vllm-router in one container.

    vLLM owns the per-DP-rank ports (engine_port, engine_port+1, ...) and the
    router owns the client-facing port. The router starts only after every
    engine rank reports healthy, so the container readiness probe on the
    router port also implies the engine is ready.
    """
    if str(router_config.get("worker_mode", "vllm")) == "split":
        return _wrap_container_with_split_router(
            container,
            engine_port=engine_port,
            router_config=router_config,
            engine_args=engine_args,
        )

    router_port = int(router_config.get("port", 8000))
    policy = str(router_config.get("policy", "sticky_least_loaded"))
    startup_timeout = int(router_config.get("startup_timeout_seconds", 1800))
    request_timeout = int(router_config.get("request_timeout_seconds", 14400))
    worker_urls = [str(url) for url in (router_config.get("worker_urls") or [])]
    if not worker_urls:
        data_parallel_size = int(
            engine_args.get("data-parallel-size")
            or engine_args.get("dp-size")
            or engine_args.get("dp_size")
            or 1
        )
        worker_urls = [
            f"http://localhost:{engine_port + rank}"
            for rank in range(max(data_parallel_size, 1))
        ]

    vllm_cmd = " ".join(
        shlex.quote(str(part))
        for part in [*(container.get("command") or []), *(container.get("args") or [])]
    )

    install_command = _router_install_command(router_config)

    router_args = [
        "vllm-router",
        "--host",
        "0.0.0.0",
        "--port",
        str(router_port),
        "--policy",
        policy,
        "--worker-urls",
        *worker_urls,
        "--request-timeout-secs",
        str(request_timeout),
        "--worker-startup-timeout-secs",
        str(startup_timeout),
    ]
    if router_config.get("disable_retries", True):
        router_args.append("--disable-retries")

    router_cmd = " ".join(shlex.quote(str(part)) for part in router_args)
    wait_urls = " ".join(shlex.quote(url) for url in worker_urls)

    script = f"""set -euo pipefail
{install_command}
echo "vLLM command: {vllm_cmd}" >&2
{vllm_cmd} >/tmp/vllm-server.log 2>&1 &
VLLM_PID=$!
ROUTER_PID=""
cleanup() {{
  kill "$VLLM_PID" 2>/dev/null || true
  if [ -n "$ROUTER_PID" ]; then kill "$ROUTER_PID" 2>/dev/null || true; fi
}}
trap cleanup EXIT TERM INT
for url in {wait_urls}; do
  ready=0
  for _ in $(seq 1 {startup_timeout}); do
    if curl -sf "$url/health" >/dev/null 2>&1; then ready=1; break; fi
    if ! kill -0 "$VLLM_PID" 2>/dev/null; then
      echo "vLLM exited before $url became ready" >&2
      tail -n 2000 /tmp/vllm-server.log >&2 || true
      exit 1
    fi
    sleep 1
  done
  if [ "$ready" -ne 1 ]; then
    echo "vLLM did not become ready at $url" >&2
    tail -n 2000 /tmp/vllm-server.log >&2 || true
    exit 1
  fi
done
{router_cmd} >/tmp/vllm-router.log 2>&1 &
ROUTER_PID=$!
while kill -0 "$VLLM_PID" 2>/dev/null && kill -0 "$ROUTER_PID" 2>/dev/null; do sleep 5; done
echo "vLLM or vllm-router exited" >&2
tail -n 200 /tmp/vllm-server.log /tmp/vllm-router.log >&2 || true
exit 1
"""

    wrapped = dict(container)
    wrapped["command"] = ["/bin/bash", "-c", script]
    wrapped.pop("args", None)
    wrapped["ports"] = [
        {"name": "http1", "containerPort": router_port, "protocol": "TCP"}
    ]
    wrapped["readinessProbe"] = {
        "tcpSocket": {"port": router_port},
        "initialDelaySeconds": 10,
        "periodSeconds": 10,
        "failureThreshold": max(1, startup_timeout // 10),
    }
    return wrapped


def _wrap_container_with_split_router(
    container: dict[str, Any],
    *,
    engine_port: int,
    router_config: dict,
    engine_args: dict,
) -> dict[str, Any]:
    """Run one independent vLLM server per DP rank, plus vllm-router.

    The vLLM DP supervisor in the current image maps global CUDA ordinals
    inside a process whose visibility is already sliced to one TP group,
    which fails with ``CUDA error: invalid device ordinal``. Starting
    independent TP groups with explicit CUDA_VISIBLE_DEVICES keeps the same
    data-parallel shape without relying on that path.
    """
    router_port = int(router_config.get("port", 8000))
    policy = str(router_config.get("policy", "sticky_least_loaded"))
    startup_timeout = int(router_config.get("startup_timeout_seconds", 1800))
    request_timeout = int(router_config.get("request_timeout_seconds", 14400))
    data_parallel_size = int(
        engine_args.get("data-parallel-size")
        or engine_args.get("dp-size")
        or engine_args.get("dp_size")
        or 1
    )
    tensor_parallel_size = int(
        engine_args.get("tensor-parallel-size")
        or engine_args.get("tp-size")
        or engine_args.get("tp_size")
        or 1
    )
    worker_urls = [str(url) for url in (router_config.get("worker_urls") or [])]
    if not worker_urls:
        worker_urls = [
            f"http://localhost:{engine_port + rank}"
            for rank in range(max(data_parallel_size, 1))
        ]

    base_command = list(container.get("command") or [])
    base_args = [
        str(arg)
        for arg in (container.get("args") or [])
        if not str(arg).startswith(
            (
                "--data-parallel-size=",
                "--data-parallel-size-local=",
                "--data-parallel-multi-port-external-lb",
                "--port=",
            )
        )
    ]

    start_lines: list[str] = []
    for rank in range(max(data_parallel_size, 1)):
        devices = ",".join(
            str(device)
            for device in range(
                rank * tensor_parallel_size, (rank + 1) * tensor_parallel_size
            )
        )
        port = engine_port + rank
        command = [
            "env",
            f"CUDA_VISIBLE_DEVICES={devices}",
            *base_command,
            *base_args,
            f"--port={port}",
        ]
        command_str = " ".join(shlex.quote(str(part)) for part in command)
        start_lines.extend(
            [
                f'echo "vLLM command [rank {rank}]: {command_str}" >&2',
                f"{command_str} >/tmp/vllm-server-{rank}.log 2>&1 &",
                "PIDS+=($!)",
            ]
        )

    install_command = _router_install_command(router_config)

    router_args = [
        "--host",
        "0.0.0.0",
        "--port",
        str(router_port),
        "--policy",
        policy,
        "--worker-urls",
        *worker_urls,
        "--request-timeout-secs",
        str(request_timeout),
        "--worker-startup-timeout-secs",
        str(startup_timeout),
    ]
    if router_config.get("disable_retries", True):
        router_args.append("--disable-retries")
    router_cmd = '"$ROUTER_BIN" ' + " ".join(
        shlex.quote(str(part)) for part in router_args
    )
    wait_urls = " ".join(shlex.quote(url) for url in worker_urls)
    start_script = "\n".join(start_lines)

    script = f"""set -euo pipefail
{install_command}
PIDS=()
{start_script}
cleanup() {{
  for p in "${{PIDS[@]:-}}"; do
    if [ -n "$p" ]; then kill "$p" 2>/dev/null || true; fi
  done
  if [ -n "${{ROUTER_PID:-}}" ]; then kill "$ROUTER_PID" 2>/dev/null || true; fi
}}
trap cleanup EXIT TERM INT
for url in {wait_urls}; do
  ready=0
  for _ in $(seq 1 {startup_timeout}); do
    if curl -sf "$url/health" >/dev/null 2>&1; then ready=1; break; fi
    alive=0
    for p in "${{PIDS[@]:-}}"; do
      if [ -n "$p" ] && kill -0 "$p" 2>/dev/null; then alive=1; fi
    done
    if [ "$alive" -eq 0 ]; then
      echo "all vLLM processes exited before $url became ready" >&2
      tail -n 2000 /tmp/vllm-server-*.log >&2 || true
      exit 1
    fi
    sleep 1
  done
  if [ "$ready" -ne 1 ]; then
    echo "vLLM did not become ready at $url" >&2
    tail -n 2000 /tmp/vllm-server-*.log >&2 || true
    exit 1
  fi
done
{router_cmd} >/tmp/vllm-router.log 2>&1 &
ROUTER_PID=$!
while :; do
  alive=0
  for p in "${{PIDS[@]:-}}"; do
    if [ -n "$p" ] && kill -0 "$p" 2>/dev/null; then alive=1; fi
  done
  if [ "$alive" -eq 0 ] || ! kill -0 "$ROUTER_PID" 2>/dev/null; then break; fi
  sleep 5
done
echo "vLLM or vllm-router exited" >&2
tail -n 2000 /tmp/vllm-server-*.log >&2 || true
tail -n 2000 /tmp/vllm-router.log >&2 || true
exit 1
"""

    wrapped = dict(container)
    wrapped["command"] = ["/bin/bash", "-c", script]
    wrapped.pop("args", None)
    wrapped["ports"] = [
        {"name": "http1", "containerPort": router_port, "protocol": "TCP"}
    ]
    wrapped["readinessProbe"] = {
        "tcpSocket": {"port": router_port},
        "initialDelaySeconds": 10,
        "periodSeconds": 10,
        "failureThreshold": max(1, startup_timeout // 10),
    }
    return wrapped


def _build_trtllm_launch_script(
    model_id: str,
    engine_port: int,
    engine_args: dict,
    trtllm_config: dict | None,
) -> str:
    safe_model = model_id.replace("/", "--")
    parts = [
        "set -ex",
        f'if [ ! -d "/mnt/models/hub/models--{safe_model}/snapshots" ]; then',
        f"  hf download {model_id}",
        "fi",
        'python3 -c "',
        "from flashinfer.norm import get_norm_module",
        "get_norm_module()",
        "print('FlashInfer norm kernel pre-compiled successfully')",
        '"',
    ]

    if trtllm_config:
        import yaml

        config_yaml = yaml.dump(trtllm_config, default_flow_style=False).rstrip()
        parts.extend(["cat > /tmp/trtllm-config.yml << EOF", config_yaml, "EOF"])

    cmd = [f"trtllm-serve {model_id} \\", "  --host 0.0.0.0 \\", f"  --port={engine_port}"]

    for key, val in (engine_args or {}).items():
        if key == "trtllm-config":
            continue
        if isinstance(val, bool):
            if val:
                cmd.append(f"  --{key}")
        else:
            cmd.append(f"  --{key}={val}")

    if trtllm_config:
        cmd.append("  --extra_llm_api_options=/tmp/trtllm-config.yml")

    # Add line continuations between cmd parts (except last)
    cmd_lines = []
    for i, line in enumerate(cmd):
        if i < len(cmd) - 1 and not line.endswith("\\"):
            cmd_lines.append(f"{line} \\")
        else:
            cmd_lines.append(line)

    parts.extend(cmd_lines)
    return "\n".join(parts) + "\n"


def _build_trtllm_container(
    *,
    model_id: str,
    serving_image: str,
    engine_args: dict,
    engine_port: int,
    env_vars_list: list[dict],
    trtllm_config: dict | None,
) -> dict[str, Any]:
    script = _build_trtllm_launch_script(model_id, engine_port, engine_args, trtllm_config)

    env: list[dict[str, Any]] = [
        {"name": "HF_HUB_OFFLINE", "value": "0"},
        {"name": "HF_HOME", "value": "/mnt/models"},
        {
            "name": "HF_TOKEN",
            "valueFrom": {"secretKeyRef": {"name": "storage-config", "key": "HF_TOKEN"}},
        },
        {"name": "TRTLLM_ENABLE_PDL", "value": "1"},
        {"name": "HOME", "value": "/tmp"},
        {"name": "XDG_CACHE_HOME", "value": "/tmp/.cache"},
        {"name": "FLASHINFER_WORKSPACE_BASE", "value": "/mnt/models"},
    ]
    env.extend(env_vars_list)

    return {
        "name": "kserve-container",
        "image": serving_image,
        "command": ["/bin/bash", "-c", script],
        "env": env,
        "securityContext": {"runAsUser": 0},
        "ports": [{"containerPort": engine_port, "protocol": "TCP"}],
        "volumeMounts": [{"name": "shared-memory", "mountPath": "/dev/shm"}],
    }
