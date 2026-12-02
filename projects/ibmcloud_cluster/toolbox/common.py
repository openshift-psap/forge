"""Shared release-script preparation, private execution, and path validation."""

from __future__ import annotations

import json
import logging
import os
import re
import shlex
import subprocess
import urllib.request
from pathlib import Path

import yaml

STEPS = {
    "conf": "ipi/conf/ipi-conf",
    "ibmcloud": "ipi/conf/ibmcloud/ipi-conf-ibmcloud",
    "credentials": "ipi/conf/ibmcloud/manual-creds/ipi-conf-ibmcloud-manual-creds",
    "install": "ipi/install/install/ipi-install-install",
    "destroy": "ipi/deprovision/deprovision/ipi-deprovision-deprovision",
}
STEP_FILE_SUFFIXES = ("commands.sh", "ref.yaml")
ROOT = "ci-operator/step-registry/"
logger = logging.getLogger("DSL")

# Only paths used by the supported IBM/public-cluster branch are relocated.
# Exact occurrence counts fail closed if a new upstream revision changes them.
# Inactive AWS/vSphere/guest-ignition paths are deliberately NOT globally replaced.
ADAPTATIONS = {
    "install": (
        # Upstream's tag stripping turns repository@sha256:... into an invalid
        # repository@sha256@sha256:... pullspec. Our inputs are always digests.
        (
            'CUSTOM_OPENSHIFT_INSTALL_RELEASE_IMAGE_OVERRIDE="${CUSTOM_OPENSHIFT_INSTALL_RELEASE_IMAGE_OVERRIDE%:*}"@"$CUSTOM_PAYLOAD_DIGEST"',
            'CUSTOM_OPENSHIFT_INSTALL_RELEASE_IMAGE_OVERRIDE="${CUSTOM_OPENSHIFT_INSTALL_RELEASE_IMAGE_OVERRIDE%@*}"@"$CUSTOM_PAYLOAD_DIGEST"',
            1,
        ),
        ('--to="/tmp"', '--to="${RELEASE_RUNTIME_DIR}"', 1),
        (
            'export INSTALLER_BINARY="/tmp/openshift-install"',
            'export INSTALLER_BINARY="${RELEASE_RUNTIME_DIR}/openshift-install"',
            1,
        ),
        ("export HOME=/tmp", 'export HOME="${RELEASE_RUNTIME_DIR}"', 1),
        ("dir=/tmp/installer", 'dir="${RELEASE_RUNTIME_DIR}/installer"', 1),
        ("backup=/tmp/install-orig", 'backup="${RELEASE_RUNTIME_DIR}/install-orig"', 1),
    ),
    "destroy": (
        (
            "cp /tmp/installer/.openshift_install.log",
            'cp "${RELEASE_RUNTIME_DIR}/installer/.openshift_install.log"',
            1,
        ),
        (
            'cp -ar "${SHARED_DIR}" /tmp/installer',
            'cp -ar "${SHARED_DIR}" "${RELEASE_RUNTIME_DIR}/installer"',
            1,
        ),
        ('--to="/tmp"', '--to="${RELEASE_RUNTIME_DIR}"', 1),
        (
            'export INSTALLER_BINARY="/tmp/openshift-install"',
            'export INSTALLER_BINARY="${RELEASE_RUNTIME_DIR}/openshift-install"',
            1,
        ),
        (
            '"/tmp/installer/metadata.json"',
            '"${RELEASE_RUNTIME_DIR}/installer/metadata.json"',
            1,
        ),
        ("--dir /tmp/installer", '--dir "${RELEASE_RUNTIME_DIR}/installer"', 2),
        (
            "[[ -s /tmp/installer/quota.json ]]",
            '[[ -s "${RELEASE_RUNTIME_DIR}/installer/quota.json" ]]',
            1,
        ),
        (
            "cp /tmp/installer/quota.json",
            'cp "${RELEASE_RUNTIME_DIR}/installer/quota.json"',
            1,
        ),
    ),
}


def execution_script(source: Path, action: str) -> bytes:
    content = (source / f"{action}-commands.sh").read_text()
    for old, new, count in ADAPTATIONS[action]:
        if content.count(old) != count:
            raise RuntimeError(
                f"Pinned upstream {action} script has changed; review path adaptation"
            )
        content = content.replace(old, new)
    return content.encode()


def prepare(commit: str, destination: Path) -> None:
    destination.mkdir(mode=0o700)
    for name, stem in STEPS.items():
        for suffix in STEP_FILE_SUFFIXES:
            url = f"https://raw.githubusercontent.com/openshift/release/{commit}/{ROOT}{stem}-{suffix}"
            with urllib.request.urlopen(url, timeout=60) as response:
                (destination / f"{name}-{suffix}").write_bytes(response.read())
    # Adapt once before installation; finally uses these same saved scripts.
    for action in ADAPTATIONS:
        (destination / f"{action}-commands.sh").write_bytes(execution_script(destination, action))
    (destination / "lease.sh").write_text(
        "# Forge uses its own account quota, outside OpenShift CI's lease service.\n"
        "lease__install_lease_eligible() { return 1; }\n"
        "lease__release() { return 0; }\n"
        "lease__acquire() { echo 'Unexpected CI lease request' >&2; return 1; }\n"
        "lease__cat() { return 1; }\n"
    )


def release_environment_defaults(source: Path) -> dict[str, str]:
    environment_defaults = {}
    for name in STEPS:
        document = yaml.safe_load((source / f"{name}-ref.yaml").read_text())
        for option in document["ref"].get("env", []):
            value = option.get("default", "")
            environment_defaults[option["name"]] = (
                str(value).lower() if isinstance(value, bool) else str(value)
            )
    return environment_defaults


def state_directory(state_dir: str) -> Path:
    """Validate a shell-safe internal path outside the public artifact trees."""
    root = Path(state_dir).resolve()
    if not state_dir or not re.fullmatch(r"/[A-Za-z0-9_./-]+", str(root)):
        raise ValueError("Internal workspace path must be shell-safe")
    for key in ("ARTIFACT_DIR", "ARTIFACT_BASE_DIR", "FORGE_BASE_ARTIFACT_DIR"):
        artifact_dir = os.environ.get(key)
        if not artifact_dir:
            continue
        public = Path(artifact_dir).resolve()
        if root != public and root not in public.parents and public not in root.parents:
            continue
        raise ValueError("Installer state must be outside the artifact workspace")
    return root


def write_resource_group_artifact(state_dir: Path, artifact_dir: Path) -> Path | None:
    """Save only the resource-group name when installer metadata exists."""
    metadata_path = state_dir / "install" / "installer" / "metadata.json"
    if not metadata_path.is_file():
        return None
    try:
        metadata = json.loads(metadata_path.read_text())
        resource_group = metadata["ibmcloud"]["resourceGroupName"]
    except (json.JSONDecodeError, KeyError, TypeError):
        raise ValueError("Installer metadata has no valid IBM resource-group name") from None
    if not isinstance(resource_group, str) or not resource_group:
        raise ValueError("Installer metadata has no valid IBM resource-group name")

    artifacts_dir = artifact_dir / "artifacts"
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    artifact_path = artifacts_dir / "ibmcloud-resource-group.json"
    artifact_path.write_text(json.dumps({"resourceGroupName": resource_group}, indent=2) + "\n")
    return artifact_path


def run_step_command(step: str, root: Path, runtime: Path, step_environment: dict) -> None:
    # Raw upstream output can contain credentials. It stays off Forge's public stdout.
    child_env = {
        **os.environ,
        **step_environment,
        "HOME": str(runtime),
        "TMPDIR": str(runtime),
        "RELEASE_RUNTIME_DIR": str(runtime),
    }
    log_path = root / "logs" / f"{runtime.name}-{step}.log"
    script_path = root / "release" / f"{step}-commands.sh"
    command = ["bash", str(script_path)]
    with log_path.open("w") as log:
        logger.info(
            "Running release/%s-commands.sh: %s (stdout and stderr saved to %s)",
            step,
            shlex.join(command),
            log_path,
        )
        result = subprocess.run(
            command,
            cwd=runtime,
            env=child_env,
            stdout=log,
            stderr=subprocess.STDOUT,
            check=False,
        )
        logger.info("release/%s-commands.sh finished with code %s", step, result.returncode)
    if result.returncode:
        raise RuntimeError(f"Release step {step} failed; inspect the internal workspace logs")
