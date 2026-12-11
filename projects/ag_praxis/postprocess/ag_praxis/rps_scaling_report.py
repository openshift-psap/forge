"""Endpoint RPS scaling comparison, with the overhead against the svc reference.

One line per configuration — every varying parameter distinguishes a line
(endpoint, product version, ...), so two runs of the same endpoint under
different conditions never collapse into one average.

Each line shows the measured request rate at each rate point. The lines whose
``endpoint`` label is ``svc`` are the references; every other line carries, at
the shared rate points, its overhead against the reference:
  - as a percentage of the reference request rate (throughput lost)
  - in ms per request (difference of the measured median request latencies)
"""

from __future__ import annotations

import html as html_module
import logging
import math
from pathlib import Path
from typing import Any

import plotly.graph_objects as go

from projects.caliper.engine.model import UnifiedResultRecord
from projects.caliper.engine.parameter_matrix import (
    create_legend_name,
    get_varying_parameters,
)
from projects.caliper.postprocess.helpers.visualization_utils import (
    compute_report_stem,
    create_report_filename,
    create_report_title_display,
    save_figure,
)
from projects.caliper.postprocess.prometheus.report import assemble_report
from projects.guidellm.postprocess.guidellm.plotting.legend_style import config_color_map
from projects.guidellm.postprocess.guidellm.plotting.performance_analysis import (
    ERROR_RATIO_CUTOFF,
    PLOT_CONFIG,
)

from .overhead_report import ENDPOINT_ORDER

logger = logging.getLogger(__name__)

REPORT_TITLE = "Endpoint RPS Scaling"
REFERENCE_ENDPOINT = "svc"


def _lines_from_records(
    records: list[UnifiedResultRecord],
    legend_keys: list[str] | None = None,
) -> list[dict[str, Any]]:
    """One line per distinct set of varying-label values.

    Lines are named after every varying parameter (``create_legend_name``),
    so runs of the same endpoint under different product versions (or any
    other varying label) end up on separate lines. Runs sharing a line
    (repeated iterations, replicas) are averaged per concurrency level by
    ``_rate_points``.
    """
    all_varying = get_varying_parameters(records, priority_keys=legend_keys)
    varying = [key for key in all_varying if key != "endpoint"]

    records_by_name: dict[str, list[UnifiedResultRecord]] = {}
    for record in records:
        name = create_legend_name(record, all_varying)
        records_by_name.setdefault(name, []).append(record)

    lines: list[dict[str, Any]] = []
    for name, line_records in records_by_name.items():
        points = _rate_points(line_records)
        if not points:
            logger.info("No rate points found for configuration %s", name)
            continue

        first = line_records[0]
        condition = tuple(sorted((key, str(first.distinguishing_labels[key])) for key in varying))
        lines.append(
            {
                "name": name,
                "endpoint": first.distinguishing_labels.get("endpoint", ""),
                "condition": condition,
                "points": points,
            }
        )

    return lines


def _rate_points(line_records: list[UnifiedResultRecord]) -> list[dict]:
    """Merge the rate points of the records of one line.

    Args:
        line_records: records sharing a configuration (line name)

    Returns:
        Rate points sorted by intended concurrency, each holding the measured
        request rate, the median request latency (seconds, None when the
        benchmark did not report it) and the error ratio (None when the
        request totals are unavailable) — runs sharing a level are averaged.
    """
    grouped: dict[float, list[tuple[float, float | None, float | None]]] = {}
    for record in line_records:
        curves = record.metrics.get("performance_curves", {})
        rates = record.metrics.get("request_rate", [])
        concurrencies = curves.get("intended_concurrency", [])
        if not rates or not concurrencies:
            continue

        latencies = curves.get("request_latency_median", [])
        successful = curves.get("successful_requests", [])
        errored = curves.get("errored_requests", [])

        for idx, concurrency in enumerate(concurrencies):
            if idx >= len(rates):
                break
            latency = (
                float(latencies[idx])
                if idx < len(latencies) and latencies[idx] is not None
                else None
            )
            error_ratio = None
            if idx < len(successful) and idx < len(errored):
                total = successful[idx] + errored[idx]
                error_ratio = errored[idx] / total if total > 0 else None
            grouped.setdefault(float(concurrency), []).append(
                (float(rates[idx]), latency, error_ratio)
            )

    def _mean(values: list[float | None]) -> float | None:
        known = [value for value in values if value is not None]
        return sum(known) / len(known) if known else None

    points: list[dict] = []
    for concurrency in sorted(grouped):
        entries = grouped[concurrency]
        points.append(
            {
                "concurrency": concurrency,
                "rps": sum(entry[0] for entry in entries) / len(entries),
                "latency_s": _mean([entry[1] for entry in entries]),
                "error_ratio": _mean([entry[2] for entry in entries]),
            }
        )
    return points


def _split_at_error_cutoff(
    points: list[dict],
    cutoff: float,
) -> tuple[list[dict], dict | None]:
    """(kept points, failing point or None) — same convention as the guidellm plots."""
    for idx, point in enumerate(points):
        error_ratio = point["error_ratio"]
        if error_ratio is not None and error_ratio > cutoff:
            return points[:idx], points[idx]
    return points, None


def _sort_lines(lines: list[dict[str, Any]], reference: str) -> list[dict[str, Any]]:
    """Reference lines first, then endpoints in ENDPOINT_ORDER, then the rest."""

    def sort_key(line: dict[str, Any]) -> tuple[int, str]:
        endpoint = line["endpoint"]
        if endpoint == reference:
            endpoint_rank = -1
        elif endpoint in ENDPOINT_ORDER:
            endpoint_rank = ENDPOINT_ORDER.index(endpoint)
        else:
            endpoint_rank = len(ENDPOINT_ORDER)
        return (endpoint_rank, line["name"])

    return sorted(lines, key=sort_key)


def _reference_line_for(
    line: dict[str, Any],
    reference_lines: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """The reference line a configuration is compared against.

    A reference with the same non-endpoint labels wins (the right product
    version when several were measured); otherwise the unique reference line
    serves everyone, and ambiguity leaves the line without a reference.
    """
    same_condition = [ref for ref in reference_lines if ref["condition"] == line["condition"]]
    if len(same_condition) == 1:
        return same_condition[0]
    if not same_condition and len(reference_lines) == 1:
        return reference_lines[0]
    return None


def _rps_overhead(point: dict, ref_point: dict) -> tuple[float | None, float | None]:
    """Overhead of a rate point against the reference: fraction of the
    reference request rate (throughput lost) and added ms per request."""
    if ref_point["rps"] <= 0:
        return None, None

    overhead_pct = (ref_point["rps"] - point["rps"]) / ref_point["rps"]
    if ref_point["latency_s"] is None or point["latency_s"] is None:
        return overhead_pct, None

    overhead_ms = (point["latency_s"] - ref_point["latency_s"]) * 1000
    return overhead_pct, overhead_ms


def _latency_overhead(point: dict, ref_point: dict) -> tuple[float | None, float | None]:
    """Latency overhead against the reference: fraction of the reference
    median request latency, and the absolute difference in ms per request."""
    if not point["latency_s"] or not ref_point["latency_s"]:
        return None, None

    overhead_pct = (point["latency_s"] - ref_point["latency_s"]) / ref_point["latency_s"]
    overhead_ms = (point["latency_s"] - ref_point["latency_s"]) * 1000
    return overhead_pct, overhead_ms


# What each figure plots and how its overhead is computed. The label format is
# shared: "+X% +Yms" against the reference line at the same rate point.
_METRIC_SPECS: dict[str, dict[str, Any]] = {
    "rps": {
        "y": lambda point: point["rps"],
        "overhead": _rps_overhead,
        "title": "RPS Scaling by Endpoint",
        "y_label": "Request Rate (req/s, log scale)",
        "metric_name": "Request rate",
        "y_format": ":.1f",
        "y_unit": "req/s",
        "reference_name": "rate",
    },
    "latency": {
        "y": lambda point: None if point["latency_s"] is None else point["latency_s"] * 1000,
        "overhead": _latency_overhead,
        "title": "E2E Latency by Endpoint",
        "y_label": "Median Request Latency (ms, log scale)",
        "metric_name": "Median request latency",
        "y_format": ":,.0f",
        "y_unit": "ms",
        "reference_name": "latency",
    },
}


def _overheads_vs_reference(
    kept: list[dict],
    reference_kept: list[dict],
    overhead_fn: Any,
) -> list[tuple[float | None, float | None]]:
    """(overhead fraction, overhead ms/request) per kept rate point.

    Both are None at levels the reference did not measure or where the metric
    is unavailable on either side.
    """
    reference_at = {point["concurrency"]: point for point in reference_kept}
    overheads = []
    for point in kept:
        ref_point = reference_at.get(point["concurrency"])
        if ref_point is None:
            overheads.append((None, None))
        else:
            overheads.append(overhead_fn(point, ref_point))
    return overheads


def _overhead_label(overhead_pct: float | None, overhead_ms: float | None) -> str:
    if overhead_pct is None:
        return ""

    label = f"{overhead_pct:+.1%}"
    if overhead_ms is not None:
        ms_format = ".0f" if abs(overhead_ms) >= 100 else ".1f"
        label += f" {overhead_ms:{'+' + ms_format}}ms"
    return label


def _build_figure(
    lines: list[dict[str, Any]],
    reference: str,
    cutoff: float,
    metric: str = "rps",
) -> go.Figure | None:
    """Endpoint scaling figure (RPS or e2e latency), overhead labels against the reference.

    The overhead labels are drawn with a background (a translucent box
    outlined in the line color) so they stay readable over the crowded part
    of the plot. Scatter text carries no background and plotly layout
    annotations are silently dropped by the old kaleido used for the PNG
    exports, so the boxes are plain scatter traces: a filled polygon behind
    the label and a text trace on top. Positioning the boxes from data
    coordinates requires a known pixel mapping, hence the pinned axis ranges
    and fixed margins below.
    """
    spec = _METRIC_SPECS[metric]
    y_of = spec["y"]
    overhead_fn = spec["overhead"]

    fig = go.Figure()
    colors = config_color_map([line["name"] for line in lines])

    reference_lines = [line for line in lines if line["endpoint"] == reference]
    any_cutoff = False

    # Pass 1: truncate every line at its first failing point, so the axis
    # ranges can be pinned before any trace is drawn.
    split_lines: list[tuple[dict, list[dict], dict | None]] = []
    drawn_y: list[float] = []
    drawn_conc: list[float] = []
    for line in lines:
        kept, fail = _split_at_error_cutoff(line["points"], cutoff)
        if fail is not None:
            any_cutoff = True
        split_lines.append((line, kept, fail))
        for point in kept + ([fail] if fail is not None else []):
            y_value = y_of(point)
            if y_value is not None and y_value > 0:
                drawn_y.append(y_value)
                drawn_conc.append(point["concurrency"])

    # Pin both ranges (plotly's log-axis autorange misbehaves with extra
    # drawing on top, and the boxes need the pixel mapping anyway). The y
    # range is in log10 units; extra headroom above fits the label boxes.
    log_values = [math.log10(value) for value in drawn_y]
    if not log_values:
        return None  # nothing drawable on a log axis
    log_lo, log_hi = min(log_values), max(log_values)
    log_span = (log_hi - log_lo) or 1.0
    y_range = (log_lo - 0.07 * log_span, log_hi + 0.15 * log_span)

    conc_span = (max(drawn_conc) - min(drawn_conc)) if drawn_conc else 0.0
    conc_pad = 0.05 * conc_span if conc_span else max(1.0, 0.05 * (max(drawn_conc) or 1.0))
    x_range = (min(drawn_conc) - conc_pad, max(drawn_conc) + conc_pad)

    margins = dict(l=70, r=30, t=100, b=60)
    plot_w = PLOT_CONFIG["width"] - margins["l"] - margins["r"]
    plot_h = PLOT_CONFIG["height"] - margins["t"] - margins["b"]
    units_per_px_x = (x_range[1] - x_range[0]) / plot_w
    logs_per_px_y = (y_range[1] - y_range[0]) / plot_h

    # Label box geometry, in pixels: the box bottom sits one yshift above the
    # rate point, one line of size-10 text plus padding high.
    box_yshift_px = 12
    box_h_px = 18
    char_w_px = 6.5
    box_pad_px = 4

    own_hover_line = f"{spec['metric_name']}: %{{y{spec['y_format']}}} {spec['y_unit']}<br>"

    def _label_positions(conc, y_value, label):
        """(box corners, text anchor) of one label, in data coordinates."""
        box_w_px = char_w_px * len(label) + 2 * box_pad_px
        half_w_units = box_w_px / 2 * units_per_px_x
        log_y = math.log10(y_value)
        box_bottom_log = log_y + box_yshift_px * logs_per_px_y
        box_top_log = box_bottom_log + box_h_px * logs_per_px_y
        text_log = (box_bottom_log + box_top_log) / 2
        box = (
            conc - half_w_units,
            conc + half_w_units,
            10**box_bottom_log,
            10**box_top_log,
        )
        return box, 10**text_log

    for line, kept, fail in split_lines:
        color = colors[line["name"]]
        is_reference = line["endpoint"] == reference

        reference_line = (
            _reference_line_for(line, reference_lines)
            if not is_reference and reference_lines
            else None
        )
        reference_kept = (
            _split_at_error_cutoff(reference_line["points"], cutoff)[0]
            if reference_line is not None
            else []
        )
        reference_kept_at = {point["concurrency"]: point for point in reference_kept}
        if is_reference or reference_line is None:
            overheads: list[tuple[float | None, float | None]] = [(None, None)] * len(kept)
        else:
            overheads = _overheads_vs_reference(kept, reference_kept, overhead_fn)

        name = f"{line['name']} (reference)" if is_reference else line["name"]

        if is_reference or reference_line is None:
            hovertemplate = (
                f"<b>{html_module.escape(line['name'])}</b><br>"
                "Concurrency: %{x}<br>"
                f"{own_hover_line}"
                "Error ratio: %{customdata[3]:.1%}<extra></extra>"
            )
        else:
            ref_name = html_module.escape(reference_line["name"])
            hovertemplate = (
                f"<b>{html_module.escape(line['name'])}</b><br>"
                "Concurrency: %{x}<br>"
                f"{own_hover_line}"
                f"{ref_name} {spec['reference_name']}: "
                f"%{{customdata[0]{spec['y_format']}}} {spec['y_unit']}<br>"
                f"Overhead vs {ref_name}: %{{customdata[1]:+.1%}}"
                " / %{customdata[2]:+.1f} ms/req<br>"
                "Error ratio: %{customdata[3]:.1%}<extra></extra>"
            )

        # Points without a value for this metric become None gaps: the line
        # breaks instead of bridging, and no label is drawn there.
        x_values: list[float | None] = []
        y_values: list[float | None] = []
        customdata: list[list[float]] = []
        for point, overhead in zip(kept, overheads, strict=True):
            y_value = y_of(point)
            ref_point = reference_kept_at.get(point["concurrency"])
            ref_y = y_of(ref_point) if ref_point is not None else None
            if y_value is None:
                x_values.append(None)
                y_values.append(None)
                customdata.append([float("nan")] * 4)
                continue
            x_values.append(point["concurrency"])
            y_values.append(y_value)
            customdata.append(
                [
                    ref_y if ref_y is not None else float("nan"),
                    overhead[0] if overhead[0] is not None else float("nan"),
                    overhead[1] if overhead[1] is not None else float("nan"),
                    point["error_ratio"] if point["error_ratio"] is not None else float("nan"),
                ]
            )

        if any(value is not None for value in y_values):
            fig.add_trace(
                go.Scatter(
                    x=x_values,
                    y=y_values,
                    mode="lines+markers",
                    name=name,
                    legendgroup=name,
                    line=dict(color=color, width=2),
                    marker=dict(
                        size=8,
                        **({"symbol": "diamond"} if is_reference else {}),
                    ),
                    customdata=customdata,
                    hovertemplate=hovertemplate,
                )
            )

        labels: list[str] = []
        boxes_x: list[float | None] = []
        boxes_y: list[float | None] = []
        text_x: list[float] = []
        text_y: list[float] = []
        for point, y_value, overhead in zip(kept, y_values, overheads, strict=True):
            if y_value is None:
                continue
            label = _overhead_label(overhead[0], overhead[1])
            if not label:
                continue
            labels.append(label)
            (x0, x1, y0, y1), text_anchor = _label_positions(point["concurrency"], y_value, label)
            boxes_x += [x0, x1, x1, x0, None]
            boxes_y += [y0, y0, y1, y1, None]
            text_x.append(point["concurrency"])
            text_y.append(text_anchor)

        if labels:
            fig.add_trace(
                go.Scatter(
                    x=boxes_x,
                    y=boxes_y,
                    mode="lines",
                    fill="toself",
                    fillcolor="rgba(255, 255, 255, 0.8)",
                    line=dict(color=color, width=1),
                    name=name,
                    legendgroup=name,
                    showlegend=False,
                    hoverinfo="skip",
                )
            )
            fig.add_trace(
                go.Scatter(
                    x=text_x,
                    y=text_y,
                    mode="text",
                    text=labels,
                    textfont={"size": 10, "color": "#333333"},
                    name=name,
                    legendgroup=name,
                    showlegend=False,
                    hoverinfo="skip",
                )
            )

        fail_y = y_of(fail) if fail is not None else None
        if fail is not None and fail_y is not None:
            fig.add_trace(
                go.Scatter(
                    x=[fail["concurrency"]],
                    y=[fail_y],
                    mode="markers+text",
                    text=[f"err {fail['error_ratio']:.0%}"],
                    textposition="top center",
                    textfont={"size": 10},
                    name=name,
                    legendgroup=name,
                    showlegend=False,
                    marker=dict(symbol="x", color=color, size=11, line=dict(width=2, color=color)),
                    hovertemplate=(
                        f"<b>{html_module.escape(line['name'])}</b><br>"
                        "Concurrency: %{x}<br>"
                        f"{own_hover_line}"
                        "Error ratio: %{customdata[3]:.1%}<extra></extra>"
                    ),
                    customdata=[[float("nan")] * 3 + [fail["error_ratio"]]],
                )
            )

    subtitle = f"overhead vs the {reference} reference endpoint"
    if any_cutoff:
        subtitle += (
            f" | ✕ marks the first rate point with >{cutoff:.0%} failed requests "
            "— points beyond it are not shown"
        )

    fig.update_layout(
        title=f"{spec['title']}<br><sub>{subtitle}</sub>",
        xaxis_title="Concurrency Level (Requested)",
        yaxis_title=spec["y_label"],
        showlegend=True,
        margin=margins,
        **PLOT_CONFIG,
    )
    # Log the y axis: the overhead labels are relative percentages, and on a
    # log axis a constant relative overhead is a constant vertical offset, so
    # the labels read uniformly across all rate points. Zero values cannot
    # appear on a log axis and are dropped by plotly.
    fig.update_yaxes(type="log", range=y_range)
    fig.update_xaxes(range=x_range)
    return fig


def _render_warning_section(message: str) -> str:
    escaped = html_module.escape(message)
    return (
        f'<div class="metric-section" style="border-left: 4px solid #dc3545;">'
        f'<p style="color: #dc3545; font-weight: bold;">⚠ {escaped}</p>'
        f"</div>"
    )


def _render_summary_table(
    lines: list[dict[str, Any]],
    reference: str,
    cutoff: float,
) -> str:
    """Per-configuration summary: peak RPS and the overhead at the highest shared point."""
    header = "".join(
        f"<th>{html_module.escape(col)}</th>"
        for col in ("Configuration", "Peak request rate", "Overhead at the highest shared point")
    )
    rows = []

    reference_lines = [line for line in lines if line["endpoint"] == reference]
    kept_by_line = {
        line["name"]: _split_at_error_cutoff(line["points"], cutoff)[0] for line in lines
    }

    for line in lines:
        kept = kept_by_line[line["name"]]
        if not kept:
            rows.append(f"<tr><td>{html_module.escape(line['name'])}</td><td>—</td><td>—</td></tr>")
            continue

        peak = max(kept, key=lambda point: point["rps"])
        cells = [f"{peak['rps']:.1f} req/s @ {peak['concurrency']:.0f} streams"]

        if line["endpoint"] == reference:
            cells.append("reference")
        else:
            reference_line = _reference_line_for(line, reference_lines)
            reference_kept = (
                kept_by_line[reference_line["name"]] if reference_line is not None else []
            )
            shared = [
                point
                for point in kept
                if point["concurrency"] in {p["concurrency"] for p in reference_kept}
            ]
            if reference_line is None or not shared:
                cells.append("—")
            else:
                reference_at = {p["concurrency"]: p for p in reference_kept}
                last = shared[-1]
                overhead_pct, overhead_ms = _rps_overhead(last, reference_at[last["concurrency"]])
                cells.append(_overhead_label(overhead_pct, overhead_ms) or "—")

        row = "".join(f"<td>{cell}</td>" for cell in cells)
        rows.append(f"<tr><td>{html_module.escape(line['name'])}</td>{row}</tr>")

    return (
        "<h2>Summary</h2>"
        '<table class="rps-table">'
        f"<thead><tr>{header}</tr></thead>"
        f"<tbody>{''.join(rows)}</tbody>"
        "</table>"
    )


def _render_reading_guide(reference: str) -> str:
    return (
        "<h2>Reading guide</h2>"
        "<ul>"
        "<li>Each line is one configuration of the varying parameters (endpoint, "
        "product version, ...): the measured request rate (req/s) at each "
        "requested concurrency level.</li>"
        f"<li>Labels give the overhead against the <b>{html_module.escape(reference)}</b> "
        "line at that rate point, as a percentage of its request rate and in "
        "added ms per request (difference of median request latencies).</li>"
        "<li>A configuration is compared against the reference with the same "
        "non-endpoint labels when there is one (the right product version), "
        "otherwise against the unique reference line.</li>"
        "<li>Levels the reference did not measure carry no label.</li>"
        "<li>The tables below the figures list, per concurrency level, every "
        "configuration against the reference — the RPS improvement table the "
        "request-rate difference, the latency table the added latency — "
        "configurations ordered oldest product version first, and the % "
        "difference of the later configurations against the first one, as "
        "the baseline.</li>"
        "</ul>"
    )


def _compact_line_names(lines: list[dict[str, Any]]) -> dict[str, str]:
    """Short table-column names for the lines, keyed by the full legend name.

    Each line is named after its varying label values (product version first,
    endpoint last) with the leading ``-``-separated tokens common to every
    line stripped: ``endpoint=default, product_version=RHOAI-3.5.4`` becomes
    ``3.5.4 default``. Label keys that do not vary across the lines are
    dropped; lines whose short name would collide keep their full legend name.
    """

    def _label_pairs(line: dict[str, Any]) -> list[tuple[str, str]]:
        condition = dict(line["condition"])
        pairs = [(key, value) for key, value in line["condition"] if key != "product_version"]
        if "product_version" in condition:
            pairs.insert(0, ("product_version", condition["product_version"]))
        pairs.append(("endpoint", line["endpoint"]))
        return pairs

    all_pairs = {line["name"]: _label_pairs(line) for line in lines}

    values_by_key: dict[str, set[str]] = {}
    for pairs in all_pairs.values():
        for key, value in pairs:
            values_by_key.setdefault(key, set()).add(str(value))
    varying_keys = {key for key, values in values_by_key.items() if len(values) > 1}

    def _shortened(key: str) -> dict[str, str]:
        """Values of a label key with their common leading tokens stripped."""
        token_lists = {value: str(value).split("-") for value in values_by_key[key]}
        while (
            all(len(tokens) > 1 for tokens in token_lists.values())
            and len({tokens[0] for tokens in token_lists.values()}) == 1
        ):
            for tokens in token_lists.values():
                tokens.pop(0)
        return {value: "-".join(tokens) for value, tokens in token_lists.items()}

    names: dict[str, str] = {}
    for line in lines:
        parts = [
            _shortened(key)[str(value)]
            for key, value in all_pairs[line["name"]]
            if key in varying_keys
        ]
        names[line["name"]] = " ".join(parts) or line["name"]

    # a short name shared by several lines cannot identify a column: those
    # lines fall back to their full legend name
    for name, short in names.items():
        if list(names.values()).count(short) > 1:
            names[name] = name
    return names


def _product_version_key(line: dict[str, Any]) -> tuple[int, ...]:
    """Numeric sort key of a line's product version, for oldest-first ordering."""
    version = dict(line["condition"]).get("product_version", "")
    return tuple(int(piece) for piece in version.replace("-", ".").split(".") if piece.isdigit())


def _render_overhead_table(
    lines: list[dict[str, Any]],
    reference: str,
    cutoff: float,
    *,
    metric_label: str,
    heading: str,
    footnote: str,
    cell_of: Any,
    value_of: Any,
) -> str:
    """Per-rate-point comparison table, one column per configuration.

    Rows are the shared concurrency levels; each configuration column shows
    ``cell_of(point, ref_point)`` at that level, and each ``% difference``
    column ``value_of`` of the second configuration against the first one,
    as the baseline — negative when it is lower. Configurations are ordered
    oldest product version first, so the comparison reads new against old.
    Points past a curve's error cutoff are not listed.
    """
    reference_lines = [line for line in lines if line["endpoint"] == reference]
    kept_by_name = {
        line["name"]: _split_at_error_cutoff(line["points"], cutoff)[0] for line in lines
    }

    # per configuration: concurrency -> (cell text, % difference value)
    entries_by_line: dict[str, dict[float, tuple[str | None, float | None]]] = {}
    for line in lines:
        if line["endpoint"] == reference:
            continue  # the reference line has no overhead against itself
        reference_line = _reference_line_for(line, reference_lines)
        if reference_line is None:
            continue
        reference_at = {p["concurrency"]: p for p in kept_by_name[reference_line["name"]]}
        entries: dict[float, tuple[str | None, float | None]] = {}
        for point in kept_by_name[line["name"]]:
            ref_point = reference_at.get(point["concurrency"])
            if ref_point is None:
                continue
            cell = cell_of(point, ref_point)
            value = value_of(point, ref_point)
            if cell is None and value is None:
                continue
            entries[point["concurrency"]] = (cell, value)
        if entries:
            entries_by_line[line["name"]] = entries

    config_lines = [line for line in lines if line["name"] in entries_by_line]
    # oldest product version first, whatever the endpoint order, so the
    # % difference columns read new-against-old with the older version as
    # the baseline
    config_lines.sort(key=_product_version_key)
    config_names = [line["name"] for line in config_lines]
    if not config_names:
        return (
            f"<h2>{html_module.escape(heading)}</h2>"
            f"<p>No rate point shares a measurable {html_module.escape(metric_label)} "
            f"between a configuration and the {html_module.escape(reference)} reference.</p>"
        )

    compact_names = _compact_line_names(lines)
    concurrencies = sorted({level for entries in entries_by_line.values() for level in entries})
    pairs = [(i, j) for i in range(len(config_names)) for j in range(i + 1, len(config_names))]

    def _pair_header(first: int, second: int) -> str:
        if len(pairs) == 1:
            return "% difference"
        return f"% difference {compact_names[config_names[second]]} vs {compact_names[config_names[first]]}"

    header = (
        "<th>Concurrency</th>"
        + "".join(f"<th>{html_module.escape(compact_names[name])}</th>" for name in config_names)
        + "".join(
            f"<th>{html_module.escape(_pair_header(first, second))}</th>" for first, second in pairs
        )
    )

    def _difference(first_value: float | None, second_value: float | None) -> str:
        """Value of the second configuration against the first one."""
        if first_value is None or second_value is None or first_value == 0:
            return "—"
        return f"{(second_value - first_value) / first_value * 100:+.2f}"

    rows = []
    for concurrency in concurrencies:
        cells = [f"<td>{concurrency:.0f}</td>"]
        for name in config_names:
            cell = entries_by_line[name].get(concurrency, (None, None))[0]
            cells.append(f"<td>{cell if cell is not None else '—'}</td>")
        for first, second in pairs:
            first_value = entries_by_line[config_names[first]].get(concurrency, (None, None))[1]
            second_value = entries_by_line[config_names[second]].get(concurrency, (None, None))[1]
            cells.append(f"<td>{_difference(first_value, second_value)}</td>")
        rows.append(f"<tr>{''.join(cells)}</tr>")

    return (
        f"<h2>{html_module.escape(heading)}</h2>"
        '<table class="rps-table">'
        f"<thead><tr>{header}</tr></thead>"
        f"<tbody>{''.join(rows)}</tbody>"
        "</table>"
        f"<p><i>{footnote}</i></p>"
    )


def generate_rps_scaling_report(
    records: list[UnifiedResultRecord],
    output_dir: str | Path,
    reference_endpoint: str = REFERENCE_ENDPOINT,
    error_ratio_cutoff: float | None = None,
    legend_keys: list[str] | None = None,
) -> Path | None:
    """Generate the global endpoint scaling report (request rate and e2e latency).

    Args:
        records: all endpoint-labeled guidellm records of the run
        output_dir: directory to write the report into
        reference_endpoint: endpoint the other lines are compared against
        error_ratio_cutoff: error ratio above which a curve stops (None uses
            the ``ERROR_RATIO_CUTOFF`` default of the guidellm plots)
        legend_keys: label keys to order first in line names (all varying
            keys appear; these are merely placed first)
    """
    lines = _lines_from_records(records, legend_keys)
    if not lines:
        logger.info("No rate points found for the RPS scaling report")
        return None

    if error_ratio_cutoff is None:
        error_ratio_cutoff = ERROR_RATIO_CUTOFF

    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    display_title = create_report_title_display(REPORT_TITLE)
    report_stem = compute_report_stem(REPORT_TITLE, None)
    report_dir = output_dir / report_stem
    report_dir.mkdir(parents=True, exist_ok=True)

    lines = _sort_lines(lines, reference_endpoint)

    sections = []
    if not any(line["endpoint"] == reference_endpoint for line in lines):
        captured = ", ".join(sorted({line["endpoint"] for line in lines}))
        sections.append(
            _render_warning_section(
                f"Reference endpoint '{reference_endpoint}' not captured "
                f"(captured: {captured}): the overhead labels and the summary are omitted."
            )
        )

    rps_fig = _build_figure(lines, reference_endpoint, error_ratio_cutoff, metric="rps")
    if rps_fig is None:
        logger.info("No drawable rate points found for the RPS scaling report")
        return None

    def _rps_gap(point: dict, ref_point: dict) -> str | None:
        """Request rate the configuration achieves against the reference."""
        ref_rps = ref_point["rps"]
        if ref_rps <= 0:
            return None
        gap = point["rps"] - ref_rps
        return f"{gap:+.1f} req/s ({gap / ref_rps:+.1%})"

    rps_improvement_table = _render_overhead_table(
        lines,
        reference_endpoint,
        error_ratio_cutoff,
        cell_of=_rps_gap,
        value_of=lambda point, ref_point: point["rps"],
        metric_label="request rate",
        heading="RPS improvement",
        footnote=(
            "Each cell gives the request rate the configuration achieves "
            "against the reference at that concurrency: the difference to "
            "the reference request rate, absolute and relative. % difference "
            "is the request rate of the second configuration against the "
            "first one, as the baseline — positive when it serves more "
            "requests (the improvement of 3.6 over 3.5). Points past a "
            "curve's error cutoff are not listed."
        ),
    )

    save_figure(rps_fig, report_dir, "endpoint_rps_scaling")
    sections.append(
        '<div class="metric-section">'
        "<h2>Measured request rate by endpoint</h2>"
        f"{rps_fig.to_html(include_plotlyjs=False, full_html=False)}"
        f"{rps_improvement_table}"
        f"{_render_summary_table(lines, reference_endpoint, error_ratio_cutoff)}"
        f"{_render_reading_guide(reference_endpoint)}"
        "</div>"
    )

    latency_fig = _build_figure(lines, reference_endpoint, error_ratio_cutoff, metric="latency")
    if latency_fig is not None:

        def _latency_overhead_cell(point: dict, ref_point: dict) -> str | None:
            overhead_pct, overhead_ms = _latency_overhead(point, ref_point)
            parts: list[str] = []
            if overhead_ms is not None:
                ms_format = ".0f" if abs(overhead_ms) >= 100 else ".1f"
                parts.append(f"{overhead_ms:{'+' + ms_format}} ms")
            if overhead_pct is not None:
                parts.append(f"({overhead_pct:+.1%})")
            return " ".join(parts) if parts else None

        latency_overhead_table = _render_overhead_table(
            lines,
            reference_endpoint,
            error_ratio_cutoff,
            cell_of=_latency_overhead_cell,
            value_of=lambda point, ref_point: _latency_overhead(point, ref_point)[1],
            metric_label="median e2e latency",
            heading=f"E2E latency overhead vs {reference_endpoint}, per rate point",
            footnote=(
                "Each cell gives the overhead against the reference at that "
                "concurrency: the added median request latency in ms per "
                "request, with the latency-relative overhead in parentheses. "
                "% difference is the added latency of the second "
                "configuration against the first one, as the baseline — "
                "negative when it adds less (3.6 has that much less overhead "
                "than 3.5). Points past a curve's error cutoff are not "
                "listed."
            ),
        )
        save_figure(latency_fig, report_dir, "endpoint_latency_scaling")
        sections.append(
            '<div class="metric-section">'
            "<h2>Median e2e request latency by endpoint</h2>"
            f"{latency_fig.to_html(include_plotlyjs=False, full_html=False)}"
            f"{latency_overhead_table}"
            "</div>"
        )
    else:
        logger.info("No median latency data found for the latency scaling figure")

    report_html = assemble_report(display_title, sections)

    report_html = report_html.replace(
        "</style>",
        ".rps-table { border-collapse: collapse; font-size: 0.95em; margin-top: 12px; }\n"
        ".rps-table th, .rps-table td { border: 1px solid #ddd; padding: 8px 12px; text-align: left; }\n"
        ".rps-table th { background: #f5f5f5; font-weight: bold; }\n"
        "</style>",
    )

    report_path = output_dir / create_report_filename(REPORT_TITLE, None)
    report_path.write_text(report_html, encoding="utf-8")
    return report_path
