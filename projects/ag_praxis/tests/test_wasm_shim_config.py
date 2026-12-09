"""Tests for the kuadrant wasm shim configuration extraction.

The shim config is embedded as a compact JSON string in the EnvoyFilter CR and
the gateway's live listener config. rhcl-operator 1.5+ wraps it in a
gzip+base64 envelope; earlier versions emit the plain JSON.
"""

from __future__ import annotations

import base64
import gzip
import json

SHIM_CONFIG = {
    "services": {
        "auth-service": {
            "endpoint": "kuadrant-auth-service",
            "type": "dynamic",
            "failureMode": "deny",
            "timeout": "10s",
        }
    },
    "actionSets": [],
}


def _listener_document(configuration_value: str) -> dict:
    """A config_dump-shaped document embedding a shim configuration string."""
    return {
        "configs": [
            {
                "dynamic_listeners": [
                    {
                        "active_state": {
                            "listener": {
                                "filter_chains": [
                                    {
                                        "filters": [
                                            {
                                                "typed_config": {
                                                    "http_filters": [
                                                        {
                                                            "typed_config": {
                                                                "value": {
                                                                    "config": {
                                                                        "configuration": {
                                                                            "value": configuration_value,
                                                                        }
                                                                    }
                                                                }
                                                            }
                                                        }
                                                    ]
                                                }
                                            }
                                        ]
                                    }
                                ]
                            }
                        }
                    }
                ]
            }
        ]
    }


def _plain_config() -> str:
    # The operator serializes actionSets first -- the walker's prefix check
    # (WASM_SHIM_CONFIG_PREFIX) relies on that key order.
    ordered = {"actionSets": SHIM_CONFIG["actionSets"], "services": SHIM_CONFIG["services"]}
    return json.dumps(ordered, separators=(",", ":"))


def _wrapped_config() -> str:
    return json.dumps(
        {
            "data": base64.b64encode(gzip.compress(_plain_config().encode())).decode(),
            "encoding": "gzip+base64",
            "maxDecompressedBytes": 33554432,
        },
        separators=(",", ":"),
    )


def test_extracts_services_from_plain_config():
    """Pre-rhcl-operator-1.5: the shim config is plain JSON in the listener."""
    from projects.ag_praxis.toolbox.capture_maas_praxis.main import (
        extract_wasm_shim_services,
    )

    services = extract_wasm_shim_services(_listener_document(_plain_config()))

    assert services == SHIM_CONFIG["services"]


def test_extracts_services_from_gzip_wrapper():
    """rhcl-operator 1.5+: the shim config is gzip+base64 wrapped."""
    from projects.ag_praxis.toolbox.capture_maas_praxis.main import (
        extract_wasm_shim_services,
    )

    services = extract_wasm_shim_services(_listener_document(_wrapped_config()))

    assert services == SHIM_CONFIG["services"]
    assert services["auth-service"]["timeout"] == "10s"


def test_no_shim_config():
    """No shim configuration in the document -> None."""
    from projects.ag_praxis.toolbox.capture_maas_praxis.main import (
        extract_wasm_shim_services,
    )

    assert extract_wasm_shim_services({"configs": [{"dynamic_listeners": []}]}) is None
    assert extract_wasm_shim_services({}) is None


def test_corrupt_wrapper_is_ignored():
    """A wrapper that fails to decode is skipped, not fatal."""
    from projects.ag_praxis.toolbox.capture_maas_praxis.main import (
        extract_wasm_shim_services,
    )

    corrupt = json.dumps({"data": "bm90LWd6aXA=", "encoding": "gzip+base64"}, separators=(",", ":"))
    document = _listener_document(corrupt)

    assert extract_wasm_shim_services(document) is None


def test_unrelated_data_string_does_not_mask_the_shim_config():
    """A {"data":...} string that is not a shim envelope must not stop the walk."""
    from projects.ag_praxis.toolbox.capture_maas_praxis.main import (
        extract_wasm_shim_services,
    )

    document = _listener_document(_wrapped_config())
    document["configs"].insert(0, {"unrelated": '{"data":"something-else","encoding":"utf-8"}'})

    services = extract_wasm_shim_services(document)

    assert services == SHIM_CONFIG["services"]
