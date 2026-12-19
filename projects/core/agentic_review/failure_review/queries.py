"""
FORGE Failure Analysis Queries

This module contains all the query templates and logic for the multi-query
failure analysis approach. Each query is focused on a specific aspect of
failure investigation.
"""

import logging
import time
import warnings
from datetime import datetime
from typing import Any

import urllib3


class FailureAnalysisQueries:
    """Container for all failure analysis query templates and logic"""

    def __init__(self, failure_data: dict[str, Any], available_files: list[str]):
        """
        Initialize with failure context

        Args:
            failure_data: Dictionary containing failure information
            available_files: List of available files in artifact directory
        """
        self.failure_content = failure_data["failure_content"]
        self.log_content = failure_data.get("log_content") or failure_data.get(
            "ansible_content", ""
        )
        self.agent_md_content = failure_data.get("agent_md_content", "")
        self.failed_tasks_section = ""
        if failure_data.get("failed_tasks_summary"):
            self.failed_tasks_section = f"""
## FAILED TASKS IDENTIFIED:
{failure_data["failed_tasks_summary"]}
"""
        self.available_files = available_files[:10]  # Limit for prompt size
        self.requested_file_contents = {}  # Will be populated when files are read
        self.exit_record = failure_data.get("exit_record") or {}

    def _smart_truncate_content(self, file_path: str, content: str, max_chars: int = 3000) -> str:
        """
        Smart truncation strategy based on file type to preserve the most relevant content

        Args:
            file_path: Path to the file (used to determine type)
            content: File content to truncate
            max_chars: Maximum characters to include

        Returns:
            Truncated content optimized for the file type
        """
        if len(content) <= max_chars:
            return content

        file_lower = file_path.lower()

        # For kubectl describe outputs and similar diagnostic files - END is most important
        if "_description.txt" in file_lower or "describe" in file_lower:
            # Keep the end (last 80%) and a small beginning (first 20%)
            beginning_chars = int(max_chars * 0.2)
            end_chars = max_chars - beginning_chars - 50  # Reserve space for separator

            beginning = content[:beginning_chars]
            end = content[-end_chars:]

            return f"{beginning}\n\n... [MIDDLE TRUNCATED - showing last {end_chars} chars with diagnostic info] ...\n\n{end}"

        # For logs - show both beginning and end
        elif ".log" in file_lower:
            # Split 50/50 between beginning and end
            half_chars = int(max_chars / 2) - 25  # Reserve space for separator

            beginning = content[:half_chars]
            end = content[-half_chars:]

            return f"{beginning}\n\n... [MIDDLE TRUNCATED] ...\n\n{end}"

        # For config files (yaml, json) - beginning is most important
        elif any(ext in file_lower for ext in [".yaml", ".yml", ".json", ".conf", ".cfg"]):
            return content[:max_chars] + f"\n\n... [TRUNCATED - showing first {max_chars} chars]"

        # For other files - show beginning and end
        else:
            beginning_chars = int(max_chars * 0.6)
            end_chars = max_chars - beginning_chars - 50

            beginning = content[:beginning_chars]
            end = content[-end_chars:]

            return f"{beginning}\n\n... [MIDDLE TRUNCATED] ...\n\n{end}"

    def query_synthetic_summary_final(self, analysis_results: dict[str, str]) -> dict[str, str]:
        """Final synthetic summary with detailed file analysis"""

        # Build comprehensive analysis results including detailed file analysis
        analysis_sections = []
        analysis_sections.append(
            f"- **Categorization**: {analysis_results.get('categorization', '')}"
        )
        analysis_sections.append(f"- **Root Cause**: {analysis_results.get('root_cause', '')}")
        analysis_sections.append(f"- **Failed Step**: {analysis_results.get('failed_step', '')}")

        # Include detailed file analysis (contains the definitive root cause)
        if analysis_results.get("detailed_file_analysis"):
            analysis_sections.append(
                f"- **Detailed File Analysis**: {analysis_results.get('detailed_file_analysis', '')}"
            )

        return {
            "type": "Final Synthetic Summary",
            "content": f"""
Create the definitive executive summary of this FORGE test failure.

## ALL ANALYSIS RESULTS:

{chr(10).join(analysis_sections)}

## TASK:
Create a brief executive summary (2-3 sentences) based on the analysis above that captures:
- What failed
- Why it failed (using the most specific root cause available)

IMPORTANT:
- PRIORITIZE findings from Detailed File Analysis if available - it contains the definitive root cause based on actual artifact files
- If Detailed File Analysis contradicts earlier analysis, use the detailed findings as they're based on actual evidence
- Use ONLY the information from the analysis results above
- Do NOT add speculations or generic advice
""",
        }

    def _get_truncation_type(self, file_path: str) -> str:
        """Get description of truncation strategy used for logging"""
        file_lower = file_path.lower()
        if "_description.txt" in file_lower or "describe" in file_lower:
            return "end-focused (20% start + 80% end)"
        elif ".log" in file_lower:
            return "balanced (50% start + 50% end)"
        elif any(ext in file_lower for ext in [".yaml", ".yml", ".json", ".conf", ".cfg"]):
            return "start-focused"
        else:
            return "balanced (60% start + 40% end)"

    def _build_exit_status_section(self) -> str:
        """Build the exit-status section for the query context, if known.

        The CI framework classifies every phase exit (see
        projects/core/library/ci.py: ExitCategory). The classification is a
        prior for the analysis: `internal_error` means the failure was left
        unclassified and the agent must categorize it from the evidence.
        """
        category = self.exit_record.get("category")
        if not category:
            return ""

        reason = self.exit_record.get("reason") or "(no reason provided)"
        return_code = self.exit_record.get("return_code")
        exit_code_str = f" (exit code: `{return_code}`)" if return_code is not None else ""
        return f"""
## EXIT STATUS:
The CI framework classified this failure as `{category}`{exit_code_str}: {reason}

Category meanings:
- `test_failure`: the test itself failed (assertion, benchmark result) - usually permanent
- `infra_failure`: cluster/infrastructure issue - often transient (flake candidate)
- `config_error`: invalid configuration - permanent until the configuration is fixed
- `internal_error`: unclassified failure - categorize it from the evidence
- `signal_abort`: aborted by an external signal - not a test or infrastructure defect
"""

    def build_common_context(self, log_excerpt_length: int = None) -> str:
        """Build the common failure and execution log context for queries"""
        log_excerpt = self.log_content
        if log_excerpt_length:
            log_excerpt = f"{self.log_content[:log_excerpt_length]}..."

        context = f"""
## FAILURE:
```
{self.failure_content}
{self.failed_tasks_section}
```
{self._build_exit_status_section()}
## EXECUTION LOG:
```
{log_excerpt}
```"""

        # Add available files information
        if self.available_files:
            context += f"""

## AVAILABLE ARTIFACT FILES:
The following files are available for deeper analysis if needed:
```
{chr(10).join(self.available_files)}
```

**NOTE**: If you need to examine specific artifact files that were captured during test execution,
mention them in your response using the format: NEED_FILES: filename1.yaml, filename2.log
Common FORGE artifacts include:
- Manifest files: *.yaml, *.yml (deployment configs) - may be in src/, artifacts/, or other subdirs
- Captured descriptions: *_description.txt (kubectl describe outputs) - usually in artifacts/
- Generated configs: *.json, *.conf, *.cfg
- Scripts and logs: *.sh, *.py, *.log files
- Endpoint/URL files: *.url, endpoint.*
Files will be searched in both the current failure directory and the broader artifact tree.
Only request files you can see in the available files list above."""

        # Add requested file contents if available
        if hasattr(self, "requested_file_contents") and self.requested_file_contents:
            context += """

## ARTIFACT FILES FOR ANALYSIS:"""
            files_included = []
            files_failed = []

            for file_path, content in self.requested_file_contents.items():
                if not content.startswith("FILE NOT FOUND") and not content.startswith(
                    "ERROR READING"
                ):
                    # Smart truncation: for diagnostic files, show both beginning and end
                    display_content = self._smart_truncate_content(file_path, content)
                    context += f"""

### {file_path}:
```
{display_content}
```"""
                    files_included.append(file_path)
                else:
                    context += f"""

### {file_path}: {content}"""
                    files_failed.append(file_path)

            if files_included:
                context += f"""

**FILES SUCCESSFULLY PROVIDED**: {", ".join(files_included)}
**IMPORTANT**: The above files contain the actual artifact content. DO NOT request more files."""

                # Log which files are being passed to the model
                import logging

                logger = logging.getLogger(__name__)
                logger.info(
                    f"🗂️  Passing {len(files_included)} files to LLM: {', '.join(files_included)}"
                )

                # Log truncation info for large files
                for file_path, content in self.requested_file_contents.items():
                    if (
                        not content.startswith(("FILE NOT FOUND", "ERROR READING"))
                        and len(content) > 3000
                    ):
                        truncation_type = self._get_truncation_type(file_path)
                        logger.info(
                            f"📄 {file_path}: {len(content)} chars → using {truncation_type} truncation strategy"
                        )

            if files_failed:
                context += f"""

**FILES UNAVAILABLE**: {", ".join(files_failed)}"""

        # Add AGENT.md content if available
        if self.agent_md_content:
            context += f"""

## POST-MORTEM ANALYSIS GUIDANCE:
```
{self.agent_md_content}
```"""

        return context

    def build_failure_context(self) -> str:
        """Build just the failure context without execution log"""
        context = f"""
## FAILURE:
```
{self.failure_content}
{self.failed_tasks_section}
```"""

        # Add AGENT.md content if available
        if self.agent_md_content:
            context += f"""

## POST-MORTEM ANALYSIS GUIDANCE:
```
{self.agent_md_content}
```"""

        return context

    def query_categorization(self) -> dict[str, str]:
        """Initial categorization and identification"""
        return {
            "type": "Initial Categorization",
            "content": f"""
Analyze this FORGE test failure for initial categorization.
{self.build_common_context(log_excerpt_length=2000)}
## TASK:
Provide a brief initial categorization based ONLY on the actual failure content and logs above:

1. **Failure Type**: Based on what is actually shown in the logs
2. **Severity**: Based on the actual impact observed
3. **Component**: Which specific system/component failed according to the logs
4. **Quick Summary**: 1-2 sentences describing what actually happened

IMPORTANT: Use ONLY information from the logs above. Do NOT speculate or invent generic possibilities.
""",
        }

    def query_root_cause(self) -> dict[str, str]:
        """Root cause analysis"""
        return {
            "type": "Root Cause Analysis",
            "content": f"""
Based on this FORGE test failure, provide a deep technical root cause analysis.
{self.build_common_context()}
## TASK:
Perform deep root cause analysis using the available evidence:

**Root Cause**: Identify the fundamental technical reason for the failure based on what is actually shown in the execution log and failure message above.

**Analysis Strategy**:
1. First analyze the failure message and execution log provided
2. Review the available artifact files listed above
3. If the root cause is unclear, examine relevant captured artifacts such as:
   - Deployment manifests (*.yaml, *.yml files in artifacts)
   - Captured kubectl descriptions (*_description.txt files)
   - Generated configuration files (*.json, *.conf)
   - Additional captured logs (*.log files beyond task.log)
   - FORGE-generated scripts or configs (*.sh, *.py files)

IMPORTANT:
- Use ONLY specific evidence from the logs and files - exact error messages, exit codes, file paths, command outputs
- If you need to examine specific files for deeper analysis, use: NEED_FILES: filename1, filename2
- Do NOT speculate about possible causes that aren't shown in the available evidence
- Quote specific log entries and file contents that support your analysis
""",
        }

    def query_failed_step(self) -> dict[str, str]:
        """Failed step breakdown"""
        return {
            "type": "Failed Step Breakdown",
            "content": f"""
Analyze the specific step that failed in this FORGE test.
{self.build_common_context()}
## TASK:
Identify the exact step that failed based on the actual log content:

**Failed Step**: Find the specific step/task/operation that failed by looking for:
- In DSL logs: "==> TASK FAILED:" patterns
- In execution logs: "----- FAILED ----" patterns
- Specific commands that returned error codes
- Operations that timed out or were interrupted

**Additional Investigation**: If the logs don't provide sufficient detail about what the step was trying to do, examine captured artifacts such as:
- Deployment manifests in the artifacts directory (*.yaml, *.yml)
- Captured service/pod descriptions (*_description.txt files)
- FORGE-generated task configurations or scripts
- Any additional captured log files beyond the main task.log

Provide the exact step name from the logs, what it was trying to do, and the immediate error message.

IMPORTANT:
- Only report what is actually shown in the logs and available files
- If you need more context about a specific step, use: NEED_FILES: filename1, filename2
- Do NOT invent or assume failure scenarios
""",
        }

    def query_synthetic_summary(self, analysis_results: dict[str, str]) -> dict[str, str]:
        """Synthetic summary (preliminary - before detailed file analysis)"""
        return {
            "type": "Synthetic Summary",
            "content": f"""
Create a concise executive summary of this FORGE test failure.

## ALL ANALYSIS RESULTS:

- **Categorization**: {analysis_results.get("categorization", "")}

- **Root Cause**: {analysis_results.get("root_cause", "")}

- **Failed Step**: {analysis_results.get("failed_step", "")}

## TASK:
Create a brief executive summary (2-3 sentences) based on the analysis above that captures:
- What failed
- Why it failed

NOTE: This is a preliminary summary. A final summary will be generated after detailed file analysis.

Use ONLY the information from the analysis results above. Do NOT add speculations or generic advice.
""",
        }

    def query_full_analysis(self, analysis_results: dict[str, str]) -> dict[str, str]:
        """Full technical analysis"""
        return {
            "type": "Full Technical Analysis",
            "content": f"""
Create a comprehensive technical analysis document for this FORGE test failure.

## ALL ANALYSIS RESULTS:
{chr(10).join([f"**{k.title().replace('_', ' ')}**: {v}" for k, v in analysis_results.items()])}

## TASK:
Create a detailed technical analysis document that combines all findings into a coherent narrative. Include:

1. **Overview**: What happened and impact
2. **Technical Details**: Deep dive into the failure mechanism
3. **Timeline**: Sequence of events leading to the failure

IMPORTANT:
- If the Detailed File Analysis contains definitive findings, incorporate them as the primary root cause
- Focus on understanding and documenting what actually occurred based on the evidence gathered
- Do NOT add speculative solutions or generic prevention strategies
""",
        }

    def query_detailed_file_analysis(self, analysis_results: dict[str, str]) -> dict[str, str]:
        """Detailed analysis using additional artifact files"""

        # Build context and check if files are actually included
        context = self.build_common_context()

        # Add debug info about file availability
        file_status = ""
        if hasattr(self, "requested_file_contents") and self.requested_file_contents:
            available_files = [
                f
                for f in self.requested_file_contents.keys()
                if not self.requested_file_contents[f].startswith(
                    ("FILE NOT FOUND", "ERROR READING")
                )
            ]
            file_status = f"FILES AVAILABLE FOR ANALYSIS: {', '.join(available_files)}\n\n"
        else:
            file_status = "NO ADDITIONAL FILES AVAILABLE - analyzing with logs only.\n\n"

        return {
            "type": "Detailed File Analysis",
            "content": f"""
Now analyze this FORGE test failure using any additional artifact files that were captured.

{context}

## PREVIOUS ANALYSIS RESULTS:
{chr(10).join([f"**{k.title()}**: {v}" for k, v in analysis_results.items()])}

## TASK:
{file_status}Provide comprehensive analysis:

1. **Enhanced Root Cause**: Using ALL available evidence (logs + any artifact files), what is the definitive root cause?
2. **Configuration Analysis**: If config/manifest files are available, identify any issues or relevant settings
3. **Deployment State Analysis**: If service descriptions are available, what was the actual state at failure?
4. **Timeline Reconstruction**: What sequence of events led to this failure?

IMPORTANT:
- If additional files are available above, quote specific content from them in your analysis
- If no additional files are available, provide the best analysis possible with the logs
- Do NOT request more files - work with what is provided above
- Focus on definitive conclusions based on actual evidence
""",
        }

    def query_prognosis(self, analysis_results: dict[str, str]) -> dict[str, str]:
        """Prognosis: will this failure reproduce if the run is repeated?"""

        analysis_sections = [
            f"- **Categorization**: {analysis_results.get('categorization', '')}",
            f"- **Root Cause**: {analysis_results.get('root_cause', '')}",
            f"- **Failed Step**: {analysis_results.get('failed_step', '')}",
            f"- **Synthetic Summary**: {analysis_results.get('synthetic_summary', '')}",
        ]
        if analysis_results.get("detailed_file_analysis"):
            analysis_sections.append(
                f"- **Detailed File Analysis**: {analysis_results['detailed_file_analysis']}"
            )
        if analysis_results.get("synthetic_summary_final"):
            analysis_sections.append(
                f"- **Final Summary**: {analysis_results['synthetic_summary_final']}"
            )

        return {
            "type": "Failure Prognosis",
            "content": f"""
Assess whether this FORGE test failure is permanent or a flake.
{self._build_exit_status_section()}
## ALL ANALYSIS RESULTS:

{chr(10).join(analysis_sections)}

## TASK:
Classify the failure prognosis: will it reproduce if the same test runs again in the same conditions?

- **permanent**: a deterministic defect. Example causes: code or configuration bug, assertion failure on a concrete value, missing or invalid resource.
- **flake**: a transient condition unlikely to reproduce. Example causes: network blips, API server timeouts, node drift, pod scheduling races, intermittent infrastructure stalls.
- **indeterminate**: the available evidence does not allow a confident call.

Guidance:
- Ground the verdict in the root cause and the detailed file analysis above, not in the failure symptom alone.
- NEED_FILES markers in the analysis results are the analysis process requesting artifact files, NOT evidence that files are missing: when the files were found, their contents appear in the Detailed File Analysis above. Never base a verdict on the absence of analysis files.
- A flaky test (intermittent assertion) is a flake even when the exit status is `test_failure`.
- Do NOT force a verdict: prefer `indeterminate` over speculation.

Respond in EXACTLY this format (the response is machine-parsed):

VERDICT: permanent | flake | indeterminate
JUSTIFICATION: <one or two sentences citing the evidence>
""",
        }

    def get_all_queries(self) -> list[dict[str, Any]]:
        """
        Get all queries in execution order.

        This method handles the sequential execution of queries where later
        queries depend on results from earlier ones.

        Returns:
            List of query dictionaries with 'query_func', 'dependencies', and 'result_key'
        """
        return [
            {
                "query_func": self.query_categorization,
                "dependencies": [],
                "result_key": "categorization",
                "description": "Initial failure categorization",
            },
            {
                "query_func": self.query_root_cause,
                "dependencies": [],
                "result_key": "root_cause",
                "description": "Deep technical root cause analysis",
            },
            {
                "query_func": self.query_failed_step,
                "dependencies": [],
                "result_key": "failed_step",
                "description": "Exact failed step identification",
            },
            {
                "query_func": self.query_synthetic_summary,
                "dependencies": ["categorization", "root_cause", "failed_step"],
                "result_key": "synthetic_summary",
                "description": "Executive summary",
            },
            {
                "query_func": self.query_full_analysis,
                "dependencies": ["categorization", "root_cause", "failed_step"],
                "result_key": "full_analysis",
                "description": "Comprehensive technical analysis",
            },
            {
                "query_func": self.query_detailed_file_analysis,
                "dependencies": ["categorization", "root_cause", "failed_step"],
                "result_key": "detailed_file_analysis",
                "description": "Deep analysis with additional artifact files",
                "requires_files": True,
            },
            {
                "query_func": self.query_synthetic_summary_final,
                "dependencies": [
                    "categorization",
                    "root_cause",
                    "failed_step",
                    "detailed_file_analysis",
                ],
                "result_key": "synthetic_summary_final",
                "description": "Final executive summary with detailed analysis",
                "requires_files": True,
            },
            {
                "query_func": self.query_prognosis,
                "dependencies": [
                    "categorization",
                    "root_cause",
                    "failed_step",
                    "synthetic_summary",
                    "detailed_file_analysis",
                    "synthetic_summary_final",
                ],
                "result_key": "prognosis",
                "description": "Failure prognosis: permanent vs flake",
                # Runs after the file resolution: the prognosis must see the
                # detailed file analysis, not the first-pass NEED_FILES requests
                "final_phase": True,
            },
        ]


# Query methods that take the full analysis_results dict instead of individual
# dependency values (their dependencies are read with .get(), so keys that a
# skipped pass left out are fine)
_DICT_TAKING_QUERIES = [
    "query_synthetic_summary",
    "query_synthetic_summary_final",
    "query_full_analysis",
    "query_detailed_file_analysis",
    "query_prognosis",
]


def _build_query_data(
    query_def: dict[str, Any], analysis_results: dict[str, str]
) -> dict[str, str]:
    """Build the query payload from its definition and the results it depends on."""
    query_func = query_def["query_func"]
    dependencies = query_def["dependencies"]

    if not dependencies:
        return query_func()

    if query_func.__name__ in _DICT_TAKING_QUERIES:
        return query_func(analysis_results)

    return query_func(*[analysis_results[dep] for dep in dependencies])


def _strip_need_files(response_content: str) -> tuple[str, list[str]]:
    """Split a response into its content and its NEED_FILES file requests.

    The markers must not leak into the stored results: downstream prompts
    would read them as missing-file evidence (a first-pass query may defer
    entirely to file requests, leaving no other content). The requests are
    replaced with an explicit, harmless note.
    """
    content_lines = []
    file_requests = []

    for line in response_content.split("\n"):
        if "NEED_FILES:" not in line:
            content_lines.append(line)
            continue

        file_request_part = line.split("NEED_FILES:", 1)[1].strip()
        file_requests.extend(f.strip() for f in file_request_part.split(",") if f.strip())

    content = "\n".join(content_lines).strip()
    if file_requests:
        note = f"(the analysis requested the artifact files: {', '.join(file_requests)})"
        content = f"{content}\n\n{note}".strip() if content else note

    return content, file_requests


def _execute_query(
    query_def: dict[str, Any],
    llm,
    analysis_results: dict[str, str],
    queries_and_responses: list[dict[str, Any]],
    verbose: bool = False,
) -> tuple[str, list[str]]:
    """Execute one query definition.

    Stores the result under its result_key (NEED_FILES markers stripped),
    tracks the exchange for the HTML report, and returns the response content
    and the file requests it carried.

    An empty response is retried once — a model that exhausted its token
    budget on hidden reasoning can return nothing visible, and an empty
    stored result silently poisons every dependent query.

    The query is passed to the LLM as a plain string: langchain chat models
    coerce it, and the module then has no langchain import — the agentic
    dependencies are optional (see failure_review's availability guards).
    """
    logger = logging.getLogger(__name__)
    logger.info(f"🤖 Executing query: {query_def['query_func'].__name__}")

    if verbose:
        print(f"\n🤖 QUERY - {query_def['query_func'].__name__.upper().replace('_', ' ')}")

    query_data = _build_query_data(query_def, analysis_results)
    query_content = query_data["content"]

    # Execute query with timing and suppress SSL warnings for internal endpoints
    start_time = time.time()
    response_content = ""
    for attempt in (1, 2):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", urllib3.exceptions.InsecureRequestWarning)
            response = llm.invoke(query_content)
        response_content = response.content.strip()
        if response_content:
            break

        logger.error(
            f"🤖 Empty response for '{query_def['query_func'].__name__}' (attempt {attempt})"
        )
    end_time = time.time()

    if not response_content:
        response_content = "(the model returned an empty response)"

    content, file_requests = _strip_need_files(response_content)

    # Extract token usage and other metadata from response
    response_metadata = getattr(response, "response_metadata", {})
    token_usage = response_metadata.get("token_usage", {})
    prompt_tokens = token_usage.get("prompt_tokens", 0)
    completion_tokens = token_usage.get("completion_tokens", 0)

    # Store result
    analysis_results[query_def["result_key"]] = content

    # Track for HTML report with enhanced metadata
    queries_and_responses.append(
        {
            "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "query_type": query_data["type"],
            "query": query_content,
            "response": content,
            "processing_time": end_time - start_time,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": token_usage.get("total_tokens", prompt_tokens + completion_tokens),
            "prompt_length": len(query_content),
            "response_length": len(content),
        }
    )

    if verbose:
        print(f"✅ {query_def['description']}: {content[:100]}...")

    return content, file_requests


def execute_query_sequence(
    queries_handler: FailureAnalysisQueries, llm, verbose: bool = False, file_reader_callback=None
) -> dict[str, Any]:
    """
    Execute the full sequence of failure analysis queries.

    Three phases, in order:
    1. First pass: queries that neither require files nor close the sequence.
       Their NEED_FILES requests are collected.
    2. Second pass: the requested files are read and the file-dependent
       queries run with their contents.
    3. Final phase: queries flagged ``final_phase`` always run, last, so they
       see the file resolution — the failure prognosis must not mistake the
       first-pass NEED_FILES requests for missing files.

    Args:
        queries_handler: Initialized FailureAnalysisQueries instance
        llm: LangChain LLM client
        verbose: Whether to show verbose output
        file_reader_callback: Function to call when files are requested (base_artifact_dir, file_list) -> dict

    Returns:
        Dictionary containing all analysis results and tracking information
    """
    logger = logging.getLogger(__name__)

    analysis_results = {}
    queries_and_responses = []
    requested_files = []

    query_sequence = queries_handler.get_all_queries()

    def _run(query_defs, collect_file_requests=False):
        for query_def in query_defs:
            _content, file_requests = _execute_query(
                query_def, llm, analysis_results, queries_and_responses, verbose
            )
            if collect_file_requests:
                requested_files.extend(file_requests)

    # First pass
    _run(
        [q for q in query_sequence if not q.get("requires_files") and not q.get("final_phase")],
        collect_file_requests=True,
    )

    logger.info(f"🔍 First pass complete. Requested files found: {requested_files}")

    # Second pass: read the requested files and run the file-dependent queries
    if requested_files and file_reader_callback:
        # Remove duplicates while preserving order
        unique_files = list(dict.fromkeys(requested_files))

        logger.info(
            f"📁 Reading {len(unique_files)} requested files from failure dir and base dir: {', '.join(unique_files)}"
        )

        # Read the requested files
        file_contents = file_reader_callback(unique_files)
        queries_handler.requested_file_contents = file_contents

        # Log which files were successfully read
        successful_files = [
            f
            for f, content in file_contents.items()
            if not content.startswith(("FILE NOT FOUND", "ERROR READING"))
        ]
        failed_files = [
            f
            for f, content in file_contents.items()
            if content.startswith(("FILE NOT FOUND", "ERROR READING"))
        ]

        if successful_files:
            logger.info(
                f"✅ Successfully read {len(successful_files)} files: {', '.join(successful_files)}"
            )
        if failed_files:
            logger.warning(
                f"❌ Failed to read {len(failed_files)} files: {', '.join(failed_files)}"
            )

        if verbose:
            print(
                f"\n📋 Files processed: {len(successful_files)} success, {len(failed_files)} failed"
            )

        _run([q for q in query_sequence if q.get("requires_files") and not q.get("final_phase")])
    else:
        logger.warning(
            f"❌ No file-dependent pass - requested_files: {bool(requested_files)}, "
            f"file_reader_callback: {file_reader_callback is not None}"
        )

    # Final phase: always runs, after the file resolution
    _run([q for q in query_sequence if q.get("final_phase")])

    return {
        "analysis_results": analysis_results,
        "queries_and_responses": queries_and_responses,
        "query_count": len(queries_and_responses),
        "files_requested": requested_files,
    }
