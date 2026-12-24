"""DCH Forge — cleanup phase (symmetric to prepare).

Prepare: preflight → ensure_ns → apply_manifest → wait_ready → install_backend → seed → fixtures → verify
Cleanup (reverse): prune_loadgen → (delete fixtures) → uninstall_backends → (keep DCS for reuse, delete if needed)

Validates prepare by running cleanup → prepare → cleanup on non-sporadic clusters.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


def cleanup() -> int:
    """Delegate to prepare module's symmetric cleanup (keeps single source of truth)."""
    from forge.projects.dch_perf.orchestration.prepare_dch_perf import cleanup as _cleanup

    return _cleanup()


if __name__ == "__main__":
    import sys

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    sys.exit(cleanup())
