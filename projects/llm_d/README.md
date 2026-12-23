# llm_d

`llm_d` is the Forge project for validating downstream llm-d on RHOAI.

The current implementation is intentionally narrow:

- target only downstream `LLMInferenceService`
- keep the public interface compatible with current Fournos phase execution
- use checked-in config chunks and manifests instead of a large mutable config surface

Configuration layout:

- project config chunk: [`orchestration/config.d/project.yaml`](./orchestration/config.d/project.yaml)
- config chunks: [`orchestration/config.d`](./orchestration/config.d)
- presets: [`orchestration/presets.d`](./orchestration/presets.d)
- manifests: [`orchestration/manifests`](./orchestration/manifests)

Main entrypoints:

- CI phase wrapper: [`orchestration/ci.py`](./orchestration/ci.py)
- CLI wrapper: [`orchestration/cli.py`](./orchestration/cli.py)
- Shared runtime/config loader: [`orchestration/runtime_config.py`](./orchestration/runtime_config.py)
- Prepare flow: [`orchestration/prepare_sequence.py`](./orchestration/prepare_sequence.py)
- Test flow: [`orchestration/test_phase.py`](./orchestration/test_phase.py)
- Cleanup flow: [`orchestration/cleanup_phase.py`](./orchestration/cleanup_phase.py)

Profile model:

- deployment profiles are defined in
  [`orchestration/config.d/deployments.yaml`](./orchestration/config.d/deployments.yaml)
  and reference scheduler/router manifest fragments under
  [`orchestration/manifests/deployments`](./orchestration/manifests/deployments)
- benchmark profiles are represented as named entries under
  [`orchestration/config.d/workloads.yaml`](./orchestration/config.d/workloads.yaml)

Current deployment presets:

- `deployment-approximate-prefix-cache`
- `deployment-precise-prefix-cache`
- `deployment-distributed-default`
- `deployment-kv-offload-cpu-64g`
- `deployment-kv-offload-cpu-256g`
- `deployment-kv-offload-cpu-512g`

Existing smoke presets extend those deployment presets and keep the model and smoke request
selection.

Model and deployment selection:

- local default behavior comes from `project.args: [smoke]`
- select a deployment preset on the `/test` line when you want preset defaults
- select one or more literal Hugging Face model names with `/var runtime.model_name: ...`
- select one or more deployment profiles with `/var runtime.deployment_profile: ...`
- select a benchmark workload with `/var runtime.benchmark_key: ...`
- pin the serving/prefill pods to specific nodes with
  `/var deployments.defaults.node_selector: {kubernetes.io/hostname: <node>}` — also selects a
  GPU model on mixed clusters (e.g. `nvidia.com/gpu.product`); the scheduler/EPP pod placement
  is controlled separately by `platform.inference_service.scheduler.node_selector`

Example:

```text
/test fournos llm_d deployment-precise-prefix-cache
/cluster athena-fire
/var runtime.model_name: meta-llama/Llama-3.1-8B-Instruct
/var runtime.benchmark_key: heavy-heterogeneous
```

Matrix example:

```text
/test fournos llm_d smoke
/cluster athena-fire
/var runtime.model_name: [openai/gpt-oss-120b, Qwen/Qwen3-0.6B]
/var runtime.deployment_profile: [distributed-default, precise-prefix-cache]
/var runtime.benchmark_key: multi-turn
```

Benchmark adaptation notes:

- deployment profiles resolve from lightweight config plus manifest fragments
- benchmark workloads are adapted to the existing GuideLLM execution model
- rate-dependent benchmarks (args containing `{rate}` / `{N*rate}` / `{rate*N}`) expand into one GuideLLM run per rate
- plain multi-rate benchmarks (no `{rate}` expressions) stay a single GuideLLM invocation
- expressions such as `{2*rate}` and `{10*rate}` are resolved in those expanded runs

## KV-cache CPU (DRAM) offloading

The `kv-offload-cpu-{64g,256g,512g}` deployment profiles benchmark vLLM's
`OffloadingConnector` (`TieringOffloadingSpec`): a CPU DRAM tier of 64/256/512 GiB
(`kv_connector_extra_config.cpu_bytes_to_use`) in front of the GPU KV cache, sized after
the BenchFlow offloading deployment profiles.

Each profile is an intelligent-routing deployment (llm-d scheduler) that:

- mounts an `emptyDir` (`medium: Memory`) at `/dev/shm`, sized above the CPU tier with
  headroom (200/300/600 Gi) — vLLM allocates the tier as a shared mmap under `/dev/shm`
- sets a matching memory request on the serving container (220/320/620 Gi) so the
  scheduler reserves the tier's RAM; there is deliberately **no memory limit** — the
  tmpfs tier would OOM-kill vLLM once it fills
- passes `--kv-cache-metrics` and
  `--kv-transfer-config={"kv_connector":"OffloadingConnector","kv_role":"kv_both",...}`
  via `VLLM_ADDITIONAL_ARGS` (rendered from the profile's `vllm_extra.kv_transfer_config`)
- defaults `deployments.defaults.serving_image` to `vllm/vllm-openai:v0.27.0` via the
  `deployment-kv-offload-cpu-*` presets — the connector ships in vLLM >= v0.25; job
  `configOverrides` on `deployments.defaults.serving_image` win over the preset value
  (overrides are applied after presets), and a profile-level `serving_image` entry wins
  over both. Selecting a profile directly (without its preset) sets no image at all.
- keeps prefix caching enabled (the `deployments.defaults` default) — required for the
  connector to serve offloaded blocks
- takes GPU topology from the model preset (`runtime.model_topology` via
  `topology_from_model`), so the same profile serves every model

Example:

```text
/test fournos llm_d nemotron3super-120b-fp8 deployment-kv-offload-cpu-256g
/cluster athena-fire
/var runtime.benchmark_key: concurrent-8k-1k
```

The tier sizes can also be combined per job through `configOverrides` instead of the
presets. Without the model preset the default model cache (15 Gi) cannot hold the
Nemotron weights, so the standalone example sets the capacity explicitly — and without
the deployment preset it also picks the serving image itself:

```yaml
configOverrides:
  runtime.model_name: nvidia/NVIDIA-Nemotron-3-Super-120B-A12B-FP8
  runtime.model_topology:
    replicas: 1
    tensor_parallelism: 2
  model_cache.pvc.size: 200Gi
  runtime.deployment_profile: kv-offload-cpu-256g
  deployments.defaults.serving_image: vllm/vllm-openai:v0.27.0
  runtime.benchmark_key: concurrent-8k-1k
```

Notes:

- The `/dev/shm` `emptyDir` counts against **node** RAM: check the GPU node's available
  memory before selecting a tier (512 Gi tier needs ~600 Gi free plus the model weights).
- The offloading connector is vLLM-specific; other engines ignore it.
- A model preset setting `runtime.model_topology` is required — the profiles use
  `topology_from_model` (e.g. `nemotron3super-120b-fp8` in
  [`orchestration/presets.d/models.yaml`](./orchestration/presets.d/models.yaml)).
- The P/D deployment path has its own independent `/dev/shm` knob:
  `deployments.pd.shmem.size`.

## Simulator runs (no GPUs)

Any deployment profile carrying `simulator: true` deploys the
[llm-d-inference-sim](https://github.com/llm-d/llm-d-inference-sim) instead of a real
vLLM model: the test phase skips the llm_d manifest rendering entirely and calls the
shared kserve `deploy_sim_llmisvc` toolbox, which owns the sim `LLMInferenceService`
(behind the llm-d router/scheduler, like every other deployment). The rest of the
pipeline — gateway, smoke request, GuideLLM benchmark, metrics, postprocess — is
unchanged, so the full harness can be exercised on clusters without GPUs and without
model-cache preparation.

Entry points:

- the `sim` template flavor in
  [`orchestration/config.d/deployments.yaml`](./orchestration/config.d/deployments.yaml)
  is the common no-frills case, with the replica count in the profile name following the
  usual `xN` convention: `/var runtime.deployment_profile: sim-x2`. The `xN` suffix is
  mandatory — a suffix-less `sim` profile fails at name resolution.
- the `smoke-sim` preset wraps `sim-x2` with the smoke model, no GPU readiness, and no
  model cache: `/test fournos llm_d smoke-sim`

Simulator parameters (image, resource name, simulated latencies, `max_num_seqs`,
`max_model_len`, …) live in the `deployments.sim` block of the same file. The simulator
advertises `runtime.model_name` as its model name unless `deployments.sim.model_name`
overrides it, so smoke requests and GuideLLM need no special-casing. GuideLLM still
downloads that model's tokenizer from Hugging Face.

Runs against the simulator are flagged `simulated: true` in the KPI labels so dashboards
and regression analysis can filter them out of real-model series. Tracing, the vLLM
profiler, and `runtime.kserve.reuse_existing` are not supported on simulator deployments
and fail fast when enabled.

### RHOAI simulator nightly

Use a clusterless FournosJob with the `nightly` pipeline and the `nightly-status`
preset:

```yaml
apiVersion: fournos.dev/v1
kind: FournosJob
metadata:
  generateName: llm-d-rhoai-simulator-nightly-
spec:
  pipeline: nightly
  clusterless: true
  ttl: 12h
  executionEngine:
    forge:
      project: llm_d
      args: [nightly-status]
```

The receiver uses the RHOAI catalog pull vault to resolve `rhoai-3.7-nightly`
to an immutable digest. It uses the image's version label when available in
the expected format, or builds a version label from the image creation time
in UTC. When the digest changes, the nightly job starts `smoke-sim` on
`kpouget-llmd` with the pinned catalog image.

Both MLflow experiments are in `forge-sandbox`. The child test records
`rhoai_catalog_digest` in `nightly-rhoai-simulator`, and the parent records the
check and outcome in `nightly-status`.

To troubleshoot image resolution separately from the nightly pipeline, run the
RHOAI toolbox in a Forge environment with the catalog vault mounted. Pass only
the path to the mounted file. Forge records toolbox arguments in its artifacts.

```bash
./bin/run_toolbox rhoai resolve-catalog-image \
  --repository rhoai/rhoai-fbc-fragment \
  --tag rhoai-3.7-nightly \
  --product-version-prefix RHOAI-3.7.0-nightly \
  --pull-secret-path "${PSAP_RHOAI_RC_SECRET_PATH:?Mount the catalog vault}/rhoai_rc.secret"
```

The task logs the file path, parsing method, original Quay request URLs and HTTP
statuses. A successful run reports the pinned catalog image and product version.
It does not submit a child job or write to MLflow.

## Burn-in Phase

Before performance benchmarks, a **burn-in phase** runs to prime the KV cache and CUDA kernels.
This ensures stable, representative benchmark results by warming up the inference engine.

Configuration is in [`orchestration/config.d/burnin.yaml`](./orchestration/config.d/burnin.yaml):

| Setting | Default | Description |
|---------|---------|-------------|
| `burnin.enabled` | `true` | Enable/disable burn-in phase |
| `burnin.rate` | `200` | Concurrent streams during burn-in |
| `burnin.max_seconds` | `60` | Duration of burn-in in seconds |

The smoke presets use `psap-inference/smoke` from BenchConf. That workload skips burn-in.
Other workloads use their BenchConf or inline GuideLLM data for burn-in.

To disable burn-in for a specific run:
```text
/var burnin.enabled: false
```
