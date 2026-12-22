"""Select the newest stable MLflow release with a published GHCR image."""

from projects.core.nightly.base_receiver import ResolvedImage
from projects.core.nightly.resolvers.ghcr_receiver import GHCRReceiver
from projects.core.nightly.resolvers.github_commit_receiver import github_api


class GHCRReleaseReceiver(GHCRReceiver):
    def candidate_tags(self):
        suffix = self.receiver_config.get("tag_suffix", "")
        for release in github_api(self.receiver_config["github_repo"], "releases", per_page=20):
            if release.get("draft") or release.get("prerelease"):
                continue
            version = release.get("tag_name")
            if isinstance(version, str) and version:
                yield f"{version}{suffix}"

    def build_result(self, tag: str, digest: str) -> ResolvedImage:
        version = tag.removesuffix(self.receiver_config.get("tag_suffix", ""))
        image = self.registry.pinned_image(self.repository, digest)
        return ResolvedImage(version, {"images.mlflow": image})
