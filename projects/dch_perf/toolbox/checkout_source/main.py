"""Check out a pinned DCH source commit into the private Fournos workspace."""

from __future__ import annotations

import logging
import pathlib
import re
import subprocess
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")


def checkout_source(
    *,
    source_repo: str,
    source_commit: str,
    shared_dir: pathlib.Path,
    artifact_dir: pathlib.Path,
) -> pathlib.Path:
    """Fetch and verify the exact source commit without placing it in artifacts."""
    parsed = urlparse(source_repo)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("dch_perf.source_repo must be an HTTPS URL without embedded credentials")
    if not COMMIT_RE.fullmatch(source_commit):
        raise ValueError("dch_perf.source_commit must be a full 40-character commit SHA")
    if not shared_dir.is_absolute():
        raise ValueError("the private Fournos shared workspace path must be absolute")

    shared_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    checkout = shared_dir / "dch-perf-source"
    if not checkout.exists():
        clone = subprocess.run(
            ["git", "clone", "--no-checkout", "--filter=blob:none", source_repo, str(checkout)],
            capture_output=True,
            text=True,
            timeout=300,
        )
        if clone.returncode != 0:
            raise RuntimeError(
                f"could not clone the configured DCH source repository (git exit {clone.returncode})"
            )
    elif not (checkout / ".git").exists():
        raise RuntimeError("private DCH source path exists but is not a Git checkout")

    remote = subprocess.run(
        ["git", "-C", str(checkout), "remote", "get-url", "origin"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if remote.returncode != 0 or remote.stdout.strip() != source_repo:
        raise RuntimeError("private DCH source checkout has a different origin URL")

    fetched = subprocess.run(
        ["git", "-C", str(checkout), "fetch", "--no-tags", "origin", source_commit],
        capture_output=True,
        text=True,
        timeout=300,
    )
    if fetched.returncode != 0:
        raise RuntimeError(
            f"could not fetch the configured DCH source commit (git exit {fetched.returncode})"
        )
    checked_out = subprocess.run(
        ["git", "-C", str(checkout), "checkout", "--detach", "FETCH_HEAD"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if checked_out.returncode != 0:
        raise RuntimeError(
            f"could not check out the configured DCH source commit (git exit {checked_out.returncode})"
        )
    actual = subprocess.run(
        ["git", "-C", str(checkout), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if actual.returncode != 0 or actual.stdout.strip() != source_commit:
        raise RuntimeError("checked out DCH source SHA does not match the requested commit")

    required = [
        checkout / "hack" / "install-postgresql.sh",
        checkout / "dc-controller" / "charts",
    ]
    if any(not path.exists() for path in required):
        raise FileNotFoundError("the pinned DCH source commit is missing required prepare assets")

    artifact_dir.mkdir(parents=True, exist_ok=True)
    (artifact_dir / "dch-source-commit.txt").write_text(source_commit + "\n", encoding="utf-8")
    logger.info("Checked out DCH source commit %s in the private workspace", source_commit)
    return checkout
