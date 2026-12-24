"""Enforce the plan review at the boundary of each cluster write command."""

from __future__ import annotations

import json
from pathlib import Path

from .assets import chart_tree_sha256
from .foundation import AdminFoundationError, _sha256
from .plan import _review_digest
from .validation import _verify_target, explicit_target


def require_approved_inputs(
    *,
    kubeconfig: Path,
    target_context: str,
    expected_api_server: str,
    review_report: Path,
    review_sha256: str,
    namespace: str,
    namespace_role: str,
    inputs: dict[str, Path],
) -> tuple[list[str], str]:
    """Require the approved files, namespace, cluster and identity before a write."""
    oc = explicit_target(kubeconfig, target_context, expected_api_server)
    try:
        report = json.loads(review_report.read_text(encoding="utf-8"))
        target = report["target"]
        installation_id = report["installation_id"]
        namespaces = report["infrastructure_namespaces"]
        files = report["sha256"]
        pinned_assets = report["pinned_assets"]
        if (
            report["status"] != "INSTALLING"
            or report["apply_requested"] is not True
            or report["review_sha256"] != review_sha256
        ):
            raise AdminFoundationError("an approved foundation install review is required")
        if namespaces[namespace_role] != namespace:
            raise AdminFoundationError("requested namespace does not match the reviewed namespace")
        if target["api_server"] != expected_api_server or target["context"] != target_context:
            raise AdminFoundationError("requested cluster does not match the reviewed target")
        digest = _review_digest(
            files=files,
            pinned_assets=pinned_assets,
            resource_names=report["resource_names"],
            target_server=target["api_server"],
            target_identity=target["identity"],
            target_context=target["context"],
            source_commit=report["source"]["git_commit"],
            installation_id=installation_id,
            infrastructure_namespaces=namespaces,
        )
        if digest != review_sha256:
            raise AdminFoundationError("foundation install review changed after approval")

        for key, path in inputs.items():
            if path.resolve() != Path(report["diff_files"][key]).resolve():
                raise AdminFoundationError(f"wrong artifact for reviewed input: {key}")
            if key == "patched_gateway_chart":
                matches = (
                    path.is_dir()
                    and chart_tree_sha256(path) == pinned_assets["patched_gateway_chart_sha256"]
                )
            else:
                matches = path.is_file() and _sha256(path) == files[key]
            if not matches:
                raise AdminFoundationError(f"reviewed install input changed: {key}")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise AdminFoundationError("could not read the approved foundation install review") from exc

    _, identity = _verify_target(
        oc=oc,
        expected_api_server=expected_api_server,
        namespaces={namespace_role: namespace},
        installation_id=installation_id,
    )
    if identity != target["identity"]:
        raise AdminFoundationError("cluster identity changed after install review")
    return oc, installation_id
