#!/usr/bin/env python3
"""DCH Forge — preflight toolbox (thin entry, logic in departments)."""

from __future__ import annotations

import logging
import os
import pathlib

from forge.projects.dch_perf.toolbox.preflight.common import HAS_DSL

logger = logging.getLogger(__name__)

if HAS_DSL:
    from forge.projects.dch_perf.toolbox.preflight.dsl_tasks import run  # noqa: F401
else:
    from forge.projects.dch_perf.toolbox.preflight.standalone import standalone_checks

    def run(  # type: ignore[no-redef]
        namespace: str = "opendatahub",
        strict: bool = True,
        artifact_dir: pathlib.Path | None = None,
    ) -> int:
        if artifact_dir:
            os.environ["ARTIFACT_DIR"] = str(artifact_dir)
        return standalone_checks(namespace=namespace, strict=strict)


if __name__ == "__main__":
    import argparse

    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    p = argparse.ArgumentParser(description="DCH preflight toolbox")
    p.add_argument("--namespace", default="opendatahub")
    p.add_argument("--strict", action="store_true", default=True)
    p.add_argument(
        "--no-strict", dest="strict", action="store_false", help="only whoami+nodes fatal"
    )
    p.add_argument("--artifact-dir", type=pathlib.Path, default=None)
    a = p.parse_args()
    if a.artifact_dir:
        os.environ["ARTIFACT_DIR"] = str(a.artifact_dir)
    raise SystemExit(run(namespace=a.namespace, strict=a.strict))
