#!/usr/bin/env python3

from __future__ import annotations

import base64
import logging
from dataclasses import replace

from projects.core.dsl import entrypoint, execute_tasks, retry, task
from projects.core.dsl.utils.k8s import (
    condition_status,
    oc_apply,
    oc_get_json,
    oc_resource_exists,
)
from projects.llm_d.toolbox.ensure_gateway.utils import (
    GATEWAY_NAME_LABEL,
    build_expectation,
    collect_problems,
    format_mismatch_report,
    format_missing_report,
    format_tls_create_refusal,
    published_internal_hostname,
    render_gateway,
    service_discovery_problems,
)

logger = logging.getLogger(__name__)

ON_MISMATCH_MODES = ("fail", "warn")
STATUS_ADDRESS_TARGETS = {
    "gateway-internal": "internal",
    "gateway-external": "external",
}


@entrypoint
def run(
    *,
    config_dir: str,
    namespace: str,
    name: str,
    gateway_class_name: str,
    status_address_name: str,
    create_if_missing: bool,
    expected: dict = None,
    on_mismatch: str = "fail",
) -> int:
    """
    Ensure the llm_d gateway exists, is programmed, and can serve the benchmark endpoint.

    The inference Gateway is owned by the platform/administrator.  This command
    validates the declared shape against the endpoint the benchmark will publish
    and fails early instead of letting the run die later with a TLS error.

    Args:
        config_dir: Configuration directory
        namespace: Gateway namespace
        name: Gateway name
        gateway_class_name: Gateway class name
        status_address_name: Status address name
        create_if_missing: Whether to create gateway if missing (non-TLS only)
        expected: Expected listener configuration (platform.gateway.expected)
        on_mismatch: 'fail' (default) or 'warn' for a deliberate temporary override
    """

    if on_mismatch not in ON_MISMATCH_MODES:
        raise ValueError(
            f"platform.gateway.on_mismatch must be one of {ON_MISMATCH_MODES}, "
            f"got {on_mismatch!r}"
        )

    execute_tasks(locals())
    return 0


@task
def create_gateway_if_needed(args, ctx):
    """Create gateway if it doesn't exist"""

    expected = args.expected or {}
    target = STATUS_ADDRESS_TARGETS.get(args.status_address_name)
    if target is None:
        raise ValueError(
            "platform.gateway.status_address_name must be one of "
            f"{sorted(STATUS_ADDRESS_TARGETS)}, got {args.status_address_name!r}"
        )

    ctx.internal_hostname_override = expected.get("internal_hostname")
    ctx.expectation = build_expectation(
        name=args.name,
        namespace=args.namespace,
        gateway_class_name=args.gateway_class_name,
        internal_hostname=expected.get("internal_hostname"),
        protocol=expected.get("protocol", "HTTPS"),
        port=expected.get("port", 443),
        tls=expected.get("tls", True),
        internal_certificate_secret=expected.get(
            "internal_certificate_secret", "openshift-ai-inference-internal-tls"
        ),
        external_hostname=expected.get("external_hostname"),
        external_certificate_secret=expected.get("external_certificate_secret"),
        target=target,
    )
    ctx.gateway = {
        "namespace": args.namespace,
        "name": args.name,
        "status_address_name": args.status_address_name,
        "on_mismatch": args.on_mismatch,
    }

    if oc_resource_exists("gateway", args.name, namespace=args.namespace):
        return f"Gateway {args.name} already exists"

    if not args.create_if_missing:
        raise RuntimeError(format_missing_report(ctx.expectation))

    if ctx.expectation.tls:
        # The internal certificate must cover a hostname derived from the
        # Service, which only exists after the Gateway does.  Creating the
        # Gateway here would produce an unservable endpoint by construction.
        raise RuntimeError(format_tls_create_refusal(ctx.expectation))

    # Create src directory before writing manifest
    src_dir = args.artifact_dir / "src"
    src_dir.mkdir(parents=True, exist_ok=True)

    manifest = render_gateway(ctx.expectation)
    oc_apply(src_dir / "gateway.yaml", manifest)
    return f"Created gateway {args.name}"


@retry(attempts=90, delay=10, backoff=1.0)
@task
def wait_gateway_programmed(args, ctx):
    """Wait for gateway to be programmed"""

    resource = oc_get_json(
        "gateway",
        name=ctx.gateway["name"],
        namespace=ctx.gateway["namespace"],
    )
    if condition_status(resource, "Programmed") == "True":
        return f"Gateway {ctx.gateway['name']} programmed"
    return False  # Retry


def _read_certificate(namespace: str, secret_name: str) -> bytes | None:
    """Return the PEM of ``tls.crt`` from a Secret, without logging its content."""

    secret = oc_get_json(
        "secret",
        name=secret_name,
        namespace=namespace,
        ignore_not_found=True,
        handled_secretly=True,
    )
    if not secret:
        return None

    encoded = (secret.get("data") or {}).get("tls.crt")
    if not encoded:
        return None

    return base64.b64decode(encoded)


def _collect_gateway_services(namespace: str, gateway_name: str) -> list[str]:
    """Mirror KServe's backing-Service discovery order."""

    listing = oc_get_json(
        "services",
        namespace=namespace,
        selector=f"{GATEWAY_NAME_LABEL}={gateway_name}",
    )
    names = sorted(item["metadata"]["name"] for item in (listing or {}).get("items") or [])
    if names:
        return names

    if oc_resource_exists("service", gateway_name, namespace=namespace):
        return [gateway_name]

    return []


@task
def validate_gateway(args, ctx):
    """Fail loudly if the gateway cannot serve the published endpoint"""

    expectation = ctx.expectation
    gateway = oc_get_json(
        "gateway",
        name=expectation.name,
        namespace=expectation.namespace,
        ignore_not_found=True,
    )

    services = (
        _collect_gateway_services(expectation.namespace, expectation.name)
        if expectation.target == "internal"
        else []
    )
    declared_hostname = ctx.internal_hostname_override
    if expectation.target == "internal" and services and not declared_hostname:
        expectation = replace(
            expectation,
            internal_hostname=published_internal_hostname(
                services[0], expectation.namespace
            ),
        )

    problems: list[str] = []
    if expectation.target == "internal":
        problems += service_discovery_problems(
            services,
            namespace=expectation.namespace,
            gateway_name=expectation.name,
            declared_hostname=declared_hostname,
        )
    problems += collect_problems(
        gateway,
        expectation,
        read_certificate=lambda secret_name: _read_certificate(
            expectation.namespace, secret_name
        ),
    )
    if not problems:
        return f"Gateway {expectation.namespace}/{expectation.name} satisfies the expected configuration"

    report = format_mismatch_report(expectation, gateway, problems)

    if args.on_mismatch == "warn":
        logger.warning("%s", report)
        return f"Gateway {expectation.namespace}/{expectation.name} does not match the expected configuration (warned)"

    raise RuntimeError(report)


if __name__ == "__main__":
    run.main()
