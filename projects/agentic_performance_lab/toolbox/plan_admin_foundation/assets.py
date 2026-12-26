"""Fetch pinned foundation releases and prepare the OpenShell chart."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tarfile
from pathlib import Path

from .foundation import InstallRenderError, _run, _sha256, _write_json

AGENT_SANDBOX_ASSET = "agent-sandbox-v1.0.2.yaml"
OPENSHELL_CHART_ASSET = "helm-chart-0.1.8.tgz"
OPENSHELL_WORKSPACE_CHART_ASSET = "openshell-workspace-0.1.8.tgz"

CERTGEN_RESOURCES = {
    "requests": {"cpu": "100m", "memory": "128Mi"},
    "limits": {"cpu": "500m", "memory": "512Mi"},
}
PINNED_INSTALL_ASSETS = {
    AGENT_SANDBOX_ASSET: {
        "url": "https://github.com/kubernetes-sigs/agent-sandbox/releases/download/v1.0.2/sandbox.yaml",
        "sha256": "5daf76bba85ba656a8877c9bcce1c9598bd124a61875b59b4256095fdbf1fcdb",
    },
    OPENSHELL_CHART_ASSET: {
        "chart": "oci://ghcr.io/nvidia/openshell/helm-chart",
        "version": "0.1.8",
        "sha256": "271368019433b7e5c0668757cdd880302a044924eb37077aef82a95d814efd84",
    },
    OPENSHELL_WORKSPACE_CHART_ASSET: {
        "chart": "oci://ghcr.io/nvidia/openshell/openshell-workspace",
        "version": "0.1.8",
    },
}


def fetch_pinned_install_assets(
    output_dir: Path, *, workspace_chart_sha256: str | None
) -> dict[str, Path]:
    """Fetch the reviewed release files and verify their immutable SHA-256 pins."""
    output_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    paths = {name: output_dir / name for name in PINNED_INSTALL_ASSETS}
    for name, source_details in PINNED_INSTALL_ASSETS.items():
        details = dict(source_details)
        if name == OPENSHELL_WORKSPACE_CHART_ASSET:
            if workspace_chart_sha256 is not None and not re.fullmatch(
                r"[0-9a-f]{64}", workspace_chart_sha256
            ):
                raise InstallRenderError(
                    "sandbox.workspace_chart_sha256 must be a 64-character lowercase SHA-256"
                )
            if workspace_chart_sha256 is not None:
                details["sha256"] = workspace_chart_sha256
        path = paths[name]
        if not path.is_file():
            if "url" in details:
                _run(
                    [
                        "curl",
                        "--fail",
                        "--location",
                        "--silent",
                        "--show-error",
                        "--retry",
                        "3",
                        "--output",
                        str(path),
                        str(details["url"]),
                    ]
                )
            else:
                _run(
                    [
                        "helm",
                        "pull",
                        str(details["chart"]),
                        "--version",
                        str(details["version"]),
                        "--destination",
                        str(output_dir),
                    ]
                )
        os.chmod(path, 0o600)
        actual = _sha256(path)
        expected_sha256 = details.get("sha256")
        if expected_sha256 is not None and actual != expected_sha256:
            raise InstallRenderError(
                f"pinned install asset checksum mismatch for {name}: expected "
                f"{expected_sha256}, got {actual}"
            )
    return paths


def chart_tree_sha256(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(item for item in root.rglob("*") if item.is_file()):
        digest.update(path.relative_to(root).as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def prepare_gateway_chart(chart: Path, output_dir: Path, installation_id: str) -> Path:
    """Apply a small, version-checked OpenShell chart patch for certgen resources."""
    patch_dir = output_dir / "patched-gateway-chart"
    chart_dir = patch_dir / "helm-chart"
    marker_path = patch_dir / "forge-patch.json"
    base_digest = _sha256(chart)
    if patch_dir.exists():
        try:
            marker = json.loads(marker_path.read_text(encoding="utf-8"))
            actual_tree_digest = chart_tree_sha256(chart_dir)
        except (FileNotFoundError, json.JSONDecodeError) as exc:
            raise InstallRenderError(
                "existing OpenShell chart patch directory is incomplete"
            ) from exc
        if (
            marker.get("base_chart_sha256") != base_digest
            or marker.get("installation_id") != installation_id
            or marker.get("patched_chart_sha256") != actual_tree_digest
        ):
            raise InstallRenderError("existing OpenShell chart patch does not match pinned inputs")
        return chart_dir

    chart_dir.mkdir(mode=0o700, parents=True)
    with tarfile.open(chart, "r:gz") as archive:
        for member in archive.getmembers():
            member_path = Path(member.name)
            if member_path.is_absolute() or ".." in member_path.parts or not member_path.parts:
                raise InstallRenderError("pinned OpenShell chart contains an unsafe archive path")
            if member.issym() or member.islnk() or not (member.isfile() or member.isdir()):
                raise InstallRenderError(
                    "pinned OpenShell chart contains an unsupported archive entry"
                )
            destination = patch_dir / member_path
            if member.isdir():
                destination.mkdir(mode=0o700, parents=True, exist_ok=True)
                continue
            source = archive.extractfile(member)
            if source is None:
                raise InstallRenderError("pinned OpenShell chart file could not be read")
            destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            destination.write_bytes(source.read())

    template_path = chart_dir / "templates" / "certgen.yaml"
    try:
        template = template_path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise InstallRenderError("pinned OpenShell chart has no certgen template") from exc
    image_pull_policy = "          imagePullPolicy: {{ .Values.gateway.image.pullPolicy | default .Values.global.image.pullPolicy }}\n"
    resource_block = (
        image_pull_policy
        + "          resources:\n"
        + "            {{- toYaml .Values.pkiInitJob.resources | nindent 12 }}\n"
    )
    if template.count(image_pull_policy) != 2:
        raise InstallRenderError(
            "pinned OpenShell certgen template changed; resource patch needs review"
        )
    template = template.replace(image_pull_policy, resource_block)
    label_pattern = re.compile(
        r'(?P<indent>[ \t]*)\{\{- include "openshell\.labels" \. \| nindent (?P<nindent>\d+) \}\}'
    )
    template, label_count = label_pattern.subn(
        lambda match: (
            f"{match.group(0)}\n"
            f"{match.group('indent')}forge.openshift.io/installation: {{{{ .Values.installationId | quote }}}}"
        ),
        template,
    )
    if label_count < 3:
        raise InstallRenderError(
            "pinned OpenShell certgen ownership labels changed; patch needs review"
        )
    template_path.write_text(template, encoding="utf-8")
    patched_digest = chart_tree_sha256(chart_dir)
    marker = {
        "schema": "aharush-tandem/openshell-chart-patch/v1",
        "base_chart_sha256": base_digest,
        "installation_id": installation_id,
        "certgen_resources": CERTGEN_RESOURCES,
        "patched_chart_sha256": patched_digest,
    }
    _write_json(marker_path, marker)
    return chart_dir
