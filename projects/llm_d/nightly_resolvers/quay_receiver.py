"""Resolve a RHOAI nightly catalog from Quay using the catalog pull vault."""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime

import requests

from projects.core.library import config
from projects.core.nightly.base_receiver import ImageReceiver, ResolvedImage
from projects.rhoai.library.deploy import custom_catalog_pull_secret_path

logger = logging.getLogger(__name__)

QUAY = "https://quay.io"
MANIFEST_TYPES = ", ".join(
    (
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    )
)


def _check_response(response: requests.Response, operation: str) -> None:
    # Registry errors can contain signed URLs. Only log the operation and status.
    try:
        response.raise_for_status()
    except requests.HTTPError:
        logger.error("Quay %s failed (HTTP %d)", operation, response.status_code)
        raise


def _validate_digest(digest: str) -> str:
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", digest):
        raise ValueError("Quay did not return a valid SHA-256 digest")
    return digest


class QuayCatalogReceiver(ImageReceiver):
    """Resolve the configured tag once and pin all subsequent reads to its digest."""

    def get_latest_version(self) -> str:
        return self.resolve().version

    def resolve(self) -> ResolvedImage:
        repository = self.receiver_config["repository"]
        tag = self.receiver_config["tag"]
        version_prefix = self.receiver_config["product_version_prefix"]
        catalog = config.project.get_config("platform.rhoai.custom_catalog")
        username, password = (
            custom_catalog_pull_secret_path(catalog).read_text().strip().split(":", 1)
        )
        if not username or not password:
            raise ValueError("RHOAI catalog pull vault must contain Quay basic auth")

        base_url = f"{QUAY}/v2/{repository}"
        with requests.Session() as session:
            token_response = session.get(
                f"{QUAY}/v2/auth",
                params={"service": "quay.io", "scope": f"repository:{repository}:pull"},
                auth=(username, password),
                timeout=30,
            )
            _check_response(token_response, "authentication")
            session.headers["Authorization"] = f"Bearer {token_response.json()['token']}"

            manifest = self._manifest(session, base_url, tag)
            digest = _validate_digest(manifest.headers["Docker-Content-Digest"])
            descriptor = manifest.json()
            if "manifests" in descriptor:
                # Read build metadata from the linux/amd64 image within a multi-arch index.
                platform_manifest = next(
                    (
                        item
                        for item in descriptor["manifests"]
                        if item.get("platform", {}).get("os") == "linux"
                        and item.get("platform", {}).get("architecture") == "amd64"
                    ),
                    None,
                )
                if platform_manifest is None:
                    raise ValueError("The Quay catalog index has no linux/amd64 manifest")
                platform_digest = _validate_digest(platform_manifest["digest"])
                descriptor = self._manifest(session, base_url, platform_digest).json()

            config_digest = _validate_digest(descriptor["config"]["digest"])
            image_config = session.get(f"{base_url}/blobs/{config_digest}", timeout=30)
            _check_response(image_config, "image configuration download")
            product_version = self._product_version(image_config.json(), version_prefix)

        return ResolvedImage(
            version=digest,
            overrides={
                "platform.rhoai.custom_catalog.image": f"quay.io/{repository}@{digest}",
                "cpt.kpi.labels.product_version": product_version,
            },
        )

    @staticmethod
    def _manifest(session: requests.Session, base_url: str, reference: str) -> requests.Response:
        response = session.get(
            f"{base_url}/manifests/{reference}",
            headers={"Accept": MANIFEST_TYPES},
            timeout=30,
        )
        operation = "platform manifest" if reference.startswith("sha256:") else "tag manifest"
        _check_response(response, operation)
        return response

    @staticmethod
    def _product_version(image_config: dict, prefix: str) -> str:
        labels = (image_config.get("config") or {}).get("Labels") or {}
        for key in ("org.opencontainers.image.version", "version"):
            value = labels.get(key)
            if isinstance(value, str) and value.startswith(f"{prefix}."):
                return value

        created = datetime.fromisoformat(image_config["created"])
        if created.tzinfo is None:
            raise ValueError("Quay catalog image creation timestamp has no timezone")
        timestamp = created.astimezone(UTC).replace(tzinfo=None).isoformat(timespec="seconds")
        return f"{prefix}.{timestamp}"
