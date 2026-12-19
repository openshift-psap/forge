"""Resolve a Quay image tag to its immutable OCI manifest digest."""

from __future__ import annotations

import json
import re
import urllib.parse
import urllib.request

from projects.core.nightly.base_receiver import ImageReceiver, ResolvedImage


class QuayImageDigestReceiver(ImageReceiver):
    """Resolve the configured Quay tag and pin a child run to its digest."""

    def resolve(self) -> ResolvedImage:
        repository = self.receiver_config["repository"].strip("/")
        tag = self.receiver_config["tag"]
        if not repository or not isinstance(tag, str) or not tag:
            raise ValueError("Quay receiver requires a repository and tag")

        token = self._get_token(repository)
        request = urllib.request.Request(
            f"https://quay.io/v2/{repository}/manifests/{urllib.parse.quote(tag, safe='._-')}",
            method="HEAD",
            headers={
                "Accept": ", ".join(
                    (
                        "application/vnd.oci.image.index.v1+json",
                        "application/vnd.oci.image.manifest.v1+json",
                        "application/vnd.docker.distribution.manifest.list.v2+json",
                        "application/vnd.docker.distribution.manifest.v2+json",
                    )
                ),
                "Authorization": f"Bearer {token}",
            },
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            digest = response.headers.get("Docker-Content-Digest", "")

        if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise ValueError(
                f"Quay did not return a valid SHA-256 manifest digest for {repository}:{tag}"
            )

        return ResolvedImage(
            version=digest,
            overrides={"images.mlflow": f"quay.io/{repository}@{digest}"},
        )

    def get_latest_version(self) -> str:
        return self.resolve().version

    @staticmethod
    def _get_token(repository: str) -> str:
        query = urllib.parse.urlencode(
            {"service": "quay.io", "scope": f"repository:{repository}:pull"}
        )
        with urllib.request.urlopen(f"https://quay.io/v2/auth?{query}", timeout=30) as response:
            payload = json.loads(response.read())
        token = payload.get("token") or payload.get("access_token")
        if not isinstance(token, str) or not token:
            raise ValueError("Quay token response did not contain a token")
        return token
