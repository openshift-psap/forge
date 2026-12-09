from __future__ import annotations

import json

import pytest

from projects.guidellm.toolbox.run_guidellm_benchmark import build_guidellm_args
from projects.guidellm.toolbox.run_guidellm_benchmark.utils import (
    _build_multi_run_script,
    expand_guidellm_runs,
    render_guidellm_job_from_parts,
    render_guidellm_shared_volume_job_from_parts,
)


def test_expand_guidellm_runs_converts_rates_to_individual_runs() -> None:
    runs = expand_guidellm_runs(
        [
            "--backend-type=openai_http",
            "--rate-type=concurrent",
            "--rate=32,64",
            "--data=prompt_tokens=128,prefix_count={2*rate}",
            "--max-requests={10*rate}",
        ]
    )

    assert [run.rate for run in runs] == ["32", "64"]
    assert runs[0].args == [
        "--backend-type=openai_http",
        "--rate-type=concurrent",
        "--data=prompt_tokens=128,prefix_count=64",
        "--max-requests=320",
    ]
    assert runs[1].args == [
        "--backend-type=openai_http",
        "--rate-type=concurrent",
        "--data=prompt_tokens=128,prefix_count=128",
        "--max-requests=640",
    ]


def test_expand_guidellm_runs_expands_plain_rate_reference() -> None:
    runs = expand_guidellm_runs(
        [
            "--backend-type=openai_http",
            "--rate-type=concurrent",
            "--rate=32,64",
            "--max-requests={rate}",
        ]
    )

    assert [run.rate for run in runs] == ["32", "64"]
    assert runs[0].args == [
        "--backend-type=openai_http",
        "--rate-type=concurrent",
        "--max-requests=32",
    ]
    assert runs[1].args == [
        "--backend-type=openai_http",
        "--rate-type=concurrent",
        "--max-requests=64",
    ]


def test_expand_guidellm_runs_keeps_plain_multi_rate_benchmark_as_single_run() -> None:
    runs = expand_guidellm_runs(
        [
            "--backend-type=openai_http",
            "--rate-type=concurrent",
            "--rate=300,200,100",
            "--data=prompt_tokens=1000,output_tokens=1000",
            "--max-seconds=600",
        ]
    )

    assert len(runs) == 1
    assert runs[0].rate is None
    assert runs[0].args == [
        "--backend-type=openai_http",
        "--rate-type=concurrent",
        "--rate=300,200,100",
        "--data=prompt_tokens=1000,output_tokens=1000",
        "--max-seconds=600",
    ]


def test_expand_guidellm_runs_rejects_rate_expressions_without_rate_arg() -> None:
    with pytest.raises(ValueError, match="require a '--rate=' argument"):
        expand_guidellm_runs(
            [
                "--backend-type=openai_http",
                "--rate-type=concurrent",
                "--data=prompt_tokens=128,prefix_count={2*rate}",
                "--max-requests={10*rate}",
            ]
        )


def test_expand_guidellm_runs_rejects_empty_rate_arg_when_rate_expressions_are_used() -> None:
    with pytest.raises(ValueError, match="must include at least one non-empty value"):
        expand_guidellm_runs(
            [
                "--backend-type=openai_http",
                "--rate-type=concurrent",
                "--rate=",
                "--max-requests={rate}",
            ]
        )


def test_render_guidellm_job_from_parts_uses_shell_for_multi_run_benchmarks() -> None:
    manifest = render_guidellm_job_from_parts(
        namespace="forge-llm-d",
        name="guidellm-benchmark",
        image="example/guidellm:test",
        endpoint_url="https://example.test/llm-d",
        timeout_seconds=3600,
        guidellm_args=[
            "--backend-type=openai_http",
            "--rate-type=concurrent",
            "--rate=32,64",
            "--data=prompt_tokens=128,prefix_count={2*rate}",
            "--max-requests={10*rate}",
        ],
    )

    container = manifest["spec"]["template"]["spec"]["containers"][0]
    assert manifest["spec"]["activeDeadlineSeconds"] == 3600
    assert container["command"] == ["/bin/sh", "-lc"]
    script = container["args"][0]
    assert "guidellm run" in script
    assert "kind=openai_http" in script
    assert "prefix_count=64" in script
    assert "prefix_count=128" in script
    assert "max_requests" in script
    assert "benchmarks-rate-32.json" in script
    assert "benchmarks-rate-64.json" in script


def test_render_guidellm_job_from_parts_keeps_plain_rates_as_single_guidellm_run() -> None:
    manifest = render_guidellm_job_from_parts(
        namespace="forge-llm-d",
        name="guidellm-benchmark",
        image="example/guidellm:test",
        endpoint_url="https://example.test/llm-d",
        timeout_seconds=3600,
        guidellm_args=[
            "--backend-type=openai_http",
            "--rate-type=concurrent",
            "--rate=300,200,100",
            "--data=prompt_tokens=1000,output_tokens=1000",
            "--max-seconds=600",
        ],
    )

    container = manifest["spec"]["template"]["spec"]["containers"][0]
    assert container["command"] == ["/opt/app-root/bin/guidellm"]
    args = container["args"]
    assert args[0] == "run"
    assert "--backend=kind=openai_http,target=https://example.test/llm-d" in args
    assert "--data=kind=synthetic_text,prompt_tokens=1000,output_tokens=1000" in args
    assert "--profile=kind=concurrent" in args
    override_index = args.index("--override")
    assert args[override_index : override_index + 3] == [
        "--override",
        "profile.streams",
        "300,200,100",
    ]
    assert "--constraint=kind=max_duration,seconds=600" in args


def _make_validate_parameters_args(**overrides):
    from types import SimpleNamespace

    fields = {
        "guidellm_args": [],
        "namespace": "test-namespace",
        "name": "guidellm-bench",
        "artifact_dirname_suffix": "",
        "image": None,
        "keep_full_benchmark_file": False,
        "drop_request_details": False,
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


def test_validate_parameters_accepts_k8s_compliant_name() -> None:
    from types import SimpleNamespace

    from projects.guidellm.toolbox.run_guidellm_benchmark.main import validate_parameters

    args = _make_validate_parameters_args(artifact_dirname_suffix="xs_smoke_rate2x1")
    ctx = SimpleNamespace()

    validate_parameters.__wrapped__(args, ctx)

    assert ctx.benchmark_name == "guidellm-bench-xs-smoke-rate2x1"


def test_validate_parameters_lowercases_the_suffix() -> None:
    from types import SimpleNamespace

    from projects.guidellm.toolbox.run_guidellm_benchmark.main import validate_parameters

    # payload/sweep keys in the caller config can be uppercase (e.g. "XS")
    args = _make_validate_parameters_args(artifact_dirname_suffix="XS_smoke_rate2x1")
    ctx = SimpleNamespace()

    validate_parameters.__wrapped__(args, ctx)

    assert ctx.benchmark_name == "guidellm-bench-xs-smoke-rate2x1"


@pytest.mark.parametrize(
    "name,suffix",
    [
        ("Guidellm-Bench", ""),  # uppercase
        ("guidellm_bench", ""),  # underscore
        ("guidellm-bench-", ""),  # trailing hyphen
        ("x" * 64, ""),  # too long
    ],
)
def test_validate_parameters_rejects_non_k8s_compliant_name(name: str, suffix: str) -> None:
    from types import SimpleNamespace

    from projects.guidellm.toolbox.run_guidellm_benchmark.main import validate_parameters

    args = _make_validate_parameters_args(name=name, artifact_dirname_suffix=suffix)
    ctx = SimpleNamespace()

    with pytest.raises(ValueError, match="not a valid Kubernetes object name"):
        validate_parameters.__wrapped__(args, ctx)


def test_build_guidellm_args_renders_list_values() -> None:
    benchmark = {
        "args": {
            "backend_type": "openai_http",
            "rate_type": "concurrent",
            "rate": [300, 200, 100, 50, 1],
            "max_seconds": 600,
        },
    }

    assert build_guidellm_args(benchmark) == [
        "--backend-type=openai_http",
        "--rate-type=concurrent",
        "--rate=300,200,100,50,1",
        "--max-seconds=600",
    ]


def test_build_guidellm_args_renders_top_level_rate_list() -> None:
    benchmark = {
        "args": {
            "profile": "kind=concurrent,streams={rate}",
            "data": "kind=synthetic_text,prompt_tokens=256,output_tokens=128",
            "constraint": "kind=max_duration,seconds=120",
        },
        "rate": [1, 4, 8],
    }

    args = build_guidellm_args(benchmark)
    assert "--rate=1,4,8" in args


class TestConvertDataSpec:
    def _convert(self, spec: str) -> str:
        from projects.guidellm.toolbox.run_guidellm_benchmark.utils import _convert_data_spec

        return _convert_data_spec(spec)

    def test_synthetic_text_from_token_spec(self) -> None:
        assert (
            self._convert("prompt_tokens=1000,output_tokens=100")
            == "kind=synthetic_text,prompt_tokens=1000,output_tokens=100"
        )

    def test_json_file_from_path(self) -> None:
        assert self._convert("/data/test.json") == "kind=json_file,path=/data/test.json"

    def test_csv_file_from_path(self) -> None:
        assert self._convert("dataset.csv") == "kind=csv_file,path=dataset.csv"

    def test_huggingface_from_slash_source(self) -> None:
        assert (
            self._convert("abisee/cnn_dailymail") == "kind=huggingface,source=abisee/cnn_dailymail"
        )

    def test_passthrough_already_converted(self) -> None:
        spec = "kind=synthetic_text,prompt_tokens=256"
        assert self._convert(spec) == spec


class TestBuildRunArgs:
    def _build(self, endpoint: str, old_args: list[str]) -> list[str]:
        from projects.guidellm.toolbox.run_guidellm_benchmark.utils import _build_run_args

        return _build_run_args(endpoint, old_args)

    def test_single_rate_concurrent(self) -> None:
        args = self._build(
            "http://model:8000",
            [
                "--backend-type=openai_http",
                "--rate-type=concurrent",
                "--rate=16",
                "--data=prompt_tokens=256,output_tokens=128",
                "--max-seconds=60",
            ],
        )
        assert "--backend=kind=openai_http,target=http://model:8000" in args
        assert "--data=kind=synthetic_text,prompt_tokens=256,output_tokens=128" in args
        assert "--profile=kind=concurrent,streams=16" in args
        assert "--constraint=kind=max_duration,seconds=60" in args
        assert "--output=kind=json,path=/results/benchmarks-default.json" in args

    def test_warmup_injected_into_profile(self) -> None:
        args = self._build(
            "http://model:8000",
            ["--rate-type=concurrent", "--rate=8", "--warmup=75"],
        )
        profile_arg = next(a for a in args if a.startswith("--profile="))
        assert "warmup=75" in profile_arg
        assert not any(a.startswith("--warmup") for a in args)

    def test_cooldown_injected_into_profile(self) -> None:
        args = self._build(
            "http://model:8000",
            ["--rate-type=concurrent", "--rate=8", "--cooldown=0.1"],
        )
        profile_arg = next(a for a in args if a.startswith("--profile="))
        assert "cooldown=0.1" in profile_arg
        assert not any(a.startswith("--cooldown") for a in args)

    def test_cooldown_injected_into_multi_rate_profile(self) -> None:
        args = self._build(
            "http://model:8000",
            ["--rate-type=concurrent", "--rate=8,16", "--cooldown=0.1"],
        )
        profile_arg = next(a for a in args if a.startswith("--profile="))
        assert "cooldown=0.1" in profile_arg
        assert not any(a.startswith("--cooldown") for a in args)

    def test_cooldown_injected_into_no_rate_profile(self) -> None:
        args = self._build(
            "http://model:8000",
            ["--rate-type=concurrent", "--cooldown=0.25"],
        )
        profile_arg = next(a for a in args if a.startswith("--profile="))
        assert "cooldown=0.25" in profile_arg
        assert not any(a.startswith("--cooldown") for a in args)

    def test_rampup_injected_into_profile(self) -> None:
        args = self._build(
            "http://model:8000",
            ["--rate-type=concurrent", "--rate=8", "--rampup=35"],
        )
        profile_arg = next(a for a in args if a.startswith("--profile="))
        assert "rampup_duration=35" in profile_arg

    def test_decimal_rates_preserved(self) -> None:
        args = self._build(
            "http://model:8000",
            ["--rate-type=concurrent", "--rate=0.5,1.5"],
        )
        override_index = args.index("--override")
        assert args[override_index : override_index + 3] == [
            "--override",
            "profile.streams",
            "0.5,1.5",
        ]

    def test_model_included_in_backend(self) -> None:
        args = self._build(
            "http://model:8000",
            ["--model=meta-llama/Llama-3.1-8B-Instruct"],
        )
        backend_arg = next(a for a in args if a.startswith("--backend="))
        assert "model=meta-llama/Llama-3.1-8B-Instruct" in backend_arg

    def test_max_requests_constraint(self) -> None:
        args = self._build(
            "http://model:8000",
            ["--max-requests=500"],
        )
        assert "--constraint=kind=max_requests,count=500" in args

    def test_outputs_stripped(self) -> None:
        args = self._build(
            "http://model:8000",
            ["--outputs=json", "--output-dir=/tmp"],
        )
        assert not any("--outputs" in a for a in args)
        assert not any("--output-dir" in a for a in args)
        assert "--output=kind=json,path=/results/benchmarks-default.json" in args

    def test_processor_converted_to_tokenizer(self) -> None:
        args = self._build(
            "http://model:8000",
            ["--processor=meta-llama/Llama-3.1-8B-Instruct"],
        )
        assert "--tokenizer=kind=huggingface_auto,model=meta-llama/Llama-3.1-8B-Instruct" in args
        assert not any("--processor" in a for a in args)

    def test_processor_args_preserved_as_load_kwargs(self) -> None:
        args = self._build(
            "http://model:8000",
            ["--processor=gpt2", '--processor-args={"use_fast": false}'],
        )

        expected = json.dumps(
            {"kind": "huggingface_auto", "model": "gpt2", "load_kwargs": {"use_fast": False}}
        )
        assert f"--tokenizer={expected}" in args
        assert not any("--processor-args" in a for a in args)

    def test_request_type_converted_to_backend_request_format(self) -> None:
        args = self._build(
            "http://model:8000",
            ["--request-type=text_completions"],
        )
        backend_arg = next(a for a in args if a.startswith("--backend="))
        assert "request_format=text_completions" in backend_arg
        assert not any("--request-type" in a for a in args)

    def test_backend_arg_merged_into_backend_spec(self) -> None:
        args = self._build(
            "http://model:8000",
            ["--backend=request_format=/v1/completions"],
        )
        backend_arg = next(a for a in args if a.startswith("--backend="))
        assert "request_format=/v1/completions" in backend_arg
        assert "target=http://model:8000" in backend_arg
        # Only one --backend= arg should exist
        assert sum(1 for a in args if a.startswith("--backend=")) == 1

    def test_rampup_in_no_rate_branch(self) -> None:
        args = self._build(
            "http://model:8000",
            ["--rate-type=throughput", "--rampup=30"],
        )
        profile_arg = next(a for a in args if a.startswith("--profile="))
        assert "rampup_duration=30" in profile_arg


class TestApiKeySecret:
    def test_render_shared_volume_job_with_api_key_secret(self) -> None:
        manifest = render_guidellm_shared_volume_job_from_parts(
            namespace="forge-llm-d",
            name="guidellm-benchmark",
            image="ghcr.io/vllm-project/guidellm:v0.8.1",
            endpoint_url="https://example.test/llm-d",
            timeout_seconds=3600,
            guidellm_args=["--backend-type=openai_http"],
            api_key_secret="my-api-key-secret",
        )

        pod_spec = manifest["spec"]["template"]["spec"]
        main_container = pod_spec["containers"][0]

        mount_names = [m["name"] for m in main_container.get("volumeMounts", [])]
        assert "auth-token" in mount_names

        auth_mount = next(m for m in main_container["volumeMounts"] if m["name"] == "auth-token")
        assert auth_mount["mountPath"] == "/auth-token"
        assert auth_mount["readOnly"] is True

        volume_names = [v["name"] for v in pod_spec.get("volumes", [])]
        assert "auth-token" in volume_names

        auth_volume = next(v for v in pod_spec["volumes"] if v["name"] == "auth-token")
        assert auth_volume["secret"]["secretName"] == "my-api-key-secret"

        script = main_container["args"][0]
        assert "GUIDELLM__SPEC__BACKEND__API_KEY" in script
        assert "set +x" in script

    def test_render_job_with_api_key_secret(self) -> None:
        manifest = render_guidellm_job_from_parts(
            namespace="forge-llm-d",
            name="guidellm-benchmark",
            image="ghcr.io/vllm-project/guidellm:v0.8.1",
            endpoint_url="https://example.test/llm-d",
            timeout_seconds=3600,
            guidellm_args=["--backend-type=openai_http"],
            api_key_secret="my-api-key-secret",
        )

        pod_spec = manifest["spec"]["template"]["spec"]
        main_container = pod_spec["containers"][0]

        mount_names = [m["name"] for m in main_container.get("volumeMounts", [])]
        assert "auth-token" in mount_names

        script = main_container["args"][0]
        assert "GUIDELLM__SPEC__BACKEND__API_KEY" in script
        assert "set +x" in script

    def test_no_api_key_in_command_line(self) -> None:
        manifest = render_guidellm_shared_volume_job_from_parts(
            namespace="forge-llm-d",
            name="guidellm-benchmark",
            image="ghcr.io/vllm-project/guidellm:v0.8.1",
            endpoint_url="https://example.test/llm-d",
            timeout_seconds=3600,
            guidellm_args=["--backend-type=openai_http"],
            api_key_secret="my-api-key-secret",
        )

        main_container = manifest["spec"]["template"]["spec"]["containers"][0]
        script = main_container["args"][0]
        assert "api_key=" not in script

    def test_no_api_key_secret_omits_volume(self) -> None:
        manifest = render_guidellm_shared_volume_job_from_parts(
            namespace="forge-llm-d",
            name="guidellm-benchmark",
            image="ghcr.io/vllm-project/guidellm:v0.8.1",
            endpoint_url="https://example.test/llm-d",
            timeout_seconds=3600,
            guidellm_args=["--backend-type=openai_http"],
        )

        pod_spec = manifest["spec"]["template"]["spec"]
        volume_names = [v["name"] for v in pod_spec.get("volumes", [])]
        assert "auth-token" not in volume_names

        main_container = pod_spec["containers"][0]
        mount_names = [m["name"] for m in main_container.get("volumeMounts", [])]
        assert "auth-token" not in mount_names


class TestReplicaCount:
    def test_render_shared_volume_job_with_replicas(self) -> None:
        manifest = render_guidellm_shared_volume_job_from_parts(
            namespace="forge-llm-d",
            name="guidellm-benchmark",
            image="ghcr.io/vllm-project/guidellm:v0.8.1",
            endpoint_url="https://example.test/llm-d",
            timeout_seconds=3600,
            guidellm_args=["--backend-type=openai_http"],
            replica_count=4,
        )

        job_spec = manifest["spec"]
        assert job_spec["completionMode"] == "Indexed"
        assert job_spec["completions"] == 4
        assert job_spec["parallelism"] == 4

    def test_render_job_with_replicas(self) -> None:
        manifest = render_guidellm_job_from_parts(
            namespace="forge-llm-d",
            name="guidellm-benchmark",
            image="ghcr.io/vllm-project/guidellm:v0.8.1",
            endpoint_url="https://example.test/llm-d",
            timeout_seconds=3600,
            guidellm_args=["--backend-type=openai_http"],
            replica_count=3,
        )

        job_spec = manifest["spec"]
        assert job_spec["completionMode"] == "Indexed"
        assert job_spec["completions"] == 3
        assert job_spec["parallelism"] == 3

    def test_single_replica_omits_indexed_mode(self) -> None:
        manifest = render_guidellm_shared_volume_job_from_parts(
            namespace="forge-llm-d",
            name="guidellm-benchmark",
            image="ghcr.io/vllm-project/guidellm:v0.8.1",
            endpoint_url="https://example.test/llm-d",
            timeout_seconds=3600,
            guidellm_args=["--backend-type=openai_http"],
            replica_count=1,
        )

        job_spec = manifest["spec"]
        assert "completionMode" not in job_spec
        assert "completions" not in job_spec
        assert "parallelism" not in job_spec

    def test_build_multi_run_script_with_replicas(self) -> None:
        script = _build_multi_run_script(
            endpoint_url="https://example.test/llm-d",
            runs=[
                expand_guidellm_runs(["--backend-type=openai_http"])[0],
            ],
            replica_count=4,
        )

        assert "$JOB_COMPLETION_INDEX" in script
        assert "benchmarks-default-$JOB_COMPLETION_INDEX.json" in script

    def test_build_multi_run_script_single_replica_no_index(self) -> None:
        script = _build_multi_run_script(
            endpoint_url="https://example.test/llm-d",
            runs=[
                expand_guidellm_runs(["--backend-type=openai_http"])[0],
            ],
            replica_count=1,
        )

        assert "JOB_COMPLETION_INDEX" not in script
        assert "benchmarks-default.json" in script

    def test_replicas_forces_shell_mode(self) -> None:
        manifest = render_guidellm_shared_volume_job_from_parts(
            namespace="forge-llm-d",
            name="guidellm-benchmark",
            image="ghcr.io/vllm-project/guidellm:v0.8.1",
            endpoint_url="https://example.test/llm-d",
            timeout_seconds=3600,
            guidellm_args=["--backend-type=openai_http"],
            replica_count=2,
        )

        main_container = manifest["spec"]["template"]["spec"]["containers"][0]
        assert main_container["command"] == ["/bin/sh", "-c"]
        script = main_container["args"][0]
        assert "$JOB_COMPLETION_INDEX" in script


class TestApiKeyAndReplicas:
    def test_combined_api_key_and_replicas(self) -> None:
        manifest = render_guidellm_shared_volume_job_from_parts(
            namespace="forge-llm-d",
            name="guidellm-benchmark",
            image="ghcr.io/vllm-project/guidellm:v0.8.1",
            endpoint_url="https://example.test/llm-d",
            timeout_seconds=3600,
            guidellm_args=["--backend-type=openai_http"],
            api_key_secret="my-api-key-secret",
            replica_count=4,
        )

        main_container = manifest["spec"]["template"]["spec"]["containers"][0]
        mount_names = [m["name"] for m in main_container.get("volumeMounts", [])]
        assert "auth-token" in mount_names

        script = main_container["args"][0]
        assert "GUIDELLM__SPEC__BACKEND__API_KEY" in script
        assert "api_key=" not in script
        assert "$JOB_COMPLETION_INDEX" in script


def test_job_active_deadline_is_strictly_after_wait_deadline() -> None:
    from projects.guidellm.toolbox.run_guidellm_benchmark.main import (
        JOB_COMPLETION_GRACE_SECONDS,
        job_active_deadline_seconds,
    )

    deadline = job_active_deadline_seconds(3600)

    # The Job deadline must fire after the wait task's own deadline
    # (timeout + JOB_COMPLETION_GRACE_SECONDS), so that a hung benchmark is
    # reported by the wait task while the pods still exist and their logs can
    # be captured before the job controller deletes them.
    assert deadline > 3600 + JOB_COMPLETION_GRACE_SECONDS
    assert deadline == 3600 + JOB_COMPLETION_GRACE_SECONDS + 300


@pytest.mark.parametrize("skip", [True, False])
def test_extract_results_writes_skip_from_postprocessing_marker(
    tmp_path, monkeypatch, skip: bool
) -> None:
    from types import SimpleNamespace

    from projects.guidellm.toolbox.run_guidellm_benchmark import main

    monkeypatch.setattr(main, "extract_results_from_sidecar", lambda args, ctx, results_dir: [])
    args = SimpleNamespace(
        artifact_dir=tmp_path, use_pvc=False, skip_from_postprocessing=skip, iteration=None
    )

    main.extract_results.__wrapped__(args, SimpleNamespace())

    marker = tmp_path / "results" / main.SKIP_FROM_POSTPROCESSING_MARKER
    assert marker.exists() is skip


@pytest.mark.parametrize("iteration", [1, 2])
def test_extract_results_writes_iteration_id_marker(tmp_path, monkeypatch, iteration: int) -> None:
    from types import SimpleNamespace

    from projects.guidellm.toolbox.run_guidellm_benchmark import main
    from projects.guidellm.toolbox.run_guidellm_benchmark.utils import ITERATION_ID_MARKER

    monkeypatch.setattr(main, "extract_results_from_sidecar", lambda args, ctx, results_dir: [])
    args = SimpleNamespace(
        artifact_dir=tmp_path, use_pvc=False, skip_from_postprocessing=False, iteration=iteration
    )

    main.extract_results.__wrapped__(args, SimpleNamespace())

    marker = tmp_path / "results" / ITERATION_ID_MARKER
    assert marker.exists()
    assert marker.read_text() == f"{iteration}\n"


def test_extract_results_no_iteration_id_marker_by_default(tmp_path, monkeypatch) -> None:
    from types import SimpleNamespace

    from projects.guidellm.toolbox.run_guidellm_benchmark import main
    from projects.guidellm.toolbox.run_guidellm_benchmark.utils import ITERATION_ID_MARKER

    monkeypatch.setattr(main, "extract_results_from_sidecar", lambda args, ctx, results_dir: [])
    args = SimpleNamespace(
        artifact_dir=tmp_path, use_pvc=False, skip_from_postprocessing=False, iteration=None
    )

    main.extract_results.__wrapped__(args, SimpleNamespace())

    assert not (tmp_path / "results" / ITERATION_ID_MARKER).exists()


@pytest.mark.parametrize("iteration", [0, -1, 1.5, "2"])
def test_run_rejects_invalid_iteration(iteration) -> None:
    from projects.guidellm.toolbox.run_guidellm_benchmark import main

    with pytest.raises(ValueError, match="iteration"):
        main.run(endpoint_url="http://endpoint", iteration=iteration)


def test_validate_parameters_rejects_conflicting_retention_flags() -> None:
    from types import SimpleNamespace

    from projects.guidellm.toolbox.run_guidellm_benchmark.main import validate_parameters

    args = _make_validate_parameters_args(keep_full_benchmark_file=True, drop_request_details=True)
    ctx = SimpleNamespace()

    with pytest.raises(ValueError, match="mutually exclusive"):
        validate_parameters.__wrapped__(args, ctx)


def test_validate_parameters_accepts_drop_request_details() -> None:
    from types import SimpleNamespace

    from projects.guidellm.toolbox.run_guidellm_benchmark.main import validate_parameters

    args = _make_validate_parameters_args(drop_request_details=True)
    ctx = SimpleNamespace()

    validate_parameters.__wrapped__(args, ctx)

    assert ctx.benchmark_name == "guidellm-bench"


def _sample_benchmark_payload() -> dict:
    """A minimal GuideLLM benchmarks.json payload with per-request records."""
    return {
        "args": {"rate": "concurrent"},
        "metadata": {"guidellm_version": "0.8.1"},
        "benchmarks": [
            {
                "config": {"strategy": {"type_": "concurrent", "streams": 4}},
                "scheduler": {"state": {"start_time": 1, "end_time": 61}},
                "scheduler_metrics": {"requests_made": {"successful": 10, "errored": 2}},
                "metrics": {
                    "requests_per_second": {"successful": {"mean": 5.0}},
                    "time_to_first_token_ms": {"successful": {"median": 100.0}},
                },
                "benchmarker": {"requests": {"attributes": {"data": "prompt_tokens=128"}}},
                "requests": {
                    "successful": [
                        {
                            "request_start_time": 1.5,
                            "request_latency": 2.0,
                            "prompt_tokens": 128,
                            "output_tokens": 64,
                            "request_args": {"messages": ["full prompt history"]},
                            "output": "generated text",
                            "reasoning_output": "reasoning text",
                            "info": {"turn_index": 0},
                        }
                    ],
                    "errored": [{"info": {"error": "500"}, "request_args": {"messages": []}}],
                },
            }
        ],
    }


def test_trim_benchmark_json_strips_bulk_fields_by_default() -> None:
    from projects.guidellm.toolbox.run_guidellm_benchmark.main import trim_benchmark_json

    trimmed = trim_benchmark_json(_sample_benchmark_payload())

    benchmark = trimmed["benchmarks"][0]
    assert "requests" in benchmark
    successful = benchmark["requests"]["successful"][0]
    assert "request_args" not in successful
    assert "output" not in successful
    assert "reasoning_output" not in successful
    assert successful["prompt_tokens"] == 128
    assert benchmark["requests"]["errored"][0]["info"] == {"error": "500"}
    # aggregate data preserved
    assert benchmark["metrics"]["requests_per_second"]["successful"]["mean"] == 5.0
    # non-per-request benchmarker data preserved
    assert benchmark["benchmarker"]["requests"]["attributes"] == {"data": "prompt_tokens=128"}


def test_trim_benchmark_json_drops_request_details() -> None:
    from projects.guidellm.toolbox.run_guidellm_benchmark.main import trim_benchmark_json

    trimmed = trim_benchmark_json(_sample_benchmark_payload(), drop_request_details=True)

    benchmark = trimmed["benchmarks"][0]
    assert "requests" not in benchmark
    # aggregate data preserved
    assert benchmark["metrics"]["requests_per_second"]["successful"]["mean"] == 5.0
    assert benchmark["scheduler_metrics"]["requests_made"] == {"successful": 10, "errored": 2}
    assert benchmark["config"]["strategy"]["streams"] == 4
    assert trimmed["args"] == {"rate": "concurrent"}
    assert trimmed["metadata"] == {"guidellm_version": "0.8.1"}
    # non-per-request benchmarker data preserved
    assert benchmark["benchmarker"]["requests"]["attributes"] == {"data": "prompt_tokens=128"}


def _run_trim_script(tmp_path, *script_args) -> dict:
    import json
    import subprocess
    import sys
    from pathlib import Path

    script = (
        Path(__file__).parent.parent
        / "toolbox"
        / "run_guidellm_benchmark"
        / "scripts"
        / "trim_benchmark.py"
    )
    payload = tmp_path / "benchmarks-rate4.json"
    payload.write_text(json.dumps(_sample_benchmark_payload()))

    result = subprocess.run(
        [sys.executable, str(script), *script_args, str(payload)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr

    return json.loads(payload.read_text())


def test_trim_benchmark_script_trims_bulk_fields_by_default(tmp_path) -> None:
    data = _run_trim_script(tmp_path)

    benchmark = data["benchmarks"][0]
    assert "requests" in benchmark
    successful = benchmark["requests"]["successful"][0]
    assert "request_args" not in successful
    assert "output" not in successful
    assert "reasoning_output" not in successful


def test_trim_benchmark_script_drops_request_details(tmp_path) -> None:
    data = _run_trim_script(tmp_path, "--drop-request-details")

    benchmark = data["benchmarks"][0]
    assert "requests" not in benchmark
    assert benchmark["metrics"]["requests_per_second"]["successful"]["mean"] == 5.0
    assert benchmark["benchmarker"]["requests"]["attributes"] == {"data": "prompt_tokens=128"}


def test_trim_command_includes_drop_request_details_flag() -> None:
    from projects.guidellm.toolbox.run_guidellm_benchmark.main import trim_command

    command = trim_command(
        "/tmp/trim_benchmark.py",
        "/results/benchmarks-rate4.json",
        drop_request_details=True,
    )

    assert command == [
        "python3",
        "/tmp/trim_benchmark.py",
        "--drop-request-details",
        "/results/benchmarks-rate4.json",
    ]


def test_trim_command_omits_flag_without_drop_request_details() -> None:
    from projects.guidellm.toolbox.run_guidellm_benchmark.main import trim_command

    command = trim_command(
        "/tmp/trim_benchmark.py",
        "/results/benchmarks-rate4.json",
        drop_request_details=False,
    )

    assert command == ["python3", "/tmp/trim_benchmark.py", "/results/benchmarks-rate4.json"]


def test_push_trim_script_skipped_when_keep_full(monkeypatch, tmp_path) -> None:
    from types import SimpleNamespace

    from projects.guidellm.toolbox.run_guidellm_benchmark import main as guidellm_main

    def fail_copy(*args, **kwargs):
        raise AssertionError("trim script must not be pushed when keep_full is set")

    monkeypatch.setattr(guidellm_main, "oc_cp_to_pod", fail_copy)

    args = SimpleNamespace(
        keep_full_benchmark_file=True, drop_request_details=False, artifact_dir=tmp_path
    )
    ctx = SimpleNamespace(target_namespace="test-namespace")

    assert guidellm_main._push_trim_script(args, ctx, "guidellm-bench-copy") is None


def test_push_trim_script_pushed_with_drop_request_details(monkeypatch, tmp_path) -> None:
    from types import SimpleNamespace

    from projects.guidellm.toolbox.run_guidellm_benchmark import main as guidellm_main

    copied = {}

    def fake_cp_to_pod(src, dst, *, namespace, pod, container=None, check=True):
        copied.update({"src": str(src), "dst": dst, "pod": pod, "container": container})
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(guidellm_main, "oc_cp_to_pod", fake_cp_to_pod)

    args = SimpleNamespace(
        keep_full_benchmark_file=False, drop_request_details=True, artifact_dir=tmp_path
    )
    ctx = SimpleNamespace(target_namespace="test-namespace")

    result = guidellm_main._push_trim_script(
        args, ctx, "guidellm-bench-abc", container="guidellm-sidecar"
    )

    # drop mode must not disable the pod-side trim script
    assert result == "/tmp/trim_benchmark.py"
    assert copied["dst"] == "/tmp/trim_benchmark.py"
    assert copied["pod"] == "guidellm-bench-abc"
    assert copied["container"] == "guidellm-sidecar"
    # the staged script is kept in the artifacts for traceability
    assert (tmp_path / "scripts" / "trim_benchmark.py").exists()


# --------------------------------------------------------------------------------------
# Sitemap registration
# --------------------------------------------------------------------------------------


@pytest.fixture()
def _artifact_dir(tmp_path, monkeypatch):
    """A per-test ARTIFACT_DIR, initialized like projects/core/tests/conftest.py does."""
    import projects.core.library.env as env

    artifact = tmp_path / "artifact"
    artifact.mkdir()
    monkeypatch.setenv("ARTIFACT_DIR", str(artifact))
    env.init()
    return artifact


def test_capture_guidellm_state_registers_pod_logs(monkeypatch, _artifact_dir):
    from types import SimpleNamespace

    import yaml

    from projects.core import sitemap
    from projects.guidellm.toolbox.run_guidellm_benchmark import main as guidellm_main

    def fake_oc(*command, stdout_dest=None, **kwargs):
        if stdout_dest is None:
            return SimpleNamespace(stdout="guidellm-bench-pod\n", returncode=0)
        stdout_dest.parent.mkdir(parents=True, exist_ok=True)  # setup_directories task
        stdout_dest.write_text("benchmark log line\n")
        return SimpleNamespace(stdout="", returncode=0)

    monkeypatch.setattr(guidellm_main, "oc", fake_oc)

    guidellm_main.capture_guidellm_state(
        artifact_dir=_artifact_dir, namespace="test-namespace", benchmark_name="guidellm-bench"
    )

    document = yaml.safe_load(sitemap.flush().read_text())

    entry = document["entries"]["artifacts/logs/guidellm_benchmark_guidellm-bench-pod.log"]
    assert entry["type"] == "log_file"
    assert entry["level"] == "info"
    assert entry["category"] == "diagnostic"
    assert entry["metadata"] == {"component": "guidellm"}
    assert entry["optional"] is True
    assert entry["producer"].startswith("projects/guidellm/toolbox/run_guidellm_benchmark/main.py:")


def test_extract_results_registers_the_result_files(monkeypatch, _artifact_dir):
    from types import SimpleNamespace

    import yaml

    from projects.core import sitemap
    from projects.guidellm.toolbox.run_guidellm_benchmark import main as guidellm_main

    def fake_extract(args, ctx, results_dir):
        (results_dir / "benchmarks-rate10.json").write_text("{}")
        return "extracted"

    monkeypatch.setattr(guidellm_main, "extract_results_from_copy_pod", fake_extract)

    args = SimpleNamespace(artifact_dir=_artifact_dir, use_pvc=True, skip_from_postprocessing=False)
    result = guidellm_main.extract_results.__wrapped__(args, SimpleNamespace())

    assert result == "extracted"

    document = yaml.safe_load(sitemap.flush().read_text())

    entry = document["entries"]["results/benchmarks-rate10.json"]
    assert entry["type"] == "benchmark_results"
    assert entry["format"] == "json"
    assert entry["level"] == "info"
    assert entry["category"] == "result"
    assert entry["description"] == "GuideLLM raw results of benchmarks-rate10"
    assert entry["producer"].startswith("projects/guidellm/toolbox/run_guidellm_benchmark/main.py:")
