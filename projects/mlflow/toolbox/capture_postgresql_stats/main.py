"""Reset or capture PostgreSQL performance diagnostics."""

from projects.core.dsl import entrypoint, execute_tasks, task

from . import postgres


@entrypoint
def run(*, namespace: str = "mlflow-perf-testing", action: str = "capture") -> int:
    """Reset replay counters or save a PostgreSQL diagnostics snapshot.

    Args:
        namespace: Disposable benchmark namespace.
        action: Either ``reset`` before replay or ``capture`` after replay.
    """
    if action not in ("reset", "capture"):
        raise ValueError("action must be 'reset' or 'capture'")
    execute_tasks(locals())
    return 0


@task
def collect_diagnostics(args, ctx):
    """Run the selected diagnostics operation and preserve its task log."""
    if args.action == "reset":
        postgres.reset(args.namespace)
        return "Reset PostgreSQL statement, I/O, WAL and checkpoint counters"

    postgres.capture(args.namespace, args.artifact_dir)
    return "Captured PostgreSQL statement, I/O, WAL, lock and table diagnostics"


if __name__ == "__main__":
    run.main()
