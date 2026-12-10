"""Abstract interfaces for project-specific nightly integrations.

Architecture:
    The shared ``nightly`` Forge project owns the orchestration handler and loads a
    selected project's settings from ``projects/<project>/nightly_resolvers/nightly.yaml``.
    Target projects implement the interfaces in this package.

Interfaces:
    - ImageReceiver: fetches the latest version from a registry
    - NightlyVerifier: checks if a version was already tested

"""
