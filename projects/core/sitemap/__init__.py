"""
Forge artifact sitemap (v1).

A sitemap is ``_meta/sitemap.yaml`` describing its parent directory: it maps the
important files of an artifact subtree to machine-readable properties, so external
tools can consume artifacts without well-known locations. See "Sitemap v1 Design
Decisions" and forge-internal#6.

- Toolbox tasks declare entries with ``register()``; the DSL runtime flushes the
  file at command exit, on success and on failure.
- Orchestration and standalone producers use ``write()`` (imported directly —
  AGENTS.md grants orchestration ``projects/core/sitemap``).
- Consumers that cannot import Forge Python code (caliper engine, the Control
  Center) use ``sitemap_types.yaml`` (regenerate: ``python -m projects.core.sitemap``)
  and ignore unknown types.

Every sitemap type and type helper is re-exported from ``types`` in one statement:
its ``__all__`` is derived from the registry, so a type added there is exported
here without any per-type listing.
"""

from projects.core.sitemap import types
from projects.core.sitemap.types import *  # noqa: F403 -- the sitemap types, see types.__all__
from projects.core.sitemap.writer import Entry, flush, register, write

__all__ = [
    *types.__all__,
    "Entry",
    "flush",
    "register",
    "write",
]
