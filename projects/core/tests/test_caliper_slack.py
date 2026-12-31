"""Tests for CaliperSlackProvider and analyze-report Slack formatting."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock

# Provider imports slack_sdk at module load; stub only when the package is absent.
try:
    import slack_sdk  # noqa: F401
except ImportError:
    _slack = ModuleType("slack_sdk")
    _slack.WebClient = MagicMock  # type: ignore[attr-defined]
    _slack.errors = ModuleType("slack_sdk.errors")
    _slack.errors.SlackApiError = type("SlackApiError", (Exception,), {})  # type: ignore[attr-defined]
    sys.modules["slack_sdk"] = _slack
    sys.modules["slack_sdk.errors"] = _slack.errors

import pytest

from projects.core.notifications.caliper_slack import (
    CaliperSlackProvider,
    format_caliper_slack_message,
    format_interesting_changes,
    interesting_results,
    load_analyze_report,
)
from projects.core.notifications.helpers import read_test_duration
from projects.core.notifications.provider import (
    FINISH_REASON_COMPLETED,
    FINISH_REASON_COMPLETED_WITH_CENSORING,
    FINISH_REASON_SKIPPED,
    NotificationContext,
)


def _result_row(row: dict, verdict: str) -> dict:
    """Build a result row in the current nested analyze-engine format."""
    return {
        "kpi_id": row["kpi_id"],
        "labels": row.get("labels", {"num_servers": "1", "users": "16", "target": "gateway"}),
        "current_value": {"value": row["current"], "comparison_keys": {}},
        "higher_is_better": row.get("higher_is_better", True),
        "verdict": verdict,
        "baseline_values": {"mcp_gateway_version=0.6.2": row["baseline"]},
        "details": {
            "algorithm": "SCALAR_RELATIVE_CHANGE",
            "baseline_mean": row["baseline"],
            "relative_change": row["pct"] / 100.0,
        },
    }


def _report(*, regressions: list[dict] | None = None, improvements: list[dict] | None = None):
    results = []
    for row in regressions or []:
        results.append(_result_row(row, "REGRESSION"))
    for row in improvements or []:
        results.append(_result_row(row, "PASS"))
    return {
        "analysis": {
            "status": "REGRESSION_DETECTED" if regressions else "PASS",
            "config": {
                "comparison_keys": ["mcp_gateway_version"],
                "max_relative_regression": 0.1,
            },
        },
        "results": results,
        "overall": {
            "verdict": "REGRESSION_DETECTED" if regressions else "PASS",
            "regression_count": len(regressions or []),
            "total_tested": len(results),
            "total_skipped": 0,
        },
    }


def _write_report(tmp_path: Path, payload: dict) -> Path:
    out = tmp_path / "regression_analyze" / "kpi_analyze.json"
    out.parent.mkdir(parents=True)
    out.write_text(json.dumps(payload), encoding="utf-8")
    return out


class _FakeProject:
    def __init__(self, tmp_path: Path | None = None, *, notify_always: bool = False):
        self.settings = {}
        self._tmp = tmp_path
        self._notify_always = notify_always

    def get_config(self, key, default=None, print=False, warn=False):
        if key in self.settings:
            return self.settings[key]
        if key == "notifications.slack.channel_id":
            return "C0BEBS6929L"
        if key == "notifications.slack.notify_always":
            return self._notify_always
        if key == "caliper.postprocess.analyze.output":
            return "regression_analyze/kpi_analyze.json"
        if key == "caliper.export.from" and self._tmp is not None:
            return str(self._tmp)
        return default


@pytest.fixture
def fake_config(monkeypatch):
    def _install(tmp_path: Path | None = None, *, notify_always: bool = False):
        project = _FakeProject(tmp_path, notify_always=notify_always)
        # Prefer the real config module (CI). Fall back only when deps like
        # jsonpath_ng are missing locally — never replace a loaded real module.
        try:
            import projects.core.library.config as config_mod
        except ModuleNotFoundError:
            config_mod = ModuleType("projects.core.library.config")
            monkeypatch.setitem(sys.modules, "projects.core.library.config", config_mod)
        monkeypatch.setattr(config_mod, "project", project, raising=False)
        return project

    return _install


def test_interesting_results_picks_regressions_and_improvements():
    report = _report(
        regressions=[
            {
                "kpi_id": "mcp_gw_tool_call_rps",
                "current": 1100,
                "baseline": 1200,
                "pct": -8.3,
                "higher_is_better": True,
            }
        ],
        improvements=[
            {
                "kpi_id": "mcp_gw_tool_call_p95_ms",
                "current": 20.0,
                "baseline": 24.0,
                "pct": -16.7,
                "higher_is_better": False,
            }
        ],
    )
    rows = interesting_results(report)
    assert len(rows) == 2
    assert {r["kpi_id"] for r in rows} == {
        "mcp_gw_tool_call_rps",
        "mcp_gw_tool_call_p95_ms",
    }


def test_format_interesting_changes_rhaiis_style():
    report = _report(
        regressions=[
            {
                "kpi_id": "mcp_gw_tool_call_rps",
                "current": 1100,
                "baseline": 1200,
                "pct": -8.3,
            }
        ]
    )
    text = format_interesting_changes(interesting_results(report))
    assert ":red_circle:" in text
    assert "tool call rps" in text
    assert "dropped 8.3%" in text
    assert "num_servers=1" in text


def test_load_analyze_report_from_artifact_dir(tmp_path: Path, fake_config):
    fake_config(tmp_path)
    _write_report(
        tmp_path,
        _report(
            regressions=[
                {
                    "kpi_id": "mcp_gw_requests_per_second",
                    "current": 100,
                    "baseline": 200,
                    "pct": -50.0,
                }
            ]
        ),
    )
    ctx = NotificationContext(
        status={},
        finish_reason=FINISH_REASON_COMPLETED,
        project_name="mcp_gateway",
        artifact_dir=tmp_path,
    )
    loaded = load_analyze_report(ctx)
    assert loaded is not None
    assert loaded["overall"]["regression_count"] == 1


def test_format_message_regression_headline(tmp_path: Path, fake_config, monkeypatch):
    fake_config(tmp_path)
    monkeypatch.setenv("MCP_GATEWAY_VERSION", "0.7.0")
    _write_report(
        tmp_path,
        _report(
            regressions=[
                {
                    "kpi_id": "mcp_gw_tool_call_rps",
                    "current": 100,
                    "baseline": 200,
                    "pct": -50.0,
                }
            ]
        ),
    )
    ctx = NotificationContext(
        status={
            "caliper_artifacts_export": {
                "backends": {"mlflow": {"run_url": "https://mlflow.example/run/1"}}
            }
        },
        finish_reason=FINISH_REASON_COMPLETED,
        project_name="mcp_gateway",
        artifact_dir=tmp_path,
    )
    msg = format_caliper_slack_message(ctx)
    assert "Performance regressions detected" in msg
    assert "MLflow" in msg
    assert ":red_circle:" in msg
    assert "0.7.0" in msg
    assert "0.6.2" in msg


def test_provider_channel_id(fake_config):
    fake_config()
    assert CaliperSlackProvider().get_channel_id() == "C0BEBS6929L"


def test_load_analyze_report_raises_on_corrupt_json(tmp_path: Path, fake_config):
    fake_config(tmp_path)
    out = tmp_path / "regression_analyze" / "kpi_analyze.json"
    out.parent.mkdir(parents=True)
    out.write_text("{not-json", encoding="utf-8")
    ctx = NotificationContext(
        status={},
        finish_reason=FINISH_REASON_COMPLETED,
        project_name="mcp_gateway",
        artifact_dir=tmp_path,
    )
    with pytest.raises(ValueError, match="not valid JSON"):
        load_analyze_report(ctx)


def test_should_notify_skips_quiet_success(tmp_path: Path, fake_config):
    fake_config(tmp_path)
    _write_report(
        tmp_path,
        {
            "analysis": {
                "status": "PASS",
                "config": {"comparison_keys": ["mcp_gateway_version"]},
            },
            "results": [
                {
                    "kpi_id": "mcp_gw_tool_call_rps",
                    "labels": {},
                    "current_value": {"value": 101, "comparison_keys": {}},
                    "higher_is_better": True,
                    "verdict": "PASS",
                    "details": {
                        "algorithm": "SCALAR_RELATIVE_CHANGE",
                        "baseline_mean": 100,
                        "relative_change": 0.01,
                    },
                }
            ],
            "overall": {
                "verdict": "PASS",
                "regression_count": 0,
                "total_tested": 1,
                "total_skipped": 0,
            },
        },
    )
    ctx = NotificationContext(
        status={},
        finish_reason=FINISH_REASON_COMPLETED,
        project_name="mcp_gateway",
        artifact_dir=tmp_path,
    )
    assert CaliperSlackProvider().should_notify(ctx) is False


def test_censoring_is_reported_as_warning_not_test_failure(tmp_path: Path, fake_config):
    fake_config(tmp_path)
    _write_report(tmp_path, _report())
    ctx = NotificationContext(
        status={"success": True, "censoring_occurred": True},
        finish_reason=FINISH_REASON_COMPLETED_WITH_CENSORING,
        project_name="mcp_gateway",
        artifact_dir=tmp_path,
    )

    message = format_caliper_slack_message(ctx)

    assert ":warning:" in message
    assert "test completed with artifact censoring" in message
    assert "test failed" not in message
    assert CaliperSlackProvider().should_notify(ctx) is True


def test_failed_finish_reason_remains_a_failure(tmp_path: Path, fake_config):
    fake_config(tmp_path)
    ctx = NotificationContext(
        status={"success": False},
        finish_reason="failed",
        project_name="mcp_gateway",
        artifact_dir=tmp_path,
    )

    message = format_caliper_slack_message(ctx)

    assert ":x:" in message
    assert "mcp_gateway test failed" in message


def test_skipped_finish_reason_is_not_a_failure(tmp_path: Path, fake_config):
    fake_config(tmp_path)
    ctx = NotificationContext(
        status={"success": True},
        finish_reason=FINISH_REASON_SKIPPED,
        project_name="ag_praxis",
        artifact_dir=tmp_path,
    )

    message = format_caliper_slack_message(ctx)

    assert ":fast_forward:" in message
    assert "ag_praxis test skipped" in message
    assert "test failed" not in message
    assert CaliperSlackProvider().should_notify(ctx) is True


def test_interesting_changes_support_nested_current_analyzer_rows():
    row = _result_row(
        {
            "kpi_id": "mcp_gw_tool_call_rps",
            "current": 100,
            "baseline": 200,
            "pct": -50.0,
        },
        "REGRESSION",
    )

    text = format_interesting_changes([row])

    assert "dropped 50.0%" in text
    assert "200 → 100" in text


def test_interesting_changes_still_support_legacy_rows():
    row = {
        "kpi_id": "mcp_gw_tool_call_rps",
        "labels": {},
        "current_value": 100,
        "baseline_mean": 200,
        "relative_change_pct": -50.0,
        "higher_is_better": True,
        "verdict": "REGRESSION",
    }

    text = format_interesting_changes([row])

    assert "dropped 50.0%" in text
    assert "200 → 100" in text


def test_read_test_duration_uses_test_phase_not_first_pipeline_phase(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(
        "projects.core.notifications.helpers.get_test_artifacts_root", lambda _context: tmp_path
    )
    durations = {
        "00__ibmcloud-create": "1 hour, 15 minutes, 1 second",
        "03__test": "2 minutes, 54 seconds",
    }
    for step, duration in durations.items():
        timing_file = tmp_path / step / "000__ci_metadata" / "test_duration.yaml"
        timing_file.parent.mkdir(parents=True)
        timing_file.write_text(f"duration:\n  formatted: {duration!r}\n", encoding="utf-8")

    context = NotificationContext(
        status={},
        finish_reason=FINISH_REASON_COMPLETED,
        project_name="mcp_gateway",
        artifact_dir=tmp_path,
    )

    assert read_test_duration(context) == "2 minutes, 54 seconds"


def test_read_test_duration_does_not_use_another_phase_when_test_is_missing(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setattr(
        "projects.core.notifications.helpers.get_test_artifacts_root", lambda _context: tmp_path
    )
    for step in ("00__ibmcloud-create", "01__prepare"):
        timing_file = tmp_path / step / "000__ci_metadata" / "test_duration.yaml"
        timing_file.parent.mkdir(parents=True)
        timing_file.write_text("duration:\n  formatted: unrelated phase\n", encoding="utf-8")

    context = NotificationContext(
        status={},
        finish_reason=FINISH_REASON_COMPLETED,
        project_name="mcp_gateway",
        artifact_dir=tmp_path,
    )

    assert read_test_duration(context) == ""


def test_first_run_groups_current_values_by_numeric_dimension(tmp_path, fake_config):
    project = fake_config(tmp_path)
    project.settings = {
        "notifications.slack.dimension": "agents",
        "notifications.slack.always_send": True,
    }
    rows = [
        {
            "kpi_id": "throughput",
            "unit": "spans/s",
            "verdict": "NO_BASELINE",
            "current_value": {"value": value},
            "labels": {
                "distinct_keys": {"agents": count, "workers": "8"},
                "comparison_keys": {"upstream_ref": "abc123"},
            },
        }
        for count, value in [("1024", 155), ("64", 11)]
    ]
    _write_report(tmp_path, {"overall": {"verdict": "NO_TEST_PERFORMED"}, "results": rows})
    ctx = NotificationContext({}, FINISH_REASON_COMPLETED, "mlflow", artifact_dir=tmp_path)
    provider = CaliperSlackProvider()
    assert provider.should_notify(ctx)
    message = provider.format_message(ctx)
    assert message.index("agents=64") < message.index("agents=1024")
    assert "throughput: 11 spans/s" in message and "155 spans/s" in message
    assert "abc123" in message
    assert "Changes:" not in message and "→" not in message and "workers" not in message
    project.settings["notifications.slack.always_send"] = False
    assert not provider.should_notify(ctx)


@pytest.mark.parametrize("option", ["always_send", "notify_always"])
def test_always_send_quiet_comparison(tmp_path, fake_config, option):
    project = fake_config(tmp_path)
    project.settings[f"notifications.slack.{option}"] = True
    row = _result_row({"kpi_id": "throughput", "baseline": 10, "current": 10, "pct": 0}, "PASS")
    _write_report(tmp_path, {"overall": {"verdict": "PASS"}, "results": [row]})
    ctx = NotificationContext({}, FINISH_REASON_COMPLETED, "demo", artifact_dir=tmp_path)
    provider = CaliperSlackProvider()
    assert provider.should_notify(ctx)
    assert "No significant KPI changes (1 KPI compared)" in provider.format_message(ctx)


def test_partial_matrix_uses_report_units_and_median(tmp_path, fake_config):
    project = fake_config(tmp_path)
    project.settings = {
        "notifications.slack.dimension": "agents",
        "notifications.slack.always_send": True,
    }
    delivery = {
        "kpi_id": "delivery_percent",
        "verdict": "REGRESSION",
        "unit": "%",
        "current_value": {"value": 96},
        "labels": {"distinct_keys": {"agents": "128"}},
        "details": {
            "baseline_median": 98,
            "relative_change": -0.020408,
            "absolute_change": -2,
            "config": {"max_absolute_regression": 1},
        },
    }
    rows = [
        delivery,
        {**delivery, "verdict": "NO_BASELINE", "details": {}, "labels": {"agents": "256"}},
        {
            **delivery,
            "kpi_id": "drain",
            "unit": "s",
            "current_value": {"value": 3},
            "details": {"baseline_median": 0, "relative_change": None, "absolute_change": 3},
        },
        {
            **delivery,
            "kpi_id": "throughput",
            "verdict": "PASS",
            "unit": "spans/s",
            "details": {"baseline_median": 80, "relative_change": 0.2},
        },
    ]
    _write_report(tmp_path, {"results": rows})
    ctx = NotificationContext({}, FINISH_REASON_COMPLETED, "mlflow", artifact_dir=tmp_path)
    message = CaliperSlackProvider().format_message(ctx)
    assert "agents=128" in message and "agents=256" in message
    assert "dropped 2 pp (98.00% → 96.00%)" in message
    assert "increased 3 s (0 s → 3 s)" in message
    assert "improved 20.0% (80 spans/s → 96 spans/s)" in message
    assert "delivery percent: 96.00%" in message


def _chai_settings(project, **overrides):
    project.settings.update(
        {
            "notifications.slack.allow_chai": True,
            "notifications.slack.chai_user_id": "U0CHAI",
            "notifications.slack.chai_prompt": "Investigate this regression",
            **overrides,
        }
    )


def _regression_report():
    return _report(
        regressions=[
            {
                "kpi_id": "latency",
                "current": 200,
                "baseline": 100,
                "pct": 100.0,
            }
        ]
    )


def test_chai_reply_is_added_for_regressions(tmp_path, fake_config):
    project = fake_config(tmp_path)
    _chai_settings(project)
    _write_report(tmp_path, _regression_report())
    ctx = NotificationContext({}, FINISH_REASON_COMPLETED, "mlflow", artifact_dir=tmp_path)

    assert CaliperSlackProvider().extra_thread_replies(ctx) == [
        "Investigate this regression\n\n<@U0CHAI>"
    ]


def test_chai_reply_is_not_added_for_improvements_only(tmp_path, fake_config):
    project = fake_config(tmp_path)
    _chai_settings(project)
    _write_report(
        tmp_path,
        _report(
            improvements=[
                {
                    "kpi_id": "latency",
                    "current": 80,
                    "baseline": 100,
                    "pct": -20.0,
                    "higher_is_better": False,
                }
            ]
        ),
    )
    ctx = NotificationContext({}, FINISH_REASON_COMPLETED, "mlflow", artifact_dir=tmp_path)

    assert CaliperSlackProvider().extra_thread_replies(ctx) == []


@pytest.mark.parametrize("setting", ["chai_prompt", "chai_user_id"])
def test_chai_reply_warns_and_skips_incomplete_config(tmp_path, fake_config, caplog, setting):
    project = fake_config(tmp_path)
    _chai_settings(project, **{f"notifications.slack.{setting}": ""})
    _write_report(tmp_path, _regression_report())
    ctx = NotificationContext({}, FINISH_REASON_COMPLETED, "mlflow", artifact_dir=tmp_path)

    assert CaliperSlackProvider().extra_thread_replies(ctx) == []
    assert "Skipping Chai reply" in caplog.text


def test_chai_reply_is_disabled_by_default(tmp_path, fake_config):
    fake_config(tmp_path)
    _write_report(tmp_path, _regression_report())
    ctx = NotificationContext({}, FINISH_REASON_COMPLETED, "mlflow", artifact_dir=tmp_path)

    assert CaliperSlackProvider().extra_thread_replies(ctx) == []


def test_extra_thread_replies_survive_format_thread_replies_override(
    tmp_path, fake_config, monkeypatch
):
    from projects.core.notifications import provider as provider_module

    class Provider(CaliperSlackProvider):
        def format_thread_replies(self, context):
            return ["details"]

    project = fake_config(tmp_path)
    _chai_settings(project)
    _write_report(tmp_path, _regression_report())
    ctx = NotificationContext({}, FINISH_REASON_COMPLETED, "mlflow", artifact_dir=tmp_path)

    sent = []

    def fake_send(client, message, main_ts=None, channel_id=None, reply_broadcast=False):
        sent.append((message, main_ts))
        return "ts", True

    monkeypatch.setattr(provider_module.slack_api, "send_message", fake_send)
    assert Provider()._post_thread_replies(
        object(), ctx, thread_ts="123.456", channel_id="C123", dry_run=False
    )
    assert sent == [
        ("details", "123.456"),
        ("Investigate this regression\n\n<@U0CHAI>", "123.456"),
    ]
