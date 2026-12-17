"""Read-only post-mortem capture for standalone Praxis and its simulator."""

import json
import logging
import re
from subprocess import TimeoutExpired

from projects.ag_praxis.toolbox.multiturn_stack.settings import OWNER
from projects.core.dsl.utils import write_text, write_yaml
from projects.core.dsl.utils.k8s import matches_declared_fields, oc

from .pod_readiness import _controller_uid

logger = logging.getLogger("DSL")

# Keep image digests, but drop credential-bearing lines, including signed registry URLs.
_SENSITIVE = re.compile(
    r"authorization|bearer\s|sk-oai-|password|token\b|api[_-]?key|cookie|secret|"
    r"postgres(?:ql)?://|https?://\S*[?@]|(?<!sha256:)\b[a-f0-9]{64}\b",
    re.IGNORECASE,
)


def _filtered(text):
    if "-----BEGIN" in text or "-----END" in text:
        return "[omitted: possible certificate or key]"
    return "\n".join(
        "[redacted]" if _SENSITIVE.search(line) else line for line in text.splitlines()
    )


def _snapshot(value):
    # Annotations may contain a complete last-applied manifest. Omit user-supplied literals.
    if isinstance(value, dict):
        return {
            k: _snapshot(v)
            for k, v in value.items()
            if k not in {"annotations", "managedFields", "env", "command", "args"}
        }
    if isinstance(value, list):
        return [_snapshot(v) for v in value]
    if isinstance(value, str):
        return _filtered(value)
    return value


def capture_workload(args, name, container):
    """Capture only the named Forge resources and their controller-owned children."""
    directory = args.artifact_dir / "artifacts" / name
    try:
        _capture(directory, args.namespace, name, container)
    except OSError as exc:
        logger.warning("Cannot write diagnostics for %s: %s", name, type(exc).__name__)


def _capture(directory, namespace, name, container):
    def read(*command):
        # Filter in memory before writing anything. Never echo unfiltered output to task.log.
        try:
            result = oc(
                *command,
                "-n",
                namespace,
                check=False,
                timeout_seconds=10,
                log_stdout=False,
                log_stderr=False,
            )
        except (TimeoutExpired, OSError, UnicodeDecodeError) as exc:
            logger.warning("Cannot capture %s %s: %s", name, command, type(exc).__name__)
            return None
        if result.returncode:
            logger.warning("Cannot capture %s %s: exit %s", name, command, result.returncode)
            return None
        return result.stdout

    def get(*resource):
        raw = read("get", *resource, "-o", "json")
        if raw is None:
            return {}
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            logger.warning("Invalid JSON capturing %s %s", name, resource)
        return {}

    def save(kind, obj):
        resource = obj["metadata"]["name"]
        stem = f"{kind}-{resource}"
        write_yaml(directory / f"{stem}.yaml", _snapshot(obj))
        description = read("describe", kind, resource)
        if description:
            # Suppress multiline sections that can contain literal configuration.
            description = re.sub(
                r"(?m)^([ \t]*)(Annotations|Environment|Command|Args):.*(?:\n\1[ \t]+.*)*",
                r"\1\2: [omitted]",
                description,
            )
            write_text(directory / f"{stem}.txt", _filtered(description))

    def owned(kind):
        obj = get(kind, name)
        meta = obj.get("metadata", {})
        if (
            meta.get("name") == name
            and meta.get("uid")
            and matches_declared_fields(OWNER, meta.get("labels", {}))
        ):
            save(kind, obj)
            return meta["uid"]
        return None

    owned("service")
    deployment_uid = owned("deployment")
    if not deployment_uid:
        return

    selector = f"app={name}"
    revisions = set()
    for rs in get("replicasets", "-l", selector).get("items", []):
        if _controller_uid(rs, "Deployment") == deployment_uid:
            save("replicaset", rs)
            revisions.add(rs["metadata"]["uid"])

    for pod in get("pods", "-l", selector).get("items", []):
        if _controller_uid(pod, "ReplicaSet") not in revisions:
            continue
        save("pod", pod)
        pod_name = pod["metadata"]["name"]
        statuses = pod.get("status", {}).get("containerStatuses", [])
        streams = {"": ()}
        if any(c["name"] == container and c.get("restartCount", 0) for c in statuses):
            streams["-previous"] = ("--previous",)
        for suffix, flags in streams.items():
            logs = read("logs", pod_name, "-c", container, "--tail=200", *flags)
            if logs:
                write_text(directory / f"{pod_name}{suffix}.log", _filtered(logs))
