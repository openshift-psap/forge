"""
Utilities for the ensure gateway toolbox module.

The inference Gateway is an administrator/installer-owned object (RHOAI
documents the GatewayClass and Gateway as prerequisites).  The benchmark
derives its endpoint from ``LLMInferenceService.status``, which is a discovery
result and not a connectivity check.  This module validates the declared
Gateway shape against the endpoint the benchmark will publish, so a mismatch
fails during preparation instead of as a TLS error during the run.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import yaml
from cryptography import x509
from cryptography.x509.oid import NameOID

from projects.core.dsl import template

GATEWAY_NAME_LABEL = "gateway.networking.k8s.io/gateway-name"
TLS_MODE_TERMINATE = "Terminate"
TARGETS = ("internal", "external")


@dataclass(frozen=True)
class ExpectedListener:
    """A listener the Gateway must expose for the benchmark endpoint to work."""

    name: str
    hostname: str | None
    protocol: str
    port: int
    tls: bool
    certificate_secret: str | None

    def describe(self) -> str:
        host = self.hostname if self.hostname else "* (any hostname)"
        if self.tls:
            return (
                f"{self.protocol}/{self.port} host={host} "
                f"tls=Terminate secret={self.certificate_secret}"
            )
        return f"{self.protocol}/{self.port} host={host} no-tls"


@dataclass(frozen=True)
class GatewayExpectation:
    """Everything the run requires from the inference Gateway."""

    name: str
    namespace: str
    gateway_class_name: str
    internal_hostname: str
    declared_internal_hostname: str | None = None
    protocol: str = "HTTPS"
    port: int = 443
    tls: bool = True
    internal_certificate_secret: str = "openshift-ai-inference-internal-tls"
    external_hostname: str | None = None
    external_certificate_secret: str | None = None
    # Which published address this run benchmarks (platform.gateway.status_address_name).
    target: str = "internal"

    @property
    def listeners(self) -> list[ExpectedListener]:
        external = ExpectedListener(
            name="external",
            hostname=self.external_hostname,
            protocol=self.protocol,
            port=self.port,
            tls=self.tls,
            certificate_secret=self.external_certificate_secret if self.tls else None,
        )
        if self.target == "external":
            return [external]

        listeners = [
            ExpectedListener(
                name="internal",
                hostname=self.internal_hostname,
                protocol=self.protocol,
                port=self.port,
                tls=self.tls,
                certificate_secret=self.internal_certificate_secret if self.tls else None,
            )
        ]
        if self.external_hostname:
            listeners.append(external)
        return listeners

    def as_config(self) -> dict[str, Any]:
        """Return the ``platform.gateway`` block that produces this expectation."""
        expected: dict[str, Any] = {
            "internal_hostname": self.declared_internal_hostname,
            "protocol": self.protocol,
            "port": self.port,
            "tls": self.tls,
            "internal_certificate_secret": self.internal_certificate_secret,
            "external_hostname": self.external_hostname,
        }
        if self.external_certificate_secret:
            expected["external_certificate_secret"] = self.external_certificate_secret
        return {
            "name": self.name,
            "namespace": self.namespace,
            "gateway_class_name": self.gateway_class_name,
            "status_address_name": (
                "gateway-internal" if self.target == "internal" else "gateway-external"
            ),
            "expected": expected,
        }


def derive_internal_hostname(name: str, gateway_class_name: str, namespace: str) -> str:
    """Hostname KServe publishes for ``gateway-internal``.

    KServe builds it from the backing Service, which OpenShift names
    ``<gateway>-<gatewayclass>`` in the Gateway namespace.
    """
    return f"{name}-{gateway_class_name}.{namespace}.svc.cluster.local"


def published_internal_hostname(service_name: str, namespace: str) -> str:
    """Hostname KServe derives from the discovered backing Service."""
    return f"{service_name}.{namespace}.svc.cluster.local"


def service_discovery_problems(
    service_names: list[str],
    *,
    namespace: str,
    gateway_name: str,
    declared_hostname: str | None,
) -> list[str]:
    """Report the Service KServe will use to publish the internal address.

    KServe selects the alphabetically first Service labelled
    ``gateway.networking.k8s.io/gateway-name=<gateway>`` and falls back to a
    Service named like the Gateway.  A stale duplicate silently redirects the
    published internal host even when the Gateway spec looks correct.
    """
    if not service_names:
        return [
            "backing Service discovery: "
            f"no Service in {namespace} is labelled '{GATEWAY_NAME_LABEL}={gateway_name}' "
            f"and none is named {gateway_name!r}; KServe cannot publish an internal address"
        ]

    problems: list[str] = []
    if len(service_names) > 1:
        problems.append(
            "backing Service discovery: "
            f"multiple Services are labelled '{GATEWAY_NAME_LABEL}={gateway_name}' in "
            f"{namespace}: {', '.join(service_names)}. KServe publishes the internal host "
            f"from the alphabetically first one ({service_names[0]!r}); delete the stale "
            "Service or fix the Gateway class."
        )

    published = published_internal_hostname(service_names[0], namespace)
    if declared_hostname and declared_hostname != published:
        problems.append(
            "platform.gateway.expected.internal_hostname is "
            f"{declared_hostname!r}, but KServe publishes {published!r} from Service "
            f"{service_names[0]!r}"
        )

    return problems


def build_expectation(
    *,
    name: str,
    namespace: str,
    gateway_class_name: str,
    internal_hostname: str | None,
    protocol: str,
    port: int,
    tls: bool,
    internal_certificate_secret: str,
    external_hostname: str | None,
    external_certificate_secret: str | None,
    target: str = "internal",
) -> GatewayExpectation:
    try:
        resolved_port = int(port)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"expected.port must be an integer, got {port!r}") from exc

    if target not in TARGETS:
        raise ValueError(f"expected.target must be one of {TARGETS}, got {target!r}")

    if target == "external" and not external_hostname:
        raise ValueError(
            "platform.gateway.expected.external_hostname is required when "
            "platform.gateway.status_address_name selects the external address"
        )

    if target == "external" and bool(tls) and not external_certificate_secret:
        raise ValueError(
            "platform.gateway.expected.external_certificate_secret is required when "
            "the external listener terminates TLS"
        )

    return GatewayExpectation(
        name=name,
        namespace=namespace,
        gateway_class_name=gateway_class_name,
        internal_hostname=internal_hostname
        or derive_internal_hostname(name, gateway_class_name, namespace),
        declared_internal_hostname=internal_hostname or None,
        protocol=str(protocol).upper(),
        port=resolved_port,
        tls=bool(tls),
        internal_certificate_secret=internal_certificate_secret,
        external_hostname=external_hostname or None,
        external_certificate_secret=external_certificate_secret or None,
        target=target,
    )


def hostname_matches(pattern: str | None, hostname: str) -> bool:
    """Match a Gateway listener/certificate name against a concrete hostname.

    An unset listener hostname matches every hostname (Gateway API wildcard).
    A leading ``*.`` matches one or more leading labels.
    """
    if pattern is None:
        return True
    if pattern == hostname:
        return True
    if pattern.startswith("*."):
        suffix = pattern[1:]
        return hostname.endswith(suffix) and len(hostname) > len(suffix)
    return False


def certificate_covers_hostname(certificate_pem: bytes, hostname: str) -> tuple[bool, list[str]]:
    """Check whether a PEM certificate's SANs (or CN) cover ``hostname``."""
    certificate = x509.load_pem_x509_certificate(certificate_pem)
    try:
        san = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        names = san.get_values_for_type(x509.DNSName)
    except x509.ExtensionNotFound:
        names = []

    if not names:
        common_names = certificate.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
        names = [attribute.value for attribute in common_names]

    covered = any(hostname_matches(name, hostname) for name in names)
    return covered, list(names)


def listener_matches(listener: dict[str, Any], expected: ExpectedListener) -> bool:
    if str(listener.get("protocol", "")).upper() != expected.protocol:
        return False
    try:
        if int(listener.get("port", 0)) != expected.port:
            return False
    except (TypeError, ValueError):
        return False

    actual_hostname = listener.get("hostname")
    if expected.hostname is not None and not hostname_matches(
        actual_hostname, expected.hostname
    ):
        return False

    tls = listener.get("tls")
    if expected.tls:
        if not tls or tls.get("mode") != TLS_MODE_TERMINATE:
            return False
        if not tls.get("certificateRefs"):
            return False
    elif tls:
        return False

    return True


def find_listener(
    listeners: list[dict[str, Any]], expected: ExpectedListener
) -> dict[str, Any] | None:
    for listener in listeners:
        if listener_matches(listener, expected):
            return listener
    return None


def tls_secret(listener: dict[str, Any]) -> str | None:
    refs = (listener.get("tls") or {}).get("certificateRefs") or []
    if not refs:
        return None
    return refs[0].get("name")


def listener_status(status: dict[str, Any] | None, listener_name: str | None) -> dict[str, str]:
    for listener in (status or {}).get("listeners") or []:
        if listener_name is not None and listener.get("name") != listener_name:
            continue
        return {
            condition.get("type"): condition.get("status")
            for condition in listener.get("conditions") or []
        }
    return {}


def collect_problems(
    gateway: dict[str, Any] | None,
    expectation: GatewayExpectation,
    *,
    read_certificate: Callable[[str], bytes | None] | None = None,
    include_status: bool = True,
) -> list[str]:
    """Return human-readable reasons the Gateway cannot serve the endpoint.

    ``read_certificate`` returns the PEM of ``tls.crt`` for a Secret name (or
    ``None`` when absent).  When omitted, certificate contents are not checked.
    """
    if gateway is None:
        return [f"gateway {expectation.namespace}/{expectation.name} does not exist"]

    problems: list[str] = []
    spec = gateway.get("spec") or {}
    status = gateway.get("status") or {}

    actual_class = spec.get("gatewayClassName")
    if actual_class != expectation.gateway_class_name:
        problems.append(
            "gatewayClassName: "
            f"expected {expectation.gateway_class_name!r}, found {actual_class!r} "
            "(the backing Service and internal hostname are named from it)"
        )

    listeners = spec.get("listeners") or []
    if not listeners:
        problems.append("spec.listeners is empty")

    for expected in expectation.listeners:
        matched = find_listener(listeners, expected)
        if matched is None:
            problems.append(
                f"{expected.name} listener: expected {expected.describe()}, "
                "found no matching listener"
            )
            continue

        if expected.tls and expected.hostname and read_certificate is not None:
            secret_name = tls_secret(matched)
            if not secret_name:
                problems.append(f"{expected.name} listener: TLS listener has no certificateRefs")
            else:
                certificate = read_certificate(secret_name)
                if certificate is None:
                    problems.append(
                        f"{expected.name} listener: Secret {secret_name!r} not found "
                        f"(needed for {expected.hostname})"
                    )
                else:
                    covered, names = certificate_covers_hostname(certificate, expected.hostname)
                    if not covered:
                        problems.append(
                            f"{expected.name} listener certificate: Secret {secret_name!r} "
                            f"does not cover {expected.hostname!r} "
                            f"(SANs: {', '.join(names) or 'none'})"
                        )

        if not include_status:
            continue

        conditions = listener_status(status, matched.get("name"))
        for condition in ("ResolvedRefs", "Accepted", "Programmed"):
            value = conditions.get(condition)
            if value is not None and value != "True":
                problems.append(
                    f"{expected.name} listener status: {condition}={value} (expected True)"
                )

    if include_status:
        conditions = {
            condition.get("type"): condition.get("status")
            for condition in status.get("conditions") or []
        }
        if conditions.get("Programmed") not in (None, "True"):
            message = next(
                (
                    condition.get("message")
                    for condition in status.get("conditions") or []
                    if condition.get("type") == "Programmed"
                ),
                "",
            )
            problems.append(
                f"Gateway Programmed={conditions['Programmed']} (expected True) {message}".strip()
            )

    return problems


def describe_actual(gateway: dict[str, Any] | None) -> str:
    if gateway is None:
        return "  (gateway not found)"
    spec = gateway.get("spec") or {}
    lines = [f"  gatewayClassName: {spec.get('gatewayClassName')}"]
    listeners = spec.get("listeners") or []
    if not listeners:
        lines.append("  listeners: []")
    else:
        lines.append("  listeners:")
        for listener in listeners:
            tls = listener.get("tls") or {}
            secret = tls_secret(listener) if tls else None
            tls_desc = f"tls={tls.get('mode')}" if tls else "no-tls"
            if secret:
                tls_desc += f"(secret={secret})"
            lines.append(
                "    - {name}: {protocol}/{port} host={host} {tls}".format(
                    name=listener.get("name"),
                    protocol=listener.get("protocol"),
                    port=listener.get("port"),
                    host=listener.get("hostname") or "*",
                    tls=tls_desc,
                )
            )
    return "\n".join(lines)


def describe_expected(expectation: GatewayExpectation) -> str:
    lines = [f"  gatewayClassName: {expectation.gateway_class_name}", "  listeners:"]
    for listener in expectation.listeners:
        tls_desc = (
            f"tls=Terminate(secret={listener.certificate_secret})"
            if listener.tls
            else "no-tls"
        )
        lines.append(
            "    - {name}: {protocol}/{port} host={host} {tls}".format(
                name=listener.name,
                protocol=listener.protocol,
                port=listener.port,
                host=listener.hostname or "*",
                tls=tls_desc,
            )
        )
        if listener.name == "internal":
            lines.append(
                f"      derived internal hostname: {expectation.internal_hostname}"
            )
    return "\n".join(lines)


def format_mismatch_report(
    expectation: GatewayExpectation,
    gateway: dict[str, Any] | None,
    problems: list[str],
) -> str:
    """Build the loud, actionable error shown when validation fails."""
    config = yaml.safe_dump(
        {"platform": {"gateway": expectation.as_config()}},
        sort_keys=False,
        default_flow_style=False,
    ).rstrip()

    return (
        f"Gateway {expectation.namespace}/{expectation.name} cannot serve the endpoint this "
        "run will benchmark.\n\n"
        "Problems:\n"
        + "\n".join(f"  - {problem}" for problem in problems)
        + "\n\nActual Gateway:\n"
        + describe_actual(gateway)
        + "\n\nExpected Gateway:\n"
        + describe_expected(expectation)
        + "\n\nThe benchmark resolves the internal endpoint from LLMInferenceService.status "
        "and cannot detect that the published host is not served; without this check it "
        "fails later with a TLS reset or connection error.\n\n"
        "Repair the Gateway (it is owned by the platform/administrator), or change this "
        "run's declaration to match the Gateway the platform actually serves. Override "
        "platform.gateway.name, namespace, gateway_class_name, or expected.* to target a "
        "different Gateway or listener. The current declaration is:\n\n"
        f"{config}\n\n"
        "Set platform.gateway.on_mismatch to 'warn' only for a deliberate, temporary override."
    )


def format_missing_report(expectation: GatewayExpectation) -> str:
    """Actionable error when the Gateway is absent and auto-creation is disabled."""
    manifest = yaml.safe_dump(render_gateway(expectation), sort_keys=False).rstrip()
    return (
        f"Gateway {expectation.namespace}/{expectation.name} does not exist and "
        "platform.gateway.create_if_missing is false.\n\n"
        "The benchmark requires this Gateway. Create it from this manifest:\n\n"
        f"{manifest}"
    )


def format_tls_create_refusal(expectation: GatewayExpectation) -> str:
    """Explains why a missing TLS Gateway is not created automatically."""
    manifest = yaml.safe_dump(render_gateway(expectation), sort_keys=False).rstrip()

    if expectation.target == "external":
        certificate_step = (
            "The harness does not create a TLS Gateway for you: the certificate Secrets "
            "named in the manifest must already exist and cover the declared listener "
            f"hostname ({expectation.external_hostname}). Create the Gateway from this "
            "manifest:\n\n"
            f"{manifest}"
        )
    else:
        service = f"{expectation.name}-{expectation.gateway_class_name}"
        certificate_step = (
            "The harness does not create a TLS Gateway for you: the internal certificate "
            "must cover the derived hostname, and the Service that needs the service-CA "
            "annotation only exists after the Gateway does. Create the Gateway from this "
            "manifest:\n\n"
            f"{manifest}\n\n"
            "Then mint the internal certificate:\n\n"
            f"  oc annotate svc {service} -n {expectation.namespace} \\\n"
            "    service.beta.openshift.io/serving-cert-secret-name="
            f"{expectation.internal_certificate_secret}"
        )

    return (
        f"Gateway {expectation.namespace}/{expectation.name} does not exist and TLS is "
        "expected in platform.gateway.expected.\n\n"
        f"{certificate_step}\n\n"
        "Or set platform.gateway.expected.tls to false (with the matching protocol and port) "
        "if this platform serves the inference Gateway in plain HTTP."
    )


def render_gateway(expectation: GatewayExpectation) -> dict[str, Any]:
    """Render the Gateway manifest that satisfies the expectation."""
    listeners = [
        {
            "name": listener.name,
            "hostname": listener.hostname,
            "protocol": listener.protocol,
            "port": listener.port,
            "tls": listener.tls,
            "certificate_secret": listener.certificate_secret,
        }
        for listener in expectation.listeners
    ]
    rendered_yaml = template.render_template(
        "gateway.yaml.j2",
        context={
            "name": expectation.name,
            "namespace": expectation.namespace,
            "gateway_class_name": expectation.gateway_class_name,
            "listeners": listeners,
        },
    )
    return yaml.safe_load(rendered_yaml)
