"""Resolve the published upstream EPP image to the digest used on Janus."""

import requests

from projects.core.dsl.utils.oci_registry import (
    get_manifest,
    get_pull_token,
    platform_digests,
    validate_sha256_digest,
)
from projects.core.nightly.base_receiver import ImageReceiver, ResolvedImage

GHCR = "https://ghcr.io"


class GHCREppReceiver(ImageReceiver):
    def get_latest_version(self) -> str:
        return self.resolve().version

    def resolve(self) -> ResolvedImage:
        repository = self.receiver_config["repository"]
        tag = self.receiver_config["tag"]
        with requests.Session() as session:
            token = get_pull_token(
                session, f"{GHCR}/token", service="ghcr.io", repository=repository
            )
            session.headers["Authorization"] = f"Bearer {token}"
            manifest = get_manifest(
                session, f"{GHCR}/v2/{repository}", tag, operation="tag manifest"
            )

        descriptor = manifest.json()
        if "manifests" in descriptor:
            candidates = set(platform_digests(descriptor, os="linux", architecture="amd64"))
            if len(candidates) != 1:
                raise ValueError("Expected one Linux amd64 manifest for the upstream EPP image")
            digest = candidates.pop()
        else:
            digest = manifest.headers.get("Docker-Content-Digest")

        digest = validate_sha256_digest(digest)
        return ResolvedImage(
            version=digest,
            overrides={"deployments.defaults.router_image": f"ghcr.io/{repository}@{digest}"},
        )
