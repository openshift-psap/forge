#!/usr/bin/env python3
"""DCH Forge — loadgen toolbox (entrypoint only, Rule 2).

Wraps dch-perf-lab via library/config.py + runner.py.
"""

from __future__ import annotations

import logging
import pathlib

from forge.projects.dch_perf.library.paths import artifact_dir as resolve_artifact_dir
from forge.projects.dch_perf.toolbox.loadgen.config import (
    build_plan,
    effective_matrix_config,
    load_settings,
)
from forge.projects.dch_perf.toolbox.loadgen.runner import LoadgenResult, run_campaign

logger = logging.getLogger(__name__)

try:
    from projects.core.dsl import entrypoint, execute_tasks, shell, task  # type: ignore

    HAS_DSL = True
except Exception:
    HAS_DSL = False

    class _Shell:  # type: ignore
        @staticmethod
        def run(cmd, stdout_dest=None, check: bool = True, timeout: int = 30):
            import pathlib
            import shlex
            import subprocess

            if isinstance(cmd, str):
                cmd = shlex.split(cmd)
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
            if stdout_dest:
                pathlib.Path(stdout_dest).parent.mkdir(parents=True, exist_ok=True)
                pathlib.Path(stdout_dest).write_text(
                    proc.stdout or proc.stderr or "", encoding="utf-8"
                )
            if check and proc.returncode != 0:
                raise RuntimeError(f"{cmd}: {proc.stderr[:800]}")
            return proc

    shell = _Shell()  # type: ignore

    def _identity_decorator(func):  # type: ignore[no-untyped-def]
        return func

    task = _identity_decorator
    entrypoint = _identity_decorator

    def execute_tasks(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        return None


# ---------------------------------------------------------------------------
# DSL tasks (mirror skeleton)
# ---------------------------------------------------------------------------

if HAS_DSL:

    @entrypoint
    def run(
        *,
        presets: list[str] | None = None,
        dry_run: bool = False,
        artifact_dir: str | None = None,
        settings_path: str | None = None,
    ):  # type: ignore
        return execute_tasks(locals())

    @task
    def load_settings_task(args, ctx):  # type: ignore
        ctx.settings_dict = load_settings(args.settings_path)
        ctx.artifact_dir = (
            pathlib.Path(args.artifact_dir) if args.artifact_dir else resolve_artifact_dir()
        )
        ctx.matrix_cfg = effective_matrix_config(
            ctx.settings_dict.get("matrix", ctx.settings_dict)
            if isinstance(ctx.settings_dict, dict)
            else {},
            args.presets,
        )
        ctx.dry_run = bool(args.dry_run)

    @task
    def build_image_if_needed(args, ctx):  # type: ignore
        # ensure loadgen image exists; build if not (quick: reuse existing)
        img = ctx.settings_dict.get("image") or ctx.settings_dict.get("loadgen", {}).get(
            "image", ""
        )
        if img:
            logger.info("Loadgen image: %s", img)
        # idempotent: if image pull fails, campaign will report it clearly

    @task
    def run_campaign(args, ctx):  # type: ignore
        result = run_campaign(
            ctx.matrix_cfg, ctx.settings_dict, ctx.artifact_dir, dry_run=ctx.dry_run
        )
        ctx.result = result
        if not result.success:
            raise RuntimeError(result.message)

else:

    def run(
        cfg: dict | None = None,
        presets: list[str] | None = None,
        dry_run: bool = False,
        artifact_dir: pathlib.Path | str | None = None,
        settings_path: str | None = None,
    ) -> LoadgenResult:
        settings_dict = cfg if cfg is not None else load_settings(settings_path)
        art = pathlib.Path(artifact_dir) if artifact_dir else resolve_artifact_dir()
        matrix_cfg = effective_matrix_config(
            (settings_dict.get("matrix", settings_dict) if isinstance(settings_dict, dict) else {}),
            presets,
        )
        return run_campaign(matrix_cfg, settings_dict, art, dry_run=dry_run)


def describe_matrix(as_json: bool = False, presets: list[str] | None = None) -> None:
    """Describe effective matrix — extracted to match skeleton matrix command (Rule 2)."""

    settings_data = load_settings()
    raw = settings_data.get("matrix", settings_data) if isinstance(settings_data, dict) else {}
    matrix_cfg = effective_matrix_config(raw if isinstance(raw, dict) else {}, presets)
    plan = build_plan(matrix_cfg)
    if as_json:
        import json as json_module

        payload = {
            "spec": plan.spec.as_dict(),
            "expansion": {
                "cells": [cell.id for cell in plan.cells],
                "arms": [arm.label for arm in plan.arms],
                "rungs": list(plan.rungs),
                "repeats": plan.repeats,
                "runs": plan.run_count(),
                "estimated_hours": round(plan.estimated_seconds() / 3600, 2),
            },
        }
        print(json_module.dumps(payload, indent=2, sort_keys=True))
        return
    print(plan.describe())
    print("")
    print(f"{'cell':<16} {'arm':<14} {'rungs':<24} reps")
    print("-" * 56)
    rungs_text = ",".join(str(r) for r in plan.rungs)
    for cell, arm in plan.rows():
        print(f"{cell.id:<16} {arm.label:<14} {rungs_text:<24} {plan.repeats}")


if __name__ == "__main__":
    import argparse

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    p = argparse.ArgumentParser(description="DCH loadgen toolbox (Forge)")
    p.add_argument(
        "--presets", nargs="*", default=None, help="Preset names from presets.d/presets.yaml"
    )
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--artifact-dir", type=str, default=None)
    p.add_argument("--settings", type=str, default=None)
    p.add_argument("--json", action="store_true", help="Print matrix as JSON")
    a = p.parse_args()
    if a.json:
        describe_matrix(as_json=True, presets=a.presets)
        raise SystemExit(0)
    describe_matrix(presets=a.presets)
    if a.dry_run:
        raise SystemExit(0)
    result = run(
        presets=a.presets, dry_run=False, artifact_dir=a.artifact_dir, settings_path=a.settings
    )  # type: ignore[call-arg]
    raise SystemExit(0 if result.success else 1)
