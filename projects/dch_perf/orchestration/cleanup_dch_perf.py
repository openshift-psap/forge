"""DCH Forge cleanup entrypoint for resources owned by the current run."""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


def cleanup() -> int:
    """Delegate to prepare module's symmetric cleanup (keeps single source of truth)."""
    from projects.dch_perf.orchestration.prepare_dch_perf import cleanup as _cleanup

    return _cleanup()


if __name__ == "__main__":
    import sys

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    sys.exit(cleanup())
