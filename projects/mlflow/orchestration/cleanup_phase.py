"""Keep the operator running between tests and remove it after the last one."""

from projects.mlflow.toolbox.cleanup_platform import main as cleanup_platform_command
from projects.mlflow.toolbox.cleanup_test_resources import main as cleanup_test_command


def run(namespace):
    return cleanup_test_command.run(namespace=namespace)


def run_platform_cleanup(platform):
    run(platform["namespace"])
    return cleanup_platform_command.run(
        mode=platform["mode"], dsc=platform["datasciencecluster_name"]
    )
