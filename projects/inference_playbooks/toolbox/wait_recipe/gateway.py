"""Validate the Gateway that publishes a gateway-routed recipe endpoint.

A controller publishes the internal per-model address from the Gateway's
backing Service, but it does not check that a Gateway listener accepts that
hostname.  A Gateway whose listener only covers the external hostname therefore
advertises an internal address that resets the TLS connection, and the failure
surfaces much later, inside the load generator.

The Gateway is an administrator-owned platform prerequisite: the recipe must
not repair it.  These checks are read-only and fail with the actual listener
shape so the drift is fixed where it belongs.
"""

import re
from collections.abc import Callable
from typing import Any
from urllib.parse import urlparse

GATEWAY_NAME_LABEL = "gateway.networking.k8s.io/gateway-name"
SCHEME_PROTOCOLS = {"http": "HTTP", "https": "HTTPS"}
DEFAULT_PORTS = {"http": 80, "https": 443}
LISTENER_CONDITIONS = ("ResolvedRefs", "Accepted", "Programmed")


def service_dns(hostname: str | None) -> tuple[str, str] | None:
    """Return (service, namespace) only for explicit Kubernetes Service DNS names."""
    match = re.fullmatch(r"([^.]+)\.([^.]+)\.svc(?:\.cluster\.local)?\.?", hostname or "")
    return match.groups() if match else None


def hostname_matches(pattern: str | None, hostname: str) -> bool:
    """Match a listener hostname against a concrete hostname.

    An unset hostname matches every hostname.  A leading ``*.`` matches one or
    more leading labels, but not the bare suffix.
    """
    if pattern is None:
        return True
    if pattern == hostname:
        return True
    if pattern.startswith("*."):
        suffix = pattern[1:]
        return hostname.endswith(suffix) and len(hostname) > len(suffix)
    return False


def listener_matches(listener: dict[str, Any], hostname: str, scheme: str, port: int) -> bool:
    if str(listener.get("protocol", "")).upper() != SCHEME_PROTOCOLS[scheme]:
        return False
    if listener.get("port") != port:
        return False
    return hostname_matches(listener.get("hostname"), hostname)


def backing_service_names(
    namespace: str, gateway_name: str, get_json: Callable[..., Any]
) -> list[str]:
    """Mirror KServe's backing-Service discovery, including its name fallback."""
    listing = get_json(
        "services",
        namespace=namespace,
        selector=f"{GATEWAY_NAME_LABEL}={gateway_name}",
    )
    names = sorted(item["metadata"]["name"] for item in (listing or {}).get("items") or [])
    if names:
        return names

    service = get_json("service", name=gateway_name, namespace=namespace, ignore_not_found=True)
    return [gateway_name] if service else []


def _tls(listener: dict[str, Any]) -> dict[str, Any]:
    return listener.get("tls") or {}


def _listener_conditions(gateway: dict[str, Any], listener: dict[str, Any]) -> dict[str, str]:
    for entry in (gateway.get("status") or {}).get("listeners") or []:
        if entry.get("name") == listener.get("name"):
            return {
                condition.get("type"): condition.get("status")
                for condition in entry.get("conditions") or []
            }
    return {}


def _listener_problems(gateway: dict[str, Any], listener: dict[str, Any]) -> list[str]:
    problems = []
    conditions = _listener_conditions(gateway, listener)
    for condition in LISTENER_CONDITIONS:
        value = conditions.get(condition)
        if value is not None and value != "True":
            problems.append(
                f"listener {listener.get('name')}: {condition}={value} (expected True)"
            )
    return problems


def describe_listeners(gateway: dict[str, Any] | None) -> str:
    if gateway is None:
        return "  (gateway not found)"
    listeners = (gateway.get("spec") or {}).get("listeners") or []
    if not listeners:
        return "  (no listeners declared)"
    lines = []
    for listener in listeners:
        conditions = _listener_conditions(gateway, listener)
        state = ", ".join(f"{key}={value}" for key, value in conditions.items()) or "no status"
        tls = "tls" if _tls(listener).get("certificateRefs") else "no tls"
        lines.append(
            "  - {name}: {protocol}/{port} host={host} {tls} ({state})".format(
                name=listener.get("name"),
                protocol=listener.get("protocol"),
                port=listener.get("port"),
                host=listener.get("hostname") or "*",
                tls=tls,
                state=state,
            )
        )
    return "\n".join(lines)


def _service_problems(
    matched: tuple[str, str],
    gateway_namespace: str,
    gateway_name: str,
    get_json: Callable[..., Any],
) -> list[str]:
    service, namespace = matched
    problems = []
    if namespace != gateway_namespace:
        problems.append(
            f"the published host names Service {service}.{namespace}, "
            f"but the Gateway and its backing Service live in {gateway_namespace}"
        )

    services = backing_service_names(gateway_namespace, gateway_name, get_json)
    if not services:
        problems.append(
            f"no Service carries {GATEWAY_NAME_LABEL}={gateway_name} in {gateway_namespace}"
        )
        return problems
    if len(services) > 1:
        problems.append(
            f"{len(services)} Services carry {GATEWAY_NAME_LABEL}={gateway_name}: "
            f"{', '.join(services)}; KServe publishes the internal host from the "
            f"alphabetically first one ({services[0]}), so the stale duplicate(s) must be removed"
        )
        return problems
    if services[0] != service:
        problems.append(
            f"the published host names Service {service}, "
            f"but KServe publishes from {services[0]}"
        )
    return problems


def _report(
    url: str,
    gateway_name: str,
    gateway_namespace: str,
    gateway: dict[str, Any] | None,
    problems: list[str],
) -> str:
    gateway_class = ((gateway or {}).get("spec") or {}).get("gatewayClassName")
    gateway_desc = f"{gateway_namespace}/{gateway_name}"
    if gateway_class:
        gateway_desc += f" (class {gateway_class})"
    lines = [
        "The recipe endpoint the platform publishes is not served by its Gateway.",
        "",
        f"Published endpoint: {url}",
        f"Gateway: {gateway_desc}",
        "",
        "Problems:",
        *(f"- {problem}" for problem in problems),
        "",
        "Gateway listeners (actual):",
        describe_listeners(gateway),
        "",
        "The Gateway is an administrator-owned platform prerequisite; the recipe does not "
        "modify it. Repair the Gateway (or its stale backing Service), or point the recipe "
        "at the inference Gateway the platform actually serves.",
    ]
    return "\n".join(lines)


def validate_published_endpoint(
    url: str, origin: dict[str, Any], *, get_json: Callable[..., Any]
) -> None:
    """Fail when the Gateway does not serve the endpoint the controller published."""
    parsed = urlparse(url)
    scheme = parsed.scheme
    if scheme not in SCHEME_PROTOCOLS:
        raise ValueError(f"Gateway-published endpoint uses unsupported scheme {scheme!r}")

    matched = service_dns(parsed.hostname)
    if matched is None:
        raise ValueError(
            "Gateway-published endpoint is not an internal Service address; "
            "refusing to validate or dial it"
        )

    hostname = parsed.hostname
    port = parsed.port or DEFAULT_PORTS[scheme]
    gateway_name = origin.get("name")
    gateway_namespace = origin.get("namespace")
    if not gateway_name or not gateway_namespace:
        raise ValueError("Gateway-published endpoint does not identify its Gateway")

    gateway = get_json(
        "gateway",
        name=gateway_name,
        namespace=gateway_namespace,
        ignore_not_found=True,
    )
    problems = []
    if gateway is None:
        problems.append(f"Gateway {gateway_namespace}/{gateway_name} does not exist")
    else:
        listeners = (gateway.get("spec") or {}).get("listeners") or []
        matched_listeners = [
            listener
            for listener in listeners
            if listener_matches(listener, hostname, scheme, port)
        ]
        if not matched_listeners:
            problems.append(
                f"no listener accepts {hostname} on port {port} ({SCHEME_PROTOCOLS[scheme]})"
            )
        for listener in matched_listeners:
            problems += _listener_problems(gateway, listener)
            if scheme == "https" and not _tls(listener).get("certificateRefs"):
                problems.append(
                    f"listener {listener.get('name')} terminates TLS without a certificateRefs entry"
                )

    problems += _service_problems(matched, gateway_namespace, gateway_name, get_json)
    if problems:
        raise ValueError(
            _report(url, gateway_name, gateway_namespace, gateway, problems)
        )
