"""Clean up one test or the entire DCH installation."""

from projects.dch_perf.orchestration import namespace
from projects.dch_perf.toolbox import cleanup_platform, cleanup_test_resources


def pre_cleanup():
    cleanup_test_resources.run(namespace=namespace())


def post_cleanup():
    ns = namespace()
    cleanup_test_resources.run(namespace=ns)
    cleanup_platform.run(namespace=ns)
