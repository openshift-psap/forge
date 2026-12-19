"""Prepare the selected MLflow backend."""

from projects.mlflow.toolbox.backends import backend_for_mode


def run(cfg):
    backend = backend_for_mode(cfg.platform["mode"], cfg.platform["namespace"])
    return backend.prepare_platform(cfg)
