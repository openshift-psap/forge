"""Resolve stable MLflow releases to their published GHCR server images.

Upstream publishes release-tagged images rather than commit-SHA images. This
receiver walks recent stable GitHub releases and selects the newest release
whose configured image tag is already available in GHCR.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request

from projects.core.nightly.base_receiver import ImageReceiver, ResolvedImage


class GHCRReleaseReceiver(ImageReceiver):
    """Select a published stable release image from GHCR."""

    NAME = "ghcr-release"
    RELEASES_TO_CHECK = 20

    def __init__(self, receiver_cfg: dict):
        super().__init__(receiver_cfg)
        self.repo = receiver_cfg["repo"]
        self.image = receiver_cfg["image"]
        self.tag_suffix = receiver_cfg.get("tag_suffix", "")
        self._releases_url = (
            f"https://api.github.com/repos/{self.repo}/releases?per_page={self.RELEASES_TO_CHECK}"
        )
        self._token_url = (
            f"https://ghcr.io/token?service=ghcr.io&scope=repository:{self.image}:pull"
        )
        self._manifest_url = f"https://ghcr.io/v2/{self.image}/manifests/"

    def get_latest_version(self) -> str:
        return self.resolve().version

    def resolve(self) -> ResolvedImage:
        token = self._get_ghcr_token()
        releases = self._get_recent_releases()
        for release in releases:
            if release.get("draft") or release.get("prerelease"):
                continue
            version = release.get("tag_name")
            if not isinstance(version, str) or not version:
                continue
            image_tag = f"{version}{self.tag_suffix}"
            if self._image_exists(image_tag, token):
                return ResolvedImage(
                    version=version,
                    overrides={"images.mlflow": f"ghcr.io/{self.image}:{image_tag}"},
                )
        raise RuntimeError(
            "No recent stable MLflow release has a published GHCR image "
            f"(checked {len(releases)} releases)"
        )

    def _get_ghcr_token(self) -> str:
        with urllib.request.urlopen(self._token_url, timeout=30) as response:
            data = json.loads(response.read())
        return data["token"]

    def _get_recent_releases(self) -> list[dict]:
        request = urllib.request.Request(
            self._releases_url,
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": "FORGE-MLflow-nightly",
            },
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            releases = json.loads(response.read())
        if not isinstance(releases, list):
            raise TypeError("GitHub releases response must be a list")
        return releases

    def _image_exists(self, tag: str, token: str) -> bool:
        request = urllib.request.Request(
            self._manifest_url + tag,
            headers={
                "Accept": (
                    "application/vnd.oci.image.index.v1+json, "
                    "application/vnd.docker.distribution.manifest.v2+json"
                ),
                "Authorization": f"Bearer {token}",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30):
                return True
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return False
            raise
