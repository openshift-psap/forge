"""Replay prepared trace sessions through k6."""

import json
from datetime import UTC, datetime
from pathlib import Path

import yaml

from projects.core.dsl import entrypoint, execute_tasks, retry, task, user_notification
from projects.core.dsl.template import render_template
from projects.core.dsl.utils.k8s import condition_status, oc, oc_apply, oc_get_json
from projects.mlflow.toolbox.backends import backend_for_mode
from projects.mlflow.toolbox.capture_postgresql_stats.postgres import sample_locks
from projects.mlflow.toolbox.infra import OWNER
from projects.mlflow.toolbox.run_k6_workload import metrics, sources

DRAIN_ATTEMPTS = 46


@entrypoint
def run(
    *,
    namespace: str = "mlflow-perf-testing",
    agents: int = 28,
    k6_image: str = "docker.io/grafana/k6:1.4.2",
    monitoring: bool = False,
    source: str = "exgentic",
    cache: str = "~/.cache/forge/mlflow",
) -> int:
    """Run batched OTLP replay through the benchmark Collector.

    Args:
        namespace: Disposable namespace provisioned by apply_infra.
        agents: Concurrent agent processes simulated by k6.
        k6_image: Image containing k6 and a shell.
        monitoring: Scrape the benchmark PostgreSQL and MLflow deployments.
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
        raise ValueError("Use the benchmark namespace created by apply_infra")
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
        deployment = oc_get_json("deployment", name="mlflow", namespace=ctx.applications)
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


@task
def deploy_k6(args, ctx):
    """Start k6 with the namespace default service account's MLflow integration access."""
    ns = args.namespace
    pg = oc_get_json("deployment", namespace=ns, name="postgresql")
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
            "selector": pg["spec"]["template"]["spec"]["nodeSelector"],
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
    ctx.baseline = metrics.snapshot(args.namespace)
    if ctx.baseline["queue"] or ctx.baseline["accepted"] != ctx.baseline["sent"]:
        raise RuntimeError("Collector has outstanding traffic before replay")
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
    current = metrics.snapshot(args.namespace)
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
            sample_locks(args.namespace, args.artifact_dir)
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

    return f"Exported {point['sent']} spans to MLflow at {result['otel_exported_spans_per_second']:.2f} spans/s"


if __name__ == "__main__":
    run.main()
