#!/usr/bin/env python3

"""
On Failure Agent - An agent that handles failure scenarios using LangChain

This agent analyzes FORGE test failures by processing FAILURE files and execution logs.
It supports DSL toolbox logs (task.log).

This agent provides:
- LangChain-based model interaction
- Programmatic interface for other Python modules
- Click CLI for manual triggering
- Artifact directory processing
- Structured analysis extraction
- Task failure pattern recognition ("==> TASK FAILED:" in DSL logs)

Example usage:
    from projects.core.agentic_review.on_failure import run_on_failure_agent, get_failure_explanations

    # Full analysis with metadata
    result = run_on_failure_agent(Path("/path/to/artifacts"))
    for analysis in result['analyses']:
        structured = analysis['structured_analysis']
        print(f"Root Cause: {structured['root_cause']}")
        print(f"Failed Step: {structured['failed_step']}")

    # Simplified - just structured explanations
    explanations = get_failure_explanations(Path("/path/to/artifacts"))
    for exp in explanations:
        print(f"Root Cause: {exp['root_cause']}")
        print(f"Failed Step: {exp['failed_step']}")
"""

import functools
import json
import logging
import os
import re
import sys
import tempfile
import traceback
import warnings
from datetime import datetime
from pathlib import Path

import click
import yaml

from projects.core.agentic_review.analysis_utils import extract_structured_analysis
from projects.core.agentic_review.artifact_processing import (
    find_execution_logs,
    find_failure_files,
    list_all_files_in_artifact_dir,
    read_execution_log_errors,
    read_failure_and_ansible_log,
    read_failure_and_log,
    read_failures_file,
    read_run_log,
)
from projects.core.agentic_review.failure_review.cli import cli
from projects.core.agentic_review.failure_review.report import (
    generate_html_report,
    text_to_code_block,
)
from projects.core.agentic_review.review.hard_disable import AGENTS_HARD_DISABLED
from projects.core.agentic_review.review.models import create_llm_client, load_model_config
from projects.core.library import ci as ci_lib
from projects.core.library import config, env

from .queries import (
    FailureAnalysisQueries,
    execute_query_sequence,
)

# Check for optional agentic dependencies
_AGENTIC_AVAILABLE = True
_MISSING_PACKAGES = []

try:
    import httpx
except ImportError:
    _AGENTIC_AVAILABLE = False
    _MISSING_PACKAGES.append("httpx")

try:
    import urllib3
except ImportError:
    _AGENTIC_AVAILABLE = False
    _MISSING_PACKAGES.append("urllib3")

try:
    from langchain_core.messages import HumanMessage
except ImportError:
    _AGENTIC_AVAILABLE = False
    _MISSING_PACKAGES.append("langchain_core")


def _is_agentic_dependencies_available():
    """Check if required agentic dependencies are available"""
    if not _AGENTIC_AVAILABLE:
        logger.error(
            f"🤖 Agentic processing disabled - missing packages: {', '.join(_MISSING_PACKAGES)}"
        )
        return False
    return True


@config.requires(
    agentic_enabled="agentic_review.enabled",
    failure_review_enabled="agentic_review.failure_review.enabled",
    model_key="agentic_review.model_key",
    vault_name="agentic_review.vault_name",
    vault_content="agentic_review.vault_content",
)
def _get_agentic_config(_cfg):
    """Get agentic configuration using @config.requires decorator"""
    return _cfg


logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")

# Suppress HTTP request logging
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("openai").setLevel(logging.WARNING)
logging.getLogger("langchain_openai").setLevel(logging.WARNING)

logger = logging.getLogger(__name__)


def agent_review_on_failure(func):
    """
    Decorator to automatically trigger failure agent when CI command fails.

    Usage:
        @main.command()
        @click.pass_context
        @ci_lib.safe_ci_entrypoint
        @agent_review_on_failure
        def test(ctx) -> int:
            return test_toolbox_run()
    """

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        function_name = func.__name__

        # Hard kill-switch: the LiteMaas endpoint is going EOL, the agents must not
        # run whatever the project configuration says (Refs #565)
        if AGENTS_HARD_DISABLED:
            logger.debug(
                f"🤖 Agents hard-disabled (LiteMaas endpoint EOL, Refs #565)"
                f" - skipping agent review for '{function_name}'"
            )
            return func(*args, **kwargs)

        # Check if agentic dependencies are available
        if not _is_agentic_dependencies_available():
            return func(*args, **kwargs)

        # Check if agentic processing is enabled
        if config.project is not None:
            agentic_config = _get_agentic_config()
            if not agentic_config.agentic_enabled:
                logger.info(
                    f"🤖 Agentic processing disabled - skipping agent review for '{function_name}'"
                )
                return func(*args, **kwargs)
            if not agentic_config.failure_review_enabled:
                logger.info(
                    f"🤖 On-failure agent disabled - skipping agent review for '{function_name}'"
                )
                return func(*args, **kwargs)

        logger.info(f"🤖 Agent review enabled for CI command: {function_name}")

        try:
            result = func(*args, **kwargs)
        except Exception as e:
            logger.info(
                f"🤖 Exception in CI command '{function_name}': {e} ==> triggering failure agent"
            )
            _try_run_agent_on_exception(e)
            raise e

        # Normalize the return value: CI phase functions may return None, 0 (scalar
        # convention), or a (exit_code, ExitCategory, reason) tuple, which
        # safe_ci_entrypoint/_run_ci_function would normalize after us.
        # A zero exit code means the phase did not fail: the category then only
        # distinguishes SUCCESS / WARNING / SKIPPED, all non-fatal outcomes.
        if isinstance(result, tuple) and len(result) == 3:
            exit_code = result[0]
        else:
            exit_code = result
        succeeded = exit_code in (0, None)

        # Success - no agent needed
        if succeeded:
            logger.info(f"✅ CI command '{function_name}' succeeded - no agent review needed")
            return result

        # Failure - run agent
        logger.info(
            f"❌ CI command '{function_name}' failed with exit code {result} ==> triggering failure agent"
        )
        _run_agent_and_log_results()
        return result

    return wrapper


def _get_artifact_dir_with_failures():
    """Get and validate artifact directory, checking for FAILURE files"""
    artifact_dir_env = os.environ.get("ARTIFACT_DIR")
    if not artifact_dir_env:
        logger.warning("🤖 ARTIFACT_DIR not set - cannot run failure agent")
        return None

    artifact_dir = Path(artifact_dir_env)
    if not artifact_dir.exists():
        logger.warning(
            f"🤖 Artifact directory not found: {artifact_dir} - cannot run failure agent"
        )
        return None

    # Check for FAILURE files
    failure_files = list(artifact_dir.glob("**/FAILURE.txt"))
    if not failure_files:
        return None

    logger.info(f"🤖 Found {len(failure_files)} FAILURE file(s) - agent review will proceed")
    return artifact_dir


def _run_agent_and_log_results():
    """Run failure agent and log results"""
    artifact_dir = _get_artifact_dir_with_failures()
    if not artifact_dir:
        logger.info("🤖 No FAILURE.txt files found - agent review not needed")
        return

    logger.info(f"🤖 Running failure agent on: {artifact_dir}")
    try:
        agent_result = run_on_failure_agent(artifact_dir, verbose=False)
        _log_agent_results(agent_result)
    except Exception as agent_error:
        logger.error(f"🤖 Exception while running failure agent: {agent_error}")


def _log_agent_results(agent_result):
    """Log agent analysis results"""
    if agent_result.get("status") != "success":
        logger.error(f"🤖 Agent analysis failed: {agent_result.get('error', 'unknown error')}")
        return

    failures_found = agent_result.get("failures_found", 0)
    successful_analyses = agent_result.get("successful_analyses", 0)
    logger.info(
        f"🤖 Agent analysis complete: {failures_found} failures found, {successful_analyses} successfully analyzed"
    )

    # Log key findings
    analyses = agent_result.get("analyses", [])
    for i, analysis in enumerate(analyses, 1):
        if analysis.get("status") == "success":
            _log_single_analysis(analysis, i)
        else:
            logger.warning(
                f"🤖 Failure #{i}: Agent analysis failed - {analysis.get('error', 'unknown error')}"
            )


def _log_single_analysis(analysis, index):
    """Log a single analysis result"""
    structured = analysis.get("structured_analysis", {})
    failure_dir = analysis.get("failure_dir", "unknown")

    logger.info(f"🤖 Failure #{index} ({failure_dir}):")
    if structured.get("root_cause"):
        logger.info(f"   🔍 Root Cause: {structured['root_cause']}")
    if structured.get("failed_step"):
        logger.info(f"   ❌ Failed Step: {structured['failed_step']}")


def _try_run_agent_on_exception(e):
    """Try to run agent when CI command throws exception"""
    artifact_dir = _get_artifact_dir_with_failures()
    if artifact_dir:
        try:
            logger.info("🤖 Running failure agent after exception")
            run_on_failure_agent(artifact_dir, verbose=False)
        except Exception as agent_error:
            logger.error(f"🤖 Exception while running failure agent: {agent_error}")
        return

    _run_agent_on_exception(e)


def _run_agent_on_exception(e):
    """Run the failure agent on the exception itself.

    Used when the CI command raised before any FAILURE.txt file was written:
    the exception message and traceback become the failure under analysis.
    """
    base_artifact_dir = env.BASE_ARTIFACT_DIR

    try:
        logger.info("🤖 No FAILURE.txt found - running failure agent on the exception itself")
        agent_result = run_on_exception_agent(e, base_artifact_dir, verbose=False)
        _log_agent_results(
            {
                "status": agent_result.get("status"),
                "failures_found": 1,
                "successful_analyses": int(agent_result.get("status") == "success"),
                "analyses": [agent_result],
            }
        )
    except Exception as agent_error:
        logger.error(f"🤖 Exception while running failure agent: {agent_error}")


def _read_requested_files(
    failure_dir: Path, base_artifact_dir: Path, requested_files: list[str]
) -> tuple[dict[str, str], dict[str, str]]:
    """
    Read content of requested files from failure directory or base artifact directory

    Args:
        failure_dir: Specific failure directory path (where FAILURE and task.log are)
        base_artifact_dir: Base artifact directory path
        requested_files: List of relative file paths to read

    Returns:
        Tuple of (file_contents_dict, full_paths_dict) where:
        - file_contents_dict: maps relative paths to their content
        - full_paths_dict: maps relative paths to their absolute paths where found
    """
    file_contents = {}
    full_paths = {}

    for file_path in requested_files:
        try:
            found = False

            # Try relative to failure directory first
            failure_path = failure_dir / file_path
            if failure_path.exists() and failure_path.is_file():
                with open(failure_path, encoding="utf-8", errors="replace") as f:
                    content = f.read()
                    file_contents[file_path] = content
                    full_paths[file_path] = str(failure_path.resolve())
                    logger.info(
                        f"📄 Read requested file: {file_path} ({len(content)} chars) from failure dir"
                    )
                    found = True

            # If not found in failure dir, try base artifact directory
            if not found:
                base_path = base_artifact_dir / file_path
                if base_path.exists() and base_path.is_file():
                    with open(base_path, encoding="utf-8", errors="replace") as f:
                        content = f.read()
                        file_contents[file_path] = content
                        full_paths[file_path] = str(base_path.resolve())
                        logger.info(
                            f"📄 Read requested file: {file_path} ({len(content)} chars) from base dir"
                        )
                        found = True

            if not found:
                file_contents[file_path] = (
                    f"FILE NOT FOUND: {file_path} (searched in {failure_dir.name}/ and base artifact dir)"
                )
                full_paths[file_path] = f"NOT FOUND: {file_path}"
                logger.warning(
                    f"📄 Requested file not found: {file_path} in either {failure_dir.name}/ or base dir"
                )

        except Exception as e:
            file_contents[file_path] = f"ERROR READING FILE: {e}"
            full_paths[file_path] = f"ERROR: {file_path}"
            logger.error(f"📄 Error reading requested file {file_path}: {e}")

    return file_contents, full_paths


def _generate_unique_failure_review_path(base_artifact_dir: Path, failure_dir_name: str) -> Path:
    """
    Generate a unique path for FAILURE_REVIEW file in notifications directory, adding suffix if file already exists

    Args:
        base_artifact_dir: Base artifact directory path
        failure_dir_name: Name of the failure directory

    Returns:
        Unique path for the FAILURE_REVIEW file in 000__ci_metadata/notifications/
    """
    # Create notifications directory
    notifications_dir = ci_lib.get_ci_metadata_dir_location() / "notifications"
    notifications_dir.mkdir(parents=True, exist_ok=True)

    base_filename = f"090__FAILURE_REVIEW_{failure_dir_name}.txt"

    # Check for existing files and add suffix if needed
    failure_review_path = notifications_dir / base_filename
    counter = 1
    while failure_review_path.exists():
        counter += 1
        filename_parts = base_filename.rsplit(".txt", 1)
        failure_review_filename = f"{filename_parts[0]}_{counter}.txt"
        failure_review_path = notifications_dir / failure_review_filename

    return failure_review_path


def analyze_single_failure_multi_query(
    failure_data: dict,
    llm,
    base_artifact_dir: Path,
    verbose: bool = False,
    generate_html: bool = True,
    failure_index: int = 0,
) -> dict:
    """
    Analyze a single failure using multiple focused LLM queries

    This approach breaks down the analysis into specific focused queries:
    1. Initial categorization and identification
    2. Root cause analysis
    3. Failed step breakdown
    4. Fix recommendations
    5. Synthetic summary
    6. Full technical analysis

    Args:
        failure_data: Dictionary with failure and execution log content
        llm: LangChain LLM client
        base_artifact_dir: Base artifact directory path for resolving file paths
        verbose: Whether to show verbose output during analysis
        generate_html: Whether to generate HTML report (default: True)

    Returns:
        Analysis result dictionary with all query results
    """
    logger.info(f"Multi-query analysis for: {failure_data['failure_dir']}")

    # Get list of available files from both failure directory and base artifact directory
    failure_dir = Path(failure_data["failure_dir"])
    failure_files = list_all_files_in_artifact_dir(failure_dir)
    base_files = list_all_files_in_artifact_dir(base_artifact_dir)

    # Combine files, prioritizing failure dir files and avoiding duplicates
    all_files = failure_files.copy()
    for base_file in base_files:
        if base_file not in all_files:
            all_files.append(base_file)

    logger.info(
        f"📂 Found {len(failure_files)} files in failure dir, {len(base_files)} in base dir"
    )
    relevant_files = []

    # Prioritize files likely to be useful for failure analysis
    high_priority_patterns = [
        "_description.txt",
        "description.txt",
        ".yaml",
        ".yml",
        "endpoint.url",
        ".log",
        "agent.md",
    ]
    medium_priority_patterns = [".json", ".conf", ".cfg", ".sh", ".py"]
    low_priority_patterns = [".txt"]

    # Sort files by priority for failure analysis
    high_priority = []
    medium_priority = []
    low_priority = []

    for file_path in all_files:
        file_lower = file_path.lower()

        # Skip the main failure file and task.log as they're already included
        if file_path.endswith("FAILURE.txt") or file_path.endswith("task.log"):
            continue

        if any(pattern in file_lower for pattern in high_priority_patterns):
            high_priority.append(file_path)
        elif any(pattern in file_lower for pattern in medium_priority_patterns):
            medium_priority.append(file_path)
        elif any(pattern in file_lower for pattern in low_priority_patterns):
            low_priority.append(file_path)

    # Combine with priority order, limit to avoid overwhelming the prompt
    available_files = (high_priority[:10] + medium_priority[:5] + low_priority[:5])[:15]
    logger.info(f"📋 Prioritized {len(available_files)} files for LLM analysis")
    if available_files:
        logger.info(
            f"📋 Available files: {', '.join(available_files[:5])}{'...' if len(available_files) > 5 else ''}"
        )

    try:
        # Track files being consumed
        investigated_files = []

        # Add initially consumed files (convert to paths relative to base_artifact_dir)
        if failure_data.get("failure_file"):
            failure_file_path = Path(failure_data["failure_file"])
            try:
                relative_path = failure_file_path.relative_to(base_artifact_dir)
                investigated_files.append(str(relative_path))
            except ValueError:
                # If file is not under base_artifact_dir, use absolute path
                investigated_files.append(str(failure_file_path))

        if failure_data.get("log_file") and failure_data["log_file"] != "No log file found":
            log_file_path = Path(failure_data["log_file"])
            try:
                relative_path = log_file_path.relative_to(base_artifact_dir)
                investigated_files.append(str(relative_path))
            except ValueError:
                investigated_files.append(str(log_file_path))

        if (
            failure_data.get("agent_md_content")
            and failure_data.get("agent_md_file") != "No AGENT.md file found"
        ):
            agent_md_path = Path(failure_data["agent_md_file"])
            try:
                relative_path = agent_md_path.relative_to(base_artifact_dir)
                investigated_files.append(str(relative_path))
                logger.info(f"📋 Including AGENT.md file in analysis: {relative_path}")
            except ValueError:
                investigated_files.append(str(agent_md_path))
                logger.info(f"📋 Including AGENT.md file in analysis: {agent_md_path}")

        # Initialize query handler with failure data and available files
        queries_handler = FailureAnalysisQueries(failure_data, available_files)

        # Create file reader callback for the query executor
        def file_reader_callback(requested_file_list):
            # Search in both failure directory and base artifact directory
            failure_dir = Path(failure_data["failure_dir"])
            file_contents, full_paths = _read_requested_files(
                failure_dir, base_artifact_dir, requested_file_list
            )

            # Store full paths for later use in tracking
            if not hasattr(queries_handler, "file_full_paths"):
                queries_handler.file_full_paths = {}
            queries_handler.file_full_paths.update(full_paths)

            return file_contents

        # Execute the full sequence of queries with file reading capability
        execution_result = execute_query_sequence(
            queries_handler, llm, verbose, file_reader_callback
        )

        analysis_results = execution_result["analysis_results"]
        queries_and_responses = execution_result["queries_and_responses"]
        requested_files = execution_result.get("files_requested", [])

        if requested_files:
            # Remove duplicates while preserving order
            unique_files = list(dict.fromkeys(requested_files))
            logger.info(f"📋 Queries requested and processed files: {unique_files}")

            # Update investigated files list with successfully read files (using full paths relative to base_artifact_dir)
            if hasattr(queries_handler, "requested_file_contents") and hasattr(
                queries_handler, "file_full_paths"
            ):
                file_contents = queries_handler.requested_file_contents
                full_paths = queries_handler.file_full_paths

                for f in unique_files:
                    if (
                        f in file_contents
                        and not file_contents[f].startswith("FILE NOT FOUND")
                        and not file_contents[f].startswith("ERROR READING")
                    ):
                        # Use the full path and make it relative to base_artifact_dir
                        full_path = full_paths.get(f, f)
                        if full_path.startswith(("NOT FOUND:", "ERROR:")):
                            continue

                        try:
                            full_path_obj = Path(full_path)
                            relative_path = full_path_obj.relative_to(base_artifact_dir)
                            investigated_files.append(str(relative_path))
                        except ValueError:
                            # If file is not under base_artifact_dir, add as-is
                            investigated_files.append(f)
        else:
            logger.info("📋 No additional files were requested by the analysis queries")

        # Add file tracking information to each query response
        for resp in queries_and_responses:
            resp["files_available"] = available_files.copy()
            resp["files_consumed"] = investigated_files.copy()
            resp["files_requested"] = requested_files.copy()

        # Create structured analysis in the expected format
        # Use final synthetic summary if available, otherwise fallback to regular synthetic summary
        final_summary = analysis_results.get("synthetic_summary_final") or analysis_results.get(
            "synthetic_summary", ""
        )

        structured_analysis = {
            "root_cause": analysis_results.get("root_cause", ""),
            "failed_step": analysis_results.get("failed_step", ""),
            "trigger": analysis_results.get("categorization", ""),
            "synthetic_summary": final_summary,
            "full_analysis": analysis_results.get("full_analysis", ""),
            "detailed_file_analysis": analysis_results.get("detailed_file_analysis", ""),
            "raw_analysis": "\n\n".join(
                [f"## {resp['query_type']}\n{resp['response']}" for resp in queries_and_responses]
            ),
        }

        result = {
            "status": "success",
            "failure_dir": failure_data["failure_dir"],
            "analysis": structured_analysis["full_analysis"],
            "structured_analysis": structured_analysis,
            "query_count": len(queries_and_responses),
            "analysis_results": analysis_results,
            "investigated_files": investigated_files,
            "files_available": available_files,
            "files_requested": requested_files,
        }

        # Generate FAILURE_REVIEW file from final synthetic summary
        try:
            failure_review_content = final_summary
            if failure_review_content:
                # Generate unique path for FAILURE_REVIEW file
                failure_dir_name = Path(failure_data["failure_dir"]).name
                failure_review_path = _generate_unique_failure_review_path(
                    base_artifact_dir, failure_dir_name
                )

                # Calculate relative path to artifacts directory
                relative_artifacts_path = Path(failure_data["failure_dir"]).relative_to(
                    base_artifact_dir
                )

                with open(failure_review_path, "w", encoding="utf-8") as f:
                    f.write(f"**{relative_artifacts_path}**\n\n")
                    f.write(failure_review_content.strip() + "\n")

                logger.info(f"📝 FAILURE_REVIEW generated: {failure_review_path}")
                result["failure_review_file"] = str(failure_review_path)
            else:
                logger.warning("No synthetic summary available for FAILURE_REVIEW generation")
        except Exception as e:
            logger.warning(f"Failed to generate FAILURE_REVIEW file: {e}")

        # Generate HTML report if enabled
        if generate_html or verbose:
            logger.info("📝 Generating HTML report...")
            try:
                html_path = generate_html_report(
                    queries_and_responses, base_artifact_dir, failure_data["failure_dir"]
                )
                logger.info(f"📄 Multi-query HTML report saved: {html_path}")
                result["html_report"] = html_path
            except Exception as e:
                logger.warning(f"Failed to generate HTML report: {e}")
                import traceback

                logger.debug(f"HTML generation traceback: {traceback.format_exc()}")
        else:
            logger.info(
                "ℹ️  HTML report generation disabled (set verbose=True or generate_html=True to enable)"
            )

        logger.info(
            f"✅ Multi-query analysis complete: {len(queries_and_responses)} queries executed"
        )
        return result

    except Exception as e:
        logger.exception(f"❌ Multi-query analysis failed: {e}")

        # Try to generate HTML report even on failure if verbose mode and we have some data
        error_result = {
            "status": "error",
            "failure_dir": failure_data["failure_dir"],
            "error": str(e),
            "partial_results": locals().get("analysis_results", {}),
            "queries_completed": len(locals().get("queries_and_responses", [])),
            "investigated_files": locals().get("investigated_files", []),
            "files_available": locals().get("available_files", []),
            "files_requested": locals().get("requested_files", []),
        }

        # Try to generate FAILURE_REVIEW from partial results if available
        partial_analysis_results = locals().get("analysis_results", {})
        partial_summary = partial_analysis_results.get(
            "synthetic_summary_final"
        ) or partial_analysis_results.get("synthetic_summary", "")
        if partial_summary:
            try:
                failure_dir_name = Path(failure_data["failure_dir"]).name
                failure_review_path = _generate_unique_failure_review_path(
                    base_artifact_dir, failure_dir_name
                )

                # Calculate relative path to artifacts directory
                relative_artifacts_path = Path(failure_data["failure_dir"]).relative_to(
                    base_artifact_dir
                )

                with open(failure_review_path, "w", encoding="utf-8") as f:
                    f.write(f"**{relative_artifacts_path}**\n\n")
                    f.write(partial_summary.strip() + "\n")

                logger.info(
                    f"📝 Partial FAILURE_REVIEW generated despite failure: {failure_review_path}"
                )
                error_result["failure_review_file"] = str(failure_review_path)
            except Exception as review_error:
                logger.warning(f"Failed to generate partial FAILURE_REVIEW: {review_error}")

        if (
            (generate_html or verbose)
            and "queries_and_responses" in locals()
            and queries_and_responses
        ):
            try:
                html_path = generate_html_report(
                    queries_and_responses, base_artifact_dir, failure_data["failure_dir"]
                )
                logger.info(f"📄 Partial HTML report saved despite failure: {html_path}")
                error_result["html_report"] = html_path
            except Exception as html_error:
                logger.warning(f"Failed to generate HTML report for failed analysis: {html_error}")

        return error_result


def process_failure_analysis(base_artifact_dir: Path, llm, verbose: bool = False) -> dict:
    """
    Process failure analysis for the given artifact directory

    Args:
        base_artifact_dir: Path to the base artifact directory to analyze
        llm: Configured LangChain LLM client
        verbose: Whether to show verbose output

    Returns:
        Dictionary containing analysis results
    """
    logger.info(f"Processing failure analysis for: {base_artifact_dir}")

    if not base_artifact_dir.exists():
        raise FileNotFoundError(f"Artifact directory not found: {base_artifact_dir}")

    # Find all FAILURE files
    failure_files = find_failure_files(base_artifact_dir)

    if not failure_files:
        logger.warning("No FAILURE.txt files found - bailing out")
        return {
            "artifact_dir": str(base_artifact_dir),
            "status": "success",
            "analysis": "No FAILURE.txt files found in the artifact directory.",
            "failures_found": 0,
        }

    # Analyze each failure
    failure_analyses = []
    for index, failure_file in enumerate(failure_files):
        # Read failure and corresponding log file (task.log)
        failure_data = read_failure_and_log(failure_file)

        # Log if AGENT.md file was found for enhanced analysis
        if failure_data.get("agent_md_content"):
            logger.info(
                f"🤖 Found AGENT.md file for enhanced failure analysis: {failure_data['agent_md_file']}"
            )

        # Analyze with LLM using multi-query approach
        analysis = analyze_single_failure_multi_query(
            failure_data, llm, base_artifact_dir, verbose, generate_html=True, failure_index=index
        )
        failure_analyses.append(analysis)

    # Combine all analyses
    successful_analyses = [a for a in failure_analyses if a["status"] == "success"]
    failed_analyses = [a for a in failure_analyses if a["status"] == "error"]

    result = {
        "artifact_dir": str(base_artifact_dir),
        "status": "success",
        "failures_found": len(failure_files),
        "analyses": failure_analyses,
        "successful_analyses": len(successful_analyses),
        "failed_analyses": len(failed_analyses),
        "model_used": llm.model_name if hasattr(llm, "model_name") else "unknown",
    }

    logger.info(
        f"✅ Analyzed {len(failure_files)} failures - {len(successful_analyses)} successful, {len(failed_analyses)} failed"
    )
    return result


def get_failure_explanations(base_artifact_dir: Path) -> list[dict]:
    """
    Get structured failure explanations only

    Args:
        base_artifact_dir: Path to the base artifact directory to analyze

    Returns:
        List of structured analysis dictionaries with root_cause, failed_step, etc.
    """
    result = run_on_failure_agent(base_artifact_dir, verbose=False)

    explanations = []
    if result.get("status") == "success" and result.get("analyses"):
        for analysis in result["analyses"]:
            if analysis.get("status") == "success" and analysis.get("structured_analysis"):
                explanation = analysis["structured_analysis"].copy()
                explanation["failure_dir"] = analysis["failure_dir"]
                explanation["investigated_files"] = analysis.get("investigated_files", [])
                explanation["failure_review_file"] = analysis.get("failure_review_file")
                explanations.append(explanation)

    return explanations


def _prepare_agent_llm(model_key: str = None, vault_name: str = None, vault_content: str = None):
    """Validate the agent gating and create the LLM client.

    Args:
        model_key: Model key override — falls back to the project configuration
        vault_name: Vault name override — falls back to the project configuration
        vault_content: Vault content override — falls back to the project configuration

    Returns:
        Tuple (llm, disable_reason) — exactly one of them is set.
        disable_reason is None when the agent can run.
    """
    # Hard kill-switch: the LiteMaas endpoint is going EOL, the agents must not
    # run whatever the project configuration says (Refs #565)
    if AGENTS_HARD_DISABLED:
        logger.info(
            "🤖 Agents hard-disabled (LiteMaas endpoint EOL, Refs #565) - skipping failure analysis"
        )
        return None, "agents hard-disabled (LiteMaas endpoint EOL, Refs #565)"

    # Check if agentic dependencies are available
    if not _is_agentic_dependencies_available():
        return None, "missing agentic dependencies"

    # Check if agentic processing is enabled
    if config.project is not None:
        agentic_config = _get_agentic_config()
        if not agentic_config.agentic_enabled:
            logger.info("🤖 Agentic processing disabled - skipping failure analysis")
            return None, "agentic processing disabled"

        if not agentic_config.failure_review_enabled:
            logger.info("🤖 On-failure agent disabled - skipping failure analysis")
            return None, "failure_review agent disabled"

        if model_key is None:
            model_key = agentic_config.model_key
        if vault_name is None:
            vault_name = agentic_config.vault_name
        if vault_content is None:
            vault_content = agentic_config.vault_content
    elif model_key is None:
        raise ValueError("Configuration not available and no model_key received ...")

    if not vault_name or not vault_content:
        raise ValueError(
            "Vault configuration not available and no vault_name/vault_content received ..."
        )

    # Load model configuration from vault
    logger.info("Loading model configuration from vault...")
    models_config = load_model_config(vault_name=vault_name, content_name=vault_content)

    model_config = models_config.get(model_key)
    if not model_config:
        raise ValueError(f"Model key '{model_key}' not found in the vault ...")

    logger.info(f"Loaded configuration for model: {model_config.get('model_id')}")

    # Create LangChain LLM client
    logger.info("Creating LangChain LLM client...")
    return create_llm_client(model_config), None


def run_on_failure_agent(
    base_artifact_dir: Path,
    verbose: bool = False,
    model_key: str = None,
    vault_name: str = None,
    vault_content: str = None,
) -> dict:
    """
    Main programmatic interface for the On Failure Agent

    This function can be called by other Python modules to trigger failure analysis.

    Args:
        base_artifact_dir: Path to the base artifact directory to analyze
        verbose: Whether to show verbose output
        model_key: Model key override — falls back to the project configuration
        vault_name: Vault name override — falls back to the project configuration
        vault_content: Vault content override — falls back to the project configuration

    Returns:
        Dictionary containing analysis results
    """
    try:
        llm, disable_reason = _prepare_agent_llm(model_key, vault_name, vault_content)
        if disable_reason:
            return {"status": "disabled", "reason": disable_reason, "analyses": []}

        logger.info("🤖 On Failure Agent starting...")

        # Process the failure analysis
        return process_failure_analysis(base_artifact_dir, llm, verbose)

    except Exception as e:
        logger.exception(f"❌ Agent failed: {e}")
        return {"status": "error", "error": str(e)}


def _build_exception_failure_data(e: BaseException, base_artifact_dir: Path) -> dict:
    """Build a failure_data dict from a raw CI exception.

    Mirrors the structure returned by read_failure_and_log(), with the exception
    traceback standing in for the task log.
    """
    agent_md_content = ""
    agent_md_file = Path(base_artifact_dir) / "AGENT.md"
    if agent_md_file.exists():
        try:
            agent_md_content = agent_md_file.read_text(encoding="utf-8", errors="replace").strip()
        except Exception as md_error:
            logger.warning(f"Failed to read AGENT.md file {agent_md_file}: {md_error}")

    return {
        "failure_file": "exception (no FAILURE.txt file)",
        "failure_dir": str(base_artifact_dir),
        "failure_content": f"CI command raised {type(e).__name__}: {e}",
        "log_file": "No log file found",
        "log_type": None,
        "log_content": "".join(traceback.format_exception(e)),
        "agent_md_file": str(agent_md_file) if agent_md_content else "No AGENT.md file found",
        "agent_md_content": agent_md_content,
    }


def run_on_exception_agent(
    e: BaseException,
    base_artifact_dir: Path,
    verbose: bool = False,
    model_key: str = None,
    vault_name: str = None,
    vault_content: str = None,
) -> dict:
    """
    Analyze a CI-command exception with the On Failure Agent

    Used when the command raised before any FAILURE.txt file was written: the
    exception itself (message and traceback) is the failure under analysis.

    Args:
        e: The exception raised by the CI command
        base_artifact_dir: Path to the base artifact directory for file lookups and reports

    Returns:
        Dictionary containing analysis results
    """
    try:
        llm, disable_reason = _prepare_agent_llm(model_key, vault_name, vault_content)
        if disable_reason:
            return {"status": "disabled", "reason": disable_reason, "analyses": []}

        logger.info("🤖 On Failure Agent starting (exception mode)...")

        failure_data = _build_exception_failure_data(e, base_artifact_dir)
        return analyze_single_failure_multi_query(failure_data, llm, base_artifact_dir, verbose)

    except Exception as agent_error:
        logger.exception(f"❌ Agent failed: {agent_error}")
        return {"status": "error", "error": str(agent_error)}
