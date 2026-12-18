"""
Utilities for the apply DataScienceCluster toolbox module.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import yaml

from projects.core.dsl import template
from projects.core.dsl.utils.k8s import oc

logger = logging.getLogger(__name__)
DSCI_MANIFEST = Path(__file__).resolve().parents[2] / "library/manifests/dsci.yaml"


def render_datasciencecluster(
    *,
    datasciencecluster_name: str,
    namespace: str,
    components: list[str],
) -> dict[str, Any]:
    """Render a DataScienceCluster manifest from Jinja template.

    Args:
        datasciencecluster_name: Name of the DataScienceCluster
        namespace: Namespace for the DataScienceCluster
        components: List of components to enable

    Returns:
        DataScienceCluster manifest as dict
    """
    rendered_yaml = template.render_template(
        "datasciencecluster.yaml.j2",
        context={
            "datasciencecluster_name": datasciencecluster_name,
            "namespace": namespace,
            "components": components,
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
