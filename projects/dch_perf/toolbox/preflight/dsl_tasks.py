"""DSL tasks — each does one check, thin wrapper around oc."""

from __future__ import annotations

import json
import logging

from forge.projects.dch_perf.toolbox.preflight.common import (
    HAS_DSL,
    entrypoint,
    execute_tasks,
    shell,
    task,
)

logger = logging.getLogger(__name__)

if HAS_DSL:

    @entrypoint
    def run(*, namespace: str = "opendatahub", strict: bool = True):  # type: ignore
        return execute_tasks(locals())

    @task
    def setup_directories(args, ctx):  # type: ignore
        art = args.artifact_dir / "artifacts"
        art.mkdir(parents=True, exist_ok=True)
        ctx.artifact_base = art
        ctx.failures = []
        ctx.warnings = []
        return "preflight artifacts directory ready"

    @task
    def check_whoami(args, ctx):  # type: ignore
        shell.run(["oc", "whoami"], stdout_dest=ctx.artifact_base / "preflight_whoami.txt")
        return "authenticated"

    @task
    def check_nodes(args, ctx):  # type: ignore
        shell.run(
            ["oc", "get", "nodes", "-o", "wide"],
            stdout_dest=ctx.artifact_base / "preflight_nodes.txt",
        )
        shell.run(
            ["oc", "get", "nodes", "-o", "json"],
            stdout_dest=ctx.artifact_base / "preflight_nodes.json",
        )
        try:
            data = json.loads(
                (ctx.artifact_base / "preflight_nodes.json").read_text(encoding="utf-8")
            )
            items = data.get("items", [])
            ready = sum(
                1
                for n in items
                for c in n.get("status", {}).get("conditions", [])
                if c.get("type") == "Ready" and c.get("status") == "True"
            )
            if ready == 0 and items:
                raise RuntimeError("no Ready nodes found")
        except RuntimeError:
            raise
        except Exception as exc:
            ctx.warnings.append(f"could not parse nodes JSON: {exc}")
        return "nodes checked"

    @task
    def check_dcs_crd(args, ctx):  # type: ignore
        try:
            shell.run(
                [
                    "oc",
                    "get",
                    "crd",
                    "dataconnectservices.dataconnecthub.opendatahub.io",
                    "-o",
                    "name",
                ],
                stdout_dest=ctx.artifact_base / "preflight_crd_dch.txt",
            )
        except Exception as exc:
            ctx.failures.append(f"DataConnectService CRD missing: {exc}")
            if args.strict:
                raise RuntimeError(f"DataConnectService CRD not found: {exc}") from exc
            shell.run(
                [
                    "oc",
                    "get",
                    "crd",
                    "dataconnectservices.dataconnecthub.opendatahub.io",
                    "-o",
                    "name",
                ],
                stdout_dest=ctx.artifact_base / "preflight_crd_dch.txt",
                check=False,
            )
        return "DataConnectService CRD present"

    @task
    def check_gateway_crds(args, ctx):  # type: ignore
        crds = ["gateways.gateway.networking.k8s.io", "httproutes.gateway.networking.k8s.io"]
        found: list[str] = []
        for crd in crds:
            try:
                shell.run(
                    ["oc", "get", "crd", crd, "-o", "name"],
                    stdout_dest=str(ctx.artifact_base / f"preflight_crd_{crd.split('.')[0]}.txt"),
                )
                found.append(crd)
            except Exception:
                pass
        (ctx.artifact_base / "preflight_crd_gateway.txt").write_text(
            "\n".join(found) + "\n" if found else "none found\n", encoding="utf-8"
        )
        if not found:
            ctx.warnings.append("Gateway API CRDs not present")
        return f"Gateway CRDs: {', '.join(found) if found else 'none (informational)'}"

    @task
    def check_flight_deployment(args, ctx):  # type: ignore
        ns = args.namespace
        try:
            shell.run(
                [
                    "oc",
                    "-n",
                    ns,
                    "get",
                    "deploy",
                    "-l",
                    "app.kubernetes.io/name=flight-service",
                    "-o",
                    "yaml",
                ],
                stdout_dest=ctx.artifact_base / "preflight_flight_deploy.yaml",
            )
        except Exception:
            try:
                shell.run(
                    ["oc", "-n", ns, "get", "deploy", "dch-flight-service", "-o", "yaml"],
                    stdout_dest=ctx.artifact_base / "preflight_flight_deploy.yaml",
                )
            except Exception as exc:
                ctx.failures.append(f"flight-service deployment not found in {ns}: {exc}")
                if args.strict:
                    raise RuntimeError(f"flight-service deployment missing in {ns}") from exc
                (ctx.artifact_base / "preflight_flight_deploy.yaml").write_text(
                    f"# not found: {exc}\n", encoding="utf-8"
                )
        return "flight-service deployment checked"

    @task
    def check_olm_subscriptions(args, ctx):  # type: ignore
        try:
            try:
                shell.run(
                    ["oc", "get", "csv", "-A", "-o", "json"],
                    stdout_dest=ctx.artifact_base / "preflight_subscriptions.json",
                )
                data = json.loads(
                    (ctx.artifact_base / "preflight_subscriptions.json").read_text(encoding="utf-8")
                )
            except Exception:
                shell.run(
                    ["oc", "get", "subscriptions.operators.coreos.com", "-A", "-o", "json"],
                    stdout_dest=ctx.artifact_base / "preflight_subscriptions.json",
                )
                data = json.loads(
                    (ctx.artifact_base / "preflight_subscriptions.json").read_text(encoding="utf-8")
                )
            pending: list[str] = []
            for s in data.get("items", []):
                phase = (s.get("status") or {}).get("phase", "")
                if phase and phase not in ("Succeeded", ""):
                    if phase in ("Failed", "Pending"):
                        pending.append(
                            f"{s['metadata']['namespace']}/{s['metadata']['name']} ({phase})"
                        )
                    continue
                state = (s.get("status") or {}).get("state", "")
                if state in ("UpgradePending", "UpgradeFailed"):
                    pending.append(
                        f"{s['metadata']['namespace']}/{s['metadata']['name']} ({state})"
                    )
                for c in (s.get("status") or {}).get("conditions", []):
                    if c.get("type") == "CatalogSourcesUnhealthy" and c.get("status") == "True":
                        pending.append(
                            f"{s['metadata']['namespace']}/{s['metadata']['name']} (CatalogSourcesUnhealthy)"
                        )
            if pending:
                msg = f"pending OLM resources: {', '.join(pending)}"
                ctx.failures.append(msg)
                if args.strict:
                    raise RuntimeError(msg)
        except RuntimeError:
            raise
        except Exception as exc:
            ctx.warnings.append(f"could not list OLM resources: {exc}")
            shell.run(
                ["oc", "get", "csv", "-A", "-o", "json"],
                stdout_dest=ctx.artifact_base / "preflight_subscriptions.json",
                check=False,
            )
        return "OLM CSVs checked"

    @task
    def summarize(args, ctx):  # type: ignore
        lines = ["Preflight summary:"]
        if ctx.failures:
            lines.append(f"  FAILURES ({len(ctx.failures)}):")
            lines += [f"    - {f}" for f in ctx.failures]
        if ctx.warnings:
            lines.append(f"  WARNINGS ({len(ctx.warnings)}):")
            lines += [f"    - {w}" for w in ctx.warnings]
        if not ctx.failures and not ctx.warnings:
            lines.append("  All checks passed")
        summary = "\n".join(lines)
        (ctx.artifact_base / "preflight_summary.txt").write_text(summary, encoding="utf-8")
        logger.info(summary)
        if ctx.failures and args.strict:
            raise RuntimeError(f"preflight failed: {ctx.failures[0]}")
        return summary
