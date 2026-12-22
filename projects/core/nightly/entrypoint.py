"""Click entrypoint for the ``nightly`` CI phase.

Projects register it from their ``ci.py``:

    from projects.core.nightly.entrypoint import nightly_entrypoint

    main.add_command(nightly_entrypoint)

A no-op night (no new image version, no child job) exits with the
``skipped`` category instead of ``success``.
"""

import click

from projects.core.library import ci as ci_lib


def _exit_status(outcome: str):
    """Map a nightly run outcome to the phase exit status.

    Returns the ``(exit_code, ExitCategory, reason)`` tuple that
    ``safe_ci_entrypoint`` records, or ``None`` for a plain success.
    """
    if outcome == "no-op":
        return 0, ci_lib.ExitCategory.SKIPPED, "no new image version was detected"
    if outcome == "success":
        return None
    raise ValueError(f"Unknown nightly outcome: {outcome!r}")


@click.command("nightly")
@click.pass_context
@ci_lib.safe_ci_entrypoint
def nightly_entrypoint(_ctx):
    """Check for a new image version and trigger the nightly child job."""

    from projects.core.nightly.handler import run as run_nightly

    return _exit_status(run_nightly())
