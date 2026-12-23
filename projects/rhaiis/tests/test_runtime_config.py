from __future__ import annotations

from pathlib import Path

import yaml

from projects.rhaiis.orchestration import runtime_config


class _FakeProject:
    def __init__(self, values: dict) -> None:
        self._values = values

    def get_config(self, key: str, *args, **kwargs):
        value = self._values
        for part in key.split("."):
            value = value[part]
        return value


def _install_config(monkeypatch, *, benchmark: dict, model: dict) -> None:
    monkeypatch.setattr(
        runtime_config.config,
        "project",
        _FakeProject({"benchmarks": {"guidellm": benchmark}, "models": {"test-model": model}}),
    )


def test_get_benchmark_config_uses_model_default_when_unset(monkeypatch) -> None:
    _install_config(
        monkeypatch,
        benchmark={
            "timeout": 14400,
            "args": {"backend_type": "openai_http", "request_type": None},
        },
        model={
            "hf_model_id": "openai/gpt-oss-120b",
            "benchmarks": {"guidellm": {"args": {"request_type": "/v1/completions"}}},
        },
    )

    benchmark_cfg = runtime_config.get_benchmark_config("test-model")

    assert benchmark_cfg["args"]["request_type"] == "/v1/completions"
    assert benchmark_cfg["args"]["backend_type"] == "openai_http"
    assert benchmark_cfg["timeout"] == 14400


def test_get_benchmark_config_preserves_explicit_request_type_override(monkeypatch) -> None:
    _install_config(
        monkeypatch,
        benchmark={
            "args": {"backend_type": "openai_http", "request_type": "/v1/chat/completions"},
        },
        model={
            "hf_model_id": "openai/gpt-oss-120b",
            "benchmarks": {"guidellm": {"args": {"request_type": "/v1/completions"}}},
        },
    )

    benchmark_cfg = runtime_config.get_benchmark_config("test-model")

    assert benchmark_cfg["args"]["request_type"] == "/v1/chat/completions"


def test_get_benchmark_config_fills_missing_keys_without_overwriting(monkeypatch) -> None:
    _install_config(
        monkeypatch,
        benchmark={
            "timeout": 14400,
            "args": {"backend_type": "openai_http", "request_type": None},
        },
        model={
            "hf_model_id": "openai/gpt-oss-120b",
            "benchmarks": {
                "guidellm": {
                    "timeout": 60,
                    "args": {"request_type": "/v1/completions", "rate_type": "concurrent"},
                }
            },
        },
    )

    benchmark_cfg = runtime_config.get_benchmark_config("test-model")

    assert benchmark_cfg["timeout"] == 14400
    assert benchmark_cfg["args"]["request_type"] == "/v1/completions"
    assert benchmark_cfg["args"]["rate_type"] == "concurrent"
    assert benchmark_cfg["args"]["backend_type"] == "openai_http"


def test_get_benchmark_config_leaves_global_value_without_model_override(monkeypatch) -> None:
    _install_config(
        monkeypatch,
        benchmark={"args": {"backend_type": "openai_http", "request_type": None}},
        model={"hf_model_id": "openai/gpt-oss-120b"},
    )

    assert runtime_config.get_benchmark_config("test-model")["args"]["request_type"] is None
    assert runtime_config.get_benchmark_config()["args"]["request_type"] is None


def test_text_completion_models_define_request_type() -> None:
    models_path = Path(__file__).resolve().parents[1] / "orchestration" / "config.d" / "models.yaml"
    models = yaml.safe_load(models_path.read_text())

    for model_key in ("gpt-oss-120b", "gpt-oss-20b", "google-translategemma-12b"):
        request_type = models[model_key]["benchmarks"]["guidellm"]["args"]["request_type"]
        assert request_type == "/v1/completions"


def test_merge_engine_args_null_defaults_do_not_clobber_model_args() -> None:
    """Null placeholders in the engine defaults must not erase model-level args."""
    overrides = {
        "gpu-memory-utilization": 0.92,
        "no-enable-prefix-caching": True,
        "kv-transfer-config": None,
        "kv-cache-metrics": None,
    }
    model = {
        "hf_model_id": "org/model",
        "vllm_args": {
            "tensor-parallel-size": 2,
            "kv-transfer-config": '{"kv_connector":"OffloadingConnector"}',
            "kv-cache-metrics": True,
        },
    }

    merged = runtime_config.merge_engine_args(overrides, model, {}, engine="vllm")

    assert merged["kv-transfer-config"] == '{"kv_connector":"OffloadingConnector"}'
    assert merged["kv-cache-metrics"] is True


def test_merge_engine_args_default_run_keeps_prefix_caching_disabled() -> None:
    """Default config must still render --no-enable-prefix-caching (pre-PR behavior)."""
    overrides = {
        "gpu-memory-utilization": 0.92,
        "no-enable-prefix-caching": True,
        "enable-prefix-caching": None,
    }
    model = {"hf_model_id": "org/model", "vllm_args": {"tensor-parallel-size": 1}}

    merged = runtime_config.merge_engine_args(overrides, model, {}, engine="vllm")

    assert merged["no-enable-prefix-caching"] is True
    assert "enable-prefix-caching" not in merged


def test_merge_engine_args_preset_run_enables_prefix_caching() -> None:
    """The prefix-cache-on path must keep last-flag-wins over the null placeholder."""
    overrides = {
        "gpu-memory-utilization": 0.92,
        "no-enable-prefix-caching": True,
        "enable-prefix-caching": True,
    }
    model = {"hf_model_id": "org/model", "vllm_args": {"tensor-parallel-size": 1}}

    merged = runtime_config.merge_engine_args(overrides, model, {}, engine="vllm")

    assert merged["enable-prefix-caching"] is True
    assert "no-enable-prefix-caching" not in merged


def test_resolve_boolean_flag_conflicts_ignores_null_placeholder() -> None:
    """A None positive key is an unset placeholder, not a conflict.

    The null key stays in the dict (inert — the renderer skips None values)
    but must not drop the paired explicit flag.
    """
    resolved = runtime_config._resolve_boolean_flag_conflicts(
        {"no-enable-prefix-caching": True, "enable-prefix-caching": None}
    )

    assert resolved["no-enable-prefix-caching"] is True
    assert resolved["enable-prefix-caching"] is None


def test_merge_engine_args_null_model_values_are_dropped() -> None:
    """Null values in any layer never reach the renderer as --flag=None."""
    overrides = {"gpu-memory-utilization": 0.92}
    model = {
        "hf_model_id": "org/model",
        "vllm_args": {"tensor-parallel-size": 1, "max-model-len": None},
    }

    merged = runtime_config.merge_engine_args(overrides, model, {}, engine="vllm")

    assert "max-model-len" not in merged
