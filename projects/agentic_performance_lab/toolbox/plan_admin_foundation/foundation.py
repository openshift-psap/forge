"""Shared models and command helpers for the admin foundation toolbox."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class AdminFoundationError(RuntimeError):
    """The admin foundation could not be installed or verified."""


class InstallRenderError(AdminFoundationError):
    """Pinned installation inputs could not be rendered safely."""


@dataclass(frozen=True)
class AdminInstallArguments:
    """Explicit target and output settings for one foundation install."""

    kubeconfig: Path
    context: str
    expected_api_server: str
    assets_dir: Path
    output_dir: Path
    apply: bool
    review_sha256: str | None = None


@dataclass(frozen=True)
class FoundationTarget:
    """Validated target identity, installation settings, and command prefixes."""

    arguments: AdminInstallArguments
    configuration: dict[str, Any]
    installation_id: str
    namespaces: dict[str, str]
    oc: list[str]
    helm: list[str]
    target_server: str
    target_identity: str
    source_commit: str
    source_tree_clean: bool
    storage_class: str | None


@dataclass(frozen=True)
class FoundationPlan:
    """Rendered admin foundation inputs for one validated target."""

    target: FoundationTarget
    output_dir: Path
    install_inventory: dict[str, Any]
    report: dict[str, Any]


def _run(arguments: list[str], *, timeout: int = 600, operation: str | None = None) -> str:
    """Report the requested operation and a safe failure reason."""
    description = operation or Path(arguments[0]).name
    try:
        result = subprocess.run(
            arguments,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise AdminFoundationError(f"{description} timed out after {timeout}s") from None
    except OSError:
        raise AdminFoundationError(f"{description} failed to start") from None
    if result.returncode:
        diagnostics = result.stderr.lower()
        reason = f"exit {result.returncode}"
        for pattern, category in (
            ("forbidden", "forbidden"),
            ("unauthorized", "authentication failed"),
            ("not found", "resource not found"),
            ("timed out", "timed out"),
            ("connection refused", "connection refused"),
        ):
            if pattern in diagnostics:
                reason = category
                break
        raise AdminFoundationError(f"{description} failed ({reason})")
    return result.stdout


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(temporary, 0o600)
    temporary.replace(path)


def _oc_prefix(kubeconfig: Path, context: str) -> list[str]:
    return ["oc", "--kubeconfig", str(kubeconfig), "--context", context]


def _read_json(oc: list[str], *arguments: str, timeout: int = 600) -> dict[str, Any]:
    operation = (
        f"Read {arguments[1]}/{arguments[2]}"
        if len(arguments) >= 3 and arguments[0] == "get"
        else None
    )
    if operation and "-n" in arguments:
        operation += f" in namespace {arguments[arguments.index('-n') + 1]}"
    output = _run([*oc, *arguments, "-o", "json"], timeout=timeout, operation=operation)
    try:
        value = json.loads(output)
    except json.JSONDecodeError as exc:
        raise AdminFoundationError("target returned invalid JSON during preflight") from exc
    if not isinstance(value, dict):
        raise AdminFoundationError("target returned an unexpected JSON value")
    return value


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _source_revision() -> tuple[str, bool]:
    """Return the Forge checkout commit and whether its working tree is clean."""
    git = ["git", "-C", str(PROJECT_ROOT)]
    commit = _run([*git, "rev-parse", "HEAD"]).strip()
    if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", commit):
        raise AdminFoundationError("Forge source revision is not a valid Git commit hash")
    working_tree = _run([*git, "status", "--porcelain"]).strip()
    return commit, not working_tree
