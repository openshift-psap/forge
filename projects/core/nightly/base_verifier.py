"""Abstract interface for nightly verifiers.

Projects implement this to define how run history is checked
(S3, MLflow, etc.) to determine if a version was already tested.
"""

from __future__ import annotations

from abc import ABC, abstractmethod


class NightlyVerifier(ABC):
    """Checks historical run data using a selected verifier's config mapping."""

    def __init__(self, verifier_config: dict):
        """Initialize with the selected verifier's configuration."""
        self.verifier_config = verifier_config

    @abstractmethod
    def get_last_tested_version(self) -> str | None:
        """Return the last successful version, or ``None`` if no runs exist.

        Return ``None`` only when the history source is valid but has no
        matching runs yet. Raise when the version cannot be determined (for
        example, missing credentials, connectivity failure, or an invalid
        experiment).
        """
        ...
