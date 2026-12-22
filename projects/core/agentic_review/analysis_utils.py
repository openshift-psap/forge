"""
Generic Analysis Utilities for FORGE Agentic Processing

This module contains utilities for processing and analyzing LLM responses
and other analysis data that can be used across different agentic workflows.
"""

import re

PROGNOSIS_VERDICTS = ("permanent", "flake", "indeterminate")


def extract_structured_analysis(analysis_text: str) -> dict:
    """
    Extract structured analysis from LLM response

    Args:
        analysis_text: Raw LLM response text

    Returns:
        Dictionary with extracted structured elements
    """
    extracted = {
        "root_cause": "",
        "failed_step": "",
        "trigger": "",
        "raw_analysis": analysis_text,
    }

    # Define patterns to match the 5-point structure
    patterns = {
        "root_cause": [
            r"(?:1\.|•|\*)\s*\*\*Root Cause\*\*:?\s*(.+?)(?=(?:2\.|•|\*)\s*\*\*|$)",
            r"\*\*Root Cause\*\*:?\s*(.+?)(?=\*\*|$)",
            r"Root Cause:?\s*(.+?)(?=Failed Step|Trigger|Fix|Prevent|$)",
        ],
        "failed_step": [
            r"(?:2\.|•|\*)\s*\*\*Failed Step\*\*:?\s*(.+?)(?=(?:3\.|•|\*)\s*\*\*|$)",
            r"\*\*Failed Step\*\*:?\s*(.+?)(?=\*\*|$)",
            r"Failed Step:?\s*(.+?)(?=Root Cause|Trigger|Fix|Prevent|$)",
        ],
        "trigger": [
            r"(?:3\.|•|\*)\s*\*\*Trigger\*\*:?\s*(.+?)(?=(?:4\.|•|\*)\s*\*\*|$)",
            r"\*\*Trigger\*\*:?\s*(.+?)(?=\*\*|$)",
            r"Trigger:?\s*(.+?)(?=Root Cause|Failed Step|Fix|Prevent|$)",
        ],
    }

    # Try to extract each field using multiple patterns
    for field, field_patterns in patterns.items():
        for pattern in field_patterns:
            match = re.search(pattern, analysis_text, re.DOTALL | re.IGNORECASE)
            if match:
                # Clean up the extracted text
                value = match.group(1).strip()
                # Remove extra whitespace and newlines
                value = re.sub(r"\s+", " ", value)
                # Remove trailing punctuation patterns
                value = re.sub(r"\s*(?:\n|$)", "", value)
                extracted[field] = value
                break

    return extracted


def extract_prognosis(analysis_text: str) -> dict:
    """
    Extract the failure prognosis from a query_prognosis LLM response.

    The query asks for a strict format:

        VERDICT: permanent | flake | indeterminate
        JUSTIFICATION: <one or two sentences>

    The verdict line must carry exactly one label: `VERDICT: permanent | flake`
    or trailing commentary on the line are off-format and rejected. A verdict
    without a non-empty justification is rejected too — the classification is
    not recorded without the evidence backing it.

    Args:
        analysis_text: Raw LLM response of the prognosis query

    Returns:
        Dictionary with:
        - "verdict": one of PROGNOSIS_VERDICTS, or "" when the response does
          not follow the expected format (the caller then skips the verdict)
        - "justification": the evidence cited for the verdict
    """
    # Anchor to the whole verdict line: a loose search would accept
    # 'permanent' out of 'VERDICT: permanent | flake'.
    verdict_match = re.search(
        r"^\s*VERDICT:\s*(\w+)\s*$", analysis_text, re.IGNORECASE | re.MULTILINE
    )
    justification_match = re.search(
        r"JUSTIFICATION:\s*(.+?)\s*\Z", analysis_text, re.DOTALL | re.IGNORECASE
    )

    verdict = verdict_match.group(1).lower() if verdict_match else ""
    if verdict not in PROGNOSIS_VERDICTS:
        verdict = ""

    justification = ""
    if justification_match:
        justification = re.sub(r"\s+", " ", justification_match.group(1)).strip()

    if not justification:
        verdict = ""

    return {"verdict": verdict, "justification": justification}
