#!/usr/bin/env python3
"""Install an ephemeral PostgreSQL instance and its DCH connection Secret."""

from __future__ import annotations

import json
import logging
import os
import pathlib
import secrets
import subprocess
import tempfile

logger = logging.getLogger(__name__)

try:
    from projects.core.dsl import entrypoint, execute_tasks, task  # type: ignore

    HAS_DSL = True
except Exception:
    HAS_DSL = False


def _oc_base(kubeconfig: str, target_context: str) -> list[str]:
    return ["oc", "--kubeconfig", kubeconfig, "--context", target_context]


def _verify_api_server(oc: list[str], expected_api_server: str) -> None:
    result = subprocess.run(
        [*oc, "config", "view", "--minify", "-o", "jsonpath={.clusters[0].cluster.server}"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    if result.returncode != 0 or result.stdout.strip() != expected_api_server:
        raise RuntimeError("selected cluster API server does not match expected_api_server")


def _existing_database_secret(oc: list[str], namespace: str) -> bool:
    result = subprocess.run(
        [*oc, "get", "secret", "dch-database-config", "--namespace", namespace, "-o", "json"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if result.returncode != 0:
        error = result.stderr.lower()
        if any(
            marker in error for marker in ("not found", "could not find the requested resource")
        ):
            return False
        raise RuntimeError("could not inspect the DCH database Secret")
    try:
        secret = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError("could not parse DCH database Secret metadata") from exc
    if "secret-config.toml" not in (secret.get("data") or {}):
        raise RuntimeError("existing DCH database Secret has no secret-config.toml key")
    logger.info("Using existing DCH database Secret in %s", namespace)
    return True


def _provision_database(
    *,
    kubeconfig: str,
    target_context: str,
    expected_api_server: str,
    source_dir: str,
    database_namespace: str,
    database_release: str,
    database_user: str,
    database_name: str,
    dch_namespace: str,
    owner_run_id: str,
    artifact_dir: str,
) -> bool:
    oc = _oc_base(kubeconfig, target_context)
    _verify_api_server(oc, expected_api_server)
    artifacts = pathlib.Path(artifact_dir)
    artifacts.mkdir(parents=True, exist_ok=True)
    if _existing_database_secret(oc, dch_namespace):
        (artifacts / "database-provision.json").write_text(
            json.dumps({"status": "REUSED", "secret": "dch-database-config"}, indent=2) + "\n",
            encoding="utf-8",
        )
        return True

    installer = pathlib.Path(source_dir) / "hack" / "install-postgresql.sh"
    if not installer.is_file():
        raise FileNotFoundError("PostgreSQL installer is missing from the DCH source checkout")

    # Keep the generated credential in memory and a mode-restricted temporary
    # file outside ARTIFACT_DIR. Never pass it through the captured task env.
    password = secrets.token_urlsafe(32)
    child_env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", str(pathlib.Path.home())),
        "KUBECONFIG": kubeconfig,
    }
    context = subprocess.run(
        ["kubectl", "config", "current-context"],
        capture_output=True,
        text=True,
        timeout=10,
        env=child_env,
    )
    if context.returncode != 0 or context.stdout.strip() != target_context:
        raise RuntimeError("kubectl current context does not match the explicit target context")

    with tempfile.TemporaryDirectory(prefix="dch-postgres-") as secret_dir:
        password_file = pathlib.Path(secret_dir) / "postgres-password"
        password_file.write_text(password, encoding="utf-8")
        password_file.chmod(0o600)
        install = subprocess.run(
            [
                "bash",
                str(installer),
                "-n",
                database_namespace,
                "-r",
                database_release,
                "-u",
                database_user,
                "-d",
                database_name,
                "--password-file",
                str(password_file),
            ],
            capture_output=True,
            text=True,
            timeout=330,
            env=child_env,
        )
    safe_log = (install.stdout + "\n---stderr---\n" + install.stderr).replace(
        password, "<redacted>"
    )
    (artifacts / "postgres-install.log").write_text(safe_log, encoding="utf-8")
    if install.returncode != 0:
        logger.error("ephemeral PostgreSQL setup failed; see sanitized postgres-install.log")
        return False

    host = f"{database_release}.{database_namespace}.svc"
    secret_config = (
        "[database]\n"
        f'url = "postgresql://{database_user}:{password}@{host}:5432/{database_name}?sslmode=disable"\n'
    )
    manifest = {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {
            "name": "dch-database-config",
            "namespace": dch_namespace,
            "labels": {
                "app.kubernetes.io/managed-by": "forge",
                "dch.openshift-psap.org/run-id": owner_run_id,
            },
        },
        "type": "Opaque",
        "stringData": {"secret-config.toml": secret_config},
    }
    applied = subprocess.run(
        [*oc, "apply", "-f", "-"],
        input=json.dumps(manifest),
        capture_output=True,
        text=True,
        timeout=20,
    )
    if applied.returncode != 0:
        logger.error("could not create the run-owned DCH database Secret")
        return False

    (artifacts / "database-provision.json").write_text(
        json.dumps(
            {
                "status": "CREATED",
                "database_namespace": database_namespace,
                "database_release": database_release,
                "secret": "dch-database-config",
                "secret_namespace": dch_namespace,
                "password_redacted": True,
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )
    logger.info("Installed ephemeral PostgreSQL and created a run-owned DCH database Secret")
    return True


if HAS_DSL:

    @entrypoint
    def run(
        *,
        kubeconfig: str,
        target_context: str,
        expected_api_server: str,
        source_dir: str,
        database_namespace: str,
        database_release: str,
        database_user: str,
        database_name: str,
        dch_namespace: str,
        owner_run_id: str,
        artifact_dir: str,
    ):
        return execute_tasks(locals())

    @task
    def provision_database_task(args, _ctx):
        names = (
            "kubeconfig",
            "target_context",
            "expected_api_server",
            "source_dir",
            "database_namespace",
            "database_release",
            "database_user",
            "database_name",
            "dch_namespace",
            "owner_run_id",
            "artifact_dir",
        )
        values = {name: getattr(args, name) for name in names}
        if not _provision_database(**values):
            raise RuntimeError("ephemeral database provisioning failed; see sanitized artifacts")

else:

    def run(**kwargs) -> bool:
        return _provision_database(**kwargs)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Provision the disposable DCH database")
    for name in (
        "kubeconfig",
        "target_context",
        "expected_api_server",
        "source_dir",
        "database_namespace",
        "database_release",
        "database_user",
        "database_name",
        "dch_namespace",
        "owner_run_id",
        "artifact_dir",
    ):
        parser.add_argument("--" + name.replace("_", "-"), required=True)
    arguments = vars(parser.parse_args())
    raise SystemExit(0 if run(**arguments) else 1)
