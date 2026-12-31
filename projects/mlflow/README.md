# MLflow benchmark infrastructure

Run these commands from the Forge root with the Forge Python environment active
and `oc` logged into a dedicated OpenShift test cluster. RHOAI and standalone
modes need permissions to manage the MLflow operator and custom resource.
Upstream mode runs MLflow directly from its Git source archive and needs egress
to GitHub and Python package indexes instead.

Only one controller should manage the cluster's MLflow instance at a time.

## Forge CI

Run `prepare` once per platform installation or operator update. Repeat
`test` for each benchmark. Each test creates a fresh PostgreSQL database,
SeaweedFS bucket, Collector and MLflow instance. It replays traces, collects
diagnostics and removes the disposable stack even on failure. It refuses to take over
an existing test namespace. Use `pre-cleanup` to recover after an interrupted run.
Run `post-cleanup` only after the last test to remove the MLflow operator too.
Use the same platform mode and DSC name as prepare.

```sh
./bin/run_ci mlflow ci prepare
./bin/run_ci mlflow ci test
./bin/run_ci mlflow ci post-cleanup
```

The test phase generates the Caliper reports and KPIs locally, then imports the
previous KPI history from the Forge dashboard bucket, analyzes the current run,
and publishes the new CSV/KPI files there. The separate `export-artifacts`
command uploads the complete result tree to the Forge reporting MLflow, using
the `psap-forge-mlflow-export` vault. That reporting destination comes from the
vault credentials and is independent of the MLflow server being benchmarked.

```sh
./bin/run_ci mlflow ci export-artifacts --artifact-dir /path/to/mlflow-matrix-results
```

`run-matrix-forge-on-cluster.sh` runs this export after the matrix, even when a
cell fails, so its diagnostics and partial results are retained. Provision the
`psap-forge-mlflow-export`, `psap-forge-aws-s3-export` and
`psap-forge-notifications` vaults for MLflow upload, S3 history/dashboard and
export notifications.

## Nightly MLflow checks and workload presets

Run the `nightly` pipeline with `nightly-status-midstream` or
`nightly-status-upstream` in `executionEngine.forge.args`. The selected preset
chooses the source, status experiment, child workload preset and version
parameter. The midstream receiver checks only the ODH MLflow stable image
digest; the operator remains on its stable tag and does not trigger a run. The
upstream receiver compares GitHub `master` commit SHAs.

The `mlflow-benchmark` preset holds the shared replay settings. `midstream` and
`upstream` extend it with their deployment source and results experiment.
Workload presets extend one of those source presets:

| Workload | Midstream preset | Upstream preset | Agent counts |
| --- | --- | --- | --- |
| One agent | `one-agent-midstream` | `one-agent-upstream` | `[1]` |
| High load | `lot-agent-midstream` | `lot-agent-upstream` | `[128]` |
| Full scale sweep | `full-matrix-midstream` | `full-matrix-upstream` | `[1, 2, 4, 8, 16, 32, 64, 128, 256, 512, 1024, 2048]` |
| Nightly sweep | `nightly-matrix-midstream` | `nightly-matrix-upstream` | `[1, 2, 4, 8, 16]` |

Each workload uses one MLflow replica. Select the workload preset directly in
`project.args`; it inherits the source configuration. The nightly child uses
the corresponding `nightly-matrix-*` preset. It runs with the
`forge-cloud-cluster` pipeline, which creates and destroys its IBM Cloud
cluster through the shared `projects/ibmcloud_cluster` lifecycle, then runs
the MLflow project's normal prepare, preflight and benchmark phases. Preflight
checks worker capacity,
deploys a temporary MLflow stack, runs the existing trace write/read smoke test,
and cleans up before the benchmark. The MLflow export workspace is
`ashtarkb`. Set the required IBM Cloud values in the parent nightly job's
`nightly.forge.configOverrides` so they reach the child cluster job:

The project defaults already enable replay, select Exgentic and export to
`ashtarkb`. The nightly preset does not use synthetic data.

The scheduled status record and benchmark results use separate experiments for
each source. Use `nightly-status-midstream` for ODH (the current default) or
`nightly-status-upstream` for upstream MLflow. Their status experiments are
`nightly-status-midstream` and `nightly-status-upstream`; their benchmark
experiments are `forge-mlflow-trace-reply-midstream` and
`forge-mlflow-trace-reply-upstream`. All experiments are in the `ashtarkb`
workspace. The downstream result and status experiments have names and presets,
but their nightly receiver is left for the follow-up design.

The existing `nightly-status` preset remains an alias for midstream.

The midstream nightly resolves `quay.io/opendatahub/mlflow:odh-stable` to its
OCI SHA-256 manifest digest. It compares that digest with the latest recorded
midstream result and pins the child MLflow image to it. The operator stays on
`quay.io/opendatahub/mlflow-operator:odh-stable` and does not trigger nightlies.

When the upstream status preset runs, it checks the MLflow `master` head and
submits a direct-deployment benchmark when its commit has not been tested. The
receiver pins the child to the resolved 40-character SHA; the child uses the
`nightly-matrix-upstream` preset and records that SHA in its server metadata.
This path installs MLflow from the upstream source archive when the server pod
starts, without building or publishing a container image. It exports results
to `forge-mlflow-trace-reply-upstream`, independently of midstream results.

```yaml
nightly.forge.configOverrides:
  ibmcloud.base_domain: clusters.example.com
  ibmcloud.resource_group: forge-mlflow
  ibmcloud.ocp.sha: REPLACE_ME
```

The IBM Cloud API key is resolved from the `ibmcloud-ipi` vault. The default
region, zones, machine sizes, and OpenShift payload come from
`projects/ibmcloud_cluster/defaults.yaml` through the project's
`orchestration/config.d/ibmcloud.yaml` chunk; `ibmcloud.ocp.sha` pins the
payload by digest, otherwise the `{version}-{arch}` tag is used.

The default mode is RHOAI. Forge reads `orchestration/config.d/platform.yaml`
and imports the toolbox image defaults from `toolbox/apply_infra/images.yaml`
through `config.d/images.yaml`. Use the following keys in Forge
`variable_overrides.yaml` or job `configOverrides` for standalone mode.

```yaml
platform.mode: standalone
images.operator: quay.io/opendatahub/mlflow-operator:odh-stable
images.mlflow: quay.io/opendatahub/mlflow:odh-stable
```

For either mode, override `images.postgresql`, `images.seaweedfs` and
`images.aws_cli` independently. Direct toolbox runs take the corresponding
`--postgresql-image`, `--seaweedfs-image` and `--aws-cli-image` flags.
The apply command saves rendered non-secret manifests under `src/` in
the task artifacts. Each readiness check appears separately in the task log.

## RHOAI

```sh
./bin/run_toolbox mlflow install_platform --mode rhoai --dsc default-dsc
./bin/run_toolbox mlflow apply_infra
```

On a fresh OpenShift cluster, Forge uses the shared OLM installer for
`rhods-operator` in `redhat-ods-operator`, waits for the RHOAI APIs, ensures
`default-dsci`, and creates `default-dsc` with the MLflow operator managed.
The shared DSC template marks its other listed components as removed.
Platform setup finishes when the DSC and MLflow operator are ready.

The defaults are the `stable-3.x` channel and `redhat-operators` catalog.
Override them with `rhoai.channel` and `rhoai.source` or the toolbox flags
`--rhoai-channel` and `--rhoai-source`. The cluster needs OLM, access to the
catalog and RHOAI images, and permission to install operators.

For an existing DSC, Forge only enables the MLflow component if needed.
For a custom DSC name, set `platform.datasciencecluster_name` or `--dsc`.
RHOAI supplies the server image and manages the controller in
`redhat-ods-applications`. Cleanup leaves RHOAI, its initialization and DSC in place.

## Standalone operator on OpenShift

```sh
./bin/run_toolbox mlflow install_platform --mode standalone \
  --operator-image quay.io/opendatahub/mlflow-operator:odh-stable
./bin/run_toolbox mlflow apply_infra \
  --mlflow-image quay.io/opendatahub/mlflow:odh-stable
```

In standalone mode, `ci prepare` needs only `images.operator`. Each `ci test`
uses `images.mlflow` to deploy the server, so you can test different server
images without reinstalling the operator.

Standalone mode works on fresh clusters and on
dedicated test clusters with RHOAI installed. With an existing DataScienceCluster,
Forge sets only `spec.components.mlflowoperator.managementState` to `Removed`
and waits for the RHOAI MLflow Deployment and pods to disappear. For a custom
DSC name, set `platform.datasciencecluster_name` or pass `--dsc`.

RHOAI can still own the CRD schema after removal. Forge applies
`mlflows.mlflow.opendatahub.io` with `--force-conflicts` during this handoff.
Other resources use normal server-side apply. Test cleanup leaves the standalone
operator installed and the DSC component disabled, even after a failed run.

Each prepare
fetches `main` from `https://github.com/opendatahub-io/mlflow-operator.git`.
Forge renders `config/overlays/openshift` with the requested controller image
and reapplies the full overlay, including CRDs and RBAC, even when the
controller is already installed. The server image goes in `spec.image.image`
on the MLflow CR. Forge checks both Deployment images and rollouts.

Standalone prepare prefixes cluster roles and cluster role bindings with
`forge-` to avoid collisions with RHOAI's cluster-wide resources. The operator
service account and namespaced roles keep their upstream names. Smoke and
replay workspaces use the matching integration and edit roles for each mode.
After upgrading an existing standalone install, rerun standalone prepare
once before starting the matrix. This does not delete old unprefixed RBAC.

A ready controller pod can still be unable to watch MLflow resources.
Standalone prepare and test use Kubernetes SubjectAccessReviews to check
the controller service account's list and watch access to MLflows, HTTPRoutes
and the ClusterRoleBinding named `mlflow`. The runner needs permission to
create SubjectAccessReviews. The checks leave RBAC unchanged.

If the controller reports `forbidden`, inspect the ClusterRoleBinding
`forge-mlflow-operator-manager-rolebinding` and its referenced ClusterRole.
To restore the intended permissions, reapply the rendered overlay from
a successful standalone prepare using the Forge prefix with
`oc apply --server-side -f /path/to/src/operator.yaml`, or repeat standalone
prepare with the same operator image and revision. Check that the operator
reconciles the instance before retrying a failed run. If an interrupted
test left its namespace behind, use `ci pre-cleanup` after restoring access.

The install_platform artifacts include `src/operator-commit.txt` and the rendered
`src/operator.yaml`. To repeat a run, set `operator.repo_ref` to the recorded
SHA and use image digests. A branch or tag also works. If the selected ref
cannot be fetched, preparation fails. Choose a compatible revision when
testing an operator image with different CRDs.

The optional Forge settings `operator.repo_url`, `operator.repo_ref` and
`operator.overlay` map to `--operator-repo-url`, `--operator-repo-ref` and
`--operator-overlay`. Defaults live in `toolbox/install_platform/operator.yaml`.

## Upstream MLflow source on OpenShift

Set `platform.mode: upstream` and select `platform.upstream_ref` as `master`
or a full commit SHA. `ci prepare` skips operator installation in this mode.
`ci preflight` and `ci test` deploy a Python runtime pod that installs MLflow
from the selected GitHub archive, connects it to the disposable PostgreSQL and
S3-compatible storage, and serves traces over an in-cluster HTTP Service. The
existing smoke test, replay, metrics capture and cleanup use that endpoint.
Use a SHA for repeatable manual runs; the upstream nightly receiver resolves
and pins the current `master` SHA automatically.

## Trace replay and benchmark matrix

Run from the Forge checkout using the Forge Python environment. The runner
needs Python 3.11+, access to Hugging Face on first use and permission to
read `pods/proxy`. OpenShift supplies the service certificates. The cluster
needs no Prometheus installation. Add the bundled Caliper command to PATH.

```sh
export PATH="$PWD/bin:$PATH"
```

The standard Forge runner installs MLflow through the existing `caliper` extra.
MLflow provides the Parquet and OpenTelemetry protobuf packages used to prepare
the replay corpus, so no replay-specific setup is needed.

The default CI test uses 28 agents, eight MLflow server worker processes per
replica and one replica. For one point set `test.agents`, `platform.workers`
and `platform.replicas`. For a Cartesian product use the following example
after prepare, in a fresh artifact directory. For RHOAI omit the two
standalone settings.

For a quick end-to-end replay, select the `smoke-test` preset in the normal
Forge job arguments (`project.args`). It runs three matrix cases with 1, 2
and 4 concurrent agents. Each agent replays a deterministic synthetic trace of
30 spans on a two-second cadence (about 60 seconds per case). Forge runs the
matrix cases sequentially, and it doesn't download the Exgentic corpus.

```yaml
project.args:
  - smoke-test
```

```sh
export ARTIFACT_DIR="$(mktemp -d)"
mkdir "$ARTIFACT_DIR/000__ci_metadata"
cat > "$ARTIFACT_DIR/000__ci_metadata/variable_overrides.yaml" <<'YAML'
platform.mode: standalone
images.mlflow: quay.io/opendatahub/mlflow:odh-stable
test.matrix_benchmarking.dimensions:
  test.agents: [28, 56]
  platform.workers: [4, 8]
  platform.replicas: [1, 2]
YAML
./bin/run_ci mlflow ci test
```

Each replay directory includes the platform mode, agent count, replica count
and workers per replica, for example
`001__mlflow-replay_standalone_agents-28_replicas-1_workers-4`.
Single runs and partial sweeps use the same format, including fixed settings.
Nondefault replay sources are also added to the directory name; the source is
recorded in every run's labels and `selection.json`.

These eight runs execute sequentially, each with fresh storage. A failure
stops the matrix. Set `test.replay: false` to deploy the stack without replaying
traces. The IBM Cloud pipeline runs the trace write/read smoke check during
preflight, before the benchmark test phase. For direct use after `apply_infra`, run
`./bin/run_toolbox mlflow run_k6_workload --source synthetic --agents 1` for
the short replay, or omit `--source` for the Exgentic default. Capture logs and
run test cleanup afterward. CI handles those steps and Caliper automatically.

### Workload

The bundled `swebench_10min_no_failures.csv` selects 16 SWE-bench
sessions (2,109 spans) from [Exgentic traces-v2](https://huggingface.co/datasets/Exgentic/traces-v2/tree/57f41f452d50ccd31e0827dca702dde50bce2b92/data/train).
The runner caches the three checksum-verified Parquet shards under
`test.cache` (default `~/.cache/forge/mlflow`). Keep this directory outside
the artifact tree. The original prompts and tool results are streamed into
the k6 pod and sent to the tested MLflow server. Use a dedicated test cluster.

Each virtual user replays one complete recorded session in real time. The
CSV order repeats for more than 16 agents. Smaller runs use the first N
sessions. Use multiples of 16 for the same session mix. Session starts are
evenly spaced from 0 to 60 seconds. A single agent starts immediately.
The ramp is part of the measured replay. Concurrency tapers as agents finish.
Each agent uses fresh IDs, recorded parent links, events and span
timings, and a private 2,048-span queue. It exports after five seconds,
at 512 spans, or when the session ends. By default, two Contrib Collectors
rebatch at five spans or one second. Each has 24 exporter consumers and a
queue of 1,000 batches. Their configuration requires the `headers_setter`
extension. Override `images.collector` and `images.k6` to select compatible
images.

Collector capacity and batching are configurable with:

- `platform.collector_replicas` (default `2`)
- `platform.collector_batch_size` (default `5`; sets both the target and maximum batch size)
- `platform.collector_batch_timeout` (default `1s`)
- `platform.collector_queue_size` (default `1000` batches per Collector)

These keys can also be used as `test.matrix_benchmarking.dimensions` to sweep
values. For example:

```yaml
test.matrix_benchmarking.dimensions:
  platform.collector_replicas: [1, 2]
  platform.collector_batch_size: [5, 64, 512]
  platform.collector_batch_timeout: [1s, 5s]
  platform.collector_queue_size: [1000, 5000]
```

PostgreSQL is tuned with:

- `platform.postgresql_shared_buffers` (default `16GB`)
- `platform.postgresql_max_wal_size` (default `16GB`)
- `platform.postgresql_max_connections` (default `300`)
- `platform.postgresql_memory_request` (default `24Gi`; empty disables the request)

`shared_buffers` and `max_connections` are passed through the PostgreSQL
image's native `POSTGRESQL_SHARED_BUFFERS` and `POSTGRESQL_MAX_CONNECTIONS`
environment variables. `max_wal_size` is mounted as a `postgresql-cfg` snippet
because the image does not support `POSTGRESQL_EXTRA_ARGS`. The memory request
is set on the container's resource requests. Values can be overridden in
`configOverrides` or presets. They are also recorded as test labels so runs
with different PostgreSQL configurations are not compared as equivalent
baselines. The deployment verifies that all three database settings are active
before MLflow starts.

Replay input is source-independent after preparation: each registered source
returns sessions of span records with base64 OTLP resource/span payloads,
relative start/end times, parent indexes and events. The k6 scheduler and OTLP
sender use only that shared format. To add a dataset, implement a source factory
and register it in `toolbox/run_k6_workload/sources.py`; replay and reporting
then use the same path.

To compare the effect of token and cost attributes on SQL contention, use the
same Collector settings for both sources:

```yaml
test.matrix_benchmarking.dimensions:
  test.agents: [1024]
  test.source: [exgentic, exgentic-no-usage-cost]
```

The second source uses the same sessions, timing, span relationships and events.
It removes OpenTelemetry GenAI usage, MLflow token and cost, and Exgentic cost
attributes during encoding. The source name labels each cell in the report.
Collector batch size changes the number of spans per export request independently
of this source setting.

For an upstream A/B replay, `platform.upstream_ref` can be included as a matrix
dimension alongside `test.agents`. Put it first in the dimensions mapping to run
the complete agent sweep for the first commit, then repeat it for the next commit.
The selected commit is recorded on each cell and shown in the comparison report.

### Results

Each `run_k6_workload` directory contains selection metadata, the native
`k6-summary.json`, sampled Collector counters and interval rates in
`collector.jsonl`, and `metrics.json`. The runner reads Collector internal
telemetry directly via the pod proxy. Export throughput divides the change
in `otelcol_exporter_sent_spans` by the time from releasing the staged
workload through final drain, including k6 initialization and polling.
This measures successful Collector exports to MLflow. It does not verify
database persistence. k6 rates cover the load generator's runtime.
Collector restarts invalidate the counters. Delivery mismatches after drain
produce warnings and the matrix continues. Review replay lag and the sampled exporter queue
when interpreting low throughput.

Open `reports/global/mlflow/mlflow_trace_replay.html` in the numbered
postprocessing directory. The HTML includes Plotly for offline use. Check
the running server image and digest first, then compare delivery and spans/s
at matching agent counts. The resource table includes PostgreSQL CPU and
memory, active and idle connections, commit and rollback rates, row changes,
shared buffer hit ratio, block I/O time, WAL activity, checkpoint writes and
lock waits. PostgreSQL peak lock waiters, deadlocks and cache hit ratio are
also included in the KPI outputs. Each run's `postgresql_stats/` directory
under the `capture_postgresql_stats` task contains statement-level statistics,
targeted span-read counts, lock details, table I/O and sizes, WAL/checkpoint
counters, and representative query plans.
Before MLflow starts, Forge enables PostgreSQL block and WAL I/O timing,
reloads the configuration and checks both settings from a new connection.
During replay each active k6 poll captures up to 50 lock wait and blocker
pairs in `run_k6_workload/postgresql_stats/pg_live_locks.jsonl`. Empty samples
mean no waits were observed at that instant. Match query IDs against
`pg_stat_statements_detail.csv` from the same cell. The blocker's current or
last statement may differ from the statement that acquired the lock.
Short waits between polls can be missed.
The report has a separate PostgreSQL plots section for sessions, lock
waits/deadlocks, cache hit ratio, block I/O, WAL, checkpoint and backend-write
rates. Expand a cell under PostgreSQL query diagnostics for `pg_stat_statements`,
span-content reads, lock snapshots, I/O settings and representative plans.
The resource page also plots k6 and OpenTelemetry Collector CPU and working set,
with one line per replica. The separate **Cluster resources** page shows
worker-node CPU and memory utilization, followed by one CPU chart per node with
one line per namespace/pod. **Networking** adds node and per-pod throughput,
packet and error rates. **Storage** adds node disk throughput/IOPS/busy time,
PVC usage and PostgreSQL storage pressure, plus per-pod filesystem I/O. On the
Cluster resources, Networking and Storage pages, use the shared **Run** selector
in the navigation bar to isolate one matrix run or show all runs. Select a cell
in the timelines to see whether queue growth coincided with server latency, CPU
or database activity. Caliper also writes `matrix.csv` beside the report and
`kpis/kpis.json` under postprocessing.

### Slack notifications

Configure the shared Caliper Slack provider in `orchestration/config.d/notifications.yaml`.

```yaml
slack:
  channel_id: C0BEBS6929L
  dimension: agents
  always_send: true
```

The provider groups results by the selected label. With `always_send` enabled,
each successful run sends a summary. KPIs without a comparable baseline show
their current values. Compared KPIs show regressions and significant improvements,
or a count when there are no significant changes. A partially matched matrix
can include both sections. Failures still trigger notifications.

To ask Chai to investigate regressions, enable the Caliper Slack integration
and provide the bot's Slack user ID and prompt:

```yaml
notifications:
  slack:
    allow_chai: true
    chai_user_id: U0AKNPBBVT7
    chai_prompt: "Investigate the regression using the test definition and recent commits."
```

When the analyze report contains a `REGRESSION`, the provider posts the prompt
and Chai mention as a reply in the results message's thread. MLflow enables
this only for nightly child runs through `nightly.forge.configOverrides`, so
PR and manual runs do not summon Chai.

### Nightly regression checks

Open `regression_analyze/kpi_analyze.html` under postprocessing. Caliper
compares each cell with the median of up to five previous distinct builds
with the same agent count, mode, replica and worker counts, source, dataset,
expected span count, configured storage class and Collector settings.
A build is identified by the image digest and, for upstream, the Git ref.
The same build is excluded. Each KPI needs one comparable historical
build. Older exports missing the new labels cannot provide that baseline.
A regression produces a warning and does not stop the matrix.

New KPI exports use the replay start time when that artifact is available.

| KPI | Regression when deterioration exceeds |
| --- | --- |
| Delivery | 5 percentage point decrease |
| OTLP replay p50 | 15% increase |
| OTLP replay p95 | 15% increase |
| MLflow peak CPU | 15% increase |
| MLflow peak memory | 15% increase |
| Active replay spans per second | 10% decrease |
| PostgreSQL mean lock waiters | increase of 1 waiting session |

The replay report shows OTLP p50, p95, and p99 from the change in the histogram
between the pre-replay baseline and the first scrape after Collector drain.
Forge waits up to five minutes for the baseline before creating the k6 Job.
If either boundary scrape is missing, the workload result is retained and the
report omits the replay latency percentiles.
Active throughput uses complete Collector intervals between the last scheduled
agent start and the last agent finish. Drain time is measured from the poll
that observes job completion until exports settle or the drain timeout expires.
It is zero when that first poll finds no backlog. Queue utilization is the
95th percentile of sampled queue depth divided by total configured capacity.
SQL time sums MLflow statement execution times between the reset just before
k6 sends traffic and the snapshot after Collector drain, then divides by
successful exports. Samples with multiple lock waits count once.
Unavailable KPIs are omitted with a parse warning. For a relative threshold
and a zero baseline, any change in the worse direction is a regression.
Other dashboard metrics remain available for diagnostics.

### Monitoring

CI replay enables OpenShift user workload monitoring once before the matrix.
This cluster-wide setting persists after cleanup. The runner needs monitoring
admin access, permission to create PodMonitors in both namespaces and access
to `images.postgres_exporter`. The PostgreSQL sidecar uses the disposable
database's existing Secret and custom queries for lock waits, WAL, checkpoint,
backend writes and connection activity. The MLflow Deployment owns its
PodMonitor. PostgreSQL SQL snapshots are captured for CI replay even when
Prometheus capture is disabled; lock-wait, deadlock and cache-hit KPIs require
`prom.capture.enabled`.

Each cell uses Forge's cluster toolbox to query Thanos every 15 seconds
over the replay window and archive all system and user workload series for
that window under `*__prometheus_metrics/*/prom_db/open_metrics.gz`.
Allow space for two cluster-wide dumps per cell. The focused query results,
including PostgreSQL cache hit ratio, are in the sibling capture task's
`prometheus_metrics` directory. MLflow CPU and working set sum the server
containers across replicas. Rate summaries use full one-minute windows
within the replay. The OTLP latency panel requires a server exposing
`mlflow_otlp_request_duration_seconds_bucket`. Missing samples are omitted
from summaries and KPIs.

The report also includes an **MLflow OTLP internals** page. It plots ingested
spans and ingestion errors as rates, and p50/p95/p99 values for request
duration, raw payload size, and spans per request. Histogram percentiles are
calculated from one-minute bucket rates aggregated across MLflow replicas;
the page calls out metric series that were not captured.

Set `prom.capture.db.enabled: false` to skip large archives, or
`prom.capture.enabled: false` to run only Collector and k6 measurements.
Set `prom.prepare.user_workload.during_test: false` to leave cluster
monitoring configuration untouched. Smoke-only tests skip monitoring.

## Worker placement

Set `platform.replicas` in CI or pass `--replicas` to `apply_infra` (default 1).
Forge requires at least two ready, schedulable workers. PostgreSQL and SeaweedFS
share the first eligible hostname in sorted order. The Collector and k6 use the same
worker, leaving the other workers for MLflow. PVCs still use the
default StorageClass unless `platform.storage_class` is set. Set it when the
cluster default cannot provision benchmark volumes; the selected StorageClass
is applied to both PostgreSQL and SeaweedFS claims.

MLflow runs on the remaining workers. For example, with three workers and five
replicas, the two MLflow workers should run three and two pods. When replicas
outnumber those workers, anti-affinity is a preference. Forge checks actual
placement and stops before testing if the counts differ by more than one.

## Smoke test

Run the same command for RHOAI and standalone deployments.

```sh
./bin/run_toolbox mlflow smoke_test
```

Forge checks for the `mlflow` Deployment in `redhat-ods-applications` and
`opendatahub`. If neither or both namespaces contain it, the test stops
before creating a workspace.

The toolbox requires an unused namespace named `smoke`. It runs the deployed
MLflow image as a temporary client, creates a workspace experiment, writes
one trace and verifies its single span by ID. Forge runs experiment creation, upload, readback and deletion as separate tasks in the same client pod. The client deletes the trace
and calls MLflow's experiment deletion API (soft delete). Forge removes the
namespace, pod and role bindings even if verification fails.

## Capture test logs

The CI commands in `orchestration/ci.py` delegate to `prepare_phase.py`,
`test_phase.py` and `cleanup_phase.py`. The test phase records its start time
and calls `capture_test_logs` before removing the stack, including when
deployment or replay fails. Preflight separately captures logs and removes its
temporary stack if smoke verification fails. The smoke client removes its
temporary workspace, so its output is in the smoke task log.

For a running stack, collect logs without deploying or deleting anything.

```sh
./bin/run_toolbox mlflow capture_test_logs
./bin/run_toolbox mlflow capture_test_logs --mode standalone --namespace mlflow-perf-testing
./bin/run_toolbox mlflow capture_test_logs --mode rhoai --since-time 2026-12-16T08:00:00Z
```

The default mode uses the benchmark namespace label or falls back to operator
discovery. Without a start time, each log request uses the last 50,000 lines.
The numbered `capture_test_logs` artifact directory includes these files.

- `pod_logs/` for PostgreSQL, SeaweedFS, bucket initialization, k6, the Collector, MLflow, its
  sidecars and the operator, including previous logs for restarted containers.
- `kubernetes_diagnostics/` for pod placement and descriptions, deployment
  details, volume claims and events.
- `gateway_logs/` on RHOAI for MLflow-related gateway and auth proxy lines.

Unavailable log or diagnostic requests leave an exit-code marker. Review
artifacts before sharing, since filtering common credential patterns cannot
detect every sensitive value in application output.

## Storage and cleanup

When running toolboxes directly, `apply_infra` discovers the installed
operator and leaves the stack running for `smoke_test` and manual checks.
Run `cleanup_test_resources` before starting another test.

Both modes create a dedicated `mlflow-perf-testing` namespace with PostgreSQL
and SeaweedFS, each using a 10 GiB claim. A Job creates the
`mlflow-benchmark` bucket. Forge then applies the MLflow CR and waits for
availability and deployment rollout. Reapplying reuses the volumes and
credentials. The internal tracking URL is printed on success.

```sh
./bin/run_toolbox mlflow cleanup_test_resources
```

**Cleanup deletes the MLflow instance, its two Forge connection Secrets and
the entire benchmark namespace, including both PVCs.** Keep unrelated workloads
out of this namespace. Pass the same `--namespace` to both commands if you
change it. Cleanup preserves the operator, CRDs and applications namespace
for the next run. On RHOAI the component stays enabled.

## Platform cleanup

After test cleanup, run the command matching your installation.

```sh
./bin/run_toolbox mlflow cleanup_platform --mode standalone
# For RHOAI, use the name passed to install_platform
./bin/run_toolbox mlflow cleanup_platform --mode rhoai --dsc default-dsc
```

Standalone cleanup removes the Forge-labeled controller, supporting resources
and RBAC. For older unlabeled deployments, rerun standalone prepare with the
same revision and image first. RHOAI cleanup sets the MLflow component to
`Removed` and keeps the DSC and RHOAI installation. Neither mode deletes CRDs
or application namespaces. Standalone cleanup leaves the DSC component disabled.
