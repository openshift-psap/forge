"""Resolve ordered image tags to immutable OCI references."""

from collections.abc import Iterable

from projects.core.dsl.utils.registry import Registry, registry_session, validated_digest
from projects.core.nightly.base_receiver import ImageReceiver, ResolvedImage


class RegistryReceiver(ImageReceiver):
    """Configure repository, optional tag (default latest) and child image_key."""

    registry: Registry

    def __init__(self, receiver_config: dict):
        super().__init__(receiver_config)
        repository = receiver_config.get("repository")
        if not isinstance(repository, str) or not repository.strip().strip("/"):
            raise ValueError("A registry repository is required")
        self.repository = repository.strip().strip("/")
        self.tag = receiver_config.get("tag", "latest")
        if not isinstance(self.tag, str) or not self.tag.strip():
            raise ValueError("Expected a non-empty image tag")

    def candidate_tags(self) -> Iterable[str]:
        """Override to try tags in priority order, newest first."""
        yield self.tag

    def build_result(self, tag: str, digest: str) -> ResolvedImage:
        """Override when the nightly verifier compares a release or commit instead."""
        image = self.registry.pinned_image(self.repository, digest)
        return ResolvedImage(digest, {self.receiver_config["image_key"]: image})

    def resolve(self) -> ResolvedImage:
        with registry_session() as session:
            self.registry.authenticate(session, self.repository)
            for tag in self.candidate_tags():
                manifest = self.registry.manifest(session, self.repository, tag, head_only=True)
                if manifest is None:
                    continue
                digest = validated_digest(manifest.headers.get("Docker-Content-Digest", ""))
                return self.build_result(tag, digest)
        raise RuntimeError(
            f"No matching image published for {self.registry.host}/{self.repository}"
        )

    def get_latest_version(self) -> str:
        return self.resolve().version
