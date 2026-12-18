"""Install the reusable MLflow operator."""

from projects.mlflow.toolbox.install_platform import main as install_platform_command


def run(cfg):
    platform = cfg.platform
    images = cfg.images
    return install_platform_command.run(
        mode=platform["mode"],
        dsc=platform["datasciencecluster_name"],
        rhoai_channel=cfg.rhoai["channel"],
        rhoai_source=cfg.rhoai["source"],
        operator_repo_url=cfg.operator["repo_url"],
        operator_repo_ref=cfg.operator["repo_ref"],
        operator_overlay=cfg.operator["overlay"],
        operator_image=images["operator"],
    )
