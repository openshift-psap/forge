"""
Sitemap writer — buffered registration for toolbox tasks, immediate write for others.

A sitemap is ``_meta/sitemap.yaml`` describing its parent directory. Two surfaces:

- ``register()`` — the toolbox-task surface. Buffered, keyed by the current
  ``ARTIFACT_DIR`` (thread-local); the DSL runtime flushes the file once at command
  exit, on success and on failure. Registration order is free: the file only has to
  exist by flush time.
- ``write()`` — the orchestration / standalone surface. Serializes immediately;
  there is no command context. Orchestration imports ``projects.core.sitemap``
  directly (AGENTS.md layering).

Merging is union: same path + equal entry is a no-op (retry-safe), same path +
conflicting entry is an error. ``producer`` (the registering file:line) is
provenance, not identity: the first registration wins.
"""

import dataclasses
import inspect
import logging
import os
import re
import tempfile
import threading
from pathlib import Path

import yaml

import projects.core.library.env as env
from projects.core.sitemap.types import (
    SCHEMA_VERSION,
    ConfigFile,
    FailureReport,
    Level,
    LogFile,
    NotificationDirectory,
    Script,
    get_registry,
    metadata_of,
)

# One logger per surface — the sitemap has two entrypoints:
# - the task surface: register() and flush() run inside toolbox commands, where the
#   "DSL" logger is the one captured in the command task log (see dsl/runtime.py);
# - the orchestration surface: write() runs outside any command, under the module
#   logger so its records follow the caller's logging configuration.
task_logger = logging.getLogger("DSL")
logger = logging.getLogger(__name__)

SITEMAP_RELPATH = "_meta/sitemap.yaml"

# Frames under this directory are skipped when capturing the producer: the sitemap
# package itself, never the registering code.
_SKIP_FRAME_DIRS = (Path(__file__).resolve().parent,)

_CATEGORY_RE = re.compile(r"[a-z][a-z0-9_]*")

_SUFFIX_FORMATS = {
    ".yaml": "yaml",
    ".yml": "yaml",
    ".json": "json",
    ".jsonl": "jsonl",
    ".csv": "csv",
    ".tsv": "tsv",
    ".txt": "text",
    ".log": "text",
    ".html": "html",
    ".htm": "html",
    ".md": "markdown",
    ".png": "png",
    ".svg": "svg",
    ".parquet": "parquet",
}

_LOCK = threading.Lock()
# artifact_dir -> {relative posix path -> (Entry, producer)}
_BUFFER: dict[Path, dict[str, tuple["Entry", str]]] = {}


@dataclasses.dataclass(frozen=True)
class Entry:
    """A sitemap entry: a @sitemap_type instance plus the manual properties."""

    type: object
    description: str | None = None
    format: str | None = None
    level: Level | str | None = None
    category: str | None = None
    optional: bool = False

    def __post_init__(self):
        # a bare class reference also has type_name (class attribute): reject it too
        if isinstance(self.type, type) or not hasattr(self.type, "type_name"):
            raise TypeError(
                f"Sitemap entry type must be a @sitemap_type instance, got {self.type!r}"
            )
        # the exact class must be registered under that name: rejects subclasses of a
        # registered type and instances of a type whose registration was rolled back
        if get_registry().get(self.type.type_name) is not type(self.type):
            raise TypeError(
                f"{type(self.type).__name__!r} is not a registered @sitemap_type "
                f"(its type_name {self.type.type_name!r} is owned by another class)"
            )
        # fail fast on required metadata fields explicitly set to None
        metadata_of(self.type)
        if isinstance(self.level, str):
            object.__setattr__(self, "level", Level(self.level))
        if self.category is not None and not _CATEGORY_RE.fullmatch(self.category):
            raise ValueError(
                f"Invalid sitemap category {self.category!r}: "
                "expected a lowercase snake_case string"
            )


def _log_entry(log, rel, entry):
    """One info line per declared entry, on the logger of the calling surface."""
    log.info(
        "Sitemap entry %s: %s — %s",
        rel,
        entry.type.type_name,
        entry.description or "(no description)",
    )


def register(
    path,
    *,
    type,
    description=None,
    format=None,
    level=None,
    category=None,
    optional=False,
) -> Path:
    """
    Declare a file or directory of the current toolbox command in its sitemap.

    Buffered: the sitemap file is written once by the DSL runtime at command exit
    (see flush()), so this may be called before or after the file is written.

    Args:
        path: file or directory, relative to the command artifact dir, or absolute
            (must resolve under it).
        type: an instance of a @sitemap_type type, e.g. ``PrometheusDatabase(...)``.
        description: one-line, human-readable.
        format: parse hint; defaults to the type default, then the file suffix.
        level: triage level; defaults to the type default, then "info".
        category: open vocabulary (lowercase snake_case); defaults to the type
            default, and stays absent when neither provides one.
        optional: the entry is expected but may legitimately be absent.

    Returns:
        The resolved path of the entry — register-before-write friendly.
    """
    entry = Entry(
        type=type,
        description=description,
        format=format,
        level=level,
        category=category,
        optional=optional,
    )

    artifact_dir = Path(env.ARTIFACT_DIR).resolve()
    candidate = Path(path)
    resolved = (
        candidate.resolve() if candidate.is_absolute() else (artifact_dir / candidate).resolve()
    )
    if not resolved.is_relative_to(artifact_dir):
        raise ValueError(
            f"Sitemap entry {str(path)!r} resolves outside the artifact dir {artifact_dir}"
        )
    rel = resolved.relative_to(artifact_dir).as_posix()

    producer = _capture_producer()

    with _LOCK:
        entries = _BUFFER.setdefault(artifact_dir, {})
        existing = entries.get(rel)
        if existing is not None:
            if existing[0] == entry:
                return resolved  # idempotent re-registration (e.g. @retry)
            raise ValueError(
                f"Conflicting sitemap registrations for {rel!r}:\n"
                f"  existing: {existing[0]}\n"
                f"  new:      {entry}"
            )
        entries[rel] = (entry, producer)

    _log_entry(task_logger, rel, entry)

    return resolved


def write(target_dir, entries) -> Path:
    """
    Write a sitemap for an arbitrary directory — the orchestration / standalone surface.

    Unlike register(), this serializes immediately: no command context, no buffering.
    All entries share the producer of this call.

    Args:
        target_dir: the directory the sitemap describes; its _meta/sitemap.yaml is
            written.
        entries: {relative path: Entry, or a bare @sitemap_type instance}.

    Returns:
        The path of the written sitemap file.
    """
    target_dir = Path(target_dir).resolve()
    producer = _capture_producer()

    resolved: dict[str, tuple[Entry, str]] = {}
    for rel, value in entries.items():
        if Path(rel).is_absolute():
            raise ValueError(
                f"Sitemap entry path {str(rel)!r} must be relative to the sitemap "
                f"directory {target_dir}"
            )
        entry = value if isinstance(value, Entry) else Entry(type=value)
        key = Path(rel).as_posix()
        if key in resolved and resolved[key][0] != entry:
            raise ValueError(f"Conflicting sitemap entries for {key!r}")
        resolved[key] = (entry, producer)

    if not resolved:
        raise ValueError("Cannot write an empty sitemap")

    _validate_entries(target_dir, resolved)
    for rel, (entry, _) in resolved.items():
        _log_entry(logger, rel, entry)
    return _dump(target_dir, resolved)


def flush(artifact_dir=None, *, task_failed: bool = False) -> Path | None:
    """
    Write _meta/sitemap.yaml for a command artifact dir.

    Called by the DSL runtime at command exit, on success and on failure. Seeds the
    entries of the framework-generated files, merges the buffered registrations,
    validates their existence, and writes the file.

    Args:
        artifact_dir: the command artifact dir; defaults to the current ARTIFACT_DIR.
        task_failed: when the command failed, entries pointing to files the task
            never got to write are omitted (with a warning) instead of aborting the
            publication — the sitemap of a failed run is the most valuable one, and
            the task error is already raised. Strict otherwise.

    Returns:
        The path of the written sitemap, or None when there is nothing to describe.
    """
    artifact_dir = Path(artifact_dir or env.ARTIFACT_DIR).resolve()

    with _LOCK:
        # snapshot: registrations may be added while the publication is running
        registered = dict(_BUFFER.get(artifact_dir, {}))

    entries = _framework_entries(artifact_dir)
    for rel, value in registered.items():
        if rel in entries and entries[rel][0] != value[0]:
            raise ValueError(
                f"Conflicting sitemap registrations for {rel!r}:\n"
                f"  framework: {entries[rel][0]}\n"
                f"  task:      {value[0]}"
            )
        entries.setdefault(rel, value)

    if not entries:
        return None

    missing = _missing_entries(artifact_dir, entries)
    if missing:
        if not task_failed:
            raise ValueError(_missing_entries_error(missing))
        task_logger.warning(
            "The task failed before these sitemap entries were written; "
            "omitting them from the sitemap: %s",
            ", ".join(missing),
        )
        entries = {rel: value for rel, value in entries.items() if rel not in set(missing)}

    _check_containment(artifact_dir, entries)
    sitemap_path = _dump(artifact_dir, entries)

    # consume the published registrations only now that the file is on disk, and only
    # those: registrations added while the dump was running stay buffered
    with _LOCK:
        pending = _BUFFER.get(artifact_dir)
        if pending is not None:
            for rel in registered:
                pending.pop(rel, None)
            if not pending:
                _BUFFER.pop(artifact_dir, None)

    return sitemap_path


def _framework_entries(artifact_dir: Path) -> dict[str, tuple[Entry, str]]:
    """Entries for the files the DSL runtime itself produces, seeded at flush time.

    Only existing files are seeded; the producer is the flush() caller (the runtime),
    since the seeding code lives in this package and is skipped by the stack walk.
    """
    candidates = [
        (
            "task.log",
            Entry(
                type=LogFile(component="command"),
                description="Execution log of the toolbox command",
            ),
        ),
        (
            "task-always.log",
            Entry(
                type=LogFile(component="command"),
                description="Log of the @always tasks executed after a failure",
                optional=True,
            ),
        ),
        (
            "FAILURE.txt",
            Entry(
                type=FailureReport(),
                description="Failure summary for agent analysis",
                optional=True,
            ),
        ),
        (
            "_meta/metadata.yaml",
            Entry(
                type=ConfigFile(),
                description="Execution metadata of the toolbox command",
                level=Level.DEBUG,
            ),
        ),
        (
            "_meta/restart.sh.txt",
            Entry(
                type=Script(),
                description="Script restarting the command with the same arguments",
            ),
        ),
        (
            "_meta/env.txt",
            Entry(
                type=ConfigFile(),
                description="Environment variables snapshot",
                level=Level.DEBUG,
            ),
        ),
        (
            "_meta/context.yaml",
            Entry(
                type=ConfigFile(),
                description="Final shared context of the command",
                optional=True,
            ),
        ),
        (
            "_user_notification",
            Entry(
                type=NotificationDirectory(),
                description="User notification messages emitted during the run",
                optional=True,
            ),
        ),
    ]

    producer = _capture_producer()
    return {rel: (entry, producer) for rel, entry in candidates if (artifact_dir / rel).exists()}


def _validate_entries(artifact_dir: Path, entries: dict[str, tuple[Entry, str]]) -> None:
    """Strict validation for direct write() callers: no escape, nothing missing."""
    _check_containment(artifact_dir, entries)
    missing = _missing_entries(artifact_dir, entries)
    if missing:
        raise ValueError(_missing_entries_error(missing))


def _check_containment(artifact_dir: Path, entries: dict[str, tuple[Entry, str]]) -> None:
    """Every entry must resolve inside the artifact dir — symlink swaps included."""
    escaping = [
        rel for rel in entries if not (artifact_dir / rel).resolve().is_relative_to(artifact_dir)
    ]
    if escaping:
        raise ValueError(
            f"Sitemap entries resolve outside the sitemap directory {artifact_dir}: "
            f"{', '.join(sorted(escaping))}"
        )


def _missing_entries(artifact_dir: Path, entries: dict[str, tuple[Entry, str]]) -> list[str]:
    return sorted(
        rel
        for rel, (entry, _) in entries.items()
        if not entry.optional and not (artifact_dir / rel).exists()
    )


def _missing_entries_error(missing: list[str]) -> str:
    return (
        "Sitemap entries point to missing files (mark them optional=True if they "
        f"may legitimately be absent): {', '.join(missing)}"
    )


def _dump(artifact_dir: Path, entries: dict[str, tuple[Entry, str]]) -> Path:
    document = {
        "schema_version": SCHEMA_VERSION,
        "entries": {
            rel: _entry_props(entry, producer, rel)
            for rel, (entry, producer) in sorted(entries.items())
        },
    }

    sitemap_path = artifact_dir / SITEMAP_RELPATH
    sitemap_path.parent.mkdir(parents=True, exist_ok=True)

    # write-then-replace: a failed dump must never leave a truncated sitemap behind
    fd, tmp_path = tempfile.mkstemp(
        dir=sitemap_path.parent, prefix=f"{sitemap_path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            yaml.safe_dump(document, f, sort_keys=False)
        os.replace(tmp_path, sitemap_path)
    except BaseException:
        Path(tmp_path).unlink(missing_ok=True)
        raise
    return sitemap_path


def _entry_props(entry: Entry, producer: str | None, rel: str) -> dict:
    """Materialize an entry: every derived field resolved, no consumer-side defaults."""
    props = {"type": entry.type.type_name}

    if entry.description:
        props["description"] = entry.description

    fmt = (
        entry.format
        or getattr(entry.type, "default_format", None)
        or _SUFFIX_FORMATS.get(Path(rel).suffix.lower())
    )
    if fmt:
        props["format"] = fmt

    level = entry.level or getattr(entry.type, "default_level", None) or Level.INFO
    props["level"] = level.value if isinstance(level, Level) else Level(level).value

    category = entry.category or getattr(entry.type, "default_category", None)
    if category:
        props["category"] = category

    if entry.optional:
        props["optional"] = True

    metadata = metadata_of(entry.type)
    if metadata:
        props["metadata"] = metadata

    if producer:
        props["producer"] = producer

    return props


def _capture_producer() -> str:
    """file:line of the first stack frame outside the sitemap package and its facade."""
    for frame in inspect.stack()[1:]:
        path = Path(frame.filename)
        try:
            path = path.resolve()
        except OSError:
            pass
        if any(path.is_relative_to(directory) for directory in _SKIP_FRAME_DIRS):
            continue
        return f"{_forge_relative(path)}:{frame.lineno}"
    raise RuntimeError("No stack frame outside the sitemap package to attribute the entry to")


def _forge_relative(path: Path) -> str:
    try:
        return str(path.relative_to(env.FORGE_HOME))
    except ValueError:
        return str(path)
