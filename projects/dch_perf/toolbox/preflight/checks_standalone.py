"""Standalone checks — each function does one check, short and smart."""

from __future__ import annotations

import json
import logging
import pathlib

from forge.projects.dch_perf.toolbox.preflight.common import run_oc

logger = logging.getLogger(__name__)


def check_whoami(art: pathlib.Path, failures: list[str]) -> None:
    proc = run_oc("whoami")
    (art / "artifacts" / "preflight_whoami.txt").write_text(
        proc.stdout or proc.stderr, encoding="utf-8"
    )
    if proc.returncode != 0:
        failures.append(f"oc whoami failed: {proc.stderr.strip()[:300]}")
    else:
        logger.info("preflight: authenticated as %s", proc.stdout.strip())


def check_nodes(art: pathlib.Path, failures: list[str], warnings: list[str]) -> None:
    proc = run_oc("get", "nodes", "-o", "json")
    (art / "artifacts" / "preflight_nodes.json").write_text(
        proc.stdout or proc.stderr, encoding="utf-8"
    )
    if proc.returncode != 0:
        failures.append(f"oc get nodes failed: {proc.stderr.strip()[:300]}")
        return
    try:
        nodes = json.loads(proc.stdout).get("items", [])
        ready = sum(
            1
            for n in nodes
            for c in n.get("status", {}).get("conditions", [])
            if c.get("type") == "Ready" and c.get("status") == "True"
        )
        logger.info("preflight: %d/%d nodes Ready", ready, len(nodes))
        if ready == 0 and nodes:
            failures.append("no Ready nodes found")
        elif not nodes:
            warnings.append("no nodes returned (kind/local may hide this)")
    except Exception as exc:
        warnings.append(f"could not parse nodes JSON: {exc}")


def check_crd(art: pathlib.Path, failures: list[str]) -> None:
    proc = run_oc("get", "crd", "dataconnectservices.dataconnecthub.opendatahub.io", "-o", "name")
    (art / "artifacts" / "preflight_crd_dch.txt").write_text(
        proc.stdout or proc.stderr, encoding="utf-8"
    )
    if proc.returncode != 0:
        failures.append("DataConnectService CRD not found")
    else:
        logger.info("preflight: DataConnectService CRD present")


def check_gateway(art: pathlib.Path, warnings: list[str]) -> None:
    crds = [
        "gateways.gateway.networking.k8s.io",
        "httproutes.gateway.networking.k8s.io",
        "gatewayclasses.gateway.networking.k8s.io",
    ]
    found = [c for c in crds if run_oc("get", "crd", c, "-o", "name").returncode == 0]
    (art / "artifacts" / "preflight_crd_gateway.txt").write_text(
        "\n".join(found) + "\n" if found else "none found\n", encoding="utf-8"
    )
    if found:
        logger.info("preflight: Gateway API CRDs present: %s", ", ".join(found))
    else:
        warnings.append("Gateway API CRDs not present (expected if Gateway not installed)")


def check_flight(art: pathlib.Path, namespace: str, failures: list[str]) -> None:
    proc = run_oc(
        "-n",
        namespace,
        "get",
        "deploy",
        "-l",
        "app.kubernetes.io/name=flight-service",
        "-o",
        "json",
    )
    if proc.returncode != 0:
        alt = run_oc("-n", namespace, "get", "deploy", "dch-flight-service", "-o", "json")
        proc = alt if alt.returncode == 0 else proc
    (art / "artifacts" / "preflight_flight_deploy.json").write_text(
        proc.stdout or proc.stderr, encoding="utf-8"
    )
    if proc.returncode != 0:
        failures.append(f"flight-service deployment not found in namespace {namespace}")
    else:
        logger.info("preflight: flight-service deployment found")


def check_serviceaccount(namespace: str, failures: list[str], warnings: list[str]) -> None:
    try:
        from forge.projects.dch_perf.library.token import service_account_exists

        sa = "dch-perf-user"
        if service_account_exists(namespace=namespace, service_account=sa):
            logger.info("preflight: ServiceAccount %s present", sa)
        else:
            failures.append(f"ServiceAccount {sa} not found in namespace {namespace}")
    except Exception as exc:
        warnings.append(f"could not check ServiceAccount: {exc}")


def check_olm(art: pathlib.Path, failures: list[str], warnings: list[str]) -> None:
    proc = run_oc("get", "csv", "-A", "-o", "json")
    if proc.returncode != 0:
        proc = run_oc("get", "subscriptions.operators.coreos.com", "-A", "-o", "json")
    (art / "artifacts" / "preflight_subscriptions.json").write_text(
        proc.stdout or proc.stderr, encoding="utf-8"
    )
    if proc.returncode != 0:
        warnings.append("could not list OLM resources (OLM may not be installed)")
        return
    try:
        items = json.loads(proc.stdout).get("items", [])
        pending: list[str] = []
        for s in items:
            phase = (s.get("status") or {}).get("phase", "")
            if phase and phase not in ("Succeeded", ""):
                if phase in ("Failed", "Pending"):
                    pending.append(
                        f"{s['metadata']['namespace']}/{s['metadata']['name']} ({phase})"
                    )
                continue
            state = (s.get("status") or {}).get("state", "")
            if state in ("UpgradePending", "UpgradeFailed"):
                pending.append(f"{s['metadata']['namespace']}/{s['metadata']['name']} ({state})")
            for c in (s.get("status") or {}).get("conditions", []):
                if c.get("type") == "CatalogSourcesUnhealthy" and c.get("status") == "True":
                    pending.append(
                        f"{s['metadata']['namespace']}/{s['metadata']['name']} (CatalogSourcesUnhealthy)"
                    )
        if pending:
            failures.append(f"pending OLM resources: {', '.join(pending)}")
        else:
            logger.info("preflight: no pending OLM CSVs/subscriptions")
    except Exception as exc:
        warnings.append(f"could not parse OLM JSON: {exc}")


def write_summary(art: pathlib.Path, failures: list[str], warnings: list[str]) -> str:
    lines = ["Preflight summary:"]
    if failures:
        lines.append(f"  FAILURES ({len(failures)}):")
        lines += [f"    - {f}" for f in failures]
    if warnings:
        lines.append(f"  WARNINGS ({len(warnings)}):")
        lines += [f"    - {w}" for w in warnings]
    if not failures and not warnings:
        lines.append("  All checks passed")
    summary = "\n".join(lines)
    (art / "artifacts" / "preflight_summary.txt").write_text(summary, encoding="utf-8")
    logger.info(summary)
    return summary
