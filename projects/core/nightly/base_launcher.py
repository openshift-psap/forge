"""Abstract interface for custom nightly child-job launchers.

Projects that need non-default child-job submission (for example, fanning out
a CPT matrix of multiple FournosJobs) implement this interface and reference it
under ``nightly.sources.<name>.launcher.class``.
"""

from __future__ import annotations

from abc import ABC, abstractmethod

from projects.core.nightly.base_receiver import ResolvedImage
from projects.core.nightly.base_verifier import NightlyVerifier


class NightlyLauncher(ABC):
    """Submits child FournosJob(s) when a new nightly version is detected."""

    def __init__(self, launcher_config: dict):
        self.launcher_config = launcher_config

    @abstractmethod
    def launch(
        self,
        *,
        project: str,
        image: ResolvedImage,
        last_version: str | None,
        verifier_cfg: dict,
        verifier: NightlyVerifier,
    ) -> dict[str, str] | None:
        """Launch child job(s) for ``image`` and return optional MLflow metadata."""
        ...
