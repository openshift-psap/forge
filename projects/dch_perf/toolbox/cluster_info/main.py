#!/usr/bin/env python3
"""DCH Forge — cluster_info toolbox.

Forge DSL pattern: @task functions + @entrypoint, collected via
execute_tasks() (skeleton/toolbox/cluster_info/main.py).

This version is importable both inside Forge (projects.core.dsl) and
standalone (fallback shell wrappers), so the CI works even without a
full Forge checkout.
"""

from __future__ import annotations

import os
import pathlib
import subprocess

# Try Forge DSL; fall back to plain functions
try:
    from projects.core.dsl import entrypoint, execute_tasks, shell, task  # type: ignore

    HAS_DSL = True
except Exception:
    HAS_DSL = False

    # Minimal shell shim — hardened: list-form, no shell=True, with timeout
    class _Shell:  # type: ignore
        @staticmethod
        def mkdir(p: str) -> None:
            pathlib.Path(p).mkdir(parents=True, exist_ok=True)

        @staticmethod
        def run(
            cmd, stdout_dest=None, check: bool = True, timeout: int = 30
        ) -> subprocess.CompletedProcess:
            if isinstance(cmd, str):
                import shlex

                cmd_list = shlex.split(cmd)
                proc = subprocess.run(cmd_list, capture_output=True, text=True, timeout=timeout)
            else:
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
            if stdout_dest is not None:
                pathlib.Path(stdout_dest).parent.mkdir(parents=True, exist_ok=True)
                pathlib.Path(stdout_dest).write_text(
                    proc.stdout or proc.stderr or "", encoding="utf-8"
                )
            if check and proc.returncode != 0:
                raise RuntimeError(f"command failed: {cmd}: {proc.stderr[:500]}")
            return proc

    shell = _Shell()  # type: ignore
    task = lambda fn: fn  # type: ignore
    entrypoint = lambda fn: fn  # type: ignore
    execute_tasks = lambda *_: None  # type: ignore


def _artifact_dir(args) -> pathlib.Path:
    if hasattr(args, "artifact_dir") and args.artifact_dir:
        return pathlib.Path(args.artifact_dir)
    # Forge sets ARTIFACT_DIR; standalone uses forge-artifacts/
    env_dir = os.environ.get("ARTIFACT_DIR") or os.environ.get("FORGE_ARTIFACT_DIR")
    if env_dir:
        return pathlib.Path(env_dir)
    try:
        from projects.core.library import env  # type: ignore

        return pathlib.Path(env.ARTIFACT_DIR)
    except Exception:
        return pathlib.Path("forge-artifacts") / "cluster_info"


# ---------------------------------------------------------------------------
# DSL tasks (mirror skeleton)
# ---------------------------------------------------------------------------

if HAS_DSL:

    @entrypoint
    def run(*, output_format: str = "text"):  # type: ignore
        return execute_tasks(locals())

    @task
    def prepare_ctx(args, ctx):  # type: ignore
        if args.output_format == "text" or not args.output_format:
            ctx.ext = "txt"
            ctx.output_format = ""
        elif args.output_format == "yaml":
            ctx.ext = "yaml"
            ctx.output_format = "-oyaml"
        elif args.output_format == "json":
            ctx.output_format = "-ojson"
            ctx.ext = "json"
        else:
            raise ValueError(f"Unexpected output_format={args.output_format!r}")

    @task
    def setup_directories(args, ctx):  # type: ignore
        shell.mkdir(str(args.artifact_dir / "artifacts"))
        return "artifacts directory created"

    @task
    def check_whoami(args, ctx):  # type: ignore
        shell.run(
            ["oc", "whoami"], stdout_dest=args.artifact_dir / "artifacts" / "current_user.txt"
        )

    @task
    def get_cluster_nodes(args, ctx):  # type: ignore
        ctx.cluster_nodes_dest = args.artifact_dir / "artifacts" / f"cluster_nodes.{ctx.ext}"
        base_cmd = ["oc", "get", "nodes"]
        if ctx.output_format:
            base_cmd += [ctx.output_format]
        shell.run(base_cmd, stdout_dest=ctx.cluster_nodes_dest)
        # also capture wide for DCH §6.2 link capacity
        shell.run(
            ["oc", "get", "nodes", "-o", "wide"],
            stdout_dest=args.artifact_dir / "artifacts" / "cluster_nodes_wide.txt",
        )

    @task
    def get_cluster_version(args, ctx):  # type: ignore
        shell.run(
            ["oc", "version"], stdout_dest=args.artifact_dir / "artifacts" / "cluster_version.txt"
        )

    @task
    def get_cluster_operators(args, ctx):  # type: ignore
        shell.run(
            ["oc", "get", "co"],
            stdout_dest=args.artifact_dir / "artifacts" / "cluster_operators.txt",
        )

    @task
    def capture_dch_state(args, ctx):  # type: ignore
        """DCH-specific: flight-service deployment, DCS CR, sizing (§6.4)."""
        base = args.artifact_dir / "artifacts"
        for cmd, dest in [
            (
                ["oc", "-n", "opendatahub", "get", "dataconnectservices", "-o", "yaml"],
                base / "dcs.yaml",
            ),
            (
                [
                    "oc",
                    "-n",
                    "opendatahub",
                    "get",
                    "deploy",
                    "-l",
                    "app.kubernetes.io/name=flight-service",
                    "-o",
                    "yaml",
                ],
                base / "flight_deploy.yaml",
            ),
            (
                ["oc", "-n", "opendatahub", "get", "pods", "-o", "wide"],
                base / "pods_opendatahub.txt",
            ),
        ]:
            try:
                shell.run(cmd, stdout_dest=dest)
            except Exception:
                pathlib.Path(dest).write_text(f"# failed: {cmd}\n", encoding="utf-8")
        # Node capacity — avoid shell pipe, use Python directly
        try:
            proc = shell.run(["oc", "get", "nodes", "-o", "json"], check=False)
            import json as _json

            data = _json.loads(proc.stdout or "{}")
            cap = {n["metadata"]["name"]: n["status"]["capacity"] for n in data.get("items", [])}
            (base / "node_capacity.json").write_text(_json.dumps(cap, indent=2), encoding="utf-8")
        except Exception:
            (base / "node_capacity.json").write_text(
                "# failed to capture node capacity\n", encoding="utf-8"
            )

    @task
    def summary_report(args, ctx):  # type: ignore
        # Build summary without shell cat — use Python
        dest = args.artifact_dir / "artifacts" / "summary_report.txt"
        try:
            artifacts = list((args.artifact_dir / "artifacts").glob("*.txt"))
            combined = "\n".join(p.read_text(encoding="utf-8")[:4000] for p in artifacts[:10])
            dest.write_text(combined[:20000], encoding="utf-8")
        except Exception as exc:
            dest.write_text(f"# summary failed: {exc}\n", encoding="utf-8")

else:

    def run(output_format: str = "text", artifact_dir: pathlib.Path | None = None):  # type: ignore[no-redef]
        """Standalone fallback — no DSL."""
        import types

        art = artifact_dir or _artifact_dir(types.SimpleNamespace(artifact_dir=artifact_dir))  # type: ignore
        args = types.SimpleNamespace(output_format=output_format, artifact_dir=art)
        art.mkdir(parents=True, exist_ok=True)
        (art / "artifacts").mkdir(parents=True, exist_ok=True)
        for cmd, dest in [
            (["oc", "whoami"], art / "artifacts" / "current_user.txt"),
            (["oc", "get", "nodes"], art / "artifacts" / "cluster_nodes.txt"),
            (["oc", "version"], art / "artifacts" / "cluster_version.txt"),
            (["oc", "get", "co"], art / "artifacts" / "cluster_operators.txt"),
            (
                ["oc", "-n", "opendatahub", "get", "dataconnectservices", "-o", "yaml"],
                art / "artifacts" / "dcs.yaml",
            ),
        ]:
            shell.run(cmd, stdout_dest=dest, check=False)
        return args

    # expose for test_skeleton pattern: cluster_info(...).cluster_nodes_dest
    run = run  # type: ignore


if __name__ == "__main__":
    import argparse

    p = argparse.ArgumentParser(description="DCH cluster_info toolbox")
    p.add_argument("--output-format", default="text", choices=["text", "json", "yaml"])
    p.add_argument("--artifact-dir", type=pathlib.Path, default=None)
    args = p.parse_args()
    if not args.artifact_dir:
        args.artifact_dir = _artifact_dir(args)
    args.artifact_dir = pathlib.Path(args.artifact_dir)
    run(output_format=args.output_format, artifact_dir=args.artifact_dir) if not HAS_DSL else run(
        output_format=args.output_format
    )  # type: ignore[call-arg]
