"""
Utilities for the apply DataScienceCluster toolbox module.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import yaml

from projects.core.dsl import template
from projects.core.dsl.utils.k8s import oc, oc_get_json

logger = logging.getLogger(__name__)
DSCI_MANIFEST = Path(__file__).resolve().parents[2] / "library/manifests/dsci.yaml"


def supported_dsc_components() -> set[str]:
    """Read component fields from the served API version used by the template."""
    crd = oc_get_json("crd", name="datascienceclusters.datasciencecluster.opendatahub.io")
    try:
        version = next(v for v in crd["spec"]["versions"] if v["name"] == "v2" and v["served"])
        spec = version["schema"]["openAPIV3Schema"]["properties"]["spec"]
        fields = spec["properties"]["components"]["properties"]
    except (KeyError, TypeError, StopIteration) as exc:
        raise RuntimeError("Missing served DataScienceCluster v2 component schema") from exc
    if not isinstance(fields, dict) or not fields:
        raise RuntimeError("Invalid DataScienceCluster v2 component schema")

    supported = set(fields)
    if "modelsAsAService" in fields.get("aigateway", {}).get("properties", {}):
        supported.add("aigateway.maas")
    return supported


def render_datasciencecluster(
    *,
    datasciencecluster_name: str,
    namespace: str,
    components: list[str],
    supported_components: set[str],
) -> dict[str, Any]:
    """Render a DataScienceCluster manifest from Jinja template.

    Args:
        datasciencecluster_name: Name of the DataScienceCluster
        namespace: Namespace for the DataScienceCluster
        components: List of components to enable
        supported_components: Fields supported by the installed DSC schema

    Returns:
        DataScienceCluster manifest as dict
    """
    unsupported = set(components) - supported_components
    if unsupported:
        raise ValueError(
            f"Unsupported DataScienceCluster v2 components: {', '.join(sorted(unsupported))}"
        )

    rendered_yaml = template.render_template(
        "datasciencecluster.yaml.j2",
        context={
            "datasciencecluster_name": datasciencecluster_name,
            "namespace": namespace,
            "components": components,
            "supported_components": supported_components,
        },
    )
    return yaml.safe_load(rendered_yaml)


def ensure_dsci() -> None:
    result = oc("get", "dscinitialization", "default-dsci", check=False, log_stdout=False)
    if result.returncode == 0:
        logger.info("DSCInitialization already exists, skipping creation")
        return

    if "(NotFound)" not in result.stderr:
        raise RuntimeError(f"Failed to check DSCInitialization: {result.stderr.strip()}")

    logger.info("Creating DSCInitialization from default manifest")
    oc("apply", "-f", str(DSCI_MANIFEST))
