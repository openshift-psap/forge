"""Abstract interface for image receivers.

Projects implement this to define how the latest available version
is fetched from a container registry (GHCR, Quay, etc.).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field


@dataclass(frozen=True)
class ResolvedImage:
    """Version used for comparison and values passed to the child job."""

    version: str
    overrides: dict[str, str] = field(default_factory=dict)


class ImageReceiver(ABC):
    """Fetches the latest version using a selected receiver's config mapping."""

    def __init__(self, receiver_config: dict):
        """Initialize with the selected receiver's configuration."""
        self.receiver_config = receiver_config

    def resolve(self) -> ResolvedImage:
        return ResolvedImage(self.get_latest_version())

    @abstractmethod
    def get_latest_version(self) -> str:
        """Query the registry and return the latest version string.

        Raises on failure (network, auth, no tags found, etc.).
        """
        ...
