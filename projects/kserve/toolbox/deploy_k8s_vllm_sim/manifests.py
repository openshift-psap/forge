"""Render simulator manifests for deployment and offline review."""

from pathlib import Path

import yaml

from projects.core.dsl.template import render_template

TEMPLATES = Path(__file__).with_name("templates")
PORT = 8000
REPLICAS = 1
MAX_NUM_SEQS = 2048
MAX_MODEL_LEN = 8192
TTFT = "800ms"
MODE = "random"


def deployment(
    *,
    name,
    namespace,
    image,
    model_name,
    inter_token_latency,
    port=PORT,
    replicas=REPLICAS,
    served_model_names=None,
    max_num_seqs=MAX_NUM_SEQS,
    max_model_len=MAX_MODEL_LEN,
    time_to_first_token=TTFT,
    mode=MODE,
):
    return yaml.safe_load(render_template("deployment.yaml.j2", locals(), templates_dir=TEMPLATES))


def service(*, name, namespace, port=PORT, deployment_uid=None):
    return yaml.safe_load(render_template("service.yaml.j2", locals(), templates_dir=TEMPLATES))
