"""Prepare the DCH platform, provision test resources and check readiness."""

from projects.cluster.toolbox import deploy_postgres
from projects.core.library import config
from projects.dch_perf.orchestration import namespace
from projects.dch_perf.toolbox import (
    DATABASE,
    DATABASE_CA,
    prepare_platform,
    prepare_test,
    readiness,
)


def prepare():
    ns = namespace()
    prepare_platform.run(
        namespace=ns,
        source_repo=config.project.get_config("dch_perf.source_repo"),
        source_commit=config.project.get_config("dch_perf.source_commit"),
    )
    prepare_test_resources(ns)


def prepare_test_resources(ns):
    """Deploy what one test needs. The test phase will call this for each test of a matrix."""
    prepare_test.run(namespace=ns)
    deploy_postgres.run(
        namespace=ns,
        image=config.project.get_config("dch_perf.postgres_image"),
        pvc=DATABASE,
        credential_secret_name=DATABASE,
        ca_configmap=DATABASE_CA,
        username="dch",
        database="dch",
    )
    readiness.run(namespace=ns, create=True)


def preflight():
    readiness.run(namespace=namespace(), create=False)
