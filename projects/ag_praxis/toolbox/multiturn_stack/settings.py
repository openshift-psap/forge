"""Shared names and settings for the standalone Praxis stack."""

import re

PRAXIS_SERVICE = "praxis"
PRAXIS_PORT = 8080
OWNER = {"forge.openshift.io/component": "ag-praxis-multiturn"}
# sclorg is the Software Collections project (maintainer: sclorg@redhat.com).
# Pin its CentOS Stream 10 image so benchmarks use the same PostgreSQL build.
DEFAULT_POSTGRES_IMAGE = (
    "quay.io/sclorg/postgresql-18-c10s@"
    "sha256:4ed0ea7bc926897b096c542e1010d20ef5c77486b32f4819232121bf9287d9f4"
)
CLIENT_TOKEN_KEY = "token"
SERVICE_CA_KEY = "service-ca.crt"


def praxis_endpoint(namespace):
    return f"https://{PRAXIS_SERVICE}.{namespace}.svc:{PRAXIS_PORT}"


def component_image(stack, component):
    image = stack[component]["image"]
    if component == "postgres" and image is None:
        return DEFAULT_POSTGRES_IMAGE
    return image


def validate_settings(stack):
    for component, setting in (
        ("praxis", "multiturn.stack.praxis.image"),
        ("postgres", "multiturn.stack.postgres.image"),
        ("simulator", "platform.sim.image"),
    ):
        image = component_image(stack, component)
        if not isinstance(image, str) or not image.strip():
            raise ValueError(f"Set {setting} before prepare")
    name = stack["simulator"]["name"]
    if not isinstance(name, str) or not re.fullmatch(r"[a-z](?:[-a-z0-9]{0,61}[a-z0-9])?", name):
        raise ValueError("platform.sim.name must be a DNS Service name")
    if name in ("postgres", PRAXIS_SERVICE):
        raise ValueError("platform.sim.name conflicts with another benchmark Service")
    latency = stack["simulator"]["inter_token_latency"]
    # The simulator's --inter-token-latency flag accepts Go duration strings.
    duration = r"\+?(?:0|(?:(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:ns|us|µs|μs|ms|s|m|h))+)"
    if not isinstance(latency, str) or not re.fullmatch(duration, latency):
        raise ValueError(
            "platform.sim.inter_token_latency must be a nonnegative duration, e.g. 15ms"
        )
