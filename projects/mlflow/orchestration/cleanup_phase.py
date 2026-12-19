"""Keep the operator running between tests and remove it after the last one."""

from projects.mlflow.toolbox.backends import backend_for_mode
from projects.mlflow.toolbox.cleanup_test_resources import main as cleanup_test_command


def run(namespace):
    return cleanup_test_command.run(namespace=namespace)


def run_platform_cleanup(platform):
    run(platform["namespace"])
    backend = backend_for_mode(platform["mode"], platform["namespace"])
    return backend.cleanup_platform(platform)
