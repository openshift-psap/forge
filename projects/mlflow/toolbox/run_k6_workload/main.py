"""Replay prepared trace sessions through k6."""

import json
import subprocess
from datetime import UTC, datetime
from http.client import HTTPException
from pathlib import Path
from time import monotonic

import yaml

from projects.core.dsl import always, entrypoint, execute_tasks, retry, task, user_notification
from projects.core.dsl.template import render_template
from projects.core.dsl.utils.k8s import condition_status, oc, oc_apply, oc_get_json
from projects.mlflow.toolbox.backends import backend_for_mode
from projects.mlflow.toolbox.capture_postgresql_stats import postgres
from projects.mlflow.toolbox.infra import OWNER, assign_worker_roles
from projects.mlflow.toolbox.run_k6_workload import histogram, metrics, sources

DRAIN_ATTEMPTS = 46
SCRAPE_POLL_SECONDS = 5
BASELINE_WAIT_SECONDS = 300
END_WAIT_SECONDS = 60
SCRAPE_ERRORS = (
    OSError,
    ValueError,
    KeyError,
    RuntimeError,
    HTTPException,
    subprocess.SubprocessError,
)


@entrypoint
def run(
    *,
    namespace: str = "mlflow-perf-testing",
    agents: int = 28,
    k6_image: str = (
        "docker.io/grafana/k6:1.4.2@sha256:3656673de3f30424e8ebcfa46acd9558d83b6a43612d0f668ffeac953950c6c7"
    ),
    monitoring: bool = False,
    postgresql_diagnostics: bool = False,
    source: str = "exgentic",
    cache: str = "~/.cache/forge/mlflow",
) -> int:
    """Run batched OTLP replay through the benchmark Collector.

    Args:
        namespace: Disposable namespace provisioned by prepare_stack.
        agents: Concurrent agent processes simulated by k6.
        k6_image: Image containing k6 and a shell.
        monitoring: Scrape the benchmark PostgreSQL and MLflow deployments.
        postgresql_diagnostics: Reset and capture PostgreSQL stats around replay.
        source: Registered trace source (Exgentic corpus or synthetic smoke trace).
        cache: Private directory for the pinned v2 Parquet shards.
    """
    execute_tasks(locals())
    return 0


@task
def prepare_sessions(args, ctx):
    """Prepare the selected replay source and encode its span records for k6."""
    if args.agents < 1:
        raise ValueError("agents must be positive")
    project = oc_get_json("namespace", name=args.namespace)
    mode = project["metadata"].get("labels", {}).get(OWNER)
    if not mode:
        raise ValueError("Use the benchmark namespace created by prepare_stack")
    ctx.backend = backend_for_mode(mode, args.namespace)
    ctx.mode = ctx.backend.mode
    ctx.applications = ctx.backend.applications_namespace
    prepared = sources.prepare(getattr(args, "source", "exgentic"), args.cache)
    sessions = prepared.sessions
    if not sessions or any(not session for session in sessions):
        raise ValueError(f"Replay source {prepared.name!r} returned no spans")
    ctx.lengths = [len(s) for s in sessions]
    ctx.expected = sum(ctx.lengths[i % len(sessions)] for i in range(args.agents))
    (args.artifact_dir / "selection.json").write_text(
        json.dumps(
            {
                "source": getattr(args, "source", "exgentic"),
                "dataset": prepared.name,
                "revision": prepared.revision,
                "sessions": len(sessions),
                "agents": args.agents,
                "expected_spans": ctx.expected,
            },
            indent=2,
        )
    )
    ctx.payload = json.dumps(sessions, separators=(",", ":"))
    return (
        f"Selected {len(sessions)} {prepared.name} sessions, expecting {ctx.expected} spans "
        f"from {args.agents} agents"
    )


@task
def record_server(args, ctx):
    """Identify the running build, including the operator-selected RHOAI image."""
    pods = oc_get_json("pods", namespace=ctx.applications, selector="app=mlflow")["items"]
    builds = set()
    for pod in pods:
        if pod["metadata"].get("deletionTimestamp"):
            continue
        spec = next(
            (
                container
                for container in pod.get("spec", {}).get("containers", [])
                if container["name"] == "mlflow"
            ),
            {},
        )
        ref = next(
            (item["value"] for item in spec.get("env", []) if item["name"] == "MLFLOW_GIT_REF"),
            "",
        )
        for container in pod["status"]["containerStatuses"]:
            if container["name"] == "mlflow" and container["ready"]:
                builds.add((container["image"], container["imageID"], ref))
    builds = sorted(builds)
    if not builds:
        raise RuntimeError("No ready MLflow container for replay")
    server = {
        "image": ", ".join(image for image, _, _ in builds),
        "image_id": ", ".join(digest for _, digest, _ in builds),
    }
    if upstream_refs := sorted({ref for _, _, ref in builds if ref}):
        server["upstream_ref"] = ", ".join(upstream_refs)
    (args.artifact_dir / "server.json").write_text(json.dumps(server))
    if args.monitoring:
        ctx.mlflow_pods = _ready_mlflow_pods(pods)
        deployment = oc_get_json("deployment", name="mlflow", namespace=ctx.applications)
        monitor_name = f"forge-mlflow-{deployment['metadata']['uid']}"
        ctx.monitor_job = f"{ctx.applications}/{monitor_name}"
        rendered = render_template(
            "monitor.yaml.j2",
            context={
                "namespace": args.namespace,
                "applications": ctx.applications,
                "uid": deployment["metadata"]["uid"],
                "metrics_port": ctx.backend.metrics_port,
                "metrics_scheme": ctx.backend.metrics_scheme,
                "metrics_tls": ctx.backend.metrics_tls,
            },
        )
        for monitor in yaml.safe_load_all(rendered):
            oc_apply(args.artifact_dir / f"{monitor['metadata']['name']}.yaml", monitor)
    return f"Recorded {len(builds)} MLflow builds"


def _ready_mlflow_pods(pods):
    return {
        pod["metadata"]["name"]: container["containerID"]
        for pod in pods
        if not pod["metadata"].get("deletionTimestamp")
        for container in pod.get("status", {}).get("containerStatuses", [])
        if container["name"] == "mlflow" and container["ready"]
    }


def _skip_latency(args, reason):
    user_notification.warning(
        "replay-latency-coverage",
        f"MLflow replay latency omitted for {args.agents} agents: {reason} "
        "The workload result is retained.",
    )
    return f"Replay latency omitted: {reason}"


def _read_histogram(ctx, boundary, deadline, *, after=False):
    # DSL context artifacts exclude private attributes. The client holds a bearer token.
    if ctx._histogram_source is None:
        ctx._histogram_source = histogram.HistogramSource(ctx.monitor_job, deadline)
    snapshot = ctx._histogram_source.snapshot(boundary, deadline, after=after)
    if {pod for pod, _ in snapshot} != ctx.mlflow_pods.keys():
        raise RuntimeError("No complete histogram scrape for every MLflow pod")
    return snapshot


@retry(attempts=1 + BASELINE_WAIT_SECONDS // SCRAPE_POLL_SECONDS, delay=SCRAPE_POLL_SECONDS)
@task
def wait_for_prometheus_baseline(args, ctx):
    """Wait for a first Prometheus scrape before creating the k6 Job."""
    if not args.monitoring:
        return "Replay monitoring is disabled"
    if not hasattr(ctx, "_baseline_deadline"):
        ctx._baseline_deadline = monotonic() + BASELINE_WAIT_SECONDS
        ctx._histogram_source = None
    try:
        ctx._prometheus_baseline = _read_histogram(
            ctx,
            datetime.now(UTC).timestamp(),
            ctx._baseline_deadline,
        )
    except SCRAPE_ERRORS as error:
        if ctx._baseline_deadline - monotonic() > SCRAPE_POLL_SECONDS:
            return False, f"Waiting for MLflow histogram ({type(error).__name__})"
        return _skip_latency(
            args, f"no baseline scrape within five minutes ({type(error).__name__})."
        )
    return "Prometheus has scraped the MLflow histogram"


@task
def deploy_k6(args, ctx):
    """Start k6 with the namespace default service account's MLflow integration access."""
    ns = args.namespace
    if ctx.backend.auth_enabled:
        oc("label", "namespace", ns, "mlflow-enabled=true", "--overwrite")
    oc("delete", "job/k6", "-n", ns, "--ignore-not-found")
    scripts = Path(__file__).with_name("scripts")
    oc_apply(
        args.artifact_dir / "scripts.yaml",
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"namespace": ns, "name": "k6"},
            "data": {file.name: file.read_text() for file in scripts.glob("*.js")},
        },
    )
    rendered = render_template(
        "k6.yaml.j2",
        context={
            "namespace": ns,
            "applications": ctx.applications,
            "tracking_uri": ctx.backend.tracking_uri,
            "auth_enabled": ctx.backend.auth_enabled,
            "workspace_header": ns if ctx.backend.workspace_header else "",
            "agents": args.agents,
            "selector": {
                "kubernetes.io/hostname": assign_worker_roles(
                    oc_get_json("nodes", selector="node-role.kubernetes.io/worker")["items"]
                )["load_host"]
            },
            "image": args.k6_image,
            "lengths": ctx.lengths,
        },
    )
    for obj in yaml.safe_load_all(rendered):
        oc_apply(args.artifact_dir / f"{obj['kind']}-{obj['metadata']['name']}.yaml", obj)
    return "Deployed k6 Job"


@retry(attempts=60, delay=5, backoff=1.0)
@task
def wait_for_k6(args, ctx):
    """Wait for the load generator to accept the private corpus."""
    job = oc_get_json("job", name="k6", namespace=args.namespace)
    if condition_status(job, "Failed") == "True":
        raise RuntimeError("k6 Job failed before replay")
    if not job.get("status", {}).get("ready"):
        return False, "Waiting for k6"
    return "k6 is ready"


@task
def start_replay(args, ctx):
    """Stage the selected sessions over stdin, then record the Collector baseline."""
    deployment = oc_get_json("deployment", name="collector", namespace=args.namespace)
    ctx.collector_replicas = deployment["spec"]["replicas"]
    if ctx.collector_replicas < 1:
        raise RuntimeError("Collector Deployment must have at least one replica")
    command = ["exec", "-i", "job/k6", "-n", args.namespace, "--"]
    oc(
        *command,
        "sh",
        "-ec",
        "umask 077; cat > /replay/staged",
        input_text=ctx.payload,
        handled_secretly=True,
        timeout_seconds=300,
    )
    del ctx.payload
    ctx.baseline = metrics.snapshot(args.namespace, expected_replicas=ctx.collector_replicas)
    if ctx.baseline["queue"] or ctx.baseline["accepted"] != ctx.baseline["sent"]:
        raise RuntimeError("Collector has outstanding traffic before replay")
    if getattr(ctx, "_prometheus_baseline", None):
        try:
            ctx._prometheus_baseline = _read_histogram(
                ctx,
                datetime.now(UTC).timestamp(),
                monotonic() + SCRAPE_POLL_SECONDS,
            )
        except SCRAPE_ERRORS as error:
            ctx._prometheus_baseline = None
            _skip_latency(args, f"could not refresh the baseline scrape ({type(error).__name__}).")
    if args.postgresql_diagnostics:
        postgres.reset(args.namespace)
        ctx.postgresql_reset = True
    ctx.baseline["time"] = monotonic()
    (args.artifact_dir / "replay-start.txt").write_text(datetime.now(UTC).isoformat())
    ctx.previous = ctx.baseline
    ctx.peak_queue = 0
    ctx.lock_warning_sent = False
    oc(
        "exec",
        "job/k6",
        "-n",
        args.namespace,
        "--",
        "mv",
        "/replay/staged",
        "/replay/sessions.json",
    )
    return f"Started {args.agents} agents"


def sample(args, ctx):
    current = metrics.snapshot(args.namespace, expected_replicas=ctx.collector_replicas)
    point = metrics.delta(ctx.baseline, current)
    interval = metrics.delta(ctx.previous, current)
    point["exported_spans_per_second"] = interval["sent"] / interval["seconds"]
    point["received_spans_per_second"] = interval["accepted"] / interval["seconds"]
    ctx.peak_queue = max(ctx.peak_queue, point["queue"])
    ctx.previous = current
    with (args.artifact_dir / "collector.jsonl").open("a") as out:
        out.write(json.dumps(point) + "\n")
    return point


@retry(attempts=365, delay=5, backoff=1.0)
@task
def measure_replay(args, ctx):
    """Sample Collector ingress and MLflow export counters while agents run."""
    point = sample(args, ctx)
    job = oc_get_json("job", name="k6", namespace=args.namespace)
    if condition_status(job, "Failed") == "True":
        raise RuntimeError("k6 Job failed, see captured pod logs")
    if condition_status(job, "Complete") != "True":
        try:
            postgres.sample_locks(args.namespace, args.artifact_dir)
        except Exception as error:
            if not ctx.lock_warning_sent:
                user_notification.warning(
                    "replay-lock-sampling",
                    f"PostgreSQL lock sampling failed ({type(error).__name__}). "
                    "Live diagnostics may be incomplete. Retrying on the next poll.",
                )
                ctx.lock_warning_sent = True
        return False, f"Collector received {point['accepted']}, exported {point['sent']} spans"
    log = oc("logs", "job/k6", "-n", args.namespace, log_stdout=False).stdout
    summary = next(
        (
            line.removeprefix("K6_SUMMARY=")
            for line in log.splitlines()
            if line.startswith("K6_SUMMARY=")
        ),
        None,
    )
    if not summary:
        raise RuntimeError("Missing k6 end-of-test summary")
    ctx.k6 = json.loads(summary)
    ctx.finalize_attempts = 0
    ctx.drain_start = (
        point["seconds"] if point["queue"] or metrics.unaccounted_spans(point) else None
    )
    (args.artifact_dir / "k6-summary.json").write_text(json.dumps(ctx.k6, indent=2))
    return "Agents finished"


@retry(attempts=DRAIN_ATTEMPTS, delay=5, backoff=1.0)
@task
def finalize_metrics(args, ctx):
    """Drain Collector exports, then record delivery results without failing the matrix."""
    ctx.finalize_attempts = getattr(ctx, "finalize_attempts", 0) + 1
    point = sample(args, ctx)
    result = metrics.summarize(point, ctx.k6, ctx.expected)
    result["otel_peak_queue"] = ctx.peak_queue
    # Ignore the time spent retrieving the k6 logs if the queue had already drained.
    result["otel_drain_seconds"] = (
        point["seconds"] - ctx.drain_start if ctx.drain_start is not None else 0.0
    )
    unaccounted = result["otel_unaccounted_spans"]
    if point["queue"] or unaccounted:
        if ctx.drain_start is None:
            ctx.drain_start = point["seconds"]
        if ctx.finalize_attempts < DRAIN_ATTEMPTS:
            (args.artifact_dir / "metrics.json").write_text(json.dumps(result, indent=2))
            return False, (
                f"Waiting for Collector drain: queue={point['queue']}, "
                f"unaccounted_spans={unaccounted}"
            )
    issues = []
    if point["queue"]:
        issues.append(f"{point['queue']} batches remain queued after the drain period")
    if unaccounted:
        issues.append(f"{unaccounted} accepted spans remain unaccounted for")
    if not ctx.expected == result["k6_spans"] == point["accepted"] == point["sent"]:
        issues.append(
            "expected/k6/collector accepted/exported counts differ "
            f"({ctx.expected}/{result['k6_spans']}/{point['accepted']}/{point['sent']})"
        )
    if result["k6_sessions"] != args.agents:
        issues.append(
            f"completed sessions {result['k6_sessions']} != requested agents {args.agents}"
        )
    for key in (
        "k6_span_errors",
        "k6_dropped_spans",
        "otel_failed_spans",
        "otel_refused_spans",
        "otel_enqueue_failures",
    ):
        if result[key]:
            issues.append(f"{key}={result[key]}")

    result["delivery_warning"] = bool(issues)
    result["delivery_warning_reasons"] = issues
    ctx.replay_end = datetime.now(UTC)
    ctx.collector_drained = not (point["queue"] or unaccounted)
    (args.artifact_dir / "replay-end.txt").write_text(ctx.replay_end.isoformat())
    (args.artifact_dir / "metrics.json").write_text(json.dumps(result, indent=2))
    if issues:
        message = (
            f"Replay delivery was incomplete: exported {point['sent']}/{ctx.expected} spans "
            f"({result['delivery_percent']:.2f}%). "
            + "; ".join(issues)
            + ". See metrics.json for counts. Continuing to the next matrix cell."
        )
        user_notification.warning("replay-delivery", message)
        return f"Delivery warning: {message}"

    return f"Exported {point['sent']} spans to MLflow at {result['total_exported_spans_per_second']:.2f} spans/s"


@always
@task
def capture_postgresql_diagnostics(args, ctx):
    """Snapshot PostgreSQL when replay and Collector drain finish."""
    if not getattr(ctx, "postgresql_reset", False):
        return "PostgreSQL replay diagnostics are unavailable"
    try:
        postgres.capture(args.namespace, args.artifact_dir)
    except Exception as error:
        user_notification.error(
            "mlflow-postgresql-stats",
            f"PostgreSQL diagnostic capture failed ({type(error).__name__}).",
        )
        raise
    return "Captured PostgreSQL replay diagnostics"


@retry(attempts=1 + END_WAIT_SECONDS // SCRAPE_POLL_SECONDS, delay=SCRAPE_POLL_SECONDS)
@task
def capture_replay_latency(args, ctx):
    """Use the first scrape after drain as the endpoint of the replay histogram."""
    if not getattr(ctx, "_prometheus_baseline", None):
        return "No Prometheus baseline to compare"
    if not ctx.collector_drained:
        return _skip_latency(args, "the Collector did not drain.")
    if not hasattr(ctx, "_end_deadline"):
        ctx._end_deadline = monotonic() + END_WAIT_SECONDS
        ctx._histogram_source = None  # Refresh the token after a potentially long replay.
    try:
        endpoint = _read_histogram(ctx, ctx.replay_end.timestamp(), ctx._end_deadline, after=True)
        pods = json.loads(
            oc(
                "get",
                "pods",
                "-n",
                ctx.applications,
                "-l",
                "app=mlflow",
                "-o",
                "json",
                log_stdout=False,
                timeout_seconds=SCRAPE_POLL_SECONDS,
            ).stdout
        )["items"]
    except SCRAPE_ERRORS as error:
        if ctx._end_deadline - monotonic() > SCRAPE_POLL_SECONDS:
            return False, f"Waiting for the final MLflow histogram scrape ({type(error).__name__})"
        return _skip_latency(args, f"no post-drain scrape ({type(error).__name__}).")

    if _ready_mlflow_pods(pods) != ctx.mlflow_pods:
        return _skip_latency(args, "MLflow pods or containers changed during replay.")
    try:
        latency = histogram.percentiles(ctx._prometheus_baseline, endpoint)
    except ValueError as error:
        return _skip_latency(args, f"{error}.")
    path = args.artifact_dir / "metrics.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), **latency}, indent=2))
    return "Recorded MLflow replay latency from bracketed Prometheus scrapes"


if __name__ == "__main__":
    run.main()
