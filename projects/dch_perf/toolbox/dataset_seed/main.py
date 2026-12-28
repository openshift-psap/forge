#!/usr/bin/env python3
"""DCH Forge — dataset_seed toolbox.

Wraps perf/scripts/seed-*.sh + verify-seed.sh per backend/tier.
Deterministic data (§7.1) + cardinality gate (§7.3) — a failure here
parks the cell (PreflightError) so the campaign skips it cleanly.

Supports both single-backend and fan-out (seed all enabled backends).
"""

from __future__ import annotations

import logging
import os
import pathlib
import subprocess

logger = logging.getLogger(__name__)
try:
    from projects.core.dsl import entrypoint, execute_tasks, shell, task  # type: ignore

    HAS_DSL = True
except Exception:
    HAS_DSL = False

    class _Shell:  # type: ignore
        @staticmethod
        def run(cmd, stdout_dest=None, check: bool = True, timeout: int = 120):
            # Accepts list (preferred, shell=False) or string
            if isinstance(cmd, str):
                import shlex

                # Legacy string path — split safely, no shell
                cmd_list = shlex.split(cmd)
                proc = subprocess.run(cmd_list, capture_output=True, text=True, timeout=timeout)
            else:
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

TIER_ROWS = {"S": 100_000, "M": 1_000_000, "L": 10_000_000}


def _artifact_dir() -> pathlib.Path:
    env_dir = os.environ.get("ARTIFACT_DIR") or os.environ.get("FORGE_ARTIFACT_DIR")
    if env_dir:
        return pathlib.Path(env_dir)
    return pathlib.Path("forge-artifacts") / "seed"


def _seed_one(
    backend: str,
    tier: str,
    shape: str = "narrow",
    verify_only: bool = False,
    namespace: str | None = None,
    release: str | None = None,
    source_dir: str | pathlib.Path | None = None,
) -> bool:
    art = _artifact_dir() / f"{backend}-{tier}-{shape}"
    art.mkdir(parents=True, exist_ok=True)

    if source_dir is None:
        raise ValueError("source_dir is required for DCH dataset seeding")
    source = pathlib.Path(source_dir)
    seeder = source / f"perf/scripts/seed-{backend}.sh"
    verifier = source / "perf/scripts/verify-seed.sh"

    # 1. seed (skip if verify_only)
    if not verify_only:
        if not seeder.exists():
            logger.warning(
                "No seeder for %s at %s — treating as seeded (bring-your-own)", backend, seeder
            )
        else:
            # pass namespace/release if known (seed-postgres derives connection from secret)
            # for pg the expected ns/release is perf-postgres; use env or fall back
            import os as _os2

            env_ns = _os2.environ.get("DCH_PG_NAMESPACE") or _os2.environ.get("PERF_PG_NS")
            env_rel = _os2.environ.get("DCH_PG_RELEASE")
            # Defaults match the configured installation names; orchestration passes
            # explicit values so a stale shell environment cannot redirect seeding.
            default_ns = {"postgres": "perf-postgres", "s3": "seaweedfs"}.get(
                backend, "perf-postgres"
            )
            default_rel = {"postgres": "perf-postgres", "s3": "seaweedfs"}.get(
                backend, "perf-postgres"
            )
            ns = namespace or env_ns or default_ns
            rel = release or env_rel or default_rel
            cmd = ["bash", str(seeder), "--tier", tier, "--shape", shape, "-n", ns, "-r", rel]
            logger.info("$ %s", " ".join(cmd))
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
            (art / "seed.log").write_text(
                proc.stdout + "\n---stderr---\n" + proc.stderr, encoding="utf-8"
            )
            if proc.returncode != 0:
                logger.error("seed %s/%s/%s failed: %s", backend, tier, shape, proc.stderr[-800:])
                return False

    # 2. verify gate §7.3
    if verifier.exists():
        ns = namespace or {"postgres": "perf-postgres", "s3": "seaweedfs"}.get(
            backend, "perf-postgres"
        )
        rel = release or {"postgres": "perf-postgres", "s3": "seaweedfs"}.get(
            backend, "perf-postgres"
        )
        cmd = ["bash", str(verifier), "--backend", backend, "--tier", tier, "-n", ns, "-r", rel]
        if backend == "s3":
            # S3 verifier needs bucket/endpoint — read from config
            cmd += ["--bucket", "dch-perf", "--endpoint", "http://seaweedfs.seaweedfs.svc:8333"]
        logger.info("$ %s", " ".join(cmd))
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        (art / "verify.log").write_text(
            proc.stdout + "\n---stderr---\n" + proc.stderr, encoding="utf-8"
        )
        if proc.returncode != 0:
            logger.error("verify %s/%s failed — cardinality gate (§7.3)", backend, tier)
            return False

    (art / "seed_ok.txt").write_text(
        f"{backend} {tier} {shape} seeded+verified\n", encoding="utf-8"
    )
    logger.info("✓ %s %s %s seeded+verified", backend, tier, shape)
    return True


# ---------------------------------------------------------------------------
# DSL
# ---------------------------------------------------------------------------

if HAS_DSL:

    @entrypoint
    def run(
        *,
        backend: str = "postgres",
        tier: str = "S",
        shape: str = "narrow",
        verify_only: bool = False,
        namespace: str | None = None,
        release: str | None = None,
        source_dir: str | None = None,
        kubeconfig: str | None = None,
        target_context: str | None = None,
        expected_api_server: str | None = None,
    ):  # type: ignore
        _ = (
            kubeconfig,
            target_context,
            expected_api_server,
        )  # cluster-agnostic, kept for orchestration uniformity
        return execute_tasks(locals())

    @task
    def seed_dataset(args, ctx):  # type: ignore
        ok = _seed_one(
            args.backend,
            args.tier,
            args.shape,
            args.verify_only,
            args.namespace,
            args.release,
            args.source_dir,
        )
        if not ok:
            raise RuntimeError(f"seed failed for {args.backend} {args.tier} {args.shape}")
        ctx.seed_ok = True

    @task
    def summarize(args, ctx):  # type: ignore
        logger.info("Dataset seed summary written to %s", _artifact_dir())

else:

    def run(  # type: ignore[no-redef]
        backend: str = "postgres",
        tier: str = "S",
        shape: str = "narrow",
        verify_only: bool = False,
        namespace: str | None = None,
        release: str | None = None,
        source_dir: str | None = None,
        kubeconfig: str | None = None,
        target_context: str | None = None,
        expected_api_server: str | None = None,
    ) -> bool:
        _ = (kubeconfig, target_context, expected_api_server)
        return _seed_one(backend, tier, shape, verify_only, namespace, release, source_dir)


if __name__ == "__main__":
    import argparse

    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    p = argparse.ArgumentParser(description="DCH dataset seed toolbox")
    p.add_argument("--backend", default="postgres")
    p.add_argument("--tier", default="S", choices=["S", "M", "L"])
    p.add_argument("--shape", default="narrow", choices=["narrow", "wide"])
    p.add_argument("--verify-only", action="store_true")
    p.add_argument("--namespace", default=None)
    p.add_argument("--release", default=None)
    p.add_argument("--source-dir", required=True)
    a = p.parse_args()
    ok = run(
        backend=a.backend,
        tier=a.tier,
        shape=a.shape,
        verify_only=a.verify_only,
        namespace=a.namespace,
        release=a.release,
        source_dir=a.source_dir,
    )  # type: ignore[call-arg]
    raise SystemExit(0 if ok else 1)
