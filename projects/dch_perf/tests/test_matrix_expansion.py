"""Tests for matrix presets (Rule 10)."""

from __future__ import annotations

import pathlib


def test_quick_preset() -> None:
    from forge.projects.dch_perf.toolbox.loadgen.config import (
        build_plan,
        effective_matrix_config,
        load_settings,
    )

    settings = load_settings()
    raw = settings.get("matrix", settings)
    matrix = effective_matrix_config(raw if isinstance(raw, dict) else {}, ["quick"])
    plan = build_plan(matrix)
    # quick: 2 cells ×3 arms (direct+dch/default+dch/headroom) ×3 rungs ×1 =18 (§6.4 overhead needs headroom)
    assert plan.run_count() == 18, f"quick should be 18, got {plan.run_count()}"
    assert len(plan.cells) == 2
    assert len(plan.rungs) == 3


def test_full_no_duplicates() -> None:
    from forge.projects.dch_perf.toolbox.loadgen.config import (
        build_plan,
        effective_matrix_config,
        load_settings,
    )

    settings = load_settings()
    raw = settings.get("matrix", settings)
    matrix = effective_matrix_config(raw if isinstance(raw, dict) else {}, ["full"])
    plan = build_plan(matrix)
    ids = [c.id for c in plan.cells]
    assert len(ids) == len(set(ids)), f"duplicate cells: {ids}"
    # full: 8 cells ×3 arms ×11 rungs ×3 repeats =792 (§10.3 full ladder 1..1024)
    assert plan.run_count() == 792


def test_minimal_single_run() -> None:
    from forge.projects.dch_perf.toolbox.loadgen.config import (
        build_plan,
        effective_matrix_config,
        load_settings,
    )

    settings = load_settings()
    raw = settings.get("matrix", settings)
    matrix = effective_matrix_config(raw if isinstance(raw, dict) else {}, ["minimal"])
    plan = build_plan(matrix)
    assert plan.run_count() == 1
    assert plan.rungs == (16,)


def test_paths_helper() -> None:
    from forge.projects.dch_perf.library.paths import artifact_dir

    assert artifact_dir("/tmp/x") == pathlib.Path("/tmp/x")


def test_artifact_dir_env_precedence(monkeypatch) -> None:
    from forge.projects.dch_perf.library.paths import artifact_dir

    monkeypatch.setenv("ARTIFACT_DIR", "/tmp/a")
    monkeypatch.setenv("FORGE_ARTIFACT_DIR", "/tmp/b")
    # ARTIFACT_DIR wins over FORGE_ARTIFACT_DIR
    assert artifact_dir() == pathlib.Path("/tmp/a")
    monkeypatch.delenv("ARTIFACT_DIR")
    assert artifact_dir() == pathlib.Path("/tmp/b")
    monkeypatch.delenv("FORGE_ARTIFACT_DIR")
    assert artifact_dir() == pathlib.Path("forge-artifacts") / "runs"


def test_effective_matrix_unknown_preset() -> None:
    from forge.projects.dch_perf.toolbox.loadgen.config import effective_matrix_config

    raw = {"matrix": {"cells": ["pg-S-narrow"]}}
    matrix = effective_matrix_config(raw, ["does-not-exist"])
    # Unknown preset should not crash, original matrix preserved
    assert matrix == {"cells": ["pg-S-narrow"]}


def test_verdict_zero_baseline_handled() -> None:
    from forge.projects.dch_perf.toolbox.analyze.compare_report import verdict

    # Zero baseline should not raise ZeroDivisionError
    assert verdict(0, 0, 0.2) == "OK"
    assert verdict(0, 5, 0.2) == "OK"
