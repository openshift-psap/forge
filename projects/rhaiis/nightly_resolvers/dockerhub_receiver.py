"""Resolve the latest major vLLM release image from Docker Hub.

Queries Docker Hub's tags API for tags strictly matching ``v<major>.<minor>.0``
(skipping patch releases, RCs, nightlies, and architecture/variant suffixes),
sorts them by semantic version descending, and verifies the OCI manifest on
``registry-1.docker.io``.
"""

from __future__ import annotations

import logging
import re

import requests

from projects.core.library.oci_registry import (
    _MANIFEST_TYPES,
    get_pull_token,
    validate_sha256_digest,
)
from projects.core.nightly.base_receiver import ImageReceiver, ResolvedImage

logger = logging.getLogger(__name__)

DOCKER_HUB_API = "https://hub.docker.com/v2/repositories"
DOCKER_AUTH_URL = "https://auth.docker.io/token"
DOCKER_REGISTRY_URL = "https://registry-1.docker.io/v2"
DOCKER_AUTH_SERVICE = "registry.docker.io"

_MAJOR_TAG_RE = re.compile(r"^v(?P<major>\d+)\.(?P<minor>\d+)\.0$")
_HTTP_TIMEOUT_SECONDS = 30
_DEFAULT_MAX_PAGES = 20
_DEFAULT_PAGE_SIZE = 100


def parse_major_release_tag(tag: str) -> tuple[int, int] | None:
    """Return ``(major, minor)`` for strict ``v<major>.<minor>.0`` tags, else ``None``."""
    match = _MAJOR_TAG_RE.fullmatch(tag.strip())
    if not match:
        return None
    return int(match.group("major")), int(match.group("minor"))


def format_version_label(tag: str, *, version_prefix: str = "vLLM-") -> str:
    """Convert a vLLM Docker tag like ``v0.35.0`` to a dashboard label like ``vLLM-0.35.0``."""
    parsed = parse_major_release_tag(tag)
    if parsed is None:
        raise ValueError(f"Expected a major release tag (vX.Y.0), got {tag!r}")
    major, minor = parsed
    return f"{version_prefix}{major}.{minor}.0"


class DockerHubMajorReleaseReceiver(ImageReceiver):
    """Select the newest published major release tag (``vX.Y.0``) on Docker Hub."""

    def __init__(self, receiver_config: dict):
        super().__init__(receiver_config)
        repository = receiver_config.get("repository")
        if not isinstance(repository, str) or not repository.strip().strip("/"):
            raise ValueError("DockerHubMajorReleaseReceiver requires a non-empty 'repository'")
        self.repository = repository.strip().strip("/")
        self.engine = str(receiver_config.get("engine", "vllm")).strip()
        self.accelerator = str(receiver_config.get("accelerator", "nvidia")).strip()
        self.version_prefix = str(receiver_config.get("version_prefix", "vLLM-"))
        self.tag_prefix = str(receiver_config.get("tag_prefix", "v"))
        self.max_pages = int(receiver_config.get("max_pages", _DEFAULT_MAX_PAGES))
        if self.max_pages < 1:
            raise ValueError("max_pages must be at least 1")

    def get_latest_version(self) -> str:
        return self.resolve().version

    def _list_major_tags(self, session: requests.Session) -> list[str]:
        """List and sort matching major release tags from Docker Hub, newest semver first."""
        url: str | None = f"{DOCKER_HUB_API}/{self.repository}/tags"
        params: dict[str, object] | None = {
            "name": self.tag_prefix,
            "page_size": _DEFAULT_PAGE_SIZE,
            "ordering": "last_updated",
        }
        matched: dict[tuple[int, int], str] = {}

        for page in range(1, self.max_pages + 1):
            if not url:
                break
            logger.info("Fetching Docker Hub tags page %d for %s", page, self.repository)
            try:
                response = session.get(url, params=params, timeout=_HTTP_TIMEOUT_SECONDS)
            except requests.RequestException as exc:
                raise RuntimeError(
                    f"Docker Hub tag listing failed ({type(exc).__name__})"
                ) from None
            if not response.ok:
                raise RuntimeError(f"Docker Hub tag listing failed (HTTP {response.status_code})")

            payload = response.json()
            for item in payload.get("results") or []:
                name = item.get("name")
                if not isinstance(name, str):
                    continue
                parsed = parse_major_release_tag(name)
                if parsed is not None:
                    matched[parsed] = name

            next_url = payload.get("next")
            url = next_url if isinstance(next_url, str) and next_url else None
            params = None  # Docker Hub's `next` URL already includes query params.

        return [matched[ver] for ver in sorted(matched, reverse=True)]

    def _verify_manifest(self, session: requests.Session, tag: str) -> str | None:
        """Verify that ``tag`` has a published OCI manifest; return digest or ``None`` on 404."""
        url = f"{DOCKER_REGISTRY_URL}/{self.repository}/manifests/{tag}"
        try:
            response = session.get(
                url,
                headers={"Accept": _MANIFEST_TYPES},
                timeout=_HTTP_TIMEOUT_SECONDS,
            )
        except requests.RequestException as exc:
            raise RuntimeError(
                f"Docker Hub manifest lookup failed for {tag} ({type(exc).__name__})"
            ) from None

        if response.status_code == 404:
            logger.warning(
                "Docker Hub tag %s:%s returned HTTP 404 on manifest check", self.repository, tag
            )
            return None
        if not response.ok:
            raise RuntimeError(
                f"Docker Hub manifest lookup failed for {tag} (HTTP {response.status_code})"
            )

        return validate_sha256_digest(response.headers.get("Docker-Content-Digest"))

    def resolve(self) -> ResolvedImage:
        with requests.Session() as session:
            candidate_tags = self._list_major_tags(session)
            if not candidate_tags:
                raise RuntimeError(
                    f"No major release tags (vX.Y.0) found for Docker Hub repo {self.repository}"
                )

            token = get_pull_token(
                session,
                DOCKER_AUTH_URL,
                service=DOCKER_AUTH_SERVICE,
                repository=self.repository,
            )
            session.headers["Authorization"] = f"Bearer {token}"

            for idx, tag in enumerate(candidate_tags):
                digest = self._verify_manifest(session, tag)
                if digest is None:
                    continue

                version_label = format_version_label(tag, version_prefix=self.version_prefix)
                overrides: dict[str, str] = {
                    f"rhaiis.engines.{self.engine}.images.{self.accelerator}": (
                        f"{self.repository}:{tag}"
                    ),
                    "tests.rhaiis.version": version_label,
                }

                # Record the immediately preceding major release as the default
                # comparison baseline when the verifier has no prior history yet.
                if idx + 1 < len(candidate_tags):
                    prev_tag = candidate_tags[idx + 1]
                    overrides["tests.rhaiis.compare_version"] = format_version_label(
                        prev_tag, version_prefix=self.version_prefix
                    )

                logger.info(
                    "Resolved Docker Hub major release %s (%s:%s, digest=%s)",
                    version_label,
                    self.repository,
                    tag,
                    digest,
                )
                return ResolvedImage(version=version_label, overrides=overrides)

        raise RuntimeError(
            f"No verified major release manifest published for Docker Hub repo {self.repository}"
        )
