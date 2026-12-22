"""Shared nightly pipeline handlers.

Architecture:
    Core (this package) defines abstract interfaces and the orchestration logic.
    Shared receivers live in ``resolvers/`` and shared verifiers in ``verifiers/``;
    a project selects them by dotted class path in its ``nightly`` config, and may
    implement its own in a ``nightly_resolvers/`` package when nothing shared fits.

    The handler resolves the configured classes at runtime — pure polymorphism,
    no knowledge of concrete implementations.

Interfaces:
    - ImageReceiver: fetches the latest version from a registry
    - NightlyVerifier: checks if a version was already tested

Handler:
    - handler.run(): single phase that resolves version, compares, and creates FournosJob

Projects register this as a phase in ci_base:
    "nightly" -> projects.core.nightly.handler:run
"""
