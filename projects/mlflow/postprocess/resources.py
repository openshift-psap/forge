"""Replay-aligned Collector and Prometheus samples for Caliper."""

import json
import math
from datetime import datetime
from html import escape
from statistics import fmean

from projects.caliper.postprocess.prometheus.parser import parse_capture_group

_RUN_COLORS = ("#0072B2", "#D55E00", "#009E73", "#CC79A7", "#E69F00", "#56B4E9")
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


def read_samples(directory, paths, metrics):
    samples = {}
    collector = directory / "collector.jsonl"
    if collector.exists():
        points = [json.loads(line) for line in collector.read_text().splitlines()]
        for key in ("exported_spans_per_second", "received_spans_per_second", "queue"):
            samples[key] = [(p["seconds"], p[key]) for p in points]

    for path in paths:
        if path.name != "metrics_metadata.yaml" or path.parent.name != "prometheus_metrics":
            continue
        start = datetime.fromisoformat((directory / "replay-start.txt").read_text())
        for metric in parse_capture_group(path.parent.parent).metrics:
            if not metric.series:
                continue
            # Each query aggregates across all replicas before sampling.
            (series,) = metric.series
            points = sorted(
                ((timestamp - start).total_seconds(), value)
                for timestamp, value in zip(series.timestamps, series.values, strict=True)
                if start <= timestamp
                and (timestamp - start).total_seconds() <= metrics["elapsed_seconds"]
                and math.isfinite(value)
            )
            if not points:
                continue
            key = metric.metric_name
            samples[key] = points
            values = [value for _, value in points]
            metrics[key + "_mean"] = fmean(values)
            metrics[key + "_peak"] = max(values)
    if metrics.get("mlflow_cpu_mean", 0) > 0:
        metrics["spans_per_cpu_second"] = (
            metrics["otel_exported_spans_per_second"] / metrics["mlflow_cpu_mean"]
        )
    return samples


def utilization_table(rows, labels):
    columns = (
        ("MLflow mean CPU · cores", "mlflow_cpu_mean"),
        ("MLflow peak memory · GiB", "mlflow_memory_peak"),
        ("PostgreSQL mean CPU · cores", "pg_cpu_mean"),
        ("PostgreSQL peak memory · GiB", "pg_memory_peak"),
        ("Spans per CPU-second", "spans_per_cpu_second"),
        ("MLflow OTLP p95 · ms", "mlflow_otlp_p95_peak"),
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
    missing = [title for title, key, _ in metrics if not any(samples.get(key) for samples in rows)]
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
    """Render MLflow and PostgreSQL CPU and memory charts for the resource page."""
    metrics = [
        ("MLflow CPU · cores", "mlflow_cpu", "cores"),
        ("PostgreSQL CPU · cores", "pg_cpu", "cores"),
        ("MLflow working set · GiB", "mlflow_memory", "GiB"),
        ("PostgreSQL working set · GiB", "pg_memory", "GiB"),
    ]
    return _time_series_section(
        rows,
        labels,
        metrics,
        "Resource utilization",
        "CPU and memory over elapsed replay time. Each plot uses a separate scale.",
    )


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


def postgresql_details(rows, labels):
    """Embed compact PostgreSQL query and lock snapshots in expandable report sections."""
    from html import escape

    details = {
        "pg_stat_statements.txt": "Top PostgreSQL statements",
        "pg_stat_statements_detail.csv": "Statement I/O, timing and WAL detail",
        "pg_span_content_reads.txt": "MLflow span content reads",
        "pg_lock_summary.txt": "Lock wait summary",
        "pg_live_locks.jsonl": "Lock waits and blocking query IDs during replay",
        "pg_lock_waits.txt": "Blocked and blocking statements after replay",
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
            groups.append(
                f'<details class="pg-snapshot" data-search="{escape((title + " " + filename).lower(), quote=True)}">'
                f"<summary>{escape(title)}</summary>"
                f"<pre>{escape(content + suffix)}</pre></details>"
            )
        if groups:
            sections.append(
                f'<details class="pg-cell" data-search="{escape(label.lower(), quote=True)}">'
                f"<summary>{escape(label)}</summary>" + "".join(groups) + "</details>"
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
        "pg_lock_summary.txt",
        "pg_live_locks.jsonl",
        "pg_lock_waits.txt",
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
        if not any(samples.get(key) for samples in rows):
            continue
        fig = go.Figure()
        for index, (samples, label) in enumerate(zip(rows, labels, strict=True)):
            points = samples.get(key)
            if not points:
                continue
            x, y = zip(*points, strict=True)
            fig.add_trace(
                go.Scatter(
                    x=x,
                    y=y,
                    name=label,
                    mode="lines+markers",
                    line={"color": _RUN_COLORS[index % len(_RUN_COLORS)], "width": 2},
                    marker={"size": 5},
                    hovertemplate=f"%{{x:.0f}}s<br>%{{y:,.2f}} {unit}<extra>{escape(label)}</extra>",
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
                f'<article class="plot-card pg-chart" data-search="{searchable}">'
                f"<h3>{escape(title)}</h3>" + plot + "</article>"
            )
        else:
            card = f'<article class="plot-card"><h3>{escape(title)}</h3>{plot}</article>'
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
