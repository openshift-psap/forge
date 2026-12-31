"""RHAIIS regression analysis and agent analysis helpers."""

from __future__ import annotations

import logging
import os
import tempfile
from pathlib import Path
from uuid import uuid4

from projects.core.library import env

logger = logging.getLogger(__name__)


def _notify_comparison_outcome(
    analysis_result: dict,
    *,
    model: str,
    accelerator: str,
    job_id: str,
    tp: str = "",
    dp: str = "",
    report_url: str = "",
) -> None:
    """Send a comparison notification; make delivery failures visible in CI."""
    from projects.core.library import ci, config
    from projects.rhaiis.postprocess.regression import send_regression_notification

    try:
        sent = send_regression_notification(
            analysis_result,
            model=model,
            accelerator=accelerator,
            job_id=job_id,
            slack_user=config.project.get_config("tests.rhaiis.slack_user", ""),
            owner=config.project.get_config("ci_job.owner", "") or "",
            notification_vault="psap-forge-notifications",
            report_url=report_url,
            tp=tp,
            dp=dp,
        )
        error = "" if sent else "Slack notification was not delivered"
    except Exception as exc:
        logger.exception("Could not send comparison notification")
        sent = False
        error = str(exc)

    if sent:
        return

    if not ci.add_notification_file(
        "comparison-notification-failed",
        f"The RHAIIS comparison notification could not be sent: {error}",
    ):
        logger.error("Could not create the comparison-notification-failed notification")


def _notify_comparison_skipped(
    reason: str,
    *,
    model: str,
    accelerator: str,
    job_id: str,
    tp: str = "",
    dp: str = "",
) -> None:
    """Report a comparison that could not run (credentials, S3, data issues)."""
    from projects.core.library import config

    _notify_comparison_outcome(
        {
            "status": "skipped",
            "reason": reason,
            "current_version": config.project.get_config("tests.rhaiis.version", ""),
            "compare_version": config.project.get_config("tests.rhaiis.compare_version", ""),
        },
        model=model,
        accelerator=accelerator,
        job_id=job_id,
        tp=tp,
        dp=dp,
    )


def _fetch_consolidated_csv_to_temp(
    *,
    versions: list[str] | None = None,
    model: str | None = None,
    accelerator: str | None = None,
) -> tuple[str | None, str | None, bool]:
    """Fetch baseline/consolidated dashboard rows into a temporary CSV file.

    Returns ``(csv_path, error_message, is_missing_credentials)``. Uses
    PostgreSQL when ``caliper.postprocess.csv_dashboard.backend == "postgres"``,
    otherwise falls back to downloading the consolidated CSV from S3.
    """
    from projects.core.library import config

    csv_dashboard_cfg = config.project.get_config("caliper.postprocess.csv_dashboard", {}) or {}
    backend = str(csv_dashboard_cfg.get("backend", "s3")).strip().lower()

    if backend == "postgres":
        from projects.caliper.cli.postgres_dashboard import (
            export_table_to_csv,
            load_postgres_credentials,
        )

        pg_cfg = csv_dashboard_cfg.get("postgres", {}) or {}
        vault_name = pg_cfg.get("vault", "psap-forge-dashboard-postgres")
        credentials_file = pg_cfg.get("credentials_file", "postgres.yaml")
        instance = pg_cfg.get("instance")

        if load_postgres_credentials(vault_name, credentials_file, instance=instance) is None:
            return (
                None,
                "PostgreSQL credentials are not available; cannot query dashboard database",
                True,
            )

        with tempfile.NamedTemporaryFile(suffix=".csv", delete=False) as tmp:
            consolidated_path = tmp.name

        try:
            export_table_to_csv(
                Path(consolidated_path),
                dataset=csv_dashboard_cfg.get("dataset", "rhaiis"),
                vault_name=vault_name,
                credentials_file=credentials_file,
                instance=instance,
                versions=versions,
                model=model,
                accelerator=accelerator,
            )
            return consolidated_path, None, False
        except Exception as exc:
            if os.path.exists(consolidated_path):
                os.unlink(consolidated_path)
            return None, str(exc), False

    from projects.caliper.cli.s3_export import create_s3_client, get_aws_credentials

    s3_cfg = config.project.get_config("rhaiis.s3", {}) or {}
    s3_bucket = s3_cfg.get("bucket", "")
    s3_key = csv_dashboard_cfg.get("s3_key", "")
    vault_name = s3_cfg.get("vault", "")
    credentials_file = s3_cfg.get("credentials_file", "aws.credentials")

    credentials_path = get_aws_credentials(vault_name, credentials_file)
    if not credentials_path:
        return None, "AWS credentials are not available; cannot read the consolidated CSV", True

    with tempfile.NamedTemporaryFile(suffix=".csv", delete=False) as tmp:
        consolidated_path = tmp.name
    try:
        s3 = create_s3_client(credentials_path)
        s3.download_file(s3_bucket, s3_key, consolidated_path)
        return consolidated_path, None, False
    except Exception as exc:
        if os.path.exists(consolidated_path):
            os.unlink(consolidated_path)
        return None, str(exc), False


def run_standalone_analysis(
    model_cfg: dict,
    accelerator_key: str,
    engine_args: dict,
    *,
    run_uuid: str = "",
    restrict_profiles: list[str] | None = None,
) -> None:
    """Run regression check + agent analysis using existing dashboard data (no new benchmark)."""
    from projects.core.library import config

    version = config.project.get_config("tests.rhaiis.version", "")
    compare_version = config.project.get_config("tests.rhaiis.compare_version", "")
    if not version or not compare_version:
        logger.info("Standalone analysis skipped: version or compare_version not configured")
        return

    accelerator = (
        accelerator_key.split("_")[0].upper() if "_" in accelerator_key else accelerator_key.upper()
    )
    model_id = model_cfg.get("hf_model_id", "")
    tp = str(
        engine_args.get("tensor-parallel-size")
        or engine_args.get("tp-size")
        or engine_args.get("tp_size")
        or 1
    )
    dp = str(engine_args.get("data-parallel-size") or engine_args.get("dp-size") or "")

    consolidated_path = None
    current_csv_path = None
    try:
        import pandas as pd

        consolidated_path, fetch_err, missing_creds = _fetch_consolidated_csv_to_temp(
            versions=[version],
            model=model_id,
            accelerator=accelerator,
        )
        if missing_creds:
            logger.warning("%s, skipping standalone analysis", fetch_err)
            _notify_comparison_skipped(
                fetch_err or "Credentials are not available",
                model=model_id,
                accelerator=accelerator,
                job_id=run_uuid,
                tp=tp,
                dp=dp,
            )
            return
        if fetch_err or not consolidated_path:
            raise RuntimeError(fetch_err or "Failed to load consolidated dashboard data")

        df = pd.read_csv(consolidated_path, on_bad_lines="warn")
        for col in df.columns:
            if df[col].dtype == object:
                df[col] = df[col].str.strip()

        current_rows = df[
            (df["version"] == version)
            & (df["model"] == model_id)
            & (df["accelerator"] == accelerator)
            & (pd.to_numeric(df["TP"], errors="coerce").fillna(-1).astype(int).astype(str) == tp)
        ]

        if current_rows.empty:
            logger.warning(
                "No data found for version=%s, model=%s, accelerator=%s, TP=%s",
                version,
                model_id,
                accelerator,
                tp,
            )
            _notify_comparison_skipped(
                f"No data in dashboard store for version={version}, "
                f"model={model_id}, accelerator={accelerator}, TP={tp}",
                model=model_id,
                accelerator=accelerator,
                job_id=run_uuid,
                tp=tp,
                dp=dp,
            )
            return

        with tempfile.NamedTemporaryFile(mode="w", suffix=".csv", delete=False) as tmp:
            current_csv_path = tmp.name
            current_rows.to_csv(tmp, index=False)

        logger.info("Standalone analysis: found %d rows for version=%s", len(current_rows), version)
        run_regression_check(
            current_csv_path,
            compare_version,
            version,
            model_cfg,
            accelerator,
            run_uuid=run_uuid,
            restrict_profiles=restrict_profiles,
            engine_args=engine_args,
        )
    except Exception as e:
        logger.exception("Standalone analysis failed")
        _notify_comparison_outcome(
            {
                "status": "failed",
                "error": f"Standalone analysis failed: {e}",
                "current_version": version,
                "compare_version": compare_version,
            },
            model=model_id,
            accelerator=accelerator,
            job_id=run_uuid,
            tp=tp,
            dp=dp,
        )
    finally:
        if consolidated_path and os.path.exists(consolidated_path):
            os.unlink(consolidated_path)
        if current_csv_path and os.path.exists(current_csv_path):
            os.unlink(current_csv_path)


def run_regression_check(
    csv_path,
    compare_version: str,
    current_version: str,
    model_cfg: dict,
    accelerator: str,
    *,
    run_uuid: str = "",
    restrict_profiles: list[str] | None = None,
    engine_args: dict | None = None,
) -> None:
    from projects.core.library import config
    from projects.rhaiis.postprocess.regression import METRICS, PROFILE_MAP, run_regression_analysis

    _ea = engine_args or {}
    tp = _ea.get("tensor-parallel-size") or _ea.get("tp-size") or _ea.get("tp_size") or ""
    dp = _ea.get("data-parallel-size") or _ea.get("dp-size") or ""
    model_id = model_cfg.get("hf_model_id", "")

    consolidated_path, fetch_err, missing_creds = _fetch_consolidated_csv_to_temp(
        versions=[compare_version],
        model=model_id,
        accelerator=accelerator,
    )
    if missing_creds:
        logger.warning("%s, skipping regression analysis", fetch_err)
        _notify_comparison_skipped(
            fetch_err or "Credentials are not available",
            model=model_id,
            accelerator=accelerator,
            job_id=run_uuid,
            tp=str(tp),
            dp=str(dp),
        )
        return
    if fetch_err or not consolidated_path:
        logger.warning(
            "Could not load consolidated dashboard data for regression check: %s", fetch_err
        )
        _notify_comparison_skipped(
            f"Could not load consolidated dashboard data: {fetch_err}",
            model=model_id,
            accelerator=accelerator,
            job_id=run_uuid,
            tp=str(tp),
            dp=str(dp),
        )
        return

    try:
        output_file = Path(env.ARTIFACT_DIR) / "regression_analysis.json"
        analysis = run_regression_analysis(
            current_csv_path=Path(str(csv_path)),
            consolidated_csv_path=Path(consolidated_path),
            compare_version=compare_version,
            current_version=current_version,
            output_file=output_file,
            profile_map=PROFILE_MAP,
            metrics=METRICS,
            restrict_profiles=restrict_profiles,
        )

        report_url = ""
        if analysis.get("regression_count", 0) > 0 or analysis.get("improvement_count", 0) > 0:
            agent_cfg = config.project.get_config("rhaiis.agent_analysis", {})
            if agent_cfg.get("enabled", False):
                report_url = run_agent_analysis(
                    analysis,
                    model_cfg,
                    accelerator,
                    current_version,
                    compare_version,
                    run_uuid,
                    severity_threshold=agent_cfg.get("severity_threshold", 10),
                    engine_args=engine_args,
                )

        _notify_comparison_outcome(
            analysis,
            model=model_cfg.get("hf_model_id", ""),
            accelerator=accelerator,
            job_id=run_uuid,
            tp=str(tp),
            dp=str(dp),
            report_url=report_url,
        )
    except Exception:
        logger.warning("Regression analysis failed; continuing", exc_info=True)
    finally:
        if consolidated_path and os.path.exists(consolidated_path):
            os.unlink(consolidated_path)


def run_agent_analysis(
    analysis: dict,
    model_cfg: dict,
    accelerator: str,
    current_version: str,
    compare_version: str,
    run_uuid: str,
    *,
    severity_threshold: int = 10,
    engine_args: dict | None = None,
) -> str:
    """Request AI agent analysis for significant regressions and improvements.

    Returns report URL or empty string.
    """
    from projects.core.library import ci, config, vault
    from projects.rhaiis.postprocess.agent import (
        AGENT_SEVERITY_THRESHOLD,
        build_pr_followup_prompt,
        check_agent_connectivity,
        markdown_to_html,
        request_agent_analysis,
        send_followup,
        validate_pr_analysis_scope,
    )

    threshold = severity_threshold or AGENT_SEVERITY_THRESHOLD
    severe = [r for r in analysis.get("regressions", []) if abs(r["pct_diff"]) > threshold]
    notable_improvements = [
        r for r in analysis.get("improvements", []) if abs(r["pct_diff"]) > threshold
    ]
    if not severe and not notable_improvements:
        logger.info(
            "No severe regressions or improvements (>%d%%), skipping agent analysis", threshold
        )
        return ""

    endpoint_path = vault.get_vault_content_path("psap-forge-rhaiis-agent-analysis", "agent-url")
    try:
        if endpoint_path is None or not endpoint_path.is_file():
            raise FileNotFoundError("agent endpoint secret content is unavailable")
        agent_url = endpoint_path.read_text(encoding="utf-8").strip()
        if not agent_url:
            raise ValueError("agent endpoint secret content is empty")
    except (OSError, ValueError):
        logger.error("Agent analysis endpoint is missing or unreadable in its configured vault")
        ci.add_notification_file(
            "rhaiis-agent-endpoint-unavailable",
            "RHAIIS agent analysis is enabled, but its endpoint URL could not be read "
            "from the configured secret.",
        )
        return ""

    ok, detail = check_agent_connectivity(agent_url)
    if not ok:
        logger.warning("Agent health check failed, skipping analysis: %s", detail)
        ci.add_notification_file(
            "rhaiis-agent-unreachable",
            "RHAIIS agent analysis was skipped because the configured endpoint "
            "health check failed.",
        )
        return ""

    ea = engine_args or {}
    tp = str(ea.get("tensor-parallel-size") or ea.get("tp-size") or ea.get("tp_size") or 1)
    model = model_cfg.get("hf_model_id", "")
    agent_model = config.project.get_config("rhaiis.agent_analysis.model")
    thinking_level = config.project.get_config(
        "rhaiis.agent_analysis.thinking_level", None, warn=False
    )
    thread_id = f"forge-rhaiis-{uuid4().hex}"
    logger.info("Using agent thread %s for job %s", thread_id, run_uuid)

    agent_response = request_agent_analysis(
        model=model,
        agent_model=agent_model,
        thinking_level=thinking_level,
        accelerator=accelerator,
        current_version=current_version,
        compare_version=compare_version,
        tp=tp,
        severe_regressions=severe,
        job_id=run_uuid,
        improvements=notable_improvements or None,
        agent_url=agent_url,
        thread_id=thread_id,
    )
    if not agent_response:
        ci.add_notification_file(
            "rhaiis-agent-analysis-empty",
            "RHAIIS agent analysis did not return a usable response; see the job logs.",
        )
        return ""

    pr_prompt = build_pr_followup_prompt(
        current_version,
        compare_version,
        job_id=run_uuid,
        model=model,
        accelerator=accelerator,
        tp=tp,
    )
    pr_response = send_followup(
        message=pr_prompt,
        job_id=run_uuid,
        agent_url=agent_url,
        agent_model=agent_model,
        thinking_level=thinking_level,
        thread_id=thread_id,
    )
    pr_analysis = None
    pr_warning = None
    if pr_response:
        pr_analysis, issue = validate_pr_analysis_scope(
            pr_response,
            job_id=run_uuid,
            model=model,
            accelerator=accelerator,
            tp=tp,
        )
        if issue:
            logger.error("PR analysis omitted for job %s: %s", run_uuid, issue)
            ci.add_notification_file(
                "rhaiis-pr-analysis-scope",
                "Related PR analysis was omitted because its job, model, or TP scope "
                "could not be verified. Inspect the agent follow-up trace.",
            )
            pr_warning = "PR analysis was omitted because it did not match this report's scope."
    else:
        ci.add_notification_file(
            "rhaiis-pr-analysis-unavailable",
            "Related PR analysis did not return a response. Inspect the agent follow-up trace.",
        )
        pr_warning = "PR analysis was unavailable for this job."

    html_content = markdown_to_html(
        agent_response,
        run_uuid,
        model,
        current_version,
        compare_version,
        regressions=analysis.get("regressions", []),
        improvements=analysis.get("improvements", []),
        pr_analysis=pr_analysis,
        pr_warning=pr_warning,
    )
    html_path = Path(env.ARTIFACT_DIR) / f"agent_analysis_{run_uuid}.html"
    html_path.write_text(html_content, encoding="utf-8")
    logger.info("Agent analysis saved to %s", html_path)

    try:
        from projects.caliper.cli.s3_export import create_s3_client, get_aws_credentials

        s3_cfg = config.project.get_config("rhaiis.s3", {})
        vault_name = s3_cfg.get("vault", "")
        credentials_file = s3_cfg.get("credentials_file", "aws.credentials")
        credentials_path = get_aws_credentials(vault_name, credentials_file)
        if credentials_path:
            s3 = create_s3_client(credentials_path)
            s3_bucket = s3_cfg.get("bucket", "")
            s3_key = f"reports/rhaiis/{run_uuid}_analysis.html"
            s3.upload_file(
                str(html_path),
                s3_bucket,
                s3_key,
                ExtraArgs={"ContentType": "text/html"},
            )
            report_url = s3.generate_presigned_url(
                "get_object",
                Params={"Bucket": s3_bucket, "Key": s3_key},
                ExpiresIn=2592000,
            )
            logger.info("Agent analysis uploaded to S3, presigned URL generated")
            return report_url
    except Exception:
        logger.warning("Failed to upload agent analysis to S3; continuing", exc_info=True)

    return ""
