"""OTEL passthrough — inject into pod spec."""

from __future__ import annotations

import logging
import os

logger = logging.getLogger(__name__)

OTEL_KEYS = (
    "TRACEPARENT",
    "OTEL_EXPORTER_OTLP_ENDPOINT",
    "OTEL_TRACES_EXPORTER",
    "OTEL_SERVICE_NAME",
    "OTEL_TRACES_SAMPLER",
    "OTEL_EXPORTER_OTLP_HEADERS",
    "OTEL_TRACES_SAMPLER_ARG",
)


def collect() -> dict[str, str]:
    env = {k: v for k in OTEL_KEYS if (v := os.environ.get(k))}
    for k in env:
        logger.info("OTEL passthrough: %s set", k)
    return env


def patch_cluster(env: dict[str, str]) -> None:
    if not env:
        return
    for k, v in env.items():
        os.environ[k] = v
    try:
        import dch_perf.cluster as cm

        orig = cm.run_pod_manifest

        def _wrap(*a, **kw):
            m = orig(*a, **kw)
            try:
                lst = m["spec"]["containers"][0].setdefault("env", [])
                have = {e.get("name") for e in lst}
                for ek, ev in env.items():
                    if ek not in have:
                        lst.append({"name": ek, "value": ev})
            except Exception as exc:
                logger.debug("OTEL inject failed: %s", exc)
            return m

        cm.run_pod_manifest = _wrap  # type: ignore
    except Exception as exc:
        logger.debug("OTEL patch skipped: %s", exc)
