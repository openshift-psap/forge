"""GuideLLM Performance Analysis - Advanced plotting and analysis functions."""

from __future__ import annotations

import base64
import functools
import logging
import math
from pathlib import Path
from typing import Any

import pandas as pd
from jinja2 import Environment, FileSystemLoader

from projects.caliper.engine.model import UnifiedResultRecord
from projects.caliper.engine.parameter_matrix import (
    create_legend_name,
    create_legend_title,
    get_varying_parameters,
)
from projects.caliper.postprocess.helpers.visualization_utils import (
    compute_report_stem,
    create_report_filename,
    create_report_title_display,
    save_figure,
)

from .legend_style import config_color_map, sorted_config_names

logger = logging.getLogger(__name__)

# Plot configuration constants
PLOT_CONFIG = {
    "width": 1200,
    "height": 650,
    "font": {"size": 12},
    "title_font_size": 16,
}

PLOT_CONFIG_LARGE = {
    "width": 1200,
    "height": 650,
    "font": {"size": 12},
    "title_font_size": 16,
}


def _image_to_base64(image_path: str | Path) -> str:
    """Convert an image file to a base64 data URI.

    Args:
        image_path: Path to the image file

    Returns:
        Base64 data URI string
    """
    try:
        with open(image_path, "rb") as img_file:
            img_data = img_file.read()
            img_b64 = base64.b64encode(img_data).decode("utf-8")
            return f"data:image/png;base64,{img_b64}"
    except Exception as e:
        logger.warning(f"Failed to convert image to base64: {e}")
        return ""


def _read_html_content(html_path: str | Path) -> str:
    """Read HTML file content for report inclusion.

    Now that we use CDN for all files, we can directly read the body content
    which contains just the plot without the library (since library comes from CDN).

    Args:
        html_path: Path to the HTML file

    Returns:
        Body content ready for embedding in reports
    """
    try:
        html_path = Path(html_path)
        logger.debug(f"🔍 Reading CDN-optimized content from: {html_path}")

        if not html_path.exists():
            logger.warning(f"❌ HTML file not found: {html_path}")
            return ""

        with open(html_path, encoding="utf-8") as html_file:
            content = html_file.read()
            content_size_kb = len(content.encode("utf-8")) / 1024
            logger.debug(f"   📄 Read {content_size_kb:.1f} KB from CDN-optimized HTML file")

            # Extract body content (no library since it uses CDN)
            import re

            body_match = re.search(r"<body[^>]*>(.*?)</body>", content, re.DOTALL | re.IGNORECASE)
            if body_match:
                body_content = body_match.group(1)
                body_size_kb = len(body_content.encode("utf-8")) / 1024
                logger.debug(f"   ✅ Extracted body content: {body_size_kb:.1f} KB (CDN-optimized)")
                return body_content
            else:
                logger.debug("   ⚠️  No body tags found, using full content")
                return content

    except Exception as e:
        logger.warning(f"❌ Failed to read HTML content from {html_path}: {e}")
        return ""


def _create_plot_with_optional_png_spoiler(
    html_content: str,
    png_path: str | Path | None,
    plot_name: str,
    output_dir: Path,
    html_path: str | Path | None = None,
) -> str:
    """Create HTML content with embedded plot and optional PNG spoiler.

    Args:
        html_content: HTML content to embed directly
        png_path: Relative path to PNG file (None if PNG generation failed)
        plot_name: Name of the plot for alt text
        output_dir: Base output directory to resolve PNG path
        html_path: Relative path to HTML file (for large content linking)

    Returns:
        HTML string with embedded plot and optional PNG spoiler
    """
    # Embed directly as requested
    result = f"""
        <div style="width: 100%; height: 600px; margin: 10px 0;">
            {html_content}
        </div>"""

    # Add links to PNG and HTML versions if they exist
    links = []

    if png_path is not None:
        full_png_path = Path(output_dir) / png_path
        if full_png_path.exists():
            links.append(
                f'<a href="{png_path}" target="_blank" style="color: #007acc; text-decoration: underline; font-size: 14px;">📸 Image version</a>'
            )
        else:
            logger.debug(f"PNG file not found for {plot_name} at {full_png_path}")
    else:
        logger.debug(f"PNG generation was skipped for {plot_name} (HTML-only mode)")

    if html_path is not None:
        full_html_path = Path(output_dir) / html_path
        if full_html_path.exists():
            links.append(
                f'<a href="{html_path}" target="_blank" style="color: #007acc; text-decoration: underline; font-size: 14px;">🌐 HTML version</a>'
            )

    if links:
        result += f"""
        <div style="margin-top: 15px; text-align: center;">
            {" | ".join(links)}
        </div>"""

    return result


def embed_plot_for_report(
    png_path: str | Path | None, html_path: str | Path, plot_name: str, output_dir: Path
) -> str:
    """
    Centralized function to embed plots in reports with HTML content and optional PNG spoiler.

    This is the single point to modify if we want to change how plots are embedded across all reports.
    Currently embeds HTML directly with an optional PNG spoiler, but can be easily modified to change
    the embedding behavior project-wide.

    Args:
        png_path: Relative path to PNG file (None if PNG generation failed)
        html_path: Relative path to HTML file
        plot_name: Name of the plot for alt text
        output_dir: Base output directory to resolve paths

    Returns:
        HTML string with embedded plot content
    """
    logger.debug(f"🔗 Embedding plot: {plot_name}")
    logger.debug(f"   📁 Output dir: {output_dir}")
    logger.debug(f"   🌐 HTML path: {html_path}")
    logger.debug(f"   🖼️  PNG path: {png_path}")

    # Resolve full HTML path
    full_html_path = Path(output_dir) / html_path
    logger.debug(f"   📄 Full HTML path: {full_html_path}")

    # Read HTML content for direct embedding
    plot_html_content = _read_html_content(full_html_path)

    if not plot_html_content.strip():
        logger.debug(f"   ⚠️  Empty HTML content for {plot_name}")
        return f"<p>⚠️ Could not load interactive plot for {plot_name}</p>"

    # Create plot with optional PNG spoiler
    result = _create_plot_with_optional_png_spoiler(
        plot_html_content, png_path, plot_name, output_dir, html_path
    )

    result_size_kb = len(result.encode("utf-8")) / 1024
    logger.debug(f"   ✅ Successfully embedded {plot_name} ({result_size_kb:.1f} KB)")
    return result


# Filesystem-unsafe characters for path sanitization
_PATH_UNSAFE_CHARS = ["/", "\\", ":", "*", "?", "|", "<", ">", '"']


def sanitize_for_path(text: str) -> str:
    """Replace filesystem-unsafe characters in label values."""
    result = str(text)
    for char in _PATH_UNSAFE_CHARS:
        result = result.replace(char, "_")
    return result


def _safe_get_curve_value(curves: dict, metric_name: str, index: int, default: Any = 0.0) -> Any:
    """
    Safely extract a value from a performance curve at a specific index.

    Args:
        curves: Dictionary of performance curves
        metric_name: Name of the metric curve to extract from
        index: Index in the curve array
        default: Default value if extraction fails

    Returns:
        The value at the specified index, or default if not available
    """
    try:
        curve = curves.get(metric_name, [])
        if isinstance(curve, list) and 0 <= index < len(curve):
            return curve[index]
        return default
    except (IndexError, TypeError, ValueError):
        return default


# Error-ratio threshold above which the ratio is printed as text on plot markers.
ERROR_RATIO_TEXT_THRESHOLD = 0.05

# Error-ratio threshold above which a curve is considered broken: the line is
# truncated at the first rate point exceeding it and the point is marked with an ✕.
ERROR_RATIO_CUTOFF = 0.05

# Both thresholds can be overridden per report through the plugin settings
# (GuideLLMPlugin.visualize: keys "error_ratio_text_threshold" and
# "error_ratio_cutoff"). The values defined here are the defaults.


def _error_ratio_at_point(curves: dict, index: int) -> float | None:
    """Compute errored / (errored + successful) at a rate point.

    Returns None when the request totals are unavailable for the point.
    """
    successful = _safe_get_curve_value(curves, "successful_requests", index, None)
    errored = _safe_get_curve_value(curves, "errored_requests", index, None)
    if successful is None or errored is None:
        return None

    total = successful + errored
    if total <= 0:
        return None

    return errored / total


def _error_ratio_marker_text(
    error_ratios: pd.Series,
    threshold: float = ERROR_RATIO_TEXT_THRESHOLD,
) -> list[str]:
    """Return an 'err X%' label per point, empty below the display threshold."""
    return [
        f"err {ratio:.1%}" if pd.notna(ratio) and ratio > threshold else ""
        for ratio in error_ratios
    ]


def _marker_text(
    source_df: pd.DataFrame,
    threshold: float = ERROR_RATIO_TEXT_THRESHOLD,
) -> list[str] | None:
    """Error-ratio labels aligned with source_df rows, or None when unavailable."""
    if "error_ratio" not in source_df.columns:
        return None

    return _error_ratio_marker_text(source_df["error_ratio"], threshold)


def _split_at_error_cutoff(
    source_df: pd.DataFrame,
    cutoff: float = ERROR_RATIO_CUTOFF,
) -> tuple[pd.DataFrame, pd.DataFrame | None]:
    """Split a rate-point series at the first point whose error ratio exceeds the cutoff.

    Args:
        source_df: rows sorted by x value, one row per rate point
        cutoff: error ratio above which the curve is considered broken

    Returns:
        (kept, failure): kept holds the rate points before the first point whose
        error_ratio exceeds the cutoff; failure is that point as a
        single-row DataFrame, or None when no point exceeds the cutoff (points
        with an unavailable error ratio never trigger the cutoff).
    """
    if "error_ratio" not in source_df.columns or source_df.empty:
        return source_df, None

    failing = (source_df["error_ratio"] > cutoff).to_numpy()
    if not failing.any():
        return source_df, None

    first = int(failing.argmax())
    return source_df.iloc[:first], source_df.iloc[first : first + 1]


def _custom_configuration_sort_key(config_name: str) -> tuple[int, str]:
    """
    Create a sort key that ensures heterogeneous configurations appear before multi-turn.

    Args:
        config_name: Configuration name from test_configuration column

    Returns:
        Tuple of (priority, config_name) for sorting
    """
    # Convert to lowercase for case-insensitive comparison
    config_lower = config_name.lower()

    # Priority: 0 = heterogeneous (first), 1 = multi-turn (second), 2 = others (last)
    if "heterogeneous" in config_lower:
        priority = 0
    elif "multi-turn" in config_lower or "multi_turn" in config_lower:
        priority = 1
    else:
        priority = 2

    return (priority, config_name)


# Curve keys of the latency families get a "_s" suffix in the dataframe (see
# create_dataframe_from_records); every other curve key maps to itself.
_LATENCY_CURVE_PREFIXES = ("request_latency", "ttft", "itl", "tpot")


def _df_column_for_curve_key(curve_key: str) -> str:
    if curve_key.startswith(_LATENCY_CURVE_PREFIXES):
        return f"{curve_key}_s"
    return curve_key


def _iteration_samples_at_point(repeated: Any, point_index: int, level: Any) -> dict[str, list]:
    """Per-iteration values of the sampled curves at one merged rate point.

    The parse stage (``_iteration_samples`` in the dashboard module) keeps,
    for every repeated-sweep iteration, the replica-merged observation of
    each curve at each level of the mean curve. This aligns one merged rate
    point with those values, as a ``{dataframe column: [values]}`` dict — the
    raw material for drawing the run-to-run spread (error bars,
    per-iteration markers). Levels an iteration did not capture contribute
    no value; an empty dict means the point has no repeated-sweep samples.
    """
    if not isinstance(repeated, dict):
        return {}

    samples = repeated.get("samples", {})
    levels = repeated.get("levels", [])
    if point_index >= len(levels) or levels[point_index] != level:
        return {}

    by_column: dict[str, list[float]] = {}
    for curve_key, per_iteration in samples.items():
        if curve_key == "intended_concurrency" or not isinstance(per_iteration, dict):
            continue
        column = _df_column_for_curve_key(curve_key)
        values = [
            row[point_index]
            for row in per_iteration.values()
            if point_index < len(row) and row[point_index] is not None
        ]
        if values:
            by_column[column] = values
    return by_column


def _coefficient_of_variation(values: list[float]) -> float | None:
    """Run-to-run variability of one level's repeated iterations: sample std / mean.

    None when fewer than two samples make a spread meaningless, or when the
    mean is zero (the CV would be undefined or nonsensical).
    """
    if len(values) < 2:
        return None

    mean = sum(values) / len(values)
    if mean == 0:
        return None

    variance = sum((value - mean) ** 2 for value in values) / (len(values) - 1)
    return math.sqrt(variance) / abs(mean)


def create_dataframe_from_records(
    records: list[UnifiedResultRecord],
    legend_keys: list[str] | None = None,
) -> pd.DataFrame:
    """
    Convert Caliper UnifiedResultRecord objects to pandas DataFrame for analysis.

    Args:
        records: List of unified result records from GuideLLM
        legend_keys: When provided, these label keys are ordered first in
            legend names. All varying parameters are still shown; keys that
            do not vary are dropped.

    Returns:
        DataFrame with all benchmark metrics and distinguishing labels
    """
    logger.info(f"📊 Converting {len(records)} records to analysis dataframe...")
    data = []
    replica_merged_percentiles = False

    logger.info("🔍 Analyzing parameter variations for meaningful legend names...")
    varying_params = get_varying_parameters(records, priority_keys=legend_keys)
    if varying_params:
        logger.info(f"   Found varying parameters: {', '.join(sorted(varying_params))}")
    else:
        logger.info("   No varying parameters found - using default naming")

    logger.info("📝 Processing records and extracting metrics...")
    for record in records:
        if not record.run_identity.get("guidellm") or record.metrics.get("no_benchmarks_found"):
            continue

        legend_name = create_legend_name(record, varying_params)

        # Extract performance curves data
        request_rates = record.metrics.get("request_rate", [])
        replica_merged_percentiles |= bool(record.metrics.get("performance_curves_replica_merged"))

        if not (
            isinstance(request_rates, list)
            and len(request_rates) > 0
            and "performance_curves" in record.metrics
        ):
            # Skip records that don't have the expected curve format
            logger.info(f"   ⚠️  Skipping {legend_name} - no performance curves found")
            continue

        # Expand performance curves into multiple data points
        logger.info(
            f"   🔄 Expanding performance curves for {legend_name} ({len(request_rates)} points)"
        )
        curves = record.metrics.get("performance_curves", {})

        for i, rate in enumerate(request_rates):
            # Create one row per rate point
            row = {
                # Identity and configuration
                "test_configuration": legend_name,
                "test_base_path": record.test_base_path,
                "rate_point_index": i,
                # All distinguishing labels as individual columns
                **{f"label_{k}": v for k, v in record.distinguishing_labels.items()},
                # Core performance metrics from curves
                "strategy": record.metrics.get("strategy", "unknown"),
                "duration": record.metrics.get("duration", 0.0),
                "request_concurrency": _safe_get_curve_value(
                    curves,
                    "request_concurrency",
                    i,
                    record.metrics.get("request_concurrency", 1.0),
                ),
                "intended_concurrency": _safe_get_curve_value(
                    curves,
                    "intended_concurrency",
                    i,
                    record.metrics.get("request_concurrency", 1.0),
                ),
                "request_rate": rate,
                "successful_requests": _safe_get_curve_value(curves, "successful_requests", i, 0),
                "errored_requests": _safe_get_curve_value(curves, "errored_requests", i, 0),
                "error_ratio": _error_ratio_at_point(curves, i),
                # Token metrics from curves
                "tokens_per_second": _safe_get_curve_value(curves, "tokens_per_second", i, 0.0),
                "input_tokens_per_second": _safe_get_curve_value(
                    curves, "input_tokens_per_second", i, 0.0
                ),
                "output_tokens_per_second": _safe_get_curve_value(
                    curves, "output_tokens_per_second", i, 0.0
                ),
                "input_tokens_per_request": record.metrics.get("input_tokens_per_request", 0.0),
                "output_tokens_per_request": record.metrics.get("output_tokens_per_request", 0.0),
                "total_tokens_per_request": record.metrics.get("total_tokens_per_request", 0.0),
                # Latency metrics from curves (all in seconds)
                "request_latency_median_s": _safe_get_curve_value(
                    curves, "request_latency_median", i, 0.0
                ),
                "request_latency_max_s": _safe_get_curve_value(
                    curves, "request_latency_max", i, 0.0
                ),
                "request_latency_p95_s": _safe_get_curve_value(
                    curves, "request_latency_p95", i, 0.0
                ),
                "request_latency_p10_s": _safe_get_curve_value(
                    curves, "request_latency_p10", i, 0.0
                ),
                "request_latency_p25_s": _safe_get_curve_value(
                    curves, "request_latency_p25", i, 0.0
                ),
                "request_latency_p50_s": _safe_get_curve_value(
                    curves, "request_latency_p50", i, 0.0
                ),
                "request_latency_p75_s": _safe_get_curve_value(
                    curves, "request_latency_p75", i, 0.0
                ),
                "request_latency_p90_s": _safe_get_curve_value(
                    curves, "request_latency_p90", i, 0.0
                ),
                "ttft_median_s": _safe_get_curve_value(curves, "ttft_median", i, 0.0),
                "ttft_max_s": _safe_get_curve_value(curves, "ttft_max", i, 0.0),
                "ttft_p10_s": _safe_get_curve_value(curves, "ttft_p10", i, 0.0),
                "ttft_p25_s": _safe_get_curve_value(curves, "ttft_p25", i, 0.0),
                "ttft_p50_s": _safe_get_curve_value(curves, "ttft_p50", i, 0.0),
                "ttft_p75_s": _safe_get_curve_value(curves, "ttft_p75", i, 0.0),
                "ttft_p90_s": _safe_get_curve_value(curves, "ttft_p90", i, 0.0),
                "ttft_p95_s": _safe_get_curve_value(curves, "ttft_p95", i, 0.0),
                "itl_median_s": _safe_get_curve_value(curves, "itl_median", i, 0.0),
                "itl_p10_s": _safe_get_curve_value(curves, "itl_p10", i, 0.0),
                "itl_p25_s": _safe_get_curve_value(curves, "itl_p25", i, 0.0),
                "itl_p50_s": _safe_get_curve_value(curves, "itl_p50", i, 0.0),
                "itl_p75_s": _safe_get_curve_value(curves, "itl_p75", i, 0.0),
                "itl_p90_s": _safe_get_curve_value(curves, "itl_p90", i, 0.0),
                "itl_p95_s": _safe_get_curve_value(curves, "itl_p95", i, 0.0),
                "tpot_median_s": _safe_get_curve_value(curves, "tpot_median", i, 0.0),
                "tpot_p95_s": _safe_get_curve_value(curves, "tpot_p95", i, 0.0),
                "output_tokens_per_second_max": _safe_get_curve_value(
                    curves, "output_tokens_per_second_max", i, 0.0
                ),
                "output_tokens_per_second_p10": _safe_get_curve_value(
                    curves, "output_tokens_per_second_p10", i, 0.0
                ),
                "output_tokens_per_second_p25": _safe_get_curve_value(
                    curves, "output_tokens_per_second_p25", i, 0.0
                ),
                "output_tokens_per_second_p50": _safe_get_curve_value(
                    curves, "output_tokens_per_second_p50", i, 0.0
                ),
                "output_tokens_per_second_p75": _safe_get_curve_value(
                    curves, "output_tokens_per_second_p75", i, 0.0
                ),
                "output_tokens_per_second_p90": _safe_get_curve_value(
                    curves, "output_tokens_per_second_p90", i, 0.0
                ),
                "request_rate_max": _safe_get_curve_value(curves, "request_rate_max", i, 0.0),
                "request_rate_p10": _safe_get_curve_value(curves, "request_rate_p10", i, 0.0),
                "request_rate_p25": _safe_get_curve_value(curves, "request_rate_p25", i, 0.0),
                "request_rate_p50": _safe_get_curve_value(curves, "request_rate_p50", i, 0.0),
                "request_rate_p75": _safe_get_curve_value(curves, "request_rate_p75", i, 0.0),
                "request_rate_p90": _safe_get_curve_value(curves, "request_rate_p90", i, 0.0),
            }
            # Per-iteration spread of this rate point, when the sweep repeated
            iteration_values = _iteration_samples_at_point(
                record.metrics.get("repeated_iterations"),
                i,
                row["intended_concurrency"],
            )
            if iteration_values:
                row["iteration_samples"] = iteration_values
            data.append(row)

    if not data:
        logger.info("⚠️  No GuideLLM data found in records")
        return pd.DataFrame()

    logger.info(f"✅ Successfully processed {len(data)} data points from {len(records)} records")
    df = pd.DataFrame(data)
    df.attrs["legend_title"] = create_legend_title(varying_params)
    # Set when a record collapsed multiple replicas per concurrency level:
    # its percentile values are averages of per-replica percentiles, and plots
    # must disclose that instead of presenting them as combined percentiles.
    df.attrs["percentiles_averaged_across_replicas"] = replica_merged_percentiles

    # Sort for consistent ordering
    logger.info("📋 Organizing data by configuration, concurrency, and request rate...")
    # Add custom sort column to ensure heterogeneous comes before multi-turn
    df["_config_sort_key"] = df["test_configuration"].apply(
        lambda x: _custom_configuration_sort_key(x)[0]
    )

    # Sort for consistent plotting, then fill NaN values in numeric columns
    # (error_ratio keeps NaN when unavailable — see the fill loop below)
    df = df.sort_values(
        [
            "_config_sort_key",
            "test_configuration",
            "intended_concurrency",
            "request_rate",
            "rate_point_index",
        ]
    )

    # Remove the temporary sort column
    df = df.drop(columns=["_config_sort_key"])

    # Assign replica_index within each (test_configuration, intended_concurrency) group
    df["replica_index"] = df.groupby(["test_configuration", "intended_concurrency"]).cumcount()

    # Fill NaN values in numeric columns with appropriate defaults.
    # error_ratio is the exception: when the request totals are unavailable the
    # ratio must stay missing (NaN) instead of being reported as 0%.
    # iteration_samples holds per-column lists of floats in dicts; coercing it
    # to numeric would blank it out.
    non_numeric_columns = [
        "test_configuration",
        "test_base_path",
        "strategy",
        "iteration_samples",
    ]
    numeric_columns = [
        col for col in df.columns if col not in non_numeric_columns and "label_" not in col
    ]
    for col in numeric_columns:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")
            if col != "error_ratio":
                df[col] = df[col].fillna(0)

    # Show what we found - preserve custom sort order
    configs = df["test_configuration"].drop_duplicates().tolist()
    total_records = len(
        [
            r
            for r in records
            if r.run_identity.get("guidellm") and not r.metrics.get("no_benchmarks_found")
        ]
    )

    logger.info(
        f"🎯 Expanded {total_records} benchmark records into {len(df)} data points across {len(configs)} configurations:"
    )
    for config in configs:
        config_data = df[df["test_configuration"] == config]
        rate_points = len(config_data)
        rate_range = (
            f"{config_data['request_rate'].min():.1f}-{config_data['request_rate'].max():.1f} req/s"
            if rate_points > 1
            else f"{config_data['request_rate'].iloc[0]:.1f} req/s"
        )
        logger.info(f"   - {config}: {rate_points} rate points ({rate_range})")

    return df


# Core plotting functions that return figures
def create_throughput_scaling_plot(
    df: pd.DataFrame,
    title_context: str = "",
    *,
    error_ratio_text_threshold: float = ERROR_RATIO_TEXT_THRESHOLD,
    error_ratio_cutoff: float = ERROR_RATIO_CUTOFF,
):
    """Create RPS scaling plot: measured request rate vs requested concurrency."""
    try:
        logger.info("📈 Creating RPS scaling plot...")

        if df.empty:
            logger.info("⚠️  No data available for RPS scaling plot")
            return None

        has_replicas = "replica_index" in df.columns and (df["replica_index"] > 0).any()
        x_label = (
            "Cumulated Concurrency Level (Requested)"
            if has_replicas
            else "Concurrency Level (Requested)"
        )

        fig = _build_line_with_replica_scatter(
            df,
            x_col="intended_concurrency",
            y_col="request_rate",
            title=f"RPS Scaling by Configuration{title_context}",
            x_label=x_label,
            y_label="Request Rate (req/s)",
            extra_hover_cols={
                "request_latency_median_s": ":.3f",
                "ttft_median_s": ":.3f",
                "tokens_per_second": ":.0f",
                "request_concurrency": ":.1f",
                "error_ratio": ":.1%",
            },
            error_ratio_text_threshold=error_ratio_text_threshold,
            error_ratio_cutoff=error_ratio_cutoff,
        )

        fig.update_yaxes(rangemode="tozero")

        logger.info("✅ RPS scaling plot created successfully")
        return fig

    except Exception as e:
        logger.info(f"❌ Failed to create RPS scaling plot: {e}")
        return None


def create_latency_vs_concurrency_plot(
    df: pd.DataFrame,
    title_context: str = "",
    y_col: str = "request_latency_median_s",
    y_label: str = "Request Latency (median, s)",
    title_suffix: str = "",
    *,
    error_ratio_text_threshold: float = ERROR_RATIO_TEXT_THRESHOLD,
    error_ratio_cutoff: float = ERROR_RATIO_CUTOFF,
):
    """Create request latency vs requested concurrency line plot."""
    try:
        logger.info("📈 Creating latency vs concurrency plot...")

        if df.empty or y_col not in df.columns:
            logger.info("⚠️  No data available for latency vs concurrency plot")
            return None

        has_replicas = "replica_index" in df.columns and (df["replica_index"] > 0).any()
        x_label = (
            "Cumulated Concurrency Level (Requested)"
            if has_replicas
            else "Concurrency Level (Requested)"
        )
        title = f"Request Latency vs Concurrency{title_suffix}{title_context}"

        fig = _build_line_with_replica_scatter(
            df,
            x_col="intended_concurrency",
            y_col=y_col,
            title=title,
            x_label=x_label,
            y_label=y_label,
            extra_hover_cols={
                "request_rate": ":.1f",
                "request_latency_median_s": ":.3f",
                "request_latency_p95_s": ":.3f",
                "ttft_median_s": ":.3f",
                "request_concurrency": ":.1f",
                "error_ratio": ":.1%",
            },
            y_hover_format=":.3f",
            error_ratio_text_threshold=error_ratio_text_threshold,
            error_ratio_cutoff=error_ratio_cutoff,
        )

        logger.info("✅ Latency vs concurrency plot created successfully")
        return fig

    except Exception as e:
        logger.info(f"❌ Failed to create latency vs concurrency plot: {e}")
        return None


# Line style and opacity per series label in the percentile plots.
# "Max" uses a distinct dash so it reads apart from the P50 solid line.
_PERCENTILE_STYLES: dict[str, tuple[dict, float]] = {
    "P10": ({"width": 2, "dash": "longdash"}, 0.6),
    "P25": ({"width": 2, "dash": "dot"}, 0.7),
    "P50": ({"width": 4, "dash": "solid"}, 1.0),
    "P75": ({"width": 3, "dash": "dash"}, 0.9),
    "P90": ({"width": 2, "dash": "dashdot"}, 0.8),
    "Max": ({"width": 2, "dash": "longdashdot"}, 0.55),
}


def _create_percentiles_plot(
    df: pd.DataFrame,
    *,
    columns: dict[str, str],
    title: str,
    yaxis_title: str,
    log_y: bool = False,
    include_max: bool = False,
):
    """Build a percentile line plot: one line per series label per configuration.

    Args:
        df: dataframe from create_dataframe_from_records, one row per rate point
        columns: series label -> dataframe column (e.g. "P50" -> "ttft_p50_s")
        title: full plot title, including the higher/lower-is-better subtitle
        yaxis_title: y-axis label
        log_y: use a logarithmic y-axis. Mostly relevant with ``include_max``,
            when the Max series is orders of magnitude above the percentiles
            (per-update rate metrics). Zero values cannot appear on a log axis
            and are dropped by plotly.
        include_max: also draw the "Max" series. Off by default: the per-update
            Max dwarfs the percentiles on the rate plots and flattens the
            interesting region.
    """
    if not include_max:
        columns = {label: col for label, col in columns.items() if label != "Max"}

    try:
        import plotly.graph_objects as go

        if df.empty:
            return None

        if df.attrs.get("percentiles_averaged_across_replicas"):
            # Multi-replica levels were merged (see
            # _merge_replica_performance_curves): per-update rate percentiles
            # are summed across replicas — on the cumulated scale, but an
            # approximation of the percentile of the sum — while latency
            # percentiles are averages of per-replica percentiles.
            title += (
                "<br><sup>Replica-merged levels: per-update rate percentiles "
                "summed across replicas; latency percentiles averaged</sup>"
            )

        available = {label: col for label, col in columns.items() if col in df.columns}
        if not available:
            logger.warning(f"⚠️  None of the percentile columns {sorted(columns.values())} found")
            return None

        if not any((df[col] > 0).any() for col in available.values()):
            return None

        fig = go.Figure()
        any_iteration_markers = False

        config_names = df["test_configuration"].drop_duplicates().tolist()
        configurations = sorted_config_names(config_names)
        color_map = config_color_map(config_names)

        for config in configurations:
            config_df = df[df["test_configuration"] == config].sort_values("intended_concurrency")

            for label, col in available.items():
                if col not in config_df.columns or config_df[col].isna().all():
                    continue

                line_style, opacity = _PERCENTILE_STYLES.get(
                    label, ({"width": 2, "dash": "solid"}, 0.8)
                )

                # per-point CV across the repeated-sweep iterations: drawn as a
                # text label on every point of the series and shown in its
                # hover; preformatted, so a missing spread shows as n/a in the
                # hover and draws no text label
                point_customdata = None
                point_text = None
                hovertemplate = None
                if "iteration_samples" in config_df.columns:
                    point_customdata = []
                    for _, point in config_df.iterrows():
                        values = (point.get("iteration_samples") or {}).get(col, [])
                        cv = _coefficient_of_variation(values)
                        point_customdata.append(
                            [f"{cv:.1%}" if cv is not None else "n/a", len(values)]
                        )
                    point_text = [row[0] if row[0] != "n/a" else "" for row in point_customdata]
                    hovertemplate = (
                        f"<b>{config} - {label}</b><br>"
                        "Concurrency: %{x}<br>"
                        f"{yaxis_title}: %{{y:.4g}}<br>"
                        "CV across iterations: %{customdata[0]} "
                        "(%{customdata[1]} iterations)<extra></extra>"
                    )

                has_text = bool(point_text and any(point_text))
                fig.add_trace(
                    go.Scatter(
                        x=config_df["intended_concurrency"],
                        y=config_df[col],
                        mode="lines+markers+text" if has_text else "lines+markers",
                        text=point_text,
                        textposition="top center",
                        textfont={"size": 9},
                        name=f"{config} - {label}",
                        line=dict(color=color_map[config], **line_style),
                        opacity=opacity,
                        legendgroup=f"{config} - {label}",
                        customdata=point_customdata,
                        hovertemplate=hovertemplate,
                    )
                )

                # every repeated-sweep iteration as a translucent marker under
                # its series' mean line (samples come from the
                # "iteration_samples" column; series without samples — and
                # single-iteration runs — draw none)
                if "iteration_samples" not in config_df.columns:
                    continue

                marker_x: list[Any] = []
                marker_y: list[Any] = []
                for _, point in config_df.iterrows():
                    for value in (point.get("iteration_samples") or {}).get(col, []):
                        marker_x.append(point["intended_concurrency"])
                        marker_y.append(value)
                if not marker_y:
                    continue

                any_iteration_markers = True
                fig.add_trace(
                    go.Scatter(
                        x=marker_x,
                        y=marker_y,
                        mode="markers",
                        name=f"{config} - {label} (all iterations)",
                        legendgroup=f"{config} - {label}",
                        showlegend=False,
                        marker=dict(color=color_map[config], size=5, opacity=0.45),
                        hovertemplate=(
                            f"<b>{config} - {label} (one iteration)</b><br>"
                            "Concurrency: %{x}<br>"
                            f"{yaxis_title}: %{{y:.4g}}<extra></extra>"
                        ),
                    )
                )

        if any_iteration_markers:
            title += (
                "<br><sup>translucent markers: every repeated-sweep iteration; "
                "the lines carry their mean; point labels: their CV</sup>"
            )

        fig.update_layout(
            title=title,
            xaxis_title="Concurrency Level (Requested)",
            yaxis_title=yaxis_title,
            showlegend=True,
            legend_title_text=df.attrs.get("legend_title"),
            **PLOT_CONFIG_LARGE,
        )
        if log_y:
            fig.update_yaxes(type="log")
        else:
            fig.update_yaxes(rangemode="tozero")

        return fig

    except Exception as e:
        logger.info(f"Failed to create percentiles plot '{title}': {e}")
        return None


def create_request_latency_percentiles_plot(
    df: pd.DataFrame,
    title_context: str = "",
    *,
    include_max: bool = False,
):
    """Create request latency percentiles plot (P10-P90; Max on ``include_max``)."""
    return _create_percentiles_plot(
        df,
        columns={
            "P10": "request_latency_p10_s",
            "P25": "request_latency_p25_s",
            "P50": "request_latency_p50_s",
            "P75": "request_latency_p75_s",
            "P90": "request_latency_p90_s",
            "Max": "request_latency_max_s",
        },
        title=f"Request Latency Percentiles vs Concurrency{title_context}"
        "<br><sub>Lower is better</sub>",
        yaxis_title="Request Latency (s)",
        include_max=include_max,
    )


def _build_line_with_replica_scatter(
    df: pd.DataFrame,
    *,
    x_col: str,
    y_col: str,
    title: str,
    x_label: str,
    y_label: str,
    extra_hover_cols: dict[str, str],
    y_hover_format: str = ":.1f",
    error_ratio_text_threshold: float = ERROR_RATIO_TEXT_THRESHOLD,
    error_ratio_cutoff: float = ERROR_RATIO_CUTOFF,
):
    """Build a plotly figure with mean trend line and individual replica markers.

    When only one replica exists per concurrency level, behaves identically to
    a plain ``px.line`` call.

    Args:
        error_ratio_text_threshold: error ratio above which a point is labeled 'err X%'
        error_ratio_cutoff: error ratio above which the line is truncated, the
            failing point marked with an ✕ and the later points not drawn
    """
    import plotly.graph_objects as go

    config_order = sorted_config_names(df["test_configuration"].drop_duplicates().tolist())
    color_map = config_color_map(df["test_configuration"].drop_duplicates().tolist())

    hover_cols = [(col, fmt) for col, fmt in extra_hover_cols.items() if col in df.columns]
    hover_col_names = [col for col, _ in hover_cols]
    if hover_cols:
        hover_suffix = "<br>" + "<br>".join(
            f"{col}: %{{customdata[{i}]{fmt}}}" for i, (col, fmt) in enumerate(hover_cols)
        )
    else:
        hover_suffix = ""

    def _customdata(source_df):
        if not hover_col_names:
            return None
        return source_df[hover_col_names].values

    def _error_y_from_samples(x_values, y_values, source_df, y_col_name):
        """error_y config for a trace, from the repeated-iteration samples.

        The line carries the mean across the repeated-sweep iterations; the
        bars reach the per-iteration extremes (min–max around the mean).
        None when no level has at least two sampled iterations — a
        single-iteration run draws no bars at all. ``source_df`` is the frame
        the levels are collected from; it can differ from the frame the trace
        plots (the replica-mean branch plots means of several rows per level).
        """
        if "iteration_samples" not in source_df.columns:
            return None

        samples_by_level: dict[Any, list[float]] = {}
        for _, row in source_df.iterrows():
            for value in (row.get("iteration_samples") or {}).get(y_col_name, []):
                samples_by_level.setdefault(row[x_col], []).append(value)

        above: list[float | None] = []
        below: list[float | None] = []
        any_bar = False
        for x_value, y_value in zip(x_values, y_values, strict=True):
            spread = samples_by_level.get(x_value, [])
            if len(spread) >= 2 and y_value is not None:
                above.append(max(spread) - y_value)
                below.append(y_value - min(spread))
                any_bar = True
            else:
                above.append(None)
                below.append(None)

        if not any_bar:
            return None
        # black so the bars stay readable against any config color, and do
        # not read as a series of their own
        return dict(
            type="data",
            symmetric=False,
            array=above,
            arrayminus=below,
            width=4,
            color="black",
        )

    def _cutoff_scatter(failure_df, *, color, name, legendgroup, hovertemplate):
        """✕ marker at the first rate point with an excessive error ratio."""
        ratio = float(failure_df["error_ratio"].iloc[0])
        return go.Scatter(
            x=failure_df[x_col],
            y=failure_df[y_col],
            mode="markers+text",
            text=[f"err {ratio:.0%}"],
            textposition="top center",
            textfont={"size": 10},
            name=name,
            legendgroup=legendgroup,
            showlegend=False,
            marker=dict(symbol="x", color=color, size=11, line=dict(width=2, color=color)),
            customdata=_customdata(failure_df),
            hovertemplate=hovertemplate,
        )

    def _cutoff_connector_scatter(kept_df, failure_df, *, color, name, legendgroup):
        """Dashed segment joining the last healthy point to the ✕ marker."""
        return go.Scatter(
            x=[kept_df[x_col].iloc[-1], failure_df[x_col].iloc[0]],
            y=[kept_df[y_col].iloc[-1], failure_df[y_col].iloc[0]],
            mode="lines",
            line=dict(color=color, width=2, dash="dash"),
            name=name,
            legendgroup=legendgroup,
            showlegend=False,
            hoverinfo="skip",
        )

    def _add_cutoff_traces(kept_df, failure_df, *, color, name, legendgroup, hovertemplate):
        """✕ marker, joined to the line's last healthy point by a dashed segment."""
        if failure_df is None:
            return
        if not kept_df.empty:
            fig.add_trace(
                _cutoff_connector_scatter(
                    kept_df, failure_df, color=color, name=name, legendgroup=legendgroup
                )
            )
        fig.add_trace(
            _cutoff_scatter(
                failure_df,
                color=color,
                name=name,
                legendgroup=legendgroup,
                hovertemplate=hovertemplate,
            )
        )

    fig = go.Figure()
    any_cutoff = False
    any_spread = False

    for cfg in config_order:
        cfg_df = df[df["test_configuration"] == cfg].sort_values(x_col)
        color = color_map[cfg]

        cfg_has_reps = "replica_index" in cfg_df.columns and (cfg_df["replica_index"] > 0).any()

        if cfg_has_reps:
            mean_df = cfg_df.groupby(x_col, as_index=False).mean(numeric_only=True)
            mean_df = mean_df.sort_values(x_col)
            mean_df, mean_fail = _split_at_error_cutoff(mean_df, error_ratio_cutoff)
            if mean_fail is not None:
                any_cutoff = True

            mean_hover = (
                f"<b>{cfg} (mean)</b><br>"
                f"{x_label}: %{{x}}<br>"
                f"{y_label}: %{{y{y_hover_format}}}"
                f"{hover_suffix}<extra></extra>"
            )
            mean_error_y = _error_y_from_samples(mean_df[x_col], mean_df[y_col], cfg_df, y_col)
            if mean_error_y is not None:
                any_spread = True
            fig.add_trace(
                go.Scatter(
                    x=mean_df[x_col],
                    y=mean_df[y_col],
                    mode="lines+markers+text"
                    if _marker_text(mean_df, error_ratio_text_threshold) is not None
                    else "lines+markers",
                    text=_marker_text(mean_df, error_ratio_text_threshold),
                    textposition="top center",
                    textfont={"size": 10},
                    name=f"{cfg} (mean)",
                    line=dict(color=color, width=2),
                    marker=dict(size=8, symbol="diamond"),
                    customdata=_customdata(mean_df),
                    # plotly renders error_y=None as an empty ErrorY stub —
                    # only pass the kwarg when bars are actually drawn
                    **({"error_y": mean_error_y} if mean_error_y is not None else {}),
                    hovertemplate=mean_hover,
                )
            )
            if mean_fail is not None:
                _add_cutoff_traces(
                    mean_df,
                    mean_fail,
                    color=color,
                    name=f"{cfg} (mean)",
                    legendgroup=f"{cfg} (mean)",
                    hovertemplate=mean_hover,
                )

            replica_indices = sorted(cfg_df["replica_index"].unique())
            replicas_legend = f"{cfg} ({len(replica_indices)} replicas)"
            for ri in replica_indices:
                ri_df = cfg_df[cfg_df["replica_index"] == ri].sort_values(x_col)
                ri_df, ri_fail = _split_at_error_cutoff(ri_df, error_ratio_cutoff)
                if ri_fail is not None:
                    any_cutoff = True

                replica_hover = (
                    f"<b>{cfg} replica {ri}</b><br>"
                    f"{x_label}: %{{x}}<br>"
                    f"{y_label}: %{{y{y_hover_format}}}"
                    f"{hover_suffix}<extra></extra>"
                )
                fig.add_trace(
                    go.Scatter(
                        x=ri_df[x_col],
                        y=ri_df[y_col],
                        mode="markers+text"
                        if _marker_text(ri_df, error_ratio_text_threshold) is not None
                        else "markers",
                        text=_marker_text(ri_df, error_ratio_text_threshold),
                        textposition="top center",
                        textfont={"size": 10},
                        name=replicas_legend,
                        legendgroup=replicas_legend,
                        showlegend=bool(ri == replica_indices[0]),
                        marker=dict(color=color, size=6, opacity=0.6),
                        customdata=_customdata(ri_df),
                        hovertemplate=replica_hover,
                    )
                )
                if ri_fail is not None:
                    fig.add_trace(
                        _cutoff_scatter(
                            ri_fail,
                            color=color,
                            name=replicas_legend,
                            legendgroup=replicas_legend,
                            hovertemplate=replica_hover,
                        )
                    )
        else:
            cfg_df, cfg_fail = _split_at_error_cutoff(cfg_df, error_ratio_cutoff)
            if cfg_fail is not None:
                any_cutoff = True

            cfg_hover = (
                f"<b>{cfg}</b><br>"
                f"{x_label}: %{{x}}<br>"
                f"{y_label}: %{{y{y_hover_format}}}"
                f"{hover_suffix}<extra></extra>"
            )
            # per-iteration min–max bars around the mean, after the cutoff split
            cfg_error_y = _error_y_from_samples(cfg_df[x_col], cfg_df[y_col], cfg_df, y_col)
            if cfg_error_y is not None:
                any_spread = True
            fig.add_trace(
                go.Scatter(
                    x=cfg_df[x_col],
                    y=cfg_df[y_col],
                    mode="lines+markers+text"
                    if _marker_text(cfg_df, error_ratio_text_threshold) is not None
                    else "lines+markers",
                    text=_marker_text(cfg_df, error_ratio_text_threshold),
                    textposition="top center",
                    textfont={"size": 10},
                    name=cfg,
                    line=dict(color=color, width=2),
                    marker=dict(size=8),
                    customdata=_customdata(cfg_df),
                    **({"error_y": cfg_error_y} if cfg_error_y is not None else {}),
                    hovertemplate=cfg_hover,
                )
            )
            if cfg_fail is not None:
                _add_cutoff_traces(
                    cfg_df,
                    cfg_fail,
                    color=color,
                    name=cfg,
                    legendgroup=cfg,
                    hovertemplate=cfg_hover,
                )

    if any_cutoff:
        title += (
            f"<br><sub>✕ marks the first rate point with >{error_ratio_cutoff:.0%} failed "
            "requests — joined by a dashed line; points beyond it are not shown</sub>"
        )
    if any_spread:
        title += "<br><sub>error bars span min–max across the repeated-sweep iterations</sub>"

    fig.update_layout(
        title=title,
        xaxis_title=x_label,
        yaxis_title=y_label,
        showlegend=True,
        legend_title_text=df.attrs.get("legend_title"),
        **PLOT_CONFIG,
    )
    fig.update_yaxes(rangemode="tozero")

    return fig


def create_token_throughput_vs_concurrency_plot(
    df: pd.DataFrame,
    title_context: str = "",
    *,
    error_ratio_text_threshold: float = ERROR_RATIO_TEXT_THRESHOLD,
    error_ratio_cutoff: float = ERROR_RATIO_CUTOFF,
):
    """Create token throughput vs concurrency line plot."""
    try:
        logger.info("📈 Creating token throughput vs concurrency scaling plot...")

        if df.empty:
            logger.info("⚠️  No data available for token throughput vs concurrency plot")
            return None

        subtitle_parts = ["Higher is better"]

        if "label_deployment_profile" in df.columns:
            deployment_profiles = df["label_deployment_profile"].dropna().unique()
            if len(deployment_profiles) > 0:
                legend_values = df["test_configuration"].unique()
                profile_in_legend = any(
                    any(
                        str(profile).lower() in str(legend).lower()
                        for profile in deployment_profiles
                    )
                    for legend in legend_values
                )

                if not profile_in_legend:
                    if len(deployment_profiles) == 1:
                        subtitle_parts.append(f"Deployment Profile: {deployment_profiles[0]}")
                    else:
                        subtitle_parts.append(
                            f"Deployment Profiles: {', '.join(deployment_profiles)}"
                        )

        subtitle = " | ".join(subtitle_parts)
        title = f"Token Throughput vs Concurrency{title_context}<br><sub>{subtitle}</sub>"

        has_replicas = "replica_index" in df.columns and (df["replica_index"] > 0).any()
        x_label = (
            "Cumulated Concurrency Level (Requested)"
            if has_replicas
            else "Concurrency Level (Requested)"
        )

        fig = _build_line_with_replica_scatter(
            df,
            x_col="intended_concurrency",
            y_col="output_tokens_per_second",
            title=title,
            x_label=x_label,
            y_label="Output Tokens per Second",
            extra_hover_cols={
                "request_rate": ":.1f",
                "ttft_median_s": ":.3f",
                "request_latency_median_s": ":.3f",
                "request_concurrency": ":.1f",
                "error_ratio": ":.1%",
            },
            error_ratio_text_threshold=error_ratio_text_threshold,
            error_ratio_cutoff=error_ratio_cutoff,
        )

        logger.info("✅ Token throughput vs concurrency plot created successfully")
        return fig

    except Exception as e:
        logger.info(f"❌ Failed to create token throughput vs concurrency plot: {e}")
        return None


def create_cumulated_throughput_vs_concurrency_plot(df: pd.DataFrame, title_context: str = ""):
    """Create cumulated token throughput vs cumulated concurrency line plot.

    Sums tokens_per_second and intended_concurrency across replicas at each rate point.
    Only meaningful when replicas exist — returns None otherwise.
    """
    try:
        logger.info("📈 Creating cumulated throughput vs concurrency plot...")
        import plotly.graph_objects as go

        if df.empty:
            return None

        if "replica_index" not in df.columns or not (df["replica_index"] > 0).any():
            logger.info("   ⏩ Skipping cumulated plot — no multi-replica data")
            return None

        config_names = df["test_configuration"].drop_duplicates().tolist()
        config_order = sorted_config_names(config_names)

        cumulated = (
            df.groupby(["test_configuration", "intended_concurrency"], sort=False)
            .agg(
                cumulated_tokens_per_second=("output_tokens_per_second", "sum"),
                cumulated_concurrency=("intended_concurrency", "sum"),
            )
            .reset_index()
        )

        color_map = config_color_map(config_names)

        fig = go.Figure()
        for cfg in config_order:
            cfg_df = cumulated[cumulated["test_configuration"] == cfg].sort_values(
                "cumulated_concurrency"
            )
            color = color_map[cfg]
            fig.add_trace(
                go.Scatter(
                    x=cfg_df["cumulated_concurrency"],
                    y=cfg_df["cumulated_tokens_per_second"],
                    mode="lines+markers",
                    name=cfg,
                    line=dict(color=color, width=2),
                    marker=dict(size=8),
                    hovertemplate=(
                        f"<b>{cfg}</b><br>"
                        "Cumulated Concurrency: %{x}<br>"
                        "Cumulated Tokens/s: %{y:.1f}<extra></extra>"
                    ),
                )
            )

        subtitle = "Sum across replicas | Higher is better"
        title = (
            f"Cumulated Token Throughput vs Cumulated Concurrency{title_context}"
            f"<br><sub>{subtitle}</sub>"
        )
        fig.update_layout(
            title=title,
            xaxis_title="Cumulated Concurrency Level",
            yaxis_title="Cumulated Tokens per Second",
            showlegend=True,
            legend_title_text=df.attrs.get("legend_title"),
            **PLOT_CONFIG,
        )
        fig.update_yaxes(rangemode="tozero")

        logger.info("✅ Cumulated throughput vs concurrency plot created successfully")
        return fig

    except Exception as e:
        logger.info(f"❌ Failed to create cumulated throughput vs concurrency plot: {e}")
        return None


def create_requested_vs_effective_concurrency_plot(
    df: pd.DataFrame,
    title_context: str = "",
    *,
    error_ratio_text_threshold: float = ERROR_RATIO_TEXT_THRESHOLD,
    error_ratio_cutoff: float = ERROR_RATIO_CUTOFF,
):
    """Create requested vs effective concurrency plot with a y=x reference line."""
    try:
        logger.info("📈 Creating requested vs effective concurrency plot...")

        if df.empty:
            return None

        has_replicas = "replica_index" in df.columns and (df["replica_index"] > 0).any()
        x_label = "Cumulated Requested Concurrency" if has_replicas else "Requested Concurrency"

        fig = _build_line_with_replica_scatter(
            df,
            x_col="intended_concurrency",
            y_col="request_concurrency",
            title=f"Requested vs Effective Concurrency{title_context}",
            x_label=x_label,
            y_label="Effective Concurrency",
            extra_hover_cols={
                "request_rate": ":.1f",
                "tokens_per_second": ":.1f",
            },
            error_ratio_text_threshold=error_ratio_text_threshold,
            error_ratio_cutoff=error_ratio_cutoff,
        )

        max_val = max(df["intended_concurrency"].max(), df["request_concurrency"].max())
        import plotly.graph_objects as go

        fig.add_trace(
            go.Scatter(
                x=[0, max_val * 1.1],
                y=[0, max_val * 1.1],
                mode="lines",
                name="ideal (y=x)",
                line=dict(color="gray", width=1, dash="dash"),
                showlegend=True,
            )
        )

        logger.info("✅ Requested vs effective concurrency plot created successfully")
        return fig

    except Exception as e:
        logger.info(f"❌ Failed to create requested vs effective concurrency plot: {e}")
        return None


def create_ttft_analysis_plot(
    df: pd.DataFrame,
    title_context: str = "",
    *,
    error_ratio_text_threshold: float = ERROR_RATIO_TEXT_THRESHOLD,
    error_ratio_cutoff: float = ERROR_RATIO_CUTOFF,
):
    """Create TTFT analysis line plot."""
    try:
        logger.info("📈 Creating TTFT (Time to First Token) analysis plot...")

        if df.empty:
            logger.info("⚠️  No data available for TTFT analysis plot")
            return None

        if "ttft_median_s" not in df.columns:
            logger.warning("⚠️  TTFT column 'ttft_median_s' not found in dataframe")
            logger.info(f"   Available columns: {list(df.columns)}")
            return None

        ttft_data = df["ttft_median_s"]
        non_zero_count = (ttft_data > 0).sum()
        logger.debug(
            f"   TTFT data: {len(ttft_data)} total points, {non_zero_count} non-zero values"
        )
        logger.debug(f"   TTFT range: {ttft_data.min():.4f} - {ttft_data.max():.4f} s")

        if ttft_data.max() == 0:
            logger.warning("⚠️  All TTFT values are zero - plot may appear empty")
        if non_zero_count < 2:
            logger.warning("⚠️  Insufficient non-zero TTFT data for meaningful plot")

        title = f"TTFT vs Concurrency{title_context}<br><sub>Lower is better</sub>"

        fig = _build_line_with_replica_scatter(
            df,
            x_col="intended_concurrency",
            y_col="ttft_median_s",
            title=title,
            x_label="Concurrency Level (Requested)",
            y_label="TTFT P50 (s)",
            extra_hover_cols={
                "request_rate": ":.1f",
                "tokens_per_second": ":.0f",
                "request_concurrency": ":.1f",
                "error_ratio": ":.1%",
            },
            y_hover_format=":.3f",
            error_ratio_text_threshold=error_ratio_text_threshold,
            error_ratio_cutoff=error_ratio_cutoff,
        )

        logger.info("✅ TTFT analysis plot created successfully")
        return fig

    except Exception as e:
        logger.info(f"❌ Failed to create TTFT analysis plot: {e}")
        return None


def create_ttft_percentiles_plot(
    df: pd.DataFrame,
    title_context: str = "",
    *,
    include_max: bool = False,
):
    """Create TTFT percentiles plot (P10-P90; Max on ``include_max``)."""
    return _create_percentiles_plot(
        df,
        columns={
            "P10": "ttft_p10_s",
            "P25": "ttft_p25_s",
            "P50": "ttft_p50_s",
            "P75": "ttft_p75_s",
            "P90": "ttft_p90_s",
            "Max": "ttft_max_s",
        },
        title=f"TTFT Percentiles vs Concurrency{title_context}<br><sub>Lower is better</sub>",
        yaxis_title="TTFT (s)",
        include_max=include_max,
    )


def create_token_throughput_percentiles_plot(
    df: pd.DataFrame,
    title_context: str = "",
    *,
    include_max: bool = False,
    log_scale: bool = False,
):
    """Create token throughput percentiles plot (P10-P90; Max and log scale on flags)."""
    return _create_percentiles_plot(
        df,
        columns={
            "P10": "output_tokens_per_second_p10",
            "P25": "output_tokens_per_second_p25",
            "P50": "output_tokens_per_second_p50",
            "P75": "output_tokens_per_second_p75",
            "P90": "output_tokens_per_second_p90",
            "Max": "output_tokens_per_second_max",
        },
        title=f"Output Token Throughput Percentiles{title_context}"
        "<br><sub>Per-update rates — higher is better</sub>",
        yaxis_title="Output Tokens per Second",
        log_y=log_scale,
        include_max=include_max,
    )


def create_rps_percentiles_plot(
    df: pd.DataFrame,
    title_context: str = "",
    *,
    include_max: bool = False,
    log_scale: bool = False,
):
    """Create RPS percentiles plot (P10-P90; Max and log scale on flags)."""
    return _create_percentiles_plot(
        df,
        columns={
            "P10": "request_rate_p10",
            "P25": "request_rate_p25",
            "P50": "request_rate_p50",
            "P75": "request_rate_p75",
            "P90": "request_rate_p90",
            "Max": "request_rate_max",
        },
        title=f"RPS Percentiles vs Concurrency{title_context}"
        "<br><sub>Per-update rates — higher is better</sub>",
        yaxis_title="Request Rate (req/s)",
        log_y=log_scale,
        include_max=include_max,
    )


# Rows per side-by-side column group in the percentiles table; more than
# this wraps into another "Percentile / RPS / CV" group so the table stays
# readable at the exported PNG height.
_TABLE_ROWS_PER_GROUP = 25


def create_rps_percentiles_cv_table(df: pd.DataFrame, title_context: str = ""):
    """Table of every RPS percentile per level, with its CV across iterations.

    One row per (concurrency level, percentile): the cumulated mean per-update
    request rate and the coefficient of variation of the repeated-sweep
    iterations. Returns None when no level has per-iteration samples —
    single-iteration runs keep the tab without the table.
    """
    try:
        import plotly.graph_objects as go

        if df.empty or "iteration_samples" not in df.columns:
            return None

        percentiles = {
            "P10": "request_rate_p10",
            "P25": "request_rate_p25",
            "P50": "request_rate_p50",
            "P75": "request_rate_p75",
            "P90": "request_rate_p90",
        }
        available = {label: col for label, col in percentiles.items() if col in df.columns}
        if not available:
            return None

        config_names = df["test_configuration"].drop_duplicates().tolist()
        multiple_configs = len(config_names) > 1

        rows: list[tuple[str, str, str]] = []
        for config in sorted_config_names(config_names):
            config_df = df[df["test_configuration"] == config].sort_values("intended_concurrency")
            config_prefix = f"{config} - " if multiple_configs else ""
            for _, point in config_df.iterrows():
                level = point["intended_concurrency"]
                for label, col in available.items():
                    if col not in config_df.columns or pd.isna(point.get(col)):
                        continue
                    values = (point.get("iteration_samples") or {}).get(col, [])
                    cv = _coefficient_of_variation(values)
                    rows.append(
                        (
                            f"{config_prefix}{label} @ c={level:g}",
                            f"{point[col]:,.1f}",
                            f"{cv:.1%}" if cv is not None else "n/a",
                        )
                    )

        if not rows:
            return None

        chunks = [
            rows[i : i + _TABLE_ROWS_PER_GROUP] for i in range(0, len(rows), _TABLE_ROWS_PER_GROUP)
        ]
        tallest = max(len(chunk) for chunk in chunks)
        columns: list[list[str]] = []
        for chunk in chunks:
            padded = chunk + [("", "", "")] * (tallest - len(chunk))
            columns.append([row[0] for row in padded])
            columns.append([row[1] for row in padded])
            columns.append([row[2] for row in padded])

        fig = go.Figure(
            data=[
                go.Table(
                    header=dict(
                        values=["Percentile", "RPS", "CV"] * len(chunks),
                        fill_color="#f5f5f5",
                        align="left",
                        font={"size": 12},
                    ),
                    cells=dict(
                        values=columns,
                        align="left",
                        font={"size": 11},
                        height=24,
                    ),
                )
            ]
        )
        fig.update_layout(
            title=(
                "RPS percentiles per level, with each point's CV "
                f"across the repeated-sweep iterations{title_context}"
            ),
            **PLOT_CONFIG,
        )
        return fig

    except Exception as e:
        logger.info(f"Failed to create RPS percentiles CV table: {e}")
        return None


# Wrapper functions for backward compatibility
def generate_throughput_scaling_analysis(
    records: list[UnifiedResultRecord],
    output_dir: Path,
    title_context: str = "",
    as_image: bool = True,
    report_number: int | None = None,
) -> str | None:
    """Generate throughput scaling analysis and save to file."""
    df = create_dataframe_from_records(records)
    if df.empty:
        return None

    fig = create_throughput_scaling_plot(df, title_context)
    if fig is None:
        return None

    return save_figure(fig, output_dir, "throughput_scaling_analysis", as_image, report_number)


def generate_latency_vs_concurrency_analysis(
    records: list[UnifiedResultRecord],
    output_dir: Path,
    title_context: str = "",
    as_image: bool = True,
    report_number: int | None = None,
) -> str | None:
    """Generate request latency vs requested concurrency analysis and save to file."""
    df = create_dataframe_from_records(records)
    if df.empty:
        return None

    fig = create_latency_vs_concurrency_plot(df, title_context)
    if fig is None:
        return None

    return save_figure(fig, output_dir, "latency_vs_concurrency_analysis", as_image, report_number)


def generate_token_throughput_vs_concurrency(
    records: list[UnifiedResultRecord],
    output_dir: Path,
    title_context: str = "",
    as_image: bool = True,
    report_number: int | None = None,
) -> str | None:
    """Generate token throughput vs concurrency analysis and save to file."""
    logger.debug("\n🚀 Generating token throughput vs concurrency analysis...")
    df = create_dataframe_from_records(records)
    if df.empty:
        return None

    fig = create_token_throughput_vs_concurrency_plot(df, title_context)
    if fig is None:
        return None

    return save_figure(fig, output_dir, "token_throughput_vs_concurrency", as_image, report_number)


def generate_ttft_analysis(
    records: list[UnifiedResultRecord],
    output_dir: Path,
    title_context: str = "",
    as_image: bool = True,
    report_number: int | None = None,
) -> str | None:
    """Generate TTFT analysis and save to file."""
    df = create_dataframe_from_records(records)
    if df.empty:
        return None

    fig = create_ttft_analysis_plot(df, title_context)
    if fig is None:
        return None

    return save_figure(fig, output_dir, "ttft_analysis", as_image, report_number)


def generate_token_throughput_percentiles_analysis(
    records: list[UnifiedResultRecord],
    output_dir: Path,
    title_context: str = "",
    as_image: bool = True,
    report_number: int | None = None,
) -> str | None:
    """Generate token throughput percentiles analysis and save to file."""
    df = create_dataframe_from_records(records)
    if df.empty:
        return None

    fig = create_token_throughput_percentiles_plot(df, title_context)
    if fig is None:
        return None

    # Use larger size for percentiles plot by calling save_figure with custom dimensions
    return save_figure(
        fig,
        output_dir,
        "token_throughput_percentiles",
        as_image,
        report_number,
        width=PLOT_CONFIG_LARGE["width"],
        height=PLOT_CONFIG_LARGE["height"],
    )


def group_comprehensive_records(
    records: list[UnifiedResultRecord],
    group_keys: list[str] | None,
) -> dict[str, list[UnifiedResultRecord]]:
    """
    Group records into navigation sections of the comprehensive report.

    Args:
        records: unified result records
        group_keys: None groups by guidellm_loadshape (default), an empty
            list puts all records in a single section, and a non-empty list
            groups by the combined values of the given label keys.

    Returns:
        Mapping of section names to the records of each section.
    """
    if group_keys is None:
        groups: dict[str, list] = {}
        for record in records:
            loadshape = record.distinguishing_labels.get("guidellm_loadshape", "default")
            groups.setdefault(loadshape, []).append(record)
        logger.info(f"\n🔍 Found {len(groups)} loadshape(s): {', '.join(sorted(groups.keys()))}")
        return groups

    raw_groups: dict[tuple[str, ...], list] = {}
    for record in records:
        key_values = tuple(str(record.distinguishing_labels.get(k, "")) for k in group_keys)
        raw_groups.setdefault(key_values, []).append(record)

    if not group_keys:
        logger.info("\n🔍 Single section (group_keys is an empty list)")
        return {"All Records": records}

    groups = {
        _format_group_key(group_keys, key_values): group_records
        for key_values, group_records in raw_groups.items()
    }
    logger.info(
        f"\n🔍 Grouped by {group_keys}: {len(groups)} group(s): {', '.join(sorted(groups.keys()))}"
    )
    return groups


def _format_group_key(group_keys: list[str], key_values: tuple[str, ...]) -> str:
    """Render a group section title from the label keys and their values."""
    if len(group_keys) == 1:
        return key_values[0]

    return ", ".join(f"{k}={v}" for k, v in zip(group_keys, key_values, strict=True))


def _generate_shared_performance_report(
    records: list[UnifiedResultRecord],
    output_dir: Path,
    title_context: str = "",
    report_number: int | None = None,
    report_title: str = "GuideLLM Performance Analysis",
    report_type: str = "comprehensive",  # "comprehensive" or "comparison"
    grouping_config: dict[str, Any] | None = None,
    legend_keys: list[str] | None = None,
    group_keys: list[str] | None = None,
    error_ratio_text_threshold: float = ERROR_RATIO_TEXT_THRESHOLD,
    error_ratio_cutoff: float = ERROR_RATIO_CUTOFF,
) -> str | None:
    """
    Shared function for generating performance reports with different grouping strategies.

    Args:
        records: List of unified result records
        output_dir: Directory to save files
        title_context: Additional context for titles
        report_number: Optional report number for file naming
        report_title: Title for the report
        report_type: Either "comprehensive" (loadshape grouping) or "comparison" (comparison grouping)
        grouping_config: Configuration for grouping strategy
        legend_keys: Label keys to include in chart legends (whitelist of candidates)
        group_keys: Label keys to group records into navigation sections.
            None falls back to guidellm_loadshape grouping; an empty list puts
            all records in a single section.
        error_ratio_text_threshold: error ratio above which a rate point is
            labeled 'err X%' on the plots
        error_ratio_cutoff: error ratio above which a curve is truncated at the
            first failing rate point and marked with an ✕

    Returns:
        Path to generated report file
    """
    try:
        # Create report identifier using core utilities
        display_title = create_report_title_display(report_title)

        logger.info(f"\n🚀 Starting {display_title} generation...")
        logger.info("=" * 70)

        # Error-ratio thresholds bound to the plot builders that support them
        # (see create_*_plot signatures). The percentile and cumulated plots
        # do not display error ratios and are left unbound.
        error_thresholds = {
            "error_ratio_text_threshold": error_ratio_text_threshold,
            "error_ratio_cutoff": error_ratio_cutoff,
        }

        # Generate all the plots as figures
        # Each entry is (tab_name, main_plot_func, [sub_plot_funcs...])
        # Sub-plots are rendered below the main plot inside the same tab.
        plot_functions = [
            (
                "Token Throughput vs Concurrency",
                functools.partial(create_token_throughput_vs_concurrency_plot, **error_thresholds),
                [
                    (
                        "Token Throughput Percentiles",
                        create_token_throughput_percentiles_plot,
                    ),
                    (
                        "Cumulated Throughput vs Concurrency",
                        create_cumulated_throughput_vs_concurrency_plot,
                    ),
                ],
            ),
            (
                "TTFT Analysis",
                functools.partial(create_ttft_analysis_plot, **error_thresholds),
                [("TTFT Percentiles", create_ttft_percentiles_plot)],
            ),
            (
                "RPS Scaling",
                functools.partial(create_throughput_scaling_plot, **error_thresholds),
                [
                    ("RPS Percentiles", create_rps_percentiles_plot),
                    # per-level table with the CV — only when iterations repeated
                    ("RPS Percentiles Table", create_rps_percentiles_cv_table),
                ],
            ),
            (
                "Latency vs Concurrency",
                functools.partial(create_latency_vs_concurrency_plot, **error_thresholds),
                [
                    (
                        "Request Latency Percentiles",
                        create_request_latency_percentiles_plot,
                    )
                ],
            ),
        ]

        # Group records based on report type
        if report_type == "comprehensive":
            groups = group_comprehensive_records(records, group_keys)
        else:
            # Comparison grouping logic (simplified from original)
            comparison_keys = (
                grouping_config.get("comparison_keys", {"version"})
                if grouping_config
                else {"version"}
            )
            groups = {}
            for record in records:
                # Create group key for comparison
                group_labels = {}
                for k, v in record.distinguishing_labels.items():
                    if k not in comparison_keys:
                        group_labels[k] = v
                group_key = (
                    tuple(sorted(group_labels.items())) if group_labels else ("unified_comparison",)
                )
                if group_key not in groups:
                    groups[group_key] = []
                groups[group_key].append(record)
            logger.info(f"\n🔍 Found {len(groups)} comparison group(s)")

        # Create dedicated directory for this report
        if report_number is not None:
            report_dir_name = compute_report_stem(report_title, report_number)
        else:
            report_dir_name = "performance_analysis"

        report_dir = output_dir / report_dir_name
        report_dir.mkdir(exist_ok=True)
        logger.info(f"\n📁 Created report directory: {report_dir_name}")

        all_plots_data = []
        group_mapping = {}  # Track what each group counter represents

        # Process each group (sorted by key for consistent ordering)
        for group_idx, (group_key, group_records) in enumerate(sorted(groups.items())):
            if report_type == "comprehensive":
                group_name = f"group_{group_idx:03d}"
                group_desc = str(group_key)
            else:
                group_name = f"group_{group_idx:03d}"
                group_desc = (
                    ", ".join(f"{k}={v}" for k, v in group_key)
                    if group_key != ("unified_comparison",)
                    else "All Available Data"
                )

            # Store mapping for debugging/reference
            group_mapping[group_name] = {
                "group_key": group_key,
                "group_desc": group_desc,
                "record_count": len(group_records),
            }

            logger.info(f"\n📊 Processing group: {group_desc}")
            logger.info(f"   Records: {len(group_records)}")

            df = create_dataframe_from_records(group_records, legend_keys=legend_keys)
            if df.empty:
                logger.info(f"   ⚠️  No data available for group: {group_desc}")
                continue

            logger.info(f"   📈 Generating {len(plot_functions)} plots for {group_desc}...")

            # Create subdirectory for this group
            group_dir = report_dir / group_name
            group_dir.mkdir(exist_ok=True)

            # Generate plots for this group
            group_plots = []
            for i, (plot_name, plot_func, sub_plot_funcs) in enumerate(plot_functions, 1):
                logger.info(
                    f"   📊 [{i}/{len(plot_functions)}] Creating {plot_name} for {group_desc}..."
                )
                try:
                    # Create context with group info
                    if report_type == "comprehensive":
                        # Extract model info for loadshape
                        model_info = "Unknown"
                        if group_records:
                            first_record = group_records[0]
                            model_info = (
                                first_record.distinguishing_labels.get("model")
                                or first_record.distinguishing_labels.get("model_name")
                                or first_record.distinguishing_labels.get("llm_model")
                                or first_record.run_identity.get("model")
                                or "Unknown"
                            )
                        subtitle = f"Model: {model_info} | Load Shape: {group_desc}"
                    else:
                        # Comparison group subtitle
                        subtitle = f"Comparison Group: {group_desc}"

                    group_title_context = (
                        f"{title_context}<br><sub>{subtitle}</sub>"
                        if title_context
                        else f"<br><sub>{subtitle}</sub>"
                    )

                    fig = plot_func(df, group_title_context)
                    if fig:
                        # Use counter-based filename to avoid length issues
                        plot_name_safe = plot_name.lower().replace(" ", "_").replace("-", "_")
                        filename = f"{i - 1:03d}__{plot_name_safe}"

                        config = PLOT_CONFIG_LARGE if "Percentiles" in plot_name else PLOT_CONFIG
                        width = config["width"]
                        height = config["height"]
                        png_path = save_figure(
                            fig, group_dir, filename, as_image=True, width=width, height=height
                        )
                        html_path = save_figure(fig, group_dir, filename, as_image=False)

                        if html_path:
                            png_rel_path = (
                                f"{report_dir_name}/{group_name}/{Path(png_path).name}"
                                if png_path
                                else None
                            )
                            html_rel_path = f"{report_dir_name}/{group_name}/{Path(html_path).name}"

                            sub_plots = []
                            for sub_title, sub_func in sub_plot_funcs:
                                sub_fig = sub_func(df, group_title_context)
                                if not sub_fig:
                                    continue
                                sub_filename = (
                                    f"{i - 1:03d}__{plot_name_safe}__sub_{len(sub_plots)}"
                                )
                                sub_png = save_figure(
                                    sub_fig,
                                    group_dir,
                                    sub_filename,
                                    as_image=True,
                                    width=width,
                                    height=height,
                                )
                                sub_html = save_figure(
                                    sub_fig, group_dir, sub_filename, as_image=False
                                )
                                if sub_html:
                                    sub_png_rel = (
                                        f"{report_dir_name}/{group_name}/{Path(sub_png).name}"
                                        if sub_png
                                        else None
                                    )
                                    sub_html_rel = (
                                        f"{report_dir_name}/{group_name}/{Path(sub_html).name}"
                                    )
                                    sub_plots.append((sub_title, sub_png_rel, sub_html_rel))

                            group_plots.append((plot_name, png_rel_path, html_rel_path, sub_plots))
                            logger.debug(
                                f"   ✅ {plot_name} saved - PNG: {png_rel_path}, HTML: {html_rel_path}"
                            )
                            if not png_path:
                                logger.warning(
                                    f"   ⚠️  PNG version of {plot_name} could not be generated (HTML available)"
                                )
                        else:
                            logger.warning(f"   ⚠️  HTML version of {plot_name} could not be saved")
                    else:
                        logger.warning(
                            f"   ⚠️  {plot_name} could not be created for {group_desc} (no figure returned)"
                        )

                except Exception as e:
                    logger.info(f"   ❌ Failed to generate {plot_name} for {group_desc}: {e}")

            # Store group plots data
            if group_plots:
                group_labels_dict = (
                    dict(group_key)
                    if group_key != ("unified_comparison",) and report_type == "comparison"
                    else {}
                )
                all_plots_data.append((group_desc, group_plots, group_labels_dict))

        if not all_plots_data:
            logger.info("❌ No plots were successfully generated")
            return None

        logger.info(f"\n✅ Successfully generated plots for {len(all_plots_data)} group(s)!")

        # Save group mapping for reference
        mapping_file = report_dir / "group_mapping.txt"
        with open(mapping_file, "w", encoding="utf-8") as f:
            f.write("Group Mapping Reference\n")
            f.write("=" * 50 + "\n\n")
            for group_name, info in group_mapping.items():
                f.write(f"{group_name}:\n")
                f.write(f"  Description: {info['group_desc']}\n")
                f.write(f"  Records: {info['record_count']}\n")
                if info["group_key"] != ("unified_comparison",):
                    f.write(
                        f"  Group Key: {dict(info['group_key']) if isinstance(info['group_key'], tuple) else info['group_key']}\n"
                    )
                f.write("\n")

            f.write("Plot Naming Convention:\n")
            f.write("-" * 30 + "\n")
            f.write("000__token_throughput_vs_concurrency.png/html\n")
            f.write("001__ttft_analysis.png/html\n")
            f.write("002__rps_scaling.png/html\n")
            f.write("003__latency_vs_concurrency.png/html\n")

        logger.info(f"📋 Group mapping saved to: {mapping_file.name}")

        # Generate HTML report
        html_content = _generate_html_report(
            all_plots_data, display_title, title_context, report_type, output_dir
        )

        # Save the main HTML report
        main_html_filename = create_report_filename(report_title, report_number)
        main_html_path = output_dir / main_html_filename

        with open(main_html_path, "w", encoding="utf-8") as f:
            f.write(html_content)

        logger.info(f"✅ Report saved as: {main_html_filename}")
        logger.info(f"📁 Individual plots organized in subdirectories under: {report_dir_name}/")
        logger.info("=" * 70)
        logger.info(f"🎉 {display_title} ready: {main_html_path.name}")

        return str(main_html_path)

    except Exception:
        logger.exception(f"❌ Failed to generate {report_type} performance report")
        raise


def _generate_html_report(
    all_plots_data: list[tuple[str, list[tuple[str, str, str]], dict]],
    display_title: str,
    title_context: str,
    report_type: str,
    output_dir: Path,
) -> str:
    """Generate HTML content for the performance report using Jinja2 templating."""

    if report_type == "comprehensive":
        page_description = (
            "Generated performance analysis with separate visualizations for each loadshape"
        )
        nav_header = "Quick Navigation:"
    else:
        page_description = (
            "Generated performance analysis with separate visualizations for each comparison group"
        )
        nav_header = "Quick Navigation:"

    # Set up Jinja2 environment with file-based template loading
    templates_dir = Path(__file__).parent / "templates"
    env = Environment(loader=FileSystemLoader(templates_dir))
    template = env.get_template("performance_report.html")

    # Render template with context
    html_content = template.render(
        display_title=display_title,
        page_description=page_description,
        nav_header=nav_header,
        all_plots_data=all_plots_data,
        report_type=report_type,
        output_dir=output_dir,
        embed_plot_for_report=embed_plot_for_report,
    )

    return html_content


def generate_deployment_profile_report(
    records: list[UnifiedResultRecord],
    output_dir: Path,
    title_context: str = "",
    report_number: int | None = None,
    report_title: str = "GuideLLM Deployment Profile Analysis",
    error_ratio_text_threshold: float = ERROR_RATIO_TEXT_THRESHOLD,
    error_ratio_cutoff: float = ERROR_RATIO_CUTOFF,
) -> str | None:
    """
    Generate performance analysis report with separate plots for comparison groups.

    Groups records by identical test conditions (all labels except the version key) and only
    creates plots for groups that have records with different version values.
    This enables comparing different versions under identical test conditions.

    Args:
        records: List of unified result records
        output_dir: Directory to save files
        title_context: Additional context for titles
        report_number: Optional report number for file naming (e.g., 0 for "Report 00:")
        report_title: Title for the report (used in filename and HTML title)
        error_ratio_text_threshold: error ratio above which a rate point is
            labeled 'err X%' on the plots
        error_ratio_cutoff: error ratio above which a curve is truncated at the
            first failing rate point and marked with an ✕
    """
    return _generate_shared_performance_report(
        records=records,
        output_dir=output_dir,
        title_context=title_context,
        report_number=report_number,
        report_title=report_title,
        report_type="comparison",
        grouping_config={"comparison_keys": {"version"}},
        error_ratio_text_threshold=error_ratio_text_threshold,
        error_ratio_cutoff=error_ratio_cutoff,
    )


def generate_comprehensive_performance_report(
    records: list[UnifiedResultRecord],
    output_dir: Path,
    title_context: str = "",
    report_number: int | None = None,
    report_title: str = "GuideLLM Performance Analysis",
    legend_keys: list[str] | None = None,
    group_keys: list[str] | None = None,
    error_ratio_text_threshold: float = ERROR_RATIO_TEXT_THRESHOLD,
    error_ratio_cutoff: float = ERROR_RATIO_CUTOFF,
) -> str | None:
    """
    Generate comprehensive performance analysis report with separate plots for each loadshape.

    Args:
        records: List of unified result records
        output_dir: Directory to save files
        title_context: Additional context for titles
        report_number: Optional report number for file naming (e.g., 0 for "Report 00:")
        report_title: Title for the report (used in filename and HTML title)
        legend_keys: Label keys to include in chart legends (whitelist of candidates)
        group_keys: Label keys to group records into navigation sections.
            None falls back to guidellm_loadshape grouping; an empty list puts
            all records in a single section.
        error_ratio_text_threshold: error ratio above which a rate point is
            labeled 'err X%' on the plots
        error_ratio_cutoff: error ratio above which a curve is truncated at the
            first failing rate point and marked with an ✕
    """
    return _generate_shared_performance_report(
        records=records,
        output_dir=output_dir,
        title_context=title_context,
        report_number=report_number,
        report_title=report_title,
        report_type="comprehensive",
        legend_keys=legend_keys,
        group_keys=group_keys,
        error_ratio_text_threshold=error_ratio_text_threshold,
        error_ratio_cutoff=error_ratio_cutoff,
    )


def _generate_performance_summary(df: pd.DataFrame) -> dict[str, Any]:
    """Generate performance summary statistics from the dataframe."""
    if df.empty:
        logger.info("⚠️  No data available for performance summary")
        return {}

    logger.info("   🔍 Analyzing best performers across all metrics...")

    # Find best performers
    best_tokens_idx = df["tokens_per_second"].idxmax()
    best_efficiency_idx = (
        df["tokens_per_second"] / df["intended_concurrency"].replace(0, 1)
    ).idxmax()
    best_ttft_idx = df["ttft_median_s"].idxmin()

    # Configuration analysis
    logger.info("   📊 Computing configuration performance rankings...")
    config_performance = (
        df.groupby("test_configuration")
        .agg(
            {
                "tokens_per_second": "max",
                "ttft_median_s": "mean",
                "request_rate": "max",
                "intended_concurrency": "max",
                "request_concurrency": "max",
            }
        )
        .sort_values("tokens_per_second", ascending=False)
    )

    logger.info(f"   ✅ Performance analysis complete for {len(config_performance)} configurations")

    return {
        "total_configurations": len(df["test_configuration"].unique()),
        "total_strategies": len(df),
        "best_tokens": {
            "value": df.loc[best_tokens_idx, "tokens_per_second"],
            "config": df.loc[best_tokens_idx, "test_configuration"],
            "strategy": df.loc[best_tokens_idx, "strategy"],
            "concurrency": df.loc[best_tokens_idx, "intended_concurrency"],
        },
        "best_efficiency": {
            "value": df.loc[best_efficiency_idx, "tokens_per_second"]
            / max(df.loc[best_efficiency_idx, "intended_concurrency"], 1),
            "config": df.loc[best_efficiency_idx, "test_configuration"],
            "strategy": df.loc[best_efficiency_idx, "strategy"],
        },
        "best_ttft": {
            "value": df.loc[best_ttft_idx, "ttft_median_s"],
            "config": df.loc[best_ttft_idx, "test_configuration"],
            "strategy": df.loc[best_ttft_idx, "strategy"],
        },
        "config_ranking": config_performance.to_dict("index"),
    }


def _create_comprehensive_html_report_with_images(
    plots_data: list[tuple[str, str, str]],
    summary_stats: dict[str, Any],
    title_context: str,
    output_dir: Path,
    display_title: str = "GuideLLM Performance Analysis",
) -> str:
    """Create comprehensive HTML performance analysis report with embedded or linked images."""

    html_parts = []

    # HTML header
    html_parts.append(f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{display_title}{title_context}</title>
    <style>
        body {{
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
            max-width: 1200px;
            margin: 0 auto;
            padding: 20px;
            background-color: #f8f9fa;
            line-height: 1.6;
        }}
        .header {{
            background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
            color: white;
            padding: 30px;
            border-radius: 8px;
            margin-bottom: 30px;
            text-align: center;
        }}
        .section {{
            background: white;
            padding: 25px;
            margin-bottom: 25px;
            border-radius: 8px;
            box-shadow: 0 2px 4px rgba(0,0,0,0.1);
        }}
        .plot-section {{
            background: white;
            padding: 25px;
            margin-bottom: 25px;
            border-radius: 8px;
            box-shadow: 0 2px 4px rgba(0,0,0,0.1);
            text-align: center;
        }}
        .plot-image {{
            max-width: 100%;
            height: auto;
            border: 1px solid #ddd;
            border-radius: 5px;
            margin: 10px 0;
            cursor: pointer;
        }}

        .plot-link {{
            display: inline-block;
            margin: 10px 15px 10px 0;
            padding: 12px 20px;
            background: #007bff;
            color: white;
            text-decoration: none;
            border-radius: 5px;
        }}
        .insight {{
            background: #e9f7ef;
            padding: 15px;
            border-left: 4px solid #28a745;
            margin: 15px 0;
        }}
        .stat {{
            background: #fff3cd;
            padding: 10px 15px;
            margin: 8px 0;
            border-left: 4px solid #ffc107;
            border-radius: 0 4px 4px 0;
        }}
        .ranking {{
            background: #f8f9fa;
            padding: 15px;
            border-radius: 5px;
            margin: 10px 0;
        }}
        h1 {{ margin: 0; font-size: 2.5em; }}
        h2 {{ color: #495057; }}
        h3 {{ color: #6c757d; margin-top: 30px; }}
        .meta {{ opacity: 0.9; margin-top: 10px; }}
    </style>
</head>
<body>
    <div class="header">
        <h1>📊 {display_title}</h1>
        <div class="meta">Comprehensive performance analysis including token throughput scaling and latency patterns{title_context}</div>
    </div>""")

    # Analysis plots section
    if plots_data:
        for plot_name, png_path, html_path in plots_data:
            # Use centralized embedding function
            plot_content = embed_plot_for_report(png_path, html_path, plot_name, output_dir)
            html_parts.append(f"""
    <div class="plot-section">
        <h3>📈 {plot_name}</h3>
        {plot_content}
        <br>
        <small>💡 Performance visualization with comprehensive metrics analysis</small>
    </div>""")

    # Footer
    html_parts.append("""
</body>
</html>""")

    return "".join(html_parts)
