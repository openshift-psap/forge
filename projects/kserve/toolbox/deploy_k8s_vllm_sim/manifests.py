"""Render simulator objects for preview and save live inputs to the Forge run directory."""

from pathlib import Path

import yaml

from projects.core.dsl.template import render_template
from projects.core.dsl.utils import write_yaml

TEMPLATES = Path(__file__).with_name("templates")


def render_deployment(
    *,
    name,
    namespace,
    image,
    model_name,
    inter_token_latency,
    port,
    replicas,
    served_model_names,
    max_num_seqs,
    max_model_len,
    time_to_first_token,
    mode,
):
    return yaml.safe_load(render_template("deployment.yaml.j2", locals(), templates_dir=TEMPLATES))


def render_service(*, name, namespace, port, deployment_uid):
    return yaml.safe_load(render_template("service.yaml.j2", locals(), templates_dir=TEMPLATES))


def _save(path, manifest, resource_labels):
    labels = manifest["metadata"]["labels"]
    for key, value in (resource_labels or {}).items():
        if key in labels and labels[key] != value:
            raise ValueError("Resource labels conflict with the simulator labels")
        labels[key] = value
    write_yaml(path, manifest)
    return path


def deployment(src_dir: Path, *, resource_labels, **values) -> Path:
    return _save(src_dir / "deployment.yaml", render_deployment(**values), resource_labels)


def service(src_dir: Path, *, resource_labels, **values) -> Path:
    return _save(src_dir / "service.yaml", render_service(**values), resource_labels)
