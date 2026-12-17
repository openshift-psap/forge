"""Resolve the published upstream EPP image to the digest used on Janus."""

import re

import requests

from projects.core.nightly.base_receiver import ImageReceiver, ResolvedImage

GHCR = "https://ghcr.io"
MANIFEST_TYPES = ", ".join(
    (
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    )
)


class GHCREppReceiver(ImageReceiver):
    def get_latest_version(self) -> str:
        return self.resolve().version

    def resolve(self) -> ResolvedImage:
        repository = self.receiver_config["repository"]
        tag = self.receiver_config["tag"]
        with requests.Session() as session:
            token = session.get(
                f"{GHCR}/token",
                params={"service": "ghcr.io", "scope": f"repository:{repository}:pull"},
                timeout=30,
            )
            token.raise_for_status()
            manifest = session.get(
                f"{GHCR}/v2/{repository}/manifests/{tag}",
                headers={
                    "Authorization": f"Bearer {token.json()['token']}",
                    "Accept": MANIFEST_TYPES,
                },
                timeout=30,
            )
            manifest.raise_for_status()

        descriptor = manifest.json()
        if "manifests" in descriptor:
            candidates = {
                item["digest"]
                for item in descriptor["manifests"]
                if item.get("platform", {}).get("os") == "linux"
                and item.get("platform", {}).get("architecture") == "amd64"
            }
            if len(candidates) != 1:
                raise ValueError("Expected one Linux amd64 manifest for the upstream EPP image")
            digest = candidates.pop()
        else:
            digest = manifest.headers.get("Docker-Content-Digest", "")

        if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise ValueError("GHCR did not return a valid EPP SHA-256 digest")
        return ResolvedImage(
            version=digest,
            overrides={"deployments.defaults.router_image": f"ghcr.io/{repository}@{digest}"},
        )
