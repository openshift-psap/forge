"""Tests for the failure prognosis: permanent-vs-flake classification.

Covers the parsing of the prognosis LLM response (analysis_utils), the
exit-status context handed to the analysis queries (queries.py), and the
FAILURE_REVIEW header carrying the verdict (failure_review/__init__.py).
"""

from pathlib import Path

import pytest

from projects.core.agentic_review.analysis_utils import PROGNOSIS_VERDICTS, extract_prognosis
from projects.core.agentic_review.failure_review import _format_prognosis_header
from projects.core.agentic_review.failure_review.queries import (
    FailureAnalysisQueries,
    execute_query_sequence,
)


@pytest.mark.parametrize("verdict", PROGNOSIS_VERDICTS)
def test_extract_prognosis_well_formed(verdict):
    response = f"VERDICT: {verdict}\nJUSTIFICATION: The pod crashed with a deterministic error."

    prognosis = extract_prognosis(response)

    assert prognosis == {
        "verdict": verdict,
        "justification": "The pod crashed with a deterministic error.",
    }


def test_extract_prognosis_multiline_justification():
    response = (
        "VERDICT: flake\nJUSTIFICATION: The API server returned a 503.\nThe error is transient."
    )

    prognosis = extract_prognosis(response)

    assert prognosis["verdict"] == "flake"
    assert prognosis["justification"] == "The API server returned a 503. The error is transient."


def test_extract_prognosis_case_insensitive():
    prognosis = extract_prognosis("verdict: Permanent\njustification: invalid manifest")

    assert prognosis["verdict"] == "permanent"
    assert prognosis["justification"] == "invalid manifest"


def test_extract_prognosis_unknown_verdict():
    """A verdict outside the allowed labels is not a verdict: the caller skips
    the classification header rather than guessing."""

    prognosis = extract_prognosis("VERDICT: flaky\nJUSTIFICATION: intermittent")

    assert prognosis["verdict"] == ""
    assert prognosis["justification"] == "intermittent"


def test_extract_prognosis_missing_fields():
    prognosis = extract_prognosis("The failure seems transient, retrying might work.")

    assert prognosis == {"verdict": "", "justification": ""}


def test_extract_prognosis_rejects_ambiguous_verdict_line():
    """'VERDICT: permanent | flake' is not a verdict: the line must carry
    exactly one label, anything else is off-format."""

    prognosis = extract_prognosis("VERDICT: permanent | flake\nJUSTIFICATION: unclear")

    assert prognosis == {"verdict": "", "justification": "unclear"}


def test_extract_prognosis_rejects_verdict_with_trailing_text():
    prognosis = extract_prognosis("VERDICT: flake, because the network blipped")

    assert prognosis == {"verdict": "", "justification": ""}


def test_extract_prognosis_rejects_verdict_without_justification():
    """A verdict with no evidence backing it is not recorded."""

    prognosis = extract_prognosis("VERDICT: permanent\nJUSTIFICATION:")

    assert prognosis == {"verdict": "", "justification": ""}


def _make_failure_data(exit_record=None):
    failure_data = {
        "failure_content": "benchmark failed",
        "log_content": "==> TASK FAILED: run_benchmark",
        "agent_md_content": "",
    }
    if exit_record is not None:
        failure_data["exit_record"] = exit_record
    return failure_data


def test_exit_status_section_present():
    queries = FailureAnalysisQueries(
        _make_failure_data({"return_code": 1, "category": "infra_failure", "reason": "node down"}),
        available_files=[],
    )

    context = queries.build_common_context()

    assert "EXIT STATUS" in context
    assert "`infra_failure`" in context
    assert "(exit code: `1`)" in context
    assert "node down" in context
    assert "unclassified" in context  # the category meanings are explained


def test_exit_status_section_absent_without_record():
    queries = FailureAnalysisQueries(_make_failure_data(), available_files=[])

    assert "EXIT STATUS" not in queries.build_common_context()


def test_query_prognosis_prompt():
    queries = FailureAnalysisQueries(
        _make_failure_data({"return_code": 1, "category": "internal_error", "reason": "boom"}),
        available_files=[],
    )
    analysis_results = {
        "categorization": "infra",
        "root_cause": "etcd leader lost",
        "failed_step": "wait_for_ready",
        "synthetic_summary": "The cluster lost quorum during the test.",
        "detailed_file_analysis": "The events show the etcd member lost leadership.",
    }

    query = queries.query_prognosis(analysis_results)

    assert query["type"] == "Failure Prognosis"
    # The verdict format is machine-parsed downstream
    assert "VERDICT: permanent | flake | indeterminate" in query["content"]
    assert "JUSTIFICATION:" in query["content"]
    # The analysis results are carried over as evidence
    assert "etcd leader lost" in query["content"]
    assert "The events show the etcd member lost leadership." in query["content"]
    # The exit status is a prior for the prognosis
    assert "internal_error" in query["content"]
    # NEED_FILES markers must not be mistaken for missing files
    assert "NOT evidence that files are missing" in query["content"]


def test_query_sequence_registers_prognosis():
    queries = FailureAnalysisQueries(_make_failure_data(), available_files=[])

    result_keys = [q["result_key"] for q in queries.get_all_queries()]

    assert "prognosis" in result_keys
    # The prognosis is a final-phase query: it runs after the file resolution,
    # so it must not require files (it would never run without a first-pass
    # NEED_FILES request otherwise)
    prognosis_entry = next(q for q in queries.get_all_queries() if q["result_key"] == "prognosis")
    assert not prognosis_entry.get("requires_files", False)
    assert prognosis_entry.get("final_phase") is True
    assert prognosis_entry["query_func"].__name__ == "query_prognosis"


class _FakeResponse:
    def __init__(self, content):
        self.content = content
        self.response_metadata = {}


class _FakeLLM:
    """Canned responses keyed by a marker in the prompt; records prompt order.

    Mimics the langchain chat-model interface: ``invoke`` receives a plain
    string prompt and returns an object with ``content`` and
    ``response_metadata``.
    """

    def __init__(self, responses):
        self.responses = responses
        self.prompts = []

    def invoke(self, prompt):
        self.prompts.append(prompt)
        for marker, response in self.responses:
            if marker in prompt:
                return _FakeResponse(response)
        raise AssertionError(f"Unexpected prompt: {prompt[:80]}")


def test_prognosis_runs_after_file_resolution():
    """The prognosis must see the detailed file analysis, not the first-pass
    NEED_FILES requests: mistaking them for missing files skewed its verdict
    (real failure, MLflow run e1f3959a)."""
    queries = FailureAnalysisQueries(
        _make_failure_data({"return_code": 1, "category": "internal_error", "reason": "boom"}),
        available_files=[],
    )

    llm = _FakeLLM(
        [
            ("initial categorization", "NEED_FILES: metadata.yaml"),
            ("deep technical root cause analysis", "NEED_FILES: metadata.yaml"),
            ("specific step that failed", "NEED_FILES: metadata.yaml"),
            ("preliminary summary", "Deferred to the file analysis."),
            ("comprehensive technical analysis document", "Deferred to the file analysis."),
            ("any additional artifact files", "metadata.yaml shows the intentional fail preset"),
            ("definitive executive summary", "The failure is the intentional fail preset."),
            ("permanent or a flake", "VERDICT: permanent\nJUSTIFICATION: intentional fail preset"),
        ]
    )

    def file_reader_callback(files):
        assert files == ["metadata.yaml"]
        return {"metadata.yaml": "fail_preset: true"}

    result = execute_query_sequence(queries, llm, file_reader_callback=file_reader_callback)

    # The prognosis ran last: its prompt carries the detailed file analysis
    assert "Assess whether this FORGE test failure" in llm.prompts[-1]
    assert "intentional fail preset" in llm.prompts[-1]
    assert "Detailed File Analysis" in llm.prompts[-1]

    # The NEED_FILES markers were stripped from the stored results: the
    # downstream prompts must not see them as missing-file evidence
    # (the prompt's own guidance legitimately mentions the marker by name)
    assert "NEED_FILES:" not in llm.prompts[-1]
    assert "requested the artifact files" in result["analysis_results"]["root_cause"]

    prognosis = extract_prognosis(result["analysis_results"]["prognosis"])
    assert prognosis["verdict"] == "permanent"
    assert prognosis["justification"] == "intentional fail preset"


def test_strip_need_files_markers():
    from projects.core.agentic_review.failure_review.queries import _strip_need_files

    content, requests = _strip_need_files("NEED_FILES: a.yaml, b.log\nSome actual analysis.")
    assert requests == ["a.yaml", "b.log"]
    assert (
        content
        == "Some actual analysis.\n\n(the analysis requested the artifact files: a.yaml, b.log)"
    )

    content, requests = _strip_need_files("NEED_FILES: only.yaml")
    assert requests == ["only.yaml"]
    assert content == "(the analysis requested the artifact files: only.yaml)"

    content, requests = _strip_need_files("No markers here.")
    assert content == "No markers here."
    assert requests == []


def test_empty_response_is_retried():
    """A model that exhausts its token budget on hidden reasoning can return
    an empty response: retry once, and never store an empty result."""
    queries = FailureAnalysisQueries(_make_failure_data(), available_files=[])

    class _FlakyLLM(_FakeLLM):
        def __init__(self):
            super().__init__([])
            self.empty_first = True

        def invoke(self, prompt):
            self.prompts.append(prompt)
            if "deep technical root cause analysis" in prompt and self.empty_first:
                self.empty_first = False
                return _FakeResponse("")
            return _FakeResponse("an actual response")

    llm = _FlakyLLM()

    result = execute_query_sequence(queries, llm, file_reader_callback=lambda files: {})

    assert result["analysis_results"]["root_cause"] == "an actual response"
    # The retry re-sent the same prompt
    assert llm.prompts.count(llm.prompts[1]) == 2


def test_prognosis_runs_without_file_requests():
    """Without any NEED_FILES request, the final phase still runs."""
    queries = FailureAnalysisQueries(_make_failure_data(), available_files=[])

    llm = _FakeLLM(
        [
            ("initial categorization", "categorized"),
            ("deep technical root cause analysis", "root cause"),
            ("specific step that failed", "step"),
            ("preliminary summary", "summary"),
            ("comprehensive technical analysis document", "analysis"),
            ("permanent or a flake", "VERDICT: indeterminate\nJUSTIFICATION: not enough evidence"),
        ]
    )

    result = execute_query_sequence(queries, llm, file_reader_callback=lambda files: {})

    assert "prognosis" in result["analysis_results"]
    assert extract_prognosis(result["analysis_results"]["prognosis"])["verdict"] == "indeterminate"


def test_format_prognosis_header():
    """The notification only carries the classification — the justification
    lives in its own metadata file, out of the notification noise."""
    header = _format_prognosis_header({"verdict": "flake", "justification": "transient 503"})

    assert header == "classification: flake\n\n"


def test_write_prognosis_file(tmp_path, monkeypatch):
    """The full prognosis (verdict + justification) lands in the metadata dir."""
    from projects.core.agentic_review import failure_review

    monkeypatch.setattr(failure_review.ci_lib, "get_ci_metadata_dir_location", lambda: tmp_path)

    path = failure_review._write_prognosis_file(
        "01__test", {"verdict": "permanent", "justification": "deterministic defect"}
    )

    assert path == tmp_path / "failure_prognosis_01__test.txt"
    assert path.read_text() == ("classification: permanent\njustification: deterministic defect\n")


def test_write_prognosis_file_without_verdict(tmp_path, monkeypatch):
    from projects.core.agentic_review import failure_review

    monkeypatch.setattr(failure_review.ci_lib, "get_ci_metadata_dir_location", lambda: tmp_path)

    assert failure_review._write_prognosis_file("01__test", {"verdict": ""}) is None
    assert failure_review._write_prognosis_file("01__test", {}) is None
    assert not (tmp_path / "failure_prognosis_01__test.txt").exists()


def test_write_failure_review_file_skips_root_path(tmp_path):
    """The relative path is "." when the failure dir is the artifact root
    (exception mode): no path line, the file starts with the classification."""
    from projects.core.agentic_review.failure_review import _write_failure_review_file

    target = tmp_path / "review.txt"
    _write_failure_review_file(
        target, Path("."), "summary text", {"verdict": "flake", "justification": "transient"}
    )

    assert target.read_text() == "classification: flake\n\nsummary text\n"


def test_write_failure_review_file_with_relative_path(tmp_path):
    from projects.core.agentic_review.failure_review import _write_failure_review_file

    target = tmp_path / "review.txt"
    _write_failure_review_file(target, Path("01__test"), "summary text", {"verdict": ""})

    assert target.read_text() == "**01__test**\n\nsummary text\n"
