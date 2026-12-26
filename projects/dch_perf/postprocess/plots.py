"""DCH plots — extracted from plugin.py (SRP)."""

from __future__ import annotations

import html as html_lib
import json
import logging
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger(__name__)

try:
    from projects.caliper.engine.model import UnifiedRunModel  # type: ignore

    HAS_CALIPER = True
except Exception:
    HAS_CALIPER = False

    class UnifiedRunModel:  # type: ignore[no-redef]
        unified_result_records: list = []  # type: ignore


def _write_simple_html(output_file: Path, title: str, body: str) -> str:
    output_file.parent.mkdir(parents=True, exist_ok=True)
    doc = f"<!DOCTYPE html><html><head><meta charset='utf-8'/><title>{html_lib.escape(title)}</title><style>body{{font-family:system-ui;margin:1.2rem}}table{{border-collapse:collapse}}td,th{{border:1px solid #ccc;padding:.4rem .6rem}}h1{{font-size:1.3rem}}</style></head><body>{body}</body></html>"
    output_file.write_text(doc, encoding="utf-8")
    return str(output_file)


def _iso_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


class ThroughputChartPlot:
    @staticmethod
    def generate(model, output_dir: Path) -> str:
        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        output_file = output_dir / "throughput_chart.html"
        xs, ys = [], []
        for r in getattr(model, "unified_result_records", []):
            label = str(
                r.distinguishing_labels.get("scenario")
                or r.distinguishing_labels.get("cell")
                or r.test_base_path
                or r.distinguishing_labels.get("run_id")
                or "unknown"
            )
            raw = r.metrics.get("throughput", r.metrics.get("tps", 0))
            try:
                y = float(raw)
            except Exception:
                y = 0.0
            xs.append(label)
            ys.append(y)
        title = "Throughput by scenario"
        if not xs:
            return _write_simple_html(
                output_file, title, "<h1>Throughput by scenario</h1><p>No data.</p>"
            )
        try:
            import plotly.graph_objects as go  # type: ignore

            fig = go.Figure(
                data=[go.Bar(x=xs, y=ys, text=[f"{v:.1f}" for v in ys], textposition="outside")]
            )
            fig.update_layout(title=title, xaxis_title="Scenario", yaxis_title="Throughput (tps)")
            try:
                from projects.caliper.postprocess.helpers.visualization_utils import (
                    write_full_page_html,  # type: ignore
                )

                if write_full_page_html(fig, str(output_file), title):
                    return str(output_file)
            except Exception:
                pass
            fig.write_html(str(output_file), include_plotlyjs="cdn")
            return str(output_file)
        except Exception as exc:
            logger.debug("plotly throughput fallback: %s", exc)
            rows = "".join(
                f"<tr><td>{html_lib.escape(str(x))}</td><td>{y:.2f}</td></tr>"
                for x, y in zip(xs, ys, strict=False)
            )
            return _write_simple_html(
                output_file,
                title,
                f"<h1>{html_lib.escape(title)}</h1><table><tr><th>scenario</th><th>tps</th></tr>{rows}</table>",
            )


class LatencyChartPlot:
    @staticmethod
    def generate(model, output_dir: Path) -> str:
        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        output_file = output_dir / "latency_chart.html"
        xs, ys = [], []
        for r in getattr(model, "unified_result_records", []):
            label = str(
                r.distinguishing_labels.get("scenario")
                or r.distinguishing_labels.get("cell")
                or r.test_base_path
                or "unknown"
            )
            raw = r.metrics.get("latency_p95_ms", r.metrics.get("p95_ms", r.metrics.get("p95")))
            if raw is None:
                continue
            try:
                y = float(raw)
            except Exception:
                continue
            xs.append(label)
            ys.append(y)
        title = "Latency p95 by scenario"
        if not xs:
            return _write_simple_html(
                output_file, title, "<h1>Latency p95 by scenario</h1><p>No p95 data.</p>"
            )
        try:
            import plotly.graph_objects as go  # type: ignore

            fig = go.Figure(data=[go.Bar(x=xs, y=ys, marker_color="orange")])
            fig.update_layout(title=title, xaxis_title="Scenario", yaxis_title="p95 (ms)")
            try:
                from projects.caliper.postprocess.helpers.visualization_utils import (
                    write_full_page_html,  # type: ignore
                )

                if write_full_page_html(fig, str(output_file), title):
                    return str(output_file)
            except Exception:
                pass
            fig.write_html(str(output_file), include_plotlyjs="cdn")
            return str(output_file)
        except Exception as exc:
            logger.debug("plotly latency fallback: %s", exc)
            rows = "".join(
                f"<tr><td>{html_lib.escape(str(x))}</td><td>{y:.2f} ms</td></tr>"
                for x, y in zip(xs, ys, strict=False)
            )
            return _write_simple_html(
                output_file,
                title,
                f"<h1>{html_lib.escape(title)}</h1><table><tr><th>scenario</th><th>p95 ms</th></tr>{rows}</table>",
            )


class ThrottlingChartPlot:
    @staticmethod
    def generate(model, output_dir: Path) -> str:
        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        output_file = output_dir / "throttling_chart.html"
        xs, ys = [], []
        for r in getattr(model, "unified_result_records", []):
            label = str(
                r.distinguishing_labels.get("scenario")
                or r.distinguishing_labels.get("cell")
                or r.test_base_path
                or "unknown"
            )
            raw = r.metrics.get("throttled_pct", r.metrics.get("cpu_throttled_pct"))
            ys_val = 0.0 if raw is None else float(raw) if isinstance(raw, (int, float)) else 0.0
            try:
                ys_val = float(raw) if raw is not None else 0.0
            except Exception:
                ys_val = 0.0
            xs.append(label)
            ys.append(ys_val)
        title = "Throttling (CPU throttled %) by scenario"
        if not xs:
            return _write_simple_html(
                output_file, title, "<h1>Throttling by scenario</h1><p>No data.</p>"
            )
        all_zero = all(v == 0.0 for v in ys)
        try:
            import plotly.graph_objects as go  # type: ignore

            colors = ["red" if v > 5 else "green" for v in ys]
            fig = go.Figure(data=[go.Bar(x=xs, y=ys, marker_color=colors)])
            fig.update_layout(title=title, xaxis_title="Scenario", yaxis_title="Throttled %")
            if all_zero:
                fig.add_annotation(
                    text="No throttling detected (all 0%)",
                    xref="paper",
                    yref="paper",
                    x=0.5,
                    y=0.5,
                    showarrow=False,
                )
            try:
                from projects.caliper.postprocess.helpers.visualization_utils import (
                    write_full_page_html,  # type: ignore
                )

                if write_full_page_html(fig, str(output_file), title):
                    return str(output_file)
            except Exception:
                pass
            fig.write_html(str(output_file), include_plotlyjs="cdn")
            return str(output_file)
        except Exception as exc:
            logger.debug("plotly throttling fallback: %s", exc)
            rows = "".join(
                f"<tr><td>{html_lib.escape(str(x))}</td><td>{y:.1f}%</td></tr>"
                for x, y in zip(xs, ys, strict=False)
            )
            note = "<p><em>No throttling detected.</em></p>" if all_zero else ""
            return _write_simple_html(
                output_file,
                title,
                f"<h1>{html_lib.escape(title)}</h1>{note}<table><tr><th>scenario</th><th>throttled %</th></tr>{rows}</table>",
            )


class SummaryTablePlot:
    @staticmethod
    def generate(model, output_dir: Path) -> str:
        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        output_file = output_dir / "summary_table.html"
        records = list(getattr(model, "unified_result_records", []) or [])
        rows_html: list[str] = []
        for r in records:
            cell = html_lib.escape(str(r.distinguishing_labels.get("cell", "")))
            arm = html_lib.escape(str(r.distinguishing_labels.get("arm", "")))
            conc = html_lib.escape(str(r.distinguishing_labels.get("concurrency", "")))
            run_id = html_lib.escape(str(r.distinguishing_labels.get("run_id", r.test_base_path)))
            tps = r.metrics.get("throughput", r.metrics.get("tps", ""))
            p95 = r.metrics.get("p95_ms", r.metrics.get("latency_p95_ms", ""))
            err = r.metrics.get("error_rate", "")
            overhead = r.metrics.get("overhead_p95_pct", "")
            tps_s = (
                f"{float(tps):.1f}" if isinstance(tps, (int, float)) else html_lib.escape(str(tps))
            )
            p95_s = (
                f"{float(p95):.1f}" if isinstance(p95, (int, float)) else html_lib.escape(str(p95))
            )
            err_s = (
                f"{float(err):.2%}"
                if isinstance(err, (int, float)) and err != ""
                else html_lib.escape(str(err))
            )
            overhead_s = (
                f"{float(overhead):+.1f}%"
                if isinstance(overhead, (int, float)) and overhead != ""
                else html_lib.escape(str(overhead))
            )
            rows_html.append(
                f"<tr><td>{run_id}</td><td>{cell}</td><td>{arm}</td><td>{conc}</td><td>{tps_s}</td><td>{p95_s}</td><td>{err_s}</td><td>{overhead_s}</td></tr>"
            )
        pairing_note = ""
        try:
            from dch_perf.analysis import pair_dataset  # type: ignore
            from dch_perf.analysis.dataset import Dataset, Quarantine  # type: ignore

            base_dir = Path(getattr(model, "base_directory", "") or ".")
            for cand in [base_dir / "runs", base_dir, Path("forge-artifacts") / "runs"]:
                if cand.exists():
                    ds = Dataset.load(str(cand), quarantine=Quarantine() if Quarantine else None)  # type: ignore
                    if ds and getattr(ds, "runs", []):
                        pairing = pair_dataset(ds)  # type: ignore
                        summ = pairing.summary() if hasattr(pairing, "summary") else {}
                        if summ:
                            pairing_note = f"<h2>Pairing summary (overhead)</h2><pre>{html_lib.escape(json.dumps(summ, indent=2))}</pre>"
                        break
        except Exception as exc:
            logger.debug("pairing headline skipped: %s", exc)
        table = (
            "<h1>DCH Perf — Forge Campaign Report</h1>"
            f"<p>Runs: {len(records)} &nbsp; Generated: {html_lib.escape(_iso_now())}</p>"
            f"{pairing_note}"
            "<table><thead><tr><th>run_id / path</th><th>cell</th><th>arm</th><th>concurrency</th><th>tps</th><th>p95 ms</th><th>error_rate</th><th>overhead p95 %</th></tr></thead><tbody>"
            + "".join(rows_html)
            + "</tbody></table>"
        )
        return _write_simple_html(output_file, "DCH Perf — summary", table)
