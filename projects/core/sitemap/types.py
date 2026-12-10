"""
Sitemap entry types — the producer-side vocabulary of the artifact sitemap.

Each type is a frozen dataclass decorated with @sitemap_type:

- the class name derives the YAML type name (``PrometheusDatabase`` ->
  ``prometheus_database``), so the two cannot drift,
- dataclass fields declare the per-type metadata contract: a field without a
  default is mandatory, and an invalid call fails at the ``register()`` call site,
- class-level ``default_format`` / ``default_level`` / ``default_category``
  attributes (plain attributes, not fields) ride the writer resolution chain.

The set of registered types is the contract shared with consumers that cannot
import Forge Python code (caliper engine, the Control Center):
``sitemap_types.yaml`` is generated from this module
(``python -m projects.core.sitemap``) and kept in sync by a unit test.
"""

import dataclasses
from enum import Enum

SCHEMA_VERSION = 1

# Known category values — a glossary, not a gate: categories are an open
# vocabulary, only the shape of the string is linted. New values get documented
# here as they emerge.
CATEGORIES: dict[str, str] = {
    "result": "the run's outcomes: KPI tables, test metadata, verdicts, notifications",
    "diagnostic": "triage material: execution logs, failure analysis",
    "telemetry": "raw measurement data: prometheus databases, otel traces",
    "record": "provenance and environment: configs, manifests, version markers",
}


class Level(Enum):
    """How loudly an artifact speaks in triage — not the severity of its content."""

    DEBUG = "debug"  # dig-here-only: manifests, env dumps, restart scripts
    INFO = "info"  # normal artifacts of record: logs, configs, KPI tables
    WARNING = "warning"  # flags something unusual: partial results, degraded capture
    CRITICAL = "critical"  # the run broke: failure reports, error notifications


_REGISTRY: dict[str, type] = {}


def get_registry() -> dict[str, type]:
    """All registered sitemap types, keyed by YAML type name."""
    return dict(_REGISTRY)


def _type_name(cls) -> str:
    """Derive the YAML type name: PrometheusDatabase -> "prometheus_database"."""
    return "".join("_" + char.lower() if char.isupper() else char for char in cls.__name__).lstrip(
        "_"
    )


def sitemap_type(cls):
    """Register a frozen-dataclass sitemap entry type."""
    if not dataclasses.is_dataclass(cls):
        raise TypeError(f"@sitemap_type requires a dataclass, got {cls!r}")
    if not cls.__dataclass_params__.frozen:
        raise TypeError(f"@sitemap_type requires a frozen dataclass, got {cls!r}")

    name = _type_name(cls)
    if name in _REGISTRY:
        raise ValueError(f"Duplicate sitemap type {name!r} is already registered")

    cls.type_name = name
    _REGISTRY[name] = cls
    return cls


def metadata_of(instance) -> dict:
    """Serialized metadata fields of a type instance — None-valued optional fields omitted.

    A required field (no default) explicitly set to None is rejected: the published
    entry must carry every field the registry promises to consumers.
    """
    result = {}
    for field in dataclasses.fields(instance):
        value = getattr(instance, field.name)
        if value is None:
            if (
                field.default is dataclasses.MISSING
                and field.default_factory is dataclasses.MISSING
            ):
                raise ValueError(
                    f"Required metadata field {field.name!r} of "
                    f"{type(instance).__name__} cannot be None"
                )
            continue
        result[field.name] = value
    return result


def registry_data() -> dict:
    """Machine-readable registry of the sitemap types: the cross-repo contract."""
    types = {}
    for name, cls in sorted(_REGISTRY.items()):
        entry = {
            "metadata_fields": {
                field.name: {
                    "required": field.default is dataclasses.MISSING
                    and field.default_factory is dataclasses.MISSING
                }
                for field in dataclasses.fields(cls)
            },
        }
        for prop in ("default_format", "default_level", "default_category"):
            value = getattr(cls, prop, None)
            if value is not None:
                entry[prop] = value.value if isinstance(value, Level) else value
        types[name] = entry

    return {
        "schema_version": SCHEMA_VERSION,
        "types": types,
        "categories": dict(CATEGORIES),
    }


# --------------------------------------------------------------------------------------
# Seed registry
#
# Types exist because a consumer does something different with them, not because
# producers feel like distinguishing. Adding a type costs ~4 lines: prefer a new
# type over an untyped escape hatch.
# --------------------------------------------------------------------------------------


@sitemap_type
@dataclasses.dataclass(frozen=True)
class LogFile:
    """Execution log of a component.

    component: what wrote the log — "command" (the toolbox command itself),
        "llmisvc", "kserve-controller", "guidellm", ...
    previous: True for the logs of the previous (crashed) container instance;
        omitted for current logs.
    """

    component: str
    previous: bool | None = None

    default_format = "text"
    default_level = Level.INFO
    default_category = "diagnostic"


@sitemap_type
@dataclasses.dataclass(frozen=True)
class ConfigFile:
    """Configuration of a component, as used during the execution."""

    default_level = Level.INFO
    default_category = "record"


@sitemap_type
@dataclasses.dataclass(frozen=True)
class VersionMarker:
    """File whose content identifies a version (git commit, image tag, ...)."""

    default_format = "text"
    default_level = Level.INFO
    default_category = "record"


@sitemap_type
@dataclasses.dataclass(frozen=True)
class NotificationFile:
    """User-facing notification message emitted during the run."""

    default_format = "text"
    default_level = Level.INFO
    default_category = "result"


@sitemap_type
@dataclasses.dataclass(frozen=True)
class NotificationDirectory:
    """Directory gathering the user notification messages emitted during the run.

    A distinct type from NotificationFile: a directory has no text parse hint, and
    the individual files are indexed separately, each with its own level.
    """

    default_level = Level.INFO
    default_category = "result"


@sitemap_type
@dataclasses.dataclass(frozen=True)
class PrometheusDatabase:
    """Snapshot of a Prometheus TSDB, importable for offline querying."""

    time_range: tuple[str, str]
    scrape_interval: str | None = None

    default_format = "prometheus-tsdb"
    default_level = Level.INFO
    default_category = "telemetry"


@sitemap_type
@dataclasses.dataclass(frozen=True)
class OtelTrace:
    """OpenTelemetry trace capture."""

    default_level = Level.INFO
    default_category = "telemetry"


@sitemap_type
@dataclasses.dataclass(frozen=True)
class KpiTable:
    """Table of the performance indicators measured by the run."""

    metrics: tuple[str, ...]

    default_format = "csv"
    default_level = Level.INFO
    default_category = "result"


@sitemap_type
@dataclasses.dataclass(frozen=True)
class BenchmarkResults:
    """Raw output of a benchmark run, consumed by the post-processing."""

    default_format = "json"
    default_level = Level.INFO
    default_category = "result"


@sitemap_type
@dataclasses.dataclass(frozen=True)
class TestMetadata:
    """Metadata describing the test execution (consumers parse it with its own schema)."""

    default_format = "yaml"
    default_level = Level.INFO
    default_category = "result"


@sitemap_type
@dataclasses.dataclass(frozen=True)
class ReportHtml:
    """Standalone HTML report renderable in a browser."""

    default_format = "html"
    default_level = Level.INFO
    default_category = "result"


@sitemap_type
@dataclasses.dataclass(frozen=True)
class PlotImage:
    """Standalone chart image."""

    default_format = "png"
    default_level = Level.INFO
    default_category = "result"


@sitemap_type
@dataclasses.dataclass(frozen=True)
class FailureReport:
    """Summary of the failure of the run, for agent analysis."""

    default_format = "text"
    default_level = Level.CRITICAL
    default_category = "result"


@sitemap_type
@dataclasses.dataclass(frozen=True)
class ManifestBundle:
    """Kubernetes manifests, kept for record.

    resource: the Kubernetes kind the bundle describes — "llminferenceservice",
        "deployment", ... (lowercase singular).
    origin: "source" — the manifest as sent to the cluster; "cluster" — the
        object state captured back from the live cluster.
    """

    resource: str
    origin: str

    default_format = "yaml"
    default_level = Level.DEBUG
    default_category = "record"


@sitemap_type
@dataclasses.dataclass(frozen=True)
class Script:
    """Runnable script produced by the framework."""

    default_format = "text"
    default_level = Level.DEBUG
    default_category = "record"


# --------------------------------------------------------------------------------------
# Public surface
#
# The seed types above are the bulk of it. Their names are derived from the
# registry, so a type added anywhere in this module is exported automatically —
# no hand-maintained list to drift out of sync. ``metadata_of`` stays unexported:
# a writer-internal helper, not part of the producer vocabulary.
# --------------------------------------------------------------------------------------

__all__ = [
    "CATEGORIES",
    "Level",
    "SCHEMA_VERSION",
    "get_registry",
    "registry_data",
    "sitemap_type",
    *(cls.__name__ for cls in sorted(_REGISTRY.values(), key=lambda cls: cls.__name__)),
]
