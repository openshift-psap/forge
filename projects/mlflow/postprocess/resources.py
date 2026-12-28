"""Replay-aligned Collector and Prometheus samples for Caliper."""

import csv
import json
import math
from datetime import datetime
from html import escape
from statistics import fmean

import yaml

from projects.caliper.postprocess.prometheus.parser import parse_capture_group

_RUN_COLORS = ("#0072B2", "#D55E00", "#009E73", "#CC79A7", "#E69F00", "#56B4E9")
_DASHES = ("solid", "dot", "dash", "longdash", "dashdot", "longdashdot")
_SAMPLE_SERIES_KEY = "__series__"
_PG_METRIC_GROUPS = {
    "pg_cpu": "Resource usage",
    "pg_memory": "Resource usage",
    "pg_active": "Session activity",
    "pg_idle": "Session activity",
    "pg_idle_in_transaction": "Session activity",
    "pg_sessions_opened": "Session activity",
    "pg_commits": "Transactions and rows",
    "pg_rollbacks": "Transactions and rows",
    "pg_rows_inserted": "Transactions and rows",
    "pg_rows_updated": "Transactions and rows",
    "pg_rows_deleted": "Transactions and rows",
    "pg_lock_waiters": "Locks",
    "pg_deadlocks": "Locks",
    "pg_cache_hit": "Buffer and block I/O",
    "pg_read_time": "Buffer and block I/O",
    "pg_write_time": "Buffer and block I/O",
    "pg_backend_buffers_written": "Buffer and block I/O",
    "pg_checkpoint_buffers_written": "Buffer and block I/O",
    "pg_wal_bytes": "WAL",
    "pg_wal_buffers_full": "WAL",
}


def replay_labels(directory, paths, metrics):
    """Keep workload and Collector settings in Caliper's ordinary cell match key."""
    labels = {}
    selection = directory / "selection.json"
    if selection.exists():
        source = json.loads(selection.read_text())
        labels["dataset"] = source["dataset"]
        labels["dataset_revision"] = source.get("revision") or "unversioned"
        labels["expected_spans"] = str(source["expected_spans"])
    if replicas := metrics.get("otel_collector_replicas"):
        labels["collector_replicas"] = str(replicas)
    for path in paths:
        if path.name != "collector-collector-ConfigMap.yaml":
            continue
        config = yaml.safe_load(yaml.safe_load(path.read_text())["data"]["config.yaml"])
        queue = config["exporters"]["otlphttp"]["sending_queue"]
        labels["collector_queue_size"] = str(queue["queue_size"])
        labels["collector_consumers"] = str(queue["num_consumers"])
        labels["collector_batch_size"] = str(config["processors"]["batch"]["send_batch_max_size"])
        labels["collector_batch_timeout"] = str(config["processors"]["batch"]["timeout"])
    return labels


def _collector_kpis(directory, points, metrics, labels):
    if points and labels.get("collector_queue_size") and labels.get("collector_replicas"):
        capacity = int(labels["collector_queue_size"]) * int(labels["collector_replicas"])
        queues = sorted(point["queue"] for point in points)
        if capacity > 0:
            metrics["otel_queue_utilization_p95"] = (
                100 * queues[math.ceil(0.95 * len(queues)) - 1] / capacity
            )

    summary = directory / "k6-summary.json"
    if not summary.exists():
        return
    k6 = json.loads(summary.read_text())
    if "agent_start_unix_ms" not in k6 or "agent_finish_unix_ms" not in k6:
        return
    start = datetime.fromisoformat((directory / "replay-start.txt").read_text()).timestamp()
    active_start = k6["agent_start_unix_ms"]["values"]["max"] / 1000 - start
    active_end = k6["agent_finish_unix_ms"]["values"]["max"] / 1000 - start
    # Use complete polling intervals only. Sum counters before dividing so
    # intervals with slower polling receive their actual time weight.
    active = [p for p in points if active_start <= p["seconds"] <= active_end]
    if len(active) >= 2 and active[-1]["seconds"] > active[0]["seconds"]:
        metrics["spans_per_second"] = (active[-1]["sent"] - active[0]["sent"]) / (
            active[-1]["seconds"] - active[0]["seconds"]
        )


def _postgresql_kpis(paths, metrics):
    """Read the full cell artifacts, independent of HTML preview truncation."""
    delivered = metrics.get("otel_exported_spans", 0)
    for path in paths:
        if path.parent.name != "postgresql_stats":
            continue
        if path.name == "pg_live_locks.jsonl":
            with path.open() as source:
                samples = [bool(json.loads(line)["waits"]) for line in source if line.strip()]
            if samples:
                metrics["pg_lock_contention_percent"] = 100 * fmean(samples)
        if path.name == "pg_stat_statements_detail.csv" and delivered > 0:
            # A normalized bulk INSERT can exceed the default 128 KiB CSV field limit.
            previous_limit = csv.field_size_limit()
            try:
                csv.field_size_limit(max(previous_limit, path.stat().st_size))
                with path.open(newline="") as source:
                    times = [float(row["total_exec_time"]) for row in csv.DictReader(source)]
            finally:
                csv.field_size_limit(previous_limit)
            if times:
                metrics["pg_sql_ms_per_span"] = math.fsum(times) / delivered


def _series_entries(samples, key):
    """Return per-label series captured for a multi-series Prometheus metric."""
    return samples.get(_SAMPLE_SERIES_KEY, {}).get(key, [])


def _series_for(samples, key):
    """Return (labels, points) pairs for either an aggregate or a labeled metric."""
    if key in samples:
        return [({}, samples[key])]
    return [(entry["labels"], entry["points"]) for entry in _series_entries(samples, key)]


def _has_samples(samples, key):
    return any(points for _, points in _series_for(samples, key))


def _series_label(labels):
    if not labels:
        return ""
    if set(labels) == {"node"}:
        return labels["node"]
    if "pod" in labels:
        pod = labels["pod"]
        return f"{labels['namespace']}/{pod}" if labels.get("namespace") else pod
    if "persistentvolumeclaim" in labels:
        claim = labels["persistentvolumeclaim"]
        return f"{labels['namespace']}/{claim}" if labels.get("namespace") else claim
    return " · ".join(f"{key}={value}" for key, value in sorted(labels.items()))


def run_selector(labels):
    """Render the shared run picker used by the resource-oriented report pages."""
    options = ['<option value="all">All runs</option>']
    options.extend(
        f'<option value="{index}">Run {index + 1} · {escape(label)}</option>'
        for index, label in enumerate(labels)
    )
    return (
        '<label class="run-filter">Run '
        f'<select data-run-filter aria-label="Select report run">{"".join(options)}</select>'
        "</label>"
        '<span class="run-filter-status" data-run-filter-status aria-live="polite"></span>'
    )


def run_filter_script():
    """Filter Plotly traces by their ``meta.run`` value on the current page."""
    return """
<script>
(() => {
  const select = document.querySelector("select[data-run-filter]");
  if (!select) return;
  const status = document.querySelector("[data-run-filter-status]");
  const cards = [...document.querySelectorAll("[data-run-card]")];
  const apply = () => {
    const selected = select.value;
    for (const card of cards) {
      let hasRunTraces = false;
      let anyVisible = false;
      for (const plot of card.querySelectorAll(".js-plotly-plot")) {
        if (!plot.data) continue;
        const indices = [];
        const visibility = [];
        plot.data.forEach((trace, index) => {
          const run = trace.meta && trace.meta.run;
          if (typeof run === "undefined") {
            anyVisible = true;
            return;
          }
          hasRunTraces = true;
          const visible = selected === "all" || String(run) === selected;
          indices.push(index);
          visibility.push(visible);
          if (visible) anyVisible = true;
        });
        if (indices.length && window.Plotly) {
          Plotly.restyle(plot, {visible: visibility}, indices);
        }
      }
      card.hidden = selected !== "all" && hasRunTraces && !anyVisible;
    }
    if (status) {
      status.textContent = selected === "all"
        ? `Showing all ${select.options.length - 1} runs`
        : `Showing ${select.options[select.selectedIndex].text}`;
    }
  };
  select.addEventListener("change", apply);
  apply();
})();
</script>
"""


def _relative_points(metric, series, start, elapsed_seconds):
    # A one-minute rate or increase needs a full window inside the replay.
    min_seconds = 60 if "[1m]" in metric.query else 0
    return sorted(
        ((timestamp - start).total_seconds(), value)
        for timestamp, value in zip(series.timestamps, series.values, strict=True)
        if min_seconds <= (timestamp - start).total_seconds() <= elapsed_seconds
        and math.isfinite(value)
    )


def read_samples(directory, paths, metrics, labels):
    _postgresql_kpis(paths, metrics)
    samples = {}
    series_samples = {}
    collector = directory / "collector.jsonl"
    if collector.exists():
        points = [json.loads(line) for line in collector.read_text().splitlines()]
        _collector_kpis(directory, points, metrics, labels)
        for key in ("exported_spans_per_second", "received_spans_per_second", "queue"):
            samples[key] = [(p["seconds"], p[key]) for p in points]

    for path in paths:
        if path.name != "metrics_metadata.yaml" or path.parent.name != "prometheus_metrics":
            continue
        start = datetime.fromisoformat((directory / "replay-start.txt").read_text())
        for metric in parse_capture_group(path.parent.parent).metrics:
            if not metric.series:
                continue
            key = metric.metric_name
            # Metrics with legendLabels (or an unexpected multi-series result) keep
            # their individual series for per-replica/per-node charts. Aggregated
            # metrics retain the scalar mean/peak fields used by KPIs and tables.
            keep_series = bool(metric.legend_labels) or len(metric.series) > 1
            for series in metric.series:
                points = _relative_points(metric, series, start, metrics["elapsed_seconds"])
                if not points:
                    continue
                if keep_series:
                    series_samples.setdefault(key, []).append(
                        {"labels": dict(series.labels), "points": points}
                    )
                    continue
                samples[key] = points
                values = [value for _, value in points]
                metrics[key + "_mean"] = fmean(values)
                metrics[key + "_peak"] = max(values)
    if series_samples:
        samples[_SAMPLE_SERIES_KEY] = series_samples
    if metrics.get("mlflow_cpu_mean", 0) > 0:
        metrics["spans_per_cpu_second"] = (
            metrics["total_exported_spans_per_second"] / metrics["mlflow_cpu_mean"]
        )
    return samples


def utilization_table(rows, labels):
    columns = (
        ("MLflow mean CPU · cores", "mlflow_cpu_mean"),
        ("MLflow peak memory · GiB", "mlflow_memory_peak"),
        ("PostgreSQL mean CPU · cores", "pg_cpu_mean"),
        ("PostgreSQL peak memory · GiB", "pg_memory_peak"),
        ("Spans per CPU-second", "spans_per_cpu_second"),
        ("MLflow OTLP peak 1m p95 · ms", "mlflow_otlp_p95_peak"),
        ("OTLP replay p50 · ms", "mlflow_otlp_replay_p50_ms"),
        ("OTLP replay p95 · ms", "mlflow_otlp_replay_p95_ms"),
        ("OTLP replay p99 · ms", "mlflow_otlp_replay_p99_ms"),
        ("Active spans · spans/s", "spans_per_second"),
        ("Delivery · %", "delivery_percent"),
        ("Collector drain · s", "otel_drain_seconds"),
        ("Queue p95 · %", "otel_queue_utilization_p95"),
        ("Lock contention · %", "pg_lock_contention_percent"),
        ("SQL · ms/span", "pg_sql_ms_per_span"),
    )
    available = [(title, key) for title, key in columns if any(key in row for row in rows)]
    if not available:
        return "<p>Resource utilization samples are unavailable for these runs.</p>"
    body = "".join(
        "<tr>"
        + f"<td>{escape(label)}</td>"
        + "".join(
            f"<td>{row[key]:,.2f}</td>" if key in row else "<td>—</td>" for _, key in available
        )
        + "</tr>"
        for label, row in zip(labels, rows, strict=True)
    )
    return (
        '<div class="table-scroll"><table><thead><tr><th>Run</th>'
        + "".join(f"<th>{escape(title)}</th>" for title, _ in available)
        + "</tr></thead><tbody>"
        + body
        + "</tbody></table></div>"
    )


def timeline(rows, labels):
    """Render Collector and MLflow timelines as independent, single-metric charts."""
    metrics = [
        ("Collector received rate · spans/s", "received_spans_per_second", "spans/s"),
        ("Collector export rate · spans/s", "exported_spans_per_second", "spans/s"),
        ("Collector queue · batches", "queue", "batches"),
        ("MLflow OTLP request p95 · ms", "mlflow_otlp_p95", "ms"),
    ]
    return _time_series_section(
        rows,
        labels,
        metrics,
        "Replay performance",
        "Throughput, Collector queue, and MLflow request latency during replay.",
    )


def mlflow_otlp_internal_timeline(rows, labels):
    """Render MLflow's OTLP ingestion counters and histogram percentiles."""
    metrics = [
        ("Successfully ingested spans · spans/s", "mlflow_otlp_spans_ingested_rate", "spans/s"),
        ("OTLP requests · requests/s", "mlflow_otlp_requests_rate", "requests/s"),
        ("Ingestion server errors · errors/s", "mlflow_otlp_ingestion_errors_rate", "errors/s"),
        ("Request duration · p50 ms", "mlflow_otlp_request_p50_ms", "ms"),
        ("Request duration · p95 ms", "mlflow_otlp_p95", "ms"),
        ("Request duration · p99 ms", "mlflow_otlp_request_p99_ms", "ms"),
        ("Raw request payload · p50 MiB", "mlflow_otlp_payload_p50_mib", "MiB"),
        ("Raw request payload · p95 MiB", "mlflow_otlp_payload_p95_mib", "MiB"),
        ("Raw request payload · p99 MiB", "mlflow_otlp_payload_p99_mib", "MiB"),
        ("Spans per request · p50", "mlflow_otlp_spans_per_request_p50", "spans/request"),
        ("Spans per request · p95", "mlflow_otlp_spans_per_request_p95", "spans/request"),
        ("Spans per request · p99", "mlflow_otlp_spans_per_request_p99", "spans/request"),
    ]
    missing = [
        title
        for title, key, _ in metrics
        if not any(_has_samples(samples, key) for samples in rows)
    ]
    description = (
        "Counter metrics are shown as per-second rates. Histogram percentiles are calculated "
        "from one-minute bucket rates and combined across MLflow replicas. Payload size is the "
        "raw request body before decompression."
    )
    if missing:
        description += (
            " No samples were captured for: "
            + "; ".join(missing)
            + ". An absent series means Prometheus returned no samples; a counter with no events "
            "may not be instantiated, while a missing histogram may indicate no requests or an "
            "unavailable scrape."
        )
    return _time_series_section(
        rows,
        labels,
        metrics,
        "MLflow OTLP internals",
        description,
        empty_message="No MLflow OTLP internal metrics were captured for these runs.",
    )


def resource_timeline(rows, labels):
    """Render MLflow, PostgreSQL, k6 and Collector CPU and memory charts."""
    metrics = [
        ("MLflow CPU · cores", "mlflow_cpu", "cores"),
        ("PostgreSQL CPU · cores", "pg_cpu", "cores"),
        ("k6 CPU · cores", "k6_cpu_by_pod", "cores"),
        ("OpenTelemetry Collector CPU · cores", "otel_collector_cpu_by_pod", "cores"),
        ("MLflow working set · GiB", "mlflow_memory", "GiB"),
        ("PostgreSQL working set · GiB", "pg_memory", "GiB"),
        ("k6 working set · GiB", "k6_memory_by_pod", "GiB"),
        (
            "OpenTelemetry Collector working set · GiB",
            "otel_collector_memory_by_pod",
            "GiB",
        ),
    ]
    return _time_series_section(
        rows,
        labels,
        metrics,
        "SUT Resource utilization",
        "CPU and memory over elapsed replay time. Each plot uses a separate scale. "
        "k6 and Collector plots have one line per pod.",
    )


def cluster_timeline(rows, labels):
    """Render worker-node CPU and memory utilization for the cluster page."""
    metrics = [
        ("Node CPU utilization · %", "node_cpu_utilization", "%"),
        ("Node CPU usage · cores", "node_cpu_usage", "cores"),
        ("Node memory utilization · %", "node_memory_utilization", "%"),
        ("Node memory usage · GiB", "node_memory_usage", "GiB"),
    ]
    return _time_series_section(
        rows,
        labels,
        metrics,
        "Node resources",
        "Worker-node CPU and memory over elapsed replay time, with one line per node.",
        empty_message="No worker-node resource samples were captured for these runs.",
    )


def _per_node_pod_timeline(
    rows,
    labels,
    metric_key,
    heading,
    chart_title,
    unit,
    description,
    empty_message,
):
    """Render one chart per worker node, with one line per namespace/pod."""
    import plotly.graph_objects as go

    nodes = sorted(
        {
            entry["labels"]["node"]
            for samples in rows
            for entry in _series_entries(samples, metric_key)
            if entry["labels"].get("node")
        }
    )
    if not nodes:
        return (
            f'<div class="metric-section"><h2>{escape(heading)}</h2>'
            f"<p>{escape(empty_message)}</p></div>"
        )

    cards = []
    for node in nodes:
        fig = go.Figure()
        for index, (samples, label) in enumerate(zip(rows, labels, strict=True)):
            entries = [
                entry
                for entry in _series_entries(samples, metric_key)
                if entry["labels"].get("node") == node
            ]
            entries.sort(key=lambda entry: _series_label(entry["labels"]))
            for series_index, entry in enumerate(entries):
                points = entry["points"]
                if not points:
                    continue
                x, y = zip(*points, strict=True)
                name = f"{label} · {_series_label(entry['labels'])}"
                fig.add_trace(
                    go.Scatter(
                        x=x,
                        y=y,
                        name=name,
                        meta={"run": index},
                        mode="lines",
                        line={
                            "color": _RUN_COLORS[index % len(_RUN_COLORS)],
                            "width": 1.5,
                            "dash": _DASHES[series_index % len(_DASHES)],
                        },
                        hovertemplate=(
                            f"%{{x:.0f}}s<br>%{{y:,.3f}} {unit}<extra>{escape(name)}</extra>"
                        ),
                    )
                )
        if not fig.data:
            continue
        fig.update_layout(
            template="plotly_white",
            height=380,
            margin=dict(l=55, r=20, t=55, b=45),
            hovermode="x unified",
            legend=dict(
                orientation="h",
                y=1.02,
                yanchor="bottom",
                font={"size": 10},
            ),
        )
        fig.update_xaxes(title="Elapsed time (s)", rangemode="tozero", automargin=True)
        fig.update_yaxes(title=unit, rangemode="tozero", automargin=True)
        plot = fig.to_html(include_plotlyjs=False, full_html=False, config={"responsive": True})
        cards.append(
            f'<article class="plot-card" data-run-card><h3>Node {escape(node)} · '
            f"{escape(chart_title)}</h3>{plot}</article>"
        )

    if not cards:
        return (
            f'<div class="metric-section"><h2>{escape(heading)}</h2>'
            f"<p>{escape(empty_message)}</p></div>"
        )
    return (
        f'<div class="metric-section"><h2>{escape(heading)}</h2>'
        f"<p>{escape(description)}</p>"
        f'<div class="plot-grid">{"".join(cards)}</div></div>'
    )


def cluster_pod_timeline(rows, labels):
    """Render one CPU chart per worker node, with one line per namespace/pod."""
    return _per_node_pod_timeline(
        rows,
        labels,
        "node_pod_cpu",
        "Per-node pod CPU",
        "pod CPU",
        "cores",
        "Each chart covers one worker node. Container CPU is summed per pod, "
        "with one line per namespace/pod.",
        "No per-pod CPU samples were captured for these runs.",
    )


def networking_timeline(rows, labels):
    """Render worker-node network throughput, packets and errors."""
    metrics = [
        ("Network receive · MiB/s", "node_network_receive_mib", "MiB/s"),
        ("Network transmit · MiB/s", "node_network_transmit_mib", "MiB/s"),
        ("Network receive · packets/s", "node_network_receive_packets", "packets/s"),
        ("Network transmit · packets/s", "node_network_transmit_packets", "packets/s"),
        ("Network receive errors · errors/s", "node_network_receive_errors", "errors/s"),
        ("Network transmit errors · errors/s", "node_network_transmit_errors", "errors/s"),
    ]
    return _time_series_section(
        rows,
        labels,
        metrics,
        "Node network",
        "Worker-node network throughput, packet rates and errors, with one line per node.",
        empty_message="No worker-node network samples were captured for these runs.",
    )


def networking_sections(rows, labels):
    """Render the complete networking page body."""
    return [
        networking_timeline(rows, labels),
        _per_node_pod_timeline(
            rows,
            labels,
            "pod_network_receive_mib",
            "Per-node pod network receive",
            "network receive",
            "MiB/s",
            "Each chart covers one worker node, with one receive line per namespace/pod.",
            "No per-pod network receive samples were captured for these runs.",
        ),
        _per_node_pod_timeline(
            rows,
            labels,
            "pod_network_transmit_mib",
            "Per-node pod network transmit",
            "network transmit",
            "MiB/s",
            "Each chart covers one worker node, with one transmit line per namespace/pod.",
            "No per-pod network transmit samples were captured for these runs.",
        ),
    ]


def storage_timeline(rows, labels):
    """Render node disk, PVC and PostgreSQL storage time series."""
    metrics = [
        ("Disk read throughput · MiB/s", "node_disk_read_mib", "MiB/s"),
        ("Disk write throughput · MiB/s", "node_disk_write_mib", "MiB/s"),
        ("Disk read operations · IOPS", "node_disk_read_iops", "IOPS"),
        ("Disk write operations · IOPS", "node_disk_write_iops", "IOPS"),
        ("Disk busy · %", "node_disk_busy_percent", "%"),
        ("PVC used · GiB", "pvc_used_gib", "GiB"),
        ("PVC capacity · GiB", "pvc_capacity_gib", "GiB"),
        ("PVC utilization · %", "pvc_utilization_percent", "%"),
        ("PostgreSQL WAL throughput · bytes/s", "pg_wal_bytes", "bytes/s"),
        ("PostgreSQL block read time · ms/s", "pg_read_time", "ms/s"),
        ("PostgreSQL block write time · ms/s", "pg_write_time", "ms/s"),
    ]
    return _time_series_section(
        rows,
        labels,
        metrics,
        "Storage metrics",
        "Worker-node disk activity, benchmark PVC usage and PostgreSQL storage pressure.",
        empty_message="No storage samples were captured for these runs.",
    )


def storage_sections(rows, labels):
    """Render the complete storage page body."""
    return [
        storage_timeline(rows, labels),
        _per_node_pod_timeline(
            rows,
            labels,
            "pod_fs_read_mib",
            "Per-node pod filesystem reads",
            "filesystem reads",
            "MiB/s",
            "Each chart covers one worker node, with one filesystem-read line per namespace/pod.",
            "No per-pod filesystem read samples were captured for these runs.",
        ),
        _per_node_pod_timeline(
            rows,
            labels,
            "pod_fs_write_mib",
            "Per-node pod filesystem writes",
            "filesystem writes",
            "MiB/s",
            "Each chart covers one worker node, with one filesystem-write line per namespace/pod.",
            "No per-pod filesystem write samples were captured for these runs.",
        ),
    ]


def postgresql_timeline(rows, labels):
    """Render PostgreSQL metrics as independent charts with local legends."""
    metrics = [
        ("PostgreSQL CPU · cores", "pg_cpu", "cores"),
        ("PostgreSQL working set · GiB", "pg_memory", "GiB"),
        ("Active sessions", "pg_active", "sessions"),
        ("Idle sessions", "pg_idle", "sessions"),
        ("Idle in-transaction sessions", "pg_idle_in_transaction", "sessions"),
        ("Commits · /s", "pg_commits", "transactions/s"),
        ("Rollbacks · /s", "pg_rollbacks", "transactions/s"),
        ("Rows inserted · /s", "pg_rows_inserted", "rows/s"),
        ("Rows updated · /s", "pg_rows_updated", "rows/s"),
        ("Rows deleted · /s", "pg_rows_deleted", "rows/s"),
        ("Lock waiters", "pg_lock_waiters", "sessions"),
        ("Deadlocks · trailing minute", "pg_deadlocks", "deadlocks/min"),
        ("Shared buffer hit ratio · %", "pg_cache_hit", "%"),
        ("Block read time · ms/s", "pg_read_time", "ms/s"),
        ("Block write time · ms/s", "pg_write_time", "ms/s"),
        ("Backend buffer writes · buffers/s", "pg_backend_buffers_written", "buffers/s"),
        ("Checkpoint buffer writes · buffers/s", "pg_checkpoint_buffers_written", "buffers/s"),
        ("New PostgreSQL sessions · /s", "pg_sessions_opened", "sessions/s"),
        ("WAL throughput · bytes/s", "pg_wal_bytes", "bytes/s"),
        ("WAL buffer-full events · /s", "pg_wal_buffers_full", "events/s"),
    ]
    return _time_series_section(
        rows,
        labels,
        metrics,
        "PostgreSQL diagnostics",
        "Each plot has its own scale and legend. Query, lock, table-I/O and execution-plan snapshots follow below.",
    )


def postgresql_details(rows, labels, label_keys):
    """Embed compact PostgreSQL query and lock snapshots in expandable report sections."""
    from html import escape

    details = {
        "pg_stat_statements.txt": "Top PostgreSQL statements",
        "pg_stat_statements_detail.csv": "Statement I/O, timing and WAL detail",
        "pg_span_content_reads.txt": "MLflow span content reads",
        "pg_live_locks.jsonl": "Lock waits and blocking query IDs during replay",
        "pg_io_settings.txt": "I/O tracking settings",
        "pg_stat_io.txt": "Per-backend I/O counters",
        "pg_stat_user_tables.txt": "Table activity counters",
        "pg_statio_user_tables.txt": "Table-level reads and buffer hits",
        "pg_table_sizes.txt": "Table and index sizes",
        "pg_stat_checkpointer.txt": "Checkpoint counters",
        "pg_stat_wal.txt": "WAL counters",
        "pg_explain_analyze.txt": "Representative execution plans",
    }
    sections = []
    for label, row in zip(labels, rows, strict=True):
        captures = row.get("postgresql_diagnostics", [])
        if not captures:
            continue
        groups = []
        for filename, title in details.items():
            content = next((item["content"] for item in captures if item["name"] == filename), None)
            if not content:
                continue
            clipped = len(content) > 30000
            content = content[:30000]
            suffix = (
                "\n… output clipped; see the PostgreSQL artifact for the full capture."
                if clipped
                else ""
            )
            # Preserve psql column alignment. CSV and JSON lines can still wrap.
            style = ' class="pg-aligned"' if filename.endswith(".txt") else ""
            groups.append(
                f'<details class="pg-snapshot" data-search="{escape((title + " " + filename).lower(), quote=True)}">'
                f"<summary>{escape(title)}</summary>"
                f"<pre{style}>{escape(content + suffix)}</pre></details>"
            )
        if groups:
            fields = "".join(
                f"<dt>{escape(key)}</dt><dd>{escape(str(row[key]))}</dd>"
                for key in label_keys
                if key in row
            )
            count = "1 capture" if len(groups) == 1 else f"{len(groups)} captures"
            sections.append(
                '<details class="pg-cell">'
                f"<summary>{escape(label)} <span>{count}</span></summary>"
                '<details class="pg-config"><summary>Run configuration</summary>'
                f"<dl>{fields}</dl></details>" + "".join(groups) + "</details>"
            )
    if not sections:
        return ""
    return (
        '<div class="metric-section pg-query-diagnostics" id="pg-query-diagnostics">'
        "<h2>PostgreSQL query diagnostics</h2>"
        "<p>Live lock samples are collected during replay. Other snapshots are taken afterward. "
        "Filter by capture name or content to open matching captures.</p>"
        '<label class="pg-filter">Filter query snapshots '
        '<input type="search" class="pg-query-filter" placeholder="e.g. lock, table name, WAL, SELECT" '
        'aria-label="Filter PostgreSQL query snapshots"></label>'
        '<p class="pg-filter-status" aria-live="polite"></p>'
        '<p class="pg-no-results" hidden>No PostgreSQL query snapshots match that search.</p>'
        + "".join(sections)
        + "<script>"
        "(() => {"
        "const section = document.getElementById('pg-query-diagnostics');"
        "const input = section.querySelector('.pg-query-filter');"
        "const cells = [...section.querySelectorAll('.pg-cell')];"
        "const snapshots = [...section.querySelectorAll('.pg-snapshot')];"
        "const status = section.querySelector('.pg-filter-status');"
        "const empty = section.querySelector('.pg-no-results');"
        "const update = () => {"
        "const query = input.value.trim().toLowerCase(); let count = 0;"
        "for (const snapshot of snapshots) {"
        "const match = (snapshot.dataset.search + ' ' + snapshot.textContent.toLowerCase()).includes(query); snapshot.hidden = !match;"
        "snapshot.open = Boolean(query && match); if (match) count += 1;"
        "}"
        "for (const cell of cells) {"
        "const hasMatch = [...cell.querySelectorAll('.pg-snapshot')].some(item => !item.hidden);"
        "cell.hidden = !hasMatch; cell.open = Boolean(query && hasMatch);"
        "}"
        "status.textContent = query ? `${count} matching snapshot${count === 1 ? '' : 's'}` : `${snapshots.length} snapshots across ${cells.length} runs. Search to open matching captures.`;"
        "empty.hidden = count !== 0;"
        "}; input.addEventListener('input', update); update();"
        "})();"
        "</script>" + "</div>"
    )


def read_postgresql_diagnostics(paths):
    """Read a bounded set of small diagnostic artifacts for the standalone HTML report."""
    names = {
        "pg_stat_statements.txt",
        "pg_stat_statements_detail.csv",
        "pg_span_content_reads.txt",
        "pg_live_locks.jsonl",
        "pg_io_settings.txt",
        "pg_stat_io.txt",
        "pg_stat_user_tables.txt",
        "pg_statio_user_tables.txt",
        "pg_table_sizes.txt",
        "pg_stat_checkpointer.txt",
        "pg_stat_wal.txt",
        "pg_explain_analyze.txt",
    }
    captured = []
    for path in paths:
        if path.parent.name != "postgresql_stats" or path.name not in names:
            continue
        with path.open(encoding="utf-8", errors="replace") as source:
            content = source.read(30001)
        captured.append({"name": path.name, "content": content})
    return captured


def _time_series_section(
    rows, labels, metrics, heading, description, group_map=None, empty_message=None
):
    import plotly.graph_objects as go

    cards = []
    pg_groups = {}
    time_groups = {}
    for title, key, unit in metrics:
        if not any(_has_samples(samples, key) for samples in rows):
            continue
        fig = go.Figure()
        for index, (samples, label) in enumerate(zip(rows, labels, strict=True)):
            for series_index, (series_labels, points) in enumerate(_series_for(samples, key)):
                if not points:
                    continue
                x, y = zip(*points, strict=True)
                suffix = _series_label(series_labels)
                name = f"{label} · {suffix}" if suffix else label
                fig.add_trace(
                    go.Scatter(
                        x=x,
                        y=y,
                        name=name,
                        meta={"run": index},
                        mode="lines+markers",
                        line={
                            "color": _RUN_COLORS[index % len(_RUN_COLORS)],
                            "width": 2,
                            "dash": _DASHES[series_index % len(_DASHES)],
                        },
                        marker={"size": 5},
                        hovertemplate=(
                            f"%{{x:.0f}}s<br>%{{y:,.2f}} {unit}<extra>{escape(name)}</extra>"
                        ),
                    )
                )
        fig.update_layout(
            template="plotly_white",
            height=320,
            margin=dict(l=55, r=20, t=55, b=45),
            hovermode="x unified",
            legend=dict(orientation="h", y=1.02, yanchor="bottom"),
        )
        fig.update_xaxes(title="Elapsed time (s)", rangemode="tozero", automargin=True)
        fig.update_yaxes(title=unit, rangemode="tozero", automargin=True)
        if unit == "%":
            fig.update_yaxes(range=[0, 100])
        plot = fig.to_html(include_plotlyjs=False, full_html=False, config={"responsive": True})
        if heading == "PostgreSQL diagnostics":
            category = _PG_METRIC_GROUPS.get(key, "Other")
            searchable = escape(f"{category} {title}".lower(), quote=True)
            pg_groups.setdefault(category, []).append(
                f'<article class="plot-card pg-chart" data-run-card data-search="{searchable}">'
                f"<h3>{escape(title)}</h3>" + plot + "</article>"
            )
        else:
            card = (
                f'<article class="plot-card" data-run-card><h3>{escape(title)}</h3>{plot}</article>'
            )
            if group_map:
                time_groups.setdefault(group_map.get(key, "Other"), []).append(card)
            else:
                cards.append(card)

    if heading == "PostgreSQL diagnostics":
        if not pg_groups:
            return (
                '<div class="metric-section"><h2>PostgreSQL diagnostics</h2>'
                "<p>PostgreSQL time-series are unavailable for these runs. See the query diagnostics "
                "and captured PostgreSQL artifacts below.</p></div>"
            )
        total = sum(len(charts) for charts in pg_groups.values())
        groups_html = "".join(
            f'<section class="pg-chart-group" data-search="{escape(category.lower(), quote=True)}">'
            f'<button type="button" class="pg-group-toggle" aria-expanded="false">'
            f"{escape(category)} <span>({len(charts)} charts)</span></button>"
            f'<div class="pg-chart-group-content" hidden><div class="plot-grid">{"".join(charts)}</div></div></section>'
            for category, charts in pg_groups.items()
        )
        return (
            '<div class="metric-section pg-metrics" id="pg-metrics">'
            f"<h2>{escape(heading)}</h2><p>{escape(description)}</p>"
            '<label class="pg-filter">Find PostgreSQL charts '
            '<input type="search" class="pg-chart-filter" placeholder="e.g. locks, WAL, memory, commits" '
            'aria-label="Filter PostgreSQL charts"></label>'
            f'<p class="pg-filter-status" aria-live="polite">{total} charts in {len(pg_groups)} groups. Search to filter the chart list.</p>'
            '<p class="pg-no-results" hidden>No PostgreSQL charts match that search.</p>'
            + groups_html
            + "<script>"
            "(() => {"
            "const section = document.getElementById('pg-metrics');"
            "const input = section.querySelector('.pg-chart-filter');"
            "const groups = [...section.querySelectorAll('.pg-chart-group')];"
            "const charts = [...section.querySelectorAll('.pg-chart')];"
            "const status = section.querySelector('.pg-filter-status');"
            "const empty = section.querySelector('.pg-no-results');"
            "for (const group of groups) {"
            "const button = group.querySelector('.pg-group-toggle');"
            "const content = group.querySelector('.pg-chart-group-content');"
            "button.addEventListener('click', () => {"
            "const open = button.getAttribute('aria-expanded') !== 'true';"
            "button.setAttribute('aria-expanded', String(open)); content.hidden = !open;"
            "if (open) requestAnimationFrame(() => {"
            "for (const graph of group.querySelectorAll('.js-plotly-plot'))"
            "if (window.Plotly) window.Plotly.Plots.resize(graph);"
            "}); }); }"
            "const update = () => {"
            "const query = input.value.trim().toLowerCase(); let count = 0;"
            "for (const chart of charts) {"
            "const match = chart.dataset.search.includes(query); chart.hidden = !match;"
            "if (match) count += 1;"
            "}"
            "for (const group of groups) {"
            "const matches = [...group.querySelectorAll('.pg-chart')].filter(chart => !chart.hidden).length;"
            "group.hidden = matches === 0;"
            "const open = Boolean(query && matches);"
            "group.querySelector('.pg-group-toggle').setAttribute('aria-expanded', String(open));"
            "group.querySelector('.pg-chart-group-content').hidden = !open;"
            "}"
            "status.textContent = query ? `${count} matching chart${count === 1 ? '' : 's'}` : `${charts.length} charts in ${groups.length} groups. Choose a category to view its plots.`;"
            "empty.hidden = count !== 0;"
            "}; input.addEventListener('input', update);"
            "})();"
            "</script></div>"
        )

    if group_map:
        if not time_groups:
            return ""
        groups_html = "".join(
            f'<details class="timeline-group"><summary>{escape(category)} '
            f"<span>({len(charts)} charts)</span></summary>"
            f'<div class="plot-grid">{"".join(charts)}</div></details>'
            for category, charts in time_groups.items()
        )
        return (
            '<div class="metric-section" id="replay-timeline">'
            f"<h2>{escape(heading)}</h2><p>{escape(description)}</p>" + groups_html + "</div>"
        )

    if not cards:
        if empty_message:
            return (
                f'<div class="metric-section"><h2>{escape(heading)}</h2>'
                f"<p>{escape(description)}</p><p>{escape(empty_message)}</p></div>"
            )
        return ""

    return (
        f'<div class="metric-section"><h2>{escape(heading)}</h2>'
        f'<p>{escape(description)}</p><div class="plot-grid">' + "".join(cards) + "</div></div>"
    )
