#!/usr/bin/env python3

from __future__ import annotations

import json
import logging
import socket

from projects.core.dsl import entrypoint, execute_tasks, retry, task
from projects.core.dsl.utils.k8s import oc

logger = logging.getLogger("DSL")


@entrypoint
def run(
    *,
    gateway_name: str,
    ingress_namespace: str = "openshift-ingress",
):
    """Wait for the gateway's public hostname to resolve to the gateway LoadBalancer.

    A Gateway-API gateway (GatewayClass openshift-default) is NOT served by the
    HAProxy router: the ingress-operator gives it a dedicated LoadBalancer
    service (<gateway>-<gatewayClass>) and publishes a DNSRecord mapping the
    gateway hostname (e.g. maas.apps.<cluster-domain>) to that LoadBalancer.
    Until the record is published, the hostname falls through to the wildcard
    *.apps record -- which points at the default router, whose HAProxy has no
    vhost for it -- so every request returns the router's "Application is not
    available" 503 page. The gateway data plane never sees the traffic.

    The DNSRecord publish is not awaited by anything else: it goes through the
    ingress-operator talking to the DNS provider, and fails (ProviderError)
    whenever the operator's in-cluster DNS path is broken. The operator retries
    every ~40s, so the record typically appears a few minutes after the gateway
    is (re)created -- which is why a smoke request right after the prepare step
    can 503 while the same test retried later succeeds.

    Fails loudly after the timeout so a benchmark never silently runs against
    the wildcard fallback.

    Args:
        gateway_name: Name of the MaaS Gateway resource (e.g. maas-default-gateway).
        ingress_namespace: Namespace where the gateway and its DNSRecord live.
    """
    return execute_tasks(locals())


@task
def resolve_gateway_hostname(args, ctx):
    """Resolve the gateway's public hostname and the name of its service.

    Fatal on a missing gateway: that is a setup error, not a transient state.
    """
    ctx.hostname = None
    ctx.service_name = None

    result = oc(
        "get",
        "gateway",
        args.gateway_name,
        "-n",
        args.ingress_namespace,
        "-o",
        "jsonpath={.spec.gatewayClassName} {.spec.listeners[0].hostname}",
    )
    parts = result.stdout.strip().split()
    if len(parts) != 2 or not all(parts):
        raise RuntimeError(
            f"Failed to resolve gatewayClassName/hostname for Gateway/{args.gateway_name} "
            f"in {args.ingress_namespace}: got {result.stdout.strip()!r}"
        )
    gateway_class, hostname = parts

    ctx.hostname = hostname
    ctx.service_name = f"{args.gateway_name}-{gateway_class}"
    return f"Gateway {args.gateway_name} serves {hostname} via {ctx.service_name}"


@retry(attempts=30, delay=10, backoff=1.0)  # 30 attempts * 10 seconds = 5 minutes
@task
def wait_dns_published(args, ctx):
    """Wait until the gateway hostname resolves to the gateway LoadBalancer.

    Two gates, both required:
    - the operator's DNSRecord reports Published=True for every zone (the
      authoritative provider state, with the provider error surfaced while
      it is not), and
    - the hostname actually resolves to the LoadBalancer's IPs, not to the
      *.apps wildcard (covers the resolver-side TTL after the publish).
    """

    service_lb = oc(
        "get",
        "service",
        ctx.service_name,
        "-n",
        args.ingress_namespace,
        "-o",
        "jsonpath={.status.loadBalancer.ingress[0].hostname}",
        check=False,
    )
    lb_hostname = service_lb.stdout.strip()
    if not lb_hostname:
        return False, f"Service {ctx.service_name} has no LoadBalancer hostname yet"

    result = oc(
        "get",
        "dnsrecord",
        "-n",
        args.ingress_namespace,
        "-l",
        f"gateway.networking.k8s.io/gateway-name={args.gateway_name}",
        "-o",
        "json",
        check=False,
        log_stdout=False,  # parsed for zone conditions only: the message is reported below
    )
    if result.returncode != 0:
        return False, "No DNSRecord API available yet"
    records = json.loads(result.stdout).get("items", []) if result.stdout.strip() else []
    if not records:
        return False, "The operator has not created a DNSRecord for the gateway yet"

    failures = []
    for record in records:
        zones = record.get("status", {}).get("zones", [])
        published = any(
            condition.get("type") == "Published" and condition.get("status") == "True"
            for zone in zones
            for condition in zone.get("conditions", [])
        )
        if not published:
            reason, message = next(
                (
                    (condition.get("reason"), condition.get("message"))
                    for zone in zones
                    for condition in zone.get("conditions", [])
                    if condition.get("type") == "Published"
                ),
                ("Unknown", "no Published condition reported"),
            )
            failures.append(f"{record['metadata']['name']}: {reason}: {message}")

    if failures:
        return False, f"DNSRecord not published: {'; '.join(failures)}"

    endpoint_ips = _resolve(ctx.hostname)
    if not endpoint_ips:
        return False, f"{ctx.hostname} does not resolve yet"
    lb_ips = _resolve(lb_hostname)
    if endpoint_ips.isdisjoint(lb_ips):
        return False, (
            f"{ctx.hostname} still resolves to {sorted(endpoint_ips)}, not to the gateway "
            f"LoadBalancer {lb_hostname} {sorted(lb_ips)} (stale wildcard answer: resolver cache)"
        )

    return f"{ctx.hostname} resolves to the gateway LoadBalancer {lb_hostname}"


def _resolve(hostname: str) -> set[str]:
    """Resolve a hostname to its IPv4 addresses (empty set on any failure)."""
    try:
        return {info[4][0] for info in socket.getaddrinfo(hostname, None, family=socket.AF_INET)}
    except socket.gaierror:
        return set()
