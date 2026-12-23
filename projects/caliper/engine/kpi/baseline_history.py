"""Matching and loading historical KPI records."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .analysis_config import AnalysisConfig
from .dataclasses import HierarchicalKpi, HierarchicalKpiFormat, HierarchicalTestEntry

logger = logging.getLogger(__name__)

KpiSample = tuple[HierarchicalKpi, HierarchicalTestEntry]


def observation_time(timestamp: str | None) -> datetime | None:
    """Normalize ISO timestamps and reject missing or ambiguous dates."""
    if not timestamp:
        return None
    try:
        value = datetime.fromisoformat(timestamp)
    except ValueError:
        return None
    return value.astimezone(UTC) if value.tzinfo is not None else None


def comparison_key(labels: dict[str, Any], keys: list[str]) -> frozenset:
    return frozenset((key, labels[key]) for key in keys if key in labels)


def select_baselines(
    current: HierarchicalKpi,
    test: HierarchicalTestEntry,
    candidates: dict,
    config: AnalysisConfig,
) -> list[KpiSample]:
    if config.uses_otava and not current.is_curve:
        current_time = observation_time(test.metadata.timestamp)
        if current_time is None:
            return []
        return [
            sample
            for sample in candidates.values()
            if (timestamp := observation_time(sample[1].metadata.timestamp)) is not None
            and timestamp < current_time
        ]

    current_key = comparison_key(test.labels, config.comparison_labels)
    return [sample for key, sample in candidates.items() if key != current_key]


def _filter_labels_for_matching(
    labels: dict[str, Any], excluded_labels: set[str]
) -> dict[str, Any]:
    """Filter labels for matching, removing KPI metadata and excluded labels.

    Returns only labels that should be used for baseline matching logic.
    This ensures consistent filtering between analysis and reporting.
    """
    # Known KPI metadata fields that shouldn't be used for matching
    kpi_metadata_fields = {"higher_is_better", "unit", "help", "is_curve"}

    return {
        k: v for k, v in labels.items() if k not in kpi_metadata_fields and k not in excluded_labels
    }


def _match_key(
    labels: dict[str, Any], ignored_labels: list[str], comparison_labels: list[str]
) -> tuple:
    """Build a hashable match key from labels, excluding ignored and comparison labels."""
    excluded = set(ignored_labels) | set(comparison_labels)
    filtered_labels = _filter_labels_for_matching(labels, excluded)
    return tuple(sorted((k, str(v)) for k, v in filtered_labels.items()))


def _is_relevant_baseline(
    labels: dict[str, Any],
    current_keys: dict[str, set[str]],
    config: AnalysisConfig,
) -> bool:
    """Return True if a baseline entry is relevant to the current data.

    A baseline entry is relevant if for every current test label (excluding
    ignored/comparison labels), the baseline:
    - Has the same label with a value that appears in current data

    Baseline entries missing current test labels are rejected (different config).
    Extra baseline labels not present in current are ignored.
    Uses unified filtering logic for consistency between analysis and reporting.
    """
    excluded_labels = set(config.ignored_labels) | set(config.comparison_labels)
    baseline_filtered = _filter_labels_for_matching(labels, excluded_labels)

    # Check each current test label against baseline
    for k, current_values in current_keys.items():
        if k in excluded_labels:
            continue  # Skip ignored/comparison labels
        if k not in baseline_filtered:
            # Baseline missing this label - different configuration, reject
            return False
        # Baseline has this label - check if value matches
        if str(baseline_filtered[k]) not in current_values:
            return False

    return True


def _build_baseline_index(
    baseline_kpi_data: dict[Path, HierarchicalKpiFormat],
    config: AnalysisConfig,
    current_keys: dict[str, set[str]],
) -> dict[tuple, dict[frozenset, tuple[HierarchicalKpi, HierarchicalTestEntry]]]:
    """Index baseline records by (kpi_id, match_key) for fast lookup.

    Records with unexpected labels or irrelevant values are excluded.
    Threshold detectors group baselines by comparison key. Otava keeps
    repeated runs of the same version and deduplicates by version and timestamp.

    Returns mapping from (kpi_id, match_key) -> {comparison_keys_frozenset: (kpi, test)}.
    Same-version entries are excluded at query time by the caller.
    """

    index: dict[tuple, dict[frozenset, tuple[HierarchicalKpi, HierarchicalTestEntry]]] = {}
    for _path, kpi_format in baseline_kpi_data.items():
        for test_entry in kpi_format.tests:
            test_labels = test_entry.labels
            if not _is_relevant_baseline(test_labels, current_keys, config):
                continue

            for kpi in test_entry.kpis:
                kpi_id = kpi.kpi_id
                mk = _match_key(test_labels, config.ignored_labels, config.comparison_labels)
                ck = comparison_key(test_labels, config.comparison_labels)
                if config.uses_otava and not kpi.is_curve:
                    timestamp = observation_time(test_entry.metadata.timestamp)
                    if timestamp is None:
                        continue
                    ck = ck | {("timestamp", timestamp)}
                versions = index.setdefault((kpi_id, mk), {})
                if config.regression_config.get("max_baseline_points") and ck in versions:
                    if versions[ck][1].metadata.timestamp > test_entry.metadata.timestamp:
                        continue
                versions[ck] = (kpi, test_entry)
    return index


def _log_baseline_miss(
    kpi_id: str,
    current_mk: tuple,
    baseline_index: dict[tuple, dict[frozenset, tuple[HierarchicalKpi, HierarchicalTestEntry]]],
) -> None:
    """Log why no baseline matched for a KPI record."""
    candidate_keys = [k for k in baseline_index if k[0] == kpi_id]
    logger.debug("")
    if not candidate_keys:
        logger.debug("  No baseline entry at all for kpi_id=%r", kpi_id)
        return

    current_mk_dict = dict(current_mk)
    logger.debug("  kpi_id=%r: no match. current match_key=\n%s", kpi_id, current_mk_dict)

    for _, baseline_mk in candidate_keys:
        baseline_mk_dict = dict(baseline_mk)
        in_baseline_not_current = {
            k: v for k, v in baseline_mk_dict.items() if current_mk_dict.get(k) != v
        }
        in_current_not_baseline = {
            k: v for k, v in current_mk_dict.items() if baseline_mk_dict.get(k) != v
        }
        logger.debug(
            "    candidate=\n%s\n| baseline_differs=\n%s\n| current_differs=\n%s",
            baseline_mk_dict,
            in_baseline_not_current,
            in_current_not_baseline,
        )


def find_baseline_kpis(historical_dir: Path) -> dict[Path, HierarchicalKpiFormat]:
    """Load all kpis.json files from historical directory.

    Returns mapping of file paths to loaded hierarchical KPI data (schema v2 only).
    """
    baseline_kpis: dict[Path, HierarchicalKpiFormat] = {}
    kpi_files = list(historical_dir.rglob("kpis.json"))

    if not kpi_files:
        logger.warning("No kpis.json files found in: %s", historical_dir)
        return baseline_kpis

    logger.info("Found %d historical KPI files to load", len(kpi_files))

    for kpi_file in kpi_files:
        try:
            if kpi_file.lstat().st_size == 0:
                logger.warning("Skipping %s: empty", kpi_file)
                continue

            with open(kpi_file) as f:
                raw_kpi_data = json.load(f)

            schema_version = raw_kpi_data.get("schema_version", "unknown")
            if schema_version != "2":
                logger.warning(
                    "Skipping %s: unsupported schema version %s", kpi_file, schema_version
                )
                continue

            # Parse into dataclass
            try:
                kpi_data = HierarchicalKpiFormat.from_dict(raw_kpi_data)
                baseline_kpis[kpi_file] = kpi_data
                logger.debug("Loaded baseline: %s", kpi_file)
            except Exception as parse_error:
                logger.error("Failed to parse KPI data from %s: %s", kpi_file, parse_error)
                continue

        except json.JSONDecodeError as e:
            # Try to read first line to check if it's v1 format (JSONL)
            try:
                with open(kpi_file) as f:
                    first_line = f.readline().strip()
                    if first_line:
                        first_line_data = json.loads(first_line)
                        if first_line_data.get("schema_version") == "1":
                            logger.info(
                                "Skipping %s: v1 KPI format (JSONL) is not supported, use v2 hierarchical format",
                                kpi_file,
                            )
                            continue
            except Exception:
                pass  # If first line check fails, fall back to original error

            logger.exception("Failed to load %s: %s", kpi_file, e)
        except Exception as e:
            logger.exception("Failed to load %s: %s", kpi_file, e)

    logger.info("Successfully loaded %d historical KPI files", len(baseline_kpis))
    return baseline_kpis
