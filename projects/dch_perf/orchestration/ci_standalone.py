"""Standalone CI fallback — Click group without Forge vault."""

from __future__ import annotations

import click

import prepare_dch_perf
import test_dch_perf


def fallback_group():
    @click.group()
    @click.option("--presets", multiple=True, help="Set preset configuration before starting")
    @click.pass_context
    def main(ctx: click.Context, presets: tuple[str, ...]) -> None:
        ctx.ensure_object(type("obj", (), {})())
        ctx.obj.presets = list(presets)

    @main.command()
    def prepare() -> int:
        rc = prepare_dch_perf.prepare()
        if rc != 0:
            raise click.exceptions.Exit(rc)
        return rc

    @main.command()
    def test() -> int:
        rc = test_dch_perf.test()
        if rc != 0:
            raise click.exceptions.Exit(rc)
        return rc

    @main.command("pre_cleanup")
    def pre_cleanup() -> int:
        rc = prepare_dch_perf.cleanup()
        if rc != 0:
            raise click.exceptions.Exit(rc)
        return rc

    @main.command("post_cleanup")
    def post_cleanup() -> int:
        rc = prepare_dch_perf.cleanup()
        if rc != 0:
            raise click.exceptions.Exit(rc)
        return rc

    @main.command()
    def preflight() -> int:
        from forge.projects.dch_perf.toolbox.preflight.main import run as pr

        rc = pr(strict=True)
        if rc != 0:
            raise click.exceptions.Exit(rc)
        return rc

    @main.command()
    def launcher() -> int:
        return 0

    return main
