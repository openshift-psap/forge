"""Compatibility interface for the original standalone readiness check."""

from projects.ag_praxis.toolbox import verify_praxis


def verify_stack(namespace, connection, stack):
    verify_praxis.run(namespace=namespace, connection=connection, stack=stack)
