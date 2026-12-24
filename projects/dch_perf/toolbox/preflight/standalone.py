"""Standalone fallback — runs without Forge DSL."""

from __future__ import annotations

import pathlib

from forge.projects.dch_perf.toolbox.preflight.checks_standalone import (
    check_crd,
    check_flight,
    check_gateway,
    check_nodes,
    check_olm,
    check_serviceaccount,
    check_whoami,
    write_summary,
)
from forge.projects.dch_perf.toolbox.preflight.common import artifact_dir


def standalone_checks(namespace: str = "opendatahub", strict: bool = True) -> int:
    art = artifact_dir()
    art.mkdir(parents=True, exist_ok=True)
    (art / "artifacts").mkdir(parents=True, exist_ok=True)

    failures: list[str] = []
    warnings: list[str] = []

    check_whoami(art, failures)
    check_nodes(art, failures, warnings)
    check_crd(art, failures)
    check_gateway(art, warnings)
    check_flight(art, namespace, failures)
    check_serviceaccount(namespace, failures, warnings)
    check_olm(art, failures, warnings)

    write_summary(art, failures, warnings)
    return 1 if (failures and strict) else 0
