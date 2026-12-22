"""GitHub Container Registry nightly images."""

from projects.core.dsl.utils.registry import GHCR
from projects.core.nightly.resolvers.registry_receiver import RegistryReceiver


class GHCRReceiver(RegistryReceiver):
    registry = GHCR
