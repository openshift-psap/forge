"""Select one context for the entire phase, including shared Forge toolboxes."""

import json
import os
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from projects.core.dsl.utils.k8s import oc


@contextmanager
def selected_cluster(target):
    original = os.environ.copy()
    overrides = [os.getenv("DCH_TARGET_" + key) for key in ("KUBECONFIG", "CONTEXT", "API_SERVER")]
    kube, context, expected = (
        overrides
        if any(overrides)
        else (target["kubeconfig"], target["context"], target["expected_api_server"])
    )
    if any((kube, context, expected)) and not all((kube, context, expected)):
        raise ValueError("Supply kubeconfig, context and expected API server together")
    kube = kube or original.get("KUBECONFIG")
    if not kube or not Path(kube).is_absolute() or not Path(kube).is_file():
        raise ValueError("A single absolute kubeconfig file is required")

    with TemporaryDirectory() as directory:
        # Override only current-context. Credentials stay in the original file.
        if context:
            overlay = Path(directory) / "context"
            overlay.write_text(
                json.dumps({"apiVersion": "v1", "kind": "Config", "current-context": context})
            )
            kube = os.pathsep.join((str(overlay), kube))
        # The DSL records the full environment in _meta/env.txt. Only expose
        # the paths and job identifiers needed by oc, git and Forge tasks.
        keep = {
            "PATH",
            "HOME",
            "LANG",
            "TMPDIR",
            "SSL_CERT_FILE",
            "REQUESTS_CA_BUNDLE",
            "FORGE_HOME",
            "ARTIFACT_DIR",
            "FJOB_NAME",
            "DCH_RUN_ID",
            "FOURNOS_CI",
        }
        try:
            for key in original.keys() - keep:
                del os.environ[key]
            os.environ["KUBECONFIG"] = kube
            server = oc(
                "config",
                "view",
                "--minify",
                "-o",
                "jsonpath={.clusters[0].cluster.server}",
                log_stdout=False,
            ).stdout.strip()
            if not server.startswith("https://") or (expected and server != expected):
                raise ValueError("Unexpected cluster API server")
            oc("whoami", timeout_seconds=20)
            yield
        finally:
            os.environ.clear()
            os.environ.update(original)
