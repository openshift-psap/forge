"""MLflow replay results for Forge Caliper."""

import csv
import json
from datetime import UTC, datetime
from html import escape
from pathlib import Path
from statistics import fmean

from projects.caliper.engine.kpi import KpiCatalogEntry, KpiComputationStatus, KpiRecord
from projects.caliper.engine.kpi.analyze import AnalysisConfig
from projects.caliper.engine.model import (
    ParseResult,
    PostProcessingPlugin,
    ReportFile,
    UnifiedResultRecord,
)
from projects.caliper.postprocess.helpers.visualization_utils import (
    create_report_filename,
    create_report_title_display,
)
from projects.caliper.postprocess.prometheus.report import assemble_report
from projects.mlflow.postprocess.resources import (
    cluster_pod_timeline,
    cluster_timeline,
    mlflow_otlp_internal_timeline,
    networking_sections,
    postgresql_details,
    postgresql_timeline,
    read_postgresql_diagnostics,
    read_samples,
    replay_labels,
    resource_timeline,
    run_filter_script,
    run_selector,
    storage_sections,
    timeline,
    utilization_table,
)

REPORT_TITLE = "MLflow Trace Replay"

# Inline Plotly scripts can measure the first card before auto-fit lays out its
# siblings. Observe the final width, including when a hidden chart becomes visible.
_PLOT_RESIZE_SCRIPT = """
<script>
(() => {
  if (!window.Plotly) return;
  function fit(plot) {
    const canvas = plot.querySelector(".main-svg");
    if (plot.clientWidth && canvas && canvas.clientWidth !== plot.clientWidth) {
      Plotly.relayout(plot, {autosize: true});
    }
  }
  const observer = window.ResizeObserver && new ResizeObserver(entries => {
    for (const entry of entries) fit(entry.target);
  });
  for (const plot of document.querySelectorAll(".plot-card .js-plotly-plot")) {
    fit(plot);
    if (observer) observer.observe(plot);
  }
})();
</script>
"""

REGRESSION_THRESHOLDS = {
    "delivery_percent": {"max_absolute_regression": 5},
    "mlflow_memory_peak": {"max_relative_regression": 0.15},
    "mlflow_otlp_replay_p50_ms": {"max_relative_regression": 0.15},
    "mlflow_otlp_replay_p95_ms": {"max_relative_regression": 0.15},
    "mlflow_cpu_peak": {"max_relative_regression": 0.15},
    "spans_per_second": {"max_relative_regression": 0.10},
    "pg_lock_waiters_mean": {"max_absolute_regression": 1},
}

KPIS = {
    "spans_per_second": ("Active replay spans per second", "spans/s", True),
    "mlflow_otlp_replay_p50_ms": ("OTLP replay p50", "ms", False),
    "mlflow_otlp_replay_p95_ms": ("OTLP replay p95", "ms", False),
    "otel_drain_seconds": ("Observed Collector drain duration", "s", False),
    "otel_queue_utilization_p95": ("Collector queue utilization p95", "%", False),
    "pg_cpu_mean": ("PostgreSQL mean CPU", "cores", False),
    "pg_lock_contention_percent": ("PostgreSQL samples with lock waits", "%", False),
    "pg_sql_ms_per_span": ("PostgreSQL execution time per delivered span", "ms/span", False),
    "total_exported_spans_per_second": ("Total exported spans per second", "spans/s", True),
    "mlflow_cpu_mean": ("MLflow mean CPU", "cores", False),
    "mlflow_cpu_peak": ("MLflow peak CPU", "cores", False),
    "mlflow_memory_peak": ("MLflow peak working set", "GiB", False),
    "spans_per_cpu_second": ("MLflow CPU efficiency", "spans/CPU-s", True),
    "delivery_percent": ("Spans delivered", "%", True),
    "otel_undelivered_spans": ("Undelivered spans", "spans", False),
    "otel_failed_spans": ("Failed exports", "spans", False),
    "k6_batch_p95_ms": ("Agent to Collector p95", "ms", False),
    "k6_lag_p95_ms": ("Agent scheduling lag p95", "ms", False),
    "pg_lock_waiters_mean": ("PostgreSQL mean lock waiters", "sessions", False),
    "pg_lock_waiters_peak": ("PostgreSQL peak lock waiters", "sessions", False),
    "pg_deadlocks_peak": ("PostgreSQL peak deadlocks per minute", "deadlocks/min", False),
    "pg_cache_hit_mean": ("PostgreSQL mean shared buffer hit ratio", "%", True),
}

analysis_config = AnalysisConfig(
    comparison_labels=["image_id", "upstream_ref"],
    ignored_labels=["image"],
    sorting_labels=["mode", "agents", "replicas", "workers"],
    regression_config={
        "kpis": REGRESSION_THRESHOLDS,
        "max_baseline_points": 5,
        "SCALAR_RELATIVE_CHANGE": {
            "min_baseline_points": 1,
            "use_median": True,
            "directional": True,
        },
    },
)


class ReplayPlugin(PostProcessingPlugin):
    def parse(self, nodes):
        records = []
        warnings = []
        for node in nodes:
            files = [
                p
                for p in node.artifact_paths
                if p.name == "metrics.json" and "run_k6_workload" in p.parent.name
            ]
            if len(files) != 1:
                warnings.append(f"{node.test_path}: expected one replay metrics file")
                continue
            labels = dict(node.test_labels.get("labels", node.test_labels))
            directory = files[0].parent
            server = directory / "server.json"
            if server.exists():
                labels.update(json.loads(server.read_text()))
            metrics = json.loads(files[0].read_text())
            metrics.setdefault(
                "otel_undelivered_spans",
                max(
                    int(metrics.get("expected_spans", 0))
                    - int(metrics.get("otel_exported_spans", 0)),
                    0,
                ),
            )
            labels.update(replay_labels(directory, node.artifact_paths, metrics))
            replay_start = directory / "replay-start.txt"
            if replay_start.exists():
                metrics["replay_started_at"] = replay_start.read_text().strip()
            metrics["samples"] = read_samples(directory, node.artifact_paths, metrics, labels)
            missing = REGRESSION_THRESHOLDS.keys() - metrics.keys()
            if missing:
                warnings.append(
                    f"{node.test_path}: unavailable regression KPIs: {', '.join(sorted(missing))}"
                )
            metrics["postgresql_diagnostics"] = read_postgresql_diagnostics(node.artifact_paths)
            records.append(
                UnifiedResultRecord(
                    test_base_path=str(node.test_path),
                    distinguishing_labels=labels,
                    metrics=metrics,
                )
            )
        return ParseResult(records=records, warnings=warnings)

    def kpi_catalog(self):
        return [
            KpiCatalogEntry(kpi_id=key, name=name, unit=unit, higher_is_better=higher)
            for key, (name, unit, higher) in KPIS.items()
        ]

    def compute_kpis(self, model):
        records = model.unified_result_records
        timestamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        kpis = [
            KpiRecord(
                kpi_id=k,
                run_id=r.test_base_path,
                timestamp=r.metrics.get("replay_started_at", timestamp),
                labels=r.distinguishing_labels,
                higher_is_better=higher,
                is_curve=False,
                value=float(r.metrics[k]),
                unit=unit,
            )
            for r in records
            for k, (_, unit, higher) in KPIS.items()
            if k in r.metrics
        ]
        return kpis, KpiComputationStatus.success_status(len(kpis), len(records))

    def export_dashboard_csv(self, model, output_path):
        kpis, _ = self.compute_kpis(model)
        with output_path.open("w", newline="", encoding="utf-8") as csv_file:
            writer = csv.writer(csv_file)
            writer.writerow(["kpi_id", "value", "timestamp", "labels"])
            for kpi in kpis:
                writer.writerow(
                    [kpi.kpi_id, kpi.value, kpi.timestamp, json.dumps(kpi.labels, sort_keys=True)]
                )
        return str(output_path)

    def visualize(
        self,
        model,
        output_dir,
        report_ids=None,
        group_id=None,
        visualize_config=None,
        plugin_settings=None,
    ):
        import plotly.graph_objects as go

        rows = [{**r.distinguishing_labels, **r.metrics} for r in model.unified_result_records]
        if not rows:
            raise ValueError("No MLflow replay metrics to report")
        label_keys = list(
            dict.fromkeys(
                key
                for record in model.unified_result_records
                for key in record.distinguishing_labels
            )
        )
        legend_keys = (plugin_settings or {}).get("legend_keys") or [
            "agents",
            "replicas",
            "workers",
        ]

        def sort_value(value):
            try:
                return (0, float(value))
            except (TypeError, ValueError):
                return (1, str(value))

        rows.sort(key=lambda row: tuple(sort_value(row.get(key, "")) for key in legend_keys))
        samples = [row.pop("samples", {}) for row in rows]
        builds = list(
            dict.fromkeys((row.get("image", "Unknown"), row.get("image_id", "")) for row in rows)
        )
        if len(builds) > 1:
            for row in rows:
                row["build"] = (
                    builds.index((row.get("image", "Unknown"), row.get("image_id", ""))) + 1
                )
            legend_keys = ["build", *legend_keys]
            label_keys.append("build")
        root = Path(output_dir) / "global" / "mlflow"
        root.mkdir(parents=True, exist_ok=True)
        fieldnames = list(dict.fromkeys(key for row in rows for key in row))
        with (root / "matrix.csv").open("w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)

        def cell_label(row):
            keys = list(dict.fromkeys([*legend_keys, *label_keys]))
            keys = [
                key
                for key in keys
                if key in row and key in label_keys and key not in ("image", "image_id", "mode")
            ]
            preferred = [
                key for key in keys if key in (plugin_settings or {}).get("group_keys", [])
            ]
            ordered = list(dict.fromkeys([*preferred, *keys]))
            return " · ".join(f"{key}={row[key]}" for key in ordered) or "Benchmark run"

        labels = [cell_label(row) for row in rows]
        failures = [
            int(row.get("otel_failed_spans", 0))
            + int(row.get("otel_refused_spans", 0))
            + int(row.get("otel_enqueue_failures", 0))
            + int(row.get("k6_span_errors", 0))
            + int(row.get("k6_dropped_spans", 0))
            for row in rows
        ]
        peak_row = max(rows, key=lambda row: float(row.get("total_exported_spans_per_second", 0)))
        peak = float(peak_row.get("total_exported_spans_per_second", 0))
        agent_runs = {}
        for row in rows:
            version = str(row.get("upstream_ref") or row.get("image_id") or "single build")
            agent_count = str(row.get("agents", "—"))
            agent_runs.setdefault((agent_count, version), []).append(row)

        def agent_sort(value):
            try:
                return (0, int(value))
            except (TypeError, ValueError):
                return (1, value)

        agent_result_cards = []
        for (agent_count, version), runs in sorted(
            agent_runs.items(), key=lambda item: (agent_sort(item[0][0]), item[0][1])
        ):
            mean_delivery = fmean(float(run.get("delivery_percent", 0)) for run in runs)
            mean_throughput = fmean(
                float(run.get("total_exported_spans_per_second", 0)) for run in runs
            )
            short_version = version[:8] if len(version) > 12 else version
            agent_result_cards.append(
                '<article class="agent-result-card">'
                f'<div class="card-label">{escape(agent_count)} agents · {escape(short_version)}</div>'
                f"<strong>{mean_delivery:.1f}%</strong>"
                f'<div class="muted">mean delivery · {mean_throughput:,.1f} spans/s mean · '
                f"{len(runs)} run{'s' if len(runs) != 1 else ''}</div></article>"
            )

        cards = [
            ("Configurations", f"{len(rows)}", f"{len(agent_runs)} agent/version groups"),
            (
                "Peak export throughput",
                f"{peak:,.2f} spans/s",
                f"at {peak_row.get('agents', '—')} agents",
            ),
            ("Recorded errors", f"{sum(failures):,}", "k6 and Collector counters"),
        ]
        card_html = "".join(
            f'<article class="card"><div class="card-label">{escape(title)}</div><strong>{escape(value)}</strong><div class="muted">{escape(note)}</div></article>'
            for title, value, note in cards
        )

        def distinct_label(key):
            values = list(dict.fromkeys(str(row[key]) for row in rows if row.get(key) is not None))
            return ", ".join(values) if values else "—"

        image_context = "".join(
            '<div class="build-context">'
            f'<div class="build-field"><span>MLflow image</span><code>{escape(str(image))}</code></div>'
            f'<div class="build-field"><span>Image SHA</span><code>{escape(str(digest) or "Not recorded")}</code></div>'
            "</div>"
            for image, digest in builds
        )
        run_context = "".join(
            f'<div class="context-chip"><span>{escape(title)}</span>'
            f"<strong>{escape(distinct_label(key))}</strong></div>"
            for key, title in (
                ("source", "Dataset"),
                ("workers", "Workers"),
                ("replicas", "Replicas"),
                ("upstream_ref", "MLflow commits"),
            )
        )
        overview_context = (
            '<section class="overview-context" aria-label="Build and run configuration">'
            '<div class="context-heading">Build and run configuration</div>'
            f'{image_context}<div class="context-facts">{run_context}</div></section>'
        )

        candidate_label_keys = list(dict.fromkeys([*legend_keys, *label_keys]))
        varying_keys = [
            key
            for key in candidate_label_keys
            if key in rows[0]
            and key not in ("mode", "image", "image_id", "expected_spans")
            and len({str(row.get(key, "")) for row in rows}) > 1
        ]
        if not varying_keys:
            varying_keys = [
                key for key in candidate_label_keys if key in rows[0] and key in legend_keys
            ]
        run_labels = [
            " · ".join(f"{key}={row.get(key, '—')}" for key in varying_keys) or f"Run {index + 1}"
            for index, row in enumerate(rows)
        ]
        chart_labels = run_labels
        full_labels = [escape(cell_label(row)) for row in rows]
        panels = [
            (
                "Throughput · spans/s",
                {
                    "Collector export": "total_exported_spans_per_second",
                    "Agent generation": "k6_spans_per_second",
                },
            ),
            (
                "Agent latency · p95 ms",
                {"Batch to Collector": "k6_batch_p95_ms", "Scheduling lag": "k6_lag_p95_ms"},
            ),
            ("Mean CPU · cores", {"MLflow": "mlflow_cpu_mean", "PostgreSQL": "pg_cpu_mean"}),
            (
                "Peak working set · GiB",
                {"MLflow": "mlflow_memory_peak", "PostgreSQL": "pg_memory_peak"},
            ),
        ]
        panels = [
            (title, keys)
            for title, keys in panels
            if any(k in row for row in rows for k in keys.values())
        ]
        palette = {
            "Collector export": "#147D72",
            "Agent generation": "#2B6CB0",
            "Batch to Collector": "#D9822B",
            "Scheduling lag": "#B54747",
            "MLflow": "#2457A6",
            "PostgreSQL": "#C26A16",
        }
        matrix_plots = []
        for title, keys in panels:
            fig = go.Figure()
            for name, key in keys.items():
                fig.add_trace(
                    go.Bar(
                        name=name,
                        x=[row.get(key) for row in rows],
                        y=chart_labels,
                        orientation="h",
                        marker_color=palette.get(name, "#667085"),
                        customdata=full_labels,
                        legendgroup=name,
                        showlegend=True,
                        hovertemplate="%{customdata}<br>%{x:,.2f}<extra>" + name + "</extra>",
                    )
                )
            fig.update_layout(
                barmode="group",
                height=max(280, 125 + 42 * len(rows)),
                template="plotly_white",
                margin=dict(l=185, r=25, t=50, b=45),
                legend=dict(orientation="h", y=1.02, yanchor="bottom"),
            )
            fig.update_xaxes(rangemode="tozero", automargin=True, tickfont={"size": 11})
            fig.update_yaxes(autorange="reversed", automargin=True, tickfont={"size": 11})
            matrix_plots.append(
                f'<article class="plot-card"><h3>{escape(title)}</h3>'
                + fig.to_html(include_plotlyjs=False, full_html=False, config={"responsive": True})
                + "</article>"
            )

        report_name = create_report_filename(REPORT_TITLE, None)
        report_stem = Path(report_name).stem
        performance_name = f"{report_stem}_performance.html"
        resources_name = f"{report_stem}_resources.html"
        cluster_resources_name = f"{report_stem}_cluster_resources.html"
        networking_name = f"{report_stem}_networking.html"
        storage_name = f"{report_stem}_storage.html"
        postgresql_name = f"{report_stem}_postgresql.html"
        otlp_internal_name = f"{report_stem}_otlp_internal.html"
        matrix_comparison = (
            '<div class="metric-section" id="matrix-comparison"><h2>Matrix comparison</h2>'
            "<p>Each metric has its own chart and legend. Bars compare configurations; hover for the full configuration and exact value.</p>"
            '<div class="plot-grid matrix-grid">' + "".join(matrix_plots) + "</div></div>"
        )

        ratio_html = _render_scaling_comparison(rows, label_keys)

        summary = (
            '<div class="metric-section" id="overview"><h2>Matrix results</h2>'
            "<p>Delivery is grouped by concurrent agent count. Throughput and errors summarize the full matrix.</p>"
            f'<div class="cards">{card_html}</div>'
            '<h3 class="subsection-title">Delivery by agent count</h3>'
            f'<div class="agent-results">{"".join(agent_result_cards)}</div></div>'
        )
        page_files = [
            ("Overview", report_name),
            ("Replay performance", performance_name),
            ("SUT Resource utilization", resources_name),
            ("Cluster resources", cluster_resources_name),
            ("Networking", networking_name),
            ("Storage", storage_name),
            ("PostgreSQL", postgresql_name),
            ("MLflow OTLP internals", otlp_internal_name),
        ]

        def page_navigation(active_title, filter_labels=None):
            links = []
            for title, filename in page_files:
                current = title == active_title
                current_attr = ' aria-current="page"' if current else ""
                active_class = ' class="active"' if current else ""
                links.append(
                    f'<a href="{escape(filename, quote=True)}"{active_class}{current_attr}>'
                    f"{escape(title)}</a>"
                )
            if filter_labels is not None:
                links.append(run_selector(filter_labels))
            return '<nav class="report-nav" aria-label="Report pages">' + "".join(links) + "</nav>"

        overview_sections = [summary, matrix_comparison, ratio_html]
        performance_sections = [timeline(samples, run_labels)]
        resource_sections = [
            '<div class="metric-section"><h2>Resource summary</h2>'
            + utilization_table(rows, labels)
            + "</div>",
            resource_timeline(samples, run_labels),
        ]
        cluster_sections = [
            cluster_timeline(samples, run_labels),
            cluster_pod_timeline(samples, run_labels),
        ]
        networking_page_sections = networking_sections(samples, run_labels)
        storage_page_sections = storage_sections(samples, run_labels)
        postgresql_sections = [
            postgresql_timeline(samples, run_labels),
            postgresql_details(rows, run_labels, label_keys),
        ]
        otlp_internal_sections = [mlflow_otlp_internal_timeline(samples, run_labels)]
        css = """
        body { max-width: 1500px; margin: 0 auto; padding: 24px; color: #15253b; background: #f5f7fa; }
        h1 { color: #10233d; margin-top: 8px; } h2 { color: #10233d; }
        .report-nav { position:sticky; top:0; z-index:5; display:flex; flex-wrap:wrap; gap:8px; padding:10px 0; background:rgba(245,247,250,.96); backdrop-filter:blur(8px); }
        .report-nav a { padding:8px 13px; border:1px solid #d6e0eb; border-radius:18px; background:#fff; color:#28557e; font-size:13px; text-decoration:none; white-space:nowrap; }
        .report-nav a:hover, .report-nav a.active { background:#e4eff8; border-color:#a9c5dd; color:#173f62; }
        .run-filter { display:flex; align-items:center; gap:6px; margin-left:auto; color:#43546a; font-size:12px; font-weight:600; }
        .run-filter select { max-width:min(52vw,560px); padding:7px 9px; border:1px solid #bdc9d8; border-radius:7px; background:#fff; color:#15253b; font:inherit; font-weight:400; }
        .run-filter-status { color:#596a80; font-size:12px; }
        .metric-section { background: white; border: 1px solid #dce3ec; border-radius: 12px; padding: 22px; margin: 20px 0; }
        .plot-grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,440px),1fr)); gap:16px; }
        .matrix-grid { grid-template-columns:repeat(2,minmax(0,1fr)); }
        .plot-card { min-width:0; border:1px solid #e0e6ee; border-radius:9px; padding:12px; }
        .plot-card h3 { margin:4px 8px 0; font-size:16px; color:#263d5a; }
        @media (max-width: 900px) { .matrix-grid, .build-context { grid-template-columns:1fr; } }
        .cards { display: grid; grid-template-columns: repeat(auto-fit,minmax(190px,1fr)); gap: 14px; }
        .card { background: #f7f9fc; border: 1px solid #e0e6ee; border-radius: 9px; padding: 14px; }
        .card-label { color: #596a80; font-size: 13px; } .card strong { display:block; font-size:25px; margin: 5px 0; }
        .muted { color:#596a80; font-size:12px; } .table-scroll { overflow:auto; }
        .overview-context { margin:12px 0 18px; overflow:hidden; border:1px solid #d7e0ea; border-radius:10px; background:#fff; box-shadow:0 1px 2px rgba(16,35,61,.04); }
        .context-heading { padding:10px 16px; border-bottom:1px solid #e1e7ee; background:#f7f9fc; color:#43546a; font-size:12px; font-weight:700; letter-spacing:.04em; text-transform:uppercase; }
        .build-context { display:grid; grid-template-columns:minmax(220px,1fr) minmax(300px,1.5fr); gap:14px; padding:14px 16px; }
        .build-field { display:grid; align-content:start; gap:6px; min-width:0; }
        .build-field span, .context-chip span { color:#6b7b8f; font-size:11px; font-weight:700; letter-spacing:.04em; text-transform:uppercase; }
        .build-field code { display:block; min-width:0; padding:8px 10px; border:1px solid #e3e9f0; border-radius:6px; background:#fafbfd; color:#243b53; font-size:12px; line-height:1.45; overflow-wrap:anywhere; }
        .context-facts { display:flex; flex-wrap:wrap; gap:10px; padding:0 16px 14px; }
        .context-chip { display:grid; gap:4px; min-width:105px; padding:8px 11px; border:1px solid #e1e7ee; border-radius:7px; background:#fff; }
        .context-chip strong { color:#263d5a; font-size:13px; font-weight:600; }
        .agent-results { display:grid; grid-template-columns:repeat(auto-fit,minmax(210px,1fr)); gap:12px; }
        .agent-result-card { padding:14px; border:1px solid #dce3ec; border-radius:9px; background:#f9fbfd; }
        .agent-result-card strong { display:block; margin:4px 0; color:#173f62; font-size:26px; }
        .subsection-title { margin:20px 0 10px; color:#263d5a; font-size:16px; }
        details { margin: 8px 0; border: 1px solid #e0e6ee; border-radius: 6px; padding: 9px 12px; }
        summary { cursor: pointer; color: #263d5a; font-weight: 600; }
        .timeline-group { background:#fff; }
        .timeline-group > summary { padding:4px 2px; }
        .timeline-group > summary span { color:#66768a; font-size:12px; font-weight:400; }
        .report-disclosure > summary { padding:4px 2px; }
        .pg-query-diagnostics summary { font-weight:400; font-size:14px; overflow-wrap:anywhere; }
        .pg-cell > summary { font-size:16px; color:#174b79; }
        .pg-cell > summary span { margin-left:10px; font-size:13px; color:#596a80; }
        .pg-config dl { display:grid; grid-template-columns:minmax(0, 12em) minmax(0, 1fr); gap:6px 12px; font-size:13px; overflow-wrap:anywhere; }
        .pg-config dt { color:#596a80; }
        .pg-config dd { margin:0; }
        .pg-snapshot pre { font-weight:400; line-height:1.55; margin-bottom:0; }
        .pg-snapshot pre.pg-aligned { white-space:pre; overflow-wrap:normal; }
        .pg-filter { display:grid; gap:6px; max-width:520px; color:#43546a; font-size:13px; font-weight:600; }
        .pg-filter input { box-sizing:border-box; width:100%; padding:9px 11px; border:1px solid #bdc9d8; border-radius:7px; color:#15253b; font:inherit; font-weight:400; }
        .pg-filter input:focus { outline:2px solid #75a9d6; outline-offset:1px; }
        .pg-filter-status { color:#596a80; font-size:12px; margin:8px 0; }
        .pg-chart-group { margin:10px 0; border:1px solid #d5dee9; border-radius:7px; background:#f8fafc; overflow:hidden; }
        .pg-group-toggle { display:flex; justify-content:space-between; align-items:center; gap:12px; width:100%; border:0; text-align:left; cursor:pointer; color:#263d5a; font:inherit; }
        .pg-group-toggle { padding:12px 14px; background:#f8fafc; font-size:15px; font-weight:600; }
        .pg-group-toggle span { color:#66768a; font-size:12px; font-weight:400; }
        .pg-group-toggle::after { content:'+'; color:#55708d; font-size:18px; font-weight:400; }
        .pg-group-toggle[aria-expanded='true']::after { content:'−'; }
        .pg-group-toggle:hover { background:#eef4fa; }
        .pg-chart-group-content { padding:8px 12px 12px; border-top:1px solid #e0e6ee; }
        .pg-chart { min-width:0; border:1px solid #e0e6ee; border-radius:7px; background:white; padding:0 10px; }
        .plot-card[hidden], .pg-chart[hidden], .pg-chart-group[hidden], .pg-chart-group-content[hidden], .pg-cell[hidden], .pg-snapshot[hidden] { display:none; }
        pre { max-height: 480px; overflow: auto; white-space: pre-wrap; overflow-wrap: anywhere; background:#f7f9fc; padding:12px; border-radius:6px; font-size:12px; }
        table { border-collapse:collapse; min-width:100%; font-variant-numeric:tabular-nums; }
        th,td { border-bottom:1px solid #dce3ec; text-align:right; white-space:nowrap; padding:10px; }
        th { background:#f4f7fb; color:#43546a; } th:first-child,td:first-child { text-align:left; }
        a { color:#075da8; }
        """
        page_sections = {
            "Overview": overview_sections,
            "Replay performance": performance_sections,
            "SUT Resource utilization": resource_sections,
            "Cluster resources": cluster_sections,
            "Networking": networking_page_sections,
            "Storage": storage_page_sections,
            "PostgreSQL": postgresql_sections,
            "MLflow OTLP internals": otlp_internal_sections,
        }
        filter_pages = {"Cluster resources", "Networking", "Storage"}
        reports = []
        for page_title, filename in page_files:
            display_title = create_report_title_display(f"{REPORT_TITLE} — {page_title}")
            sections = [
                page_navigation(
                    page_title,
                    run_labels if page_title in filter_pages else None,
                ),
                overview_context,
                *page_sections[page_title],
            ]
            if page_title in filter_pages:
                sections.append(run_filter_script())
            sections.append(_PLOT_RESIZE_SCRIPT)
            html = assemble_report(
                display_title,
                sections,
                extra_css=css,
            )
            (root / filename).write_text(html, encoding="utf-8")
            reports.append(
                ReportFile(
                    source="mlflow",
                    scope="global",
                    title=f"{REPORT_TITLE} — {page_title}",
                    path=f"global/mlflow/{filename}",
                )
            )
        return reports


def get_plugin():
    return ReplayPlugin()


def _render_scaling_comparison(rows, label_keys):
    import plotly.graph_objects as go

    # The replay span total scales with agent count, even for an identical dataset.
    fixed_keys = [key for key in label_keys if key not in ("agents", "expected_spans")]
    groups = {}
    for row in rows:
        try:
            agents = int(row["agents"])
        except (KeyError, TypeError, ValueError):
            continue
        group_key = tuple(str(row.get(key, "")) for key in fixed_keys)
        groups.setdefault(group_key, {}).setdefault(agents, []).append(
            float(row.get("total_exported_spans_per_second", 0))
        )

    plots = []
    for group_key, agent_rates in groups.items():
        points = sorted((agent, fmean(rates)) for agent, rates in agent_rates.items())
        if len(points) < 2:
            continue
        agents = [agent for agent, _ in points]
        measured = [rate for _, rate in points]
        baseline_agents, baseline_rate = points[0]
        linear = [baseline_rate * agent / baseline_agents for agent in agents]
        config = [
            f"{key}={value}"
            for key, value in zip(fixed_keys, group_key, strict=True)
            if value and len({str(row.get(key, "")) for row in rows}) > 1
        ]
        chart_title = " · ".join(config) or "Same worker and replica settings"
        fig = go.Figure()
        fig.add_trace(
            go.Scatter(
                x=agents,
                y=linear,
                mode="lines+markers",
                name=f"Linear from {baseline_agents}-agent run",
                line={"color": "#667085", "width": 2, "dash": "dash"},
                marker={"size": 8},
                hovertemplate="%{x} agents<br>%{y:,.2f} spans/s<extra>Linear expectation</extra>",
            )
        )
        fig.add_trace(
            go.Scatter(
                x=agents,
                y=measured,
                mode="lines+markers+text",
                name="Measured export throughput",
                text=[f"{rate:,.1f}" for rate in measured],
                textposition="top center",
                line={"color": "#147D72", "width": 3},
                marker={"size": 9},
                hovertemplate="%{x} agents<br>%{y:,.2f} spans/s<extra>Measured</extra>",
            )
        )
        fig.update_layout(
            template="plotly_white",
            height=380,
            margin=dict(l=65, r=25, t=30, b=60),
            hovermode="x unified",
            legend=dict(orientation="h", y=-0.2),
        )
        fig.update_xaxes(title="Concurrent agents", tickmode="array", tickvals=agents)
        fig.update_yaxes(title="Export throughput · spans/s", rangemode="tozero")
        plots.append(
            f'<article class="plot-card"><h3>{escape(chart_title)}</h3>'
            + fig.to_html(include_plotlyjs=False, full_html=False, config={"responsive": True})
            + "</article>"
        )

    if not plots:
        return (
            '<div class="metric-section" id="agent-scaling"><h2>Agent scaling</h2>'
            "<p>Scaling requires at least two agent counts with the same build, dataset and deployment settings.</p></div>"
        )
    return (
        '<div class="metric-section" id="agent-scaling"><h2>Agent scaling</h2>'
        "<p>The dashed line shows ideal linear scaling from the lowest agent count. The solid line shows measured Collector export throughput.</p>"
        '<div class="plot-grid scaling-grid">' + "".join(plots) + "</div></div>"
    )
