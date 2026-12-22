"""Quay nightly images."""

from projects.core.dsl.utils.registry import QUAY
from projects.core.nightly.resolvers.registry_receiver import RegistryReceiver


class QuayReceiver(RegistryReceiver):
    registry = QUAY
