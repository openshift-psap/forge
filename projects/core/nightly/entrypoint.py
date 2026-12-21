"""Click entrypoint for the ``nightly`` CI phase.

Projects register it from their ``ci.py``:

    from projects.core.nightly.entrypoint import nightly_entrypoint

    main.add_command(nightly_entrypoint)
"""

import click

from projects.core.library import ci as ci_lib


@click.command("nightly")
@click.pass_context
@ci_lib.safe_ci_entrypoint
def nightly_entrypoint(_ctx) -> None:
    """Check for a new image version and trigger the nightly child job."""

    from projects.core.nightly.handler import run as run_nightly

    run_nightly()
