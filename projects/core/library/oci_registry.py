"""Read pull tokens and image manifests from OCI registries."""

import re
from collections.abc import Iterator

import requests

from projects.core.dsl.log import logger

_MANIFEST_TYPES = ", ".join(
    (
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    )
)


def registry_get(
    session: requests.Session, operation: str, url: str, **kwargs
) -> requests.Response:
    """Fetch a registry resource without logging credentials or redirect URLs."""
    logger.info("Registry %s: GET %s", operation, url)
    try:
        response = session.get(url, timeout=30, **kwargs)
    except requests.RequestException as exc:
        raise RuntimeError(f"Registry {operation} failed ({type(exc).__name__})") from None
    if not response.ok:
        raise RuntimeError(f"Registry {operation} failed (HTTP {response.status_code})")
    logger.info("Registry %s succeeded (HTTP %d)", operation, response.status_code)
    return response


def get_pull_token(
    session: requests.Session,
    token_url: str,
    *,
    service: str,
    repository: str,
    auth: tuple[str, str] | None = None,
) -> str:
    response = registry_get(
        session,
        "authentication",
        token_url,
        params={"service": service, "scope": f"repository:{repository}:pull"},
        auth=auth,
    )
    return response.json()["token"]


def get_manifest(
    session: requests.Session, repository_url: str, reference: str, *, operation: str
) -> requests.Response:
    return registry_get(
        session,
        operation,
        f"{repository_url}/manifests/{reference}",
        headers={"Accept": _MANIFEST_TYPES},
    )


def platform_digests(manifest: dict, *, os: str, architecture: str) -> Iterator[str]:
    """Yield matching image digests in the order listed by the registry."""
    for item in manifest["manifests"]:
        platform = item.get("platform", {})
        if platform.get("os") == os and platform.get("architecture") == architecture:
            yield item["digest"]


def validate_sha256_digest(digest: str | None) -> str:
    if not digest or not re.fullmatch(r"sha256:[a-f0-9]{64}", digest):
        raise ValueError("Registry did not return a valid SHA-256 digest")
    return digest
