"""
Artifact censoring module for Caliper.

This module provides censoring capabilities to filter artifacts before upload:
1. Keyword-based censoring - filters files containing specified keywords/patterns
2. Filename-based censoring - filters files with sensitive filename patterns
"""

from __future__ import annotations

import logging
import stat
import time
from dataclasses import dataclass
from pathlib import Path

from .censoring_rules import (
    COMPILED_KEYWORD_PATTERNS_BYTES,
    KEYWORD_PATTERN_REQUIRED_LITERALS,
    KEYWORD_PATTERNS,
    matches_sensitive_filename,
)
from .timefmt import format_duration, format_time

logger = logging.getLogger(__name__)

# Text file extensions that force a scan regardless of content: a log or config
# file may embed a binary blob in its first kilobyte and still hold secrets
# further down, so the content sniff below must not be allowed to skip them.
TEXT_FILE_EXTENSIONS = {
    ".txt",
    ".log",
    ".yaml",
    ".yml",
    ".json",
    ".xml",
    ".csv",
    ".md",
    ".rst",
    ".py",
    ".js",
    ".html",
    ".css",
    ".sql",
    ".sh",
    ".bash",
    ".conf",
    ".cfg",
    ".ini",
    ".properties",
    ".out",
    ".err",
}

# Fraction of printable bytes (ASCII 32-126, tab, LF, CR) required in the first
# kilobyte of a file for it to be considered text and scanned for secrets.
# Used for files whose extension is not in TEXT_FILE_EXTENSIONS.
# Note: non-ASCII-heavy text (UTF-16, Latin-1 logs) is treated as binary — the
# byte-level patterns and UTF-8-encoded vault secrets cannot match it anyway.
TEXT_PRINTABLE_RATIO_THRESHOLD = 0.7
TEXT_SAMPLE_SIZE = 1024

REDACTED_BYTES = b"[REDACTED]"
DEFAULT_VAULT_REDACTED_BYTES = b"[REDACTED-VAULT]"


def _merge_overlapping_spans(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Merge overlapping or adjacent (start, end) spans into non-overlapping spans.

    Args:
        spans: List of (start, end) tuples representing character ranges.

    Returns:
        Sorted list of merged (start, end) tuples with no overlaps.
    """
    if not spans:
        return []

    sorted_spans = sorted(spans)
    merged = [sorted_spans[0]]

    for start, end in sorted_spans[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end:
            # Overlapping or adjacent — extend the previous span
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))

    return merged


@dataclass
class CensoringResult:
    """Result of censoring operation on a single file."""

    file_path: Path
    censored: bool
    reason: str
    sanitized: bool = False  # True if content was sanitized in-place
    safely_redacted: bool = False  # True if redacted using censor_text (expected)

    def __str__(self):
        if self.sanitized:
            return f"SANITIZED: {self.file_path} ({self.reason})"
        elif self.censored:
            return f"EXCLUDED: {self.file_path} ({self.reason})"
        else:
            return f"ALLOWED: {self.file_path} ({self.reason})"


class ArtifactCensor:
    """Main censoring class that applies keyword and secret filtering."""

    def __init__(
        self,
        vault_secrets: set[str] | None = None,
        secret_mapping: dict[str, str] | None = None,
        censor_text_mapping: dict[str, str] | None = None,
        verbose: bool = False,
        dry_run: bool = False,
    ):
        """
        Initialize the artifact censor.

        Args:
            vault_secrets: Set of secret strings loaded from vaults
            secret_mapping: Dict mapping secret strings to vault/content identifiers
            censor_text_mapping: Dict mapping secret strings to censor_text replacements
            verbose: Enable verbose logging
            dry_run: Skip file modifications while preserving analysis
        """
        self.vault_secrets = vault_secrets or set()
        self.secret_mapping = secret_mapping or {}
        self.censor_text_mapping = censor_text_mapping or {}
        self.verbose = verbose
        self.dry_run = dry_run
        self.last_duration: float | None = None

        # Precomputed byte-level vault secret specs, built once instead of
        # re-stripping and re-encoding every secret for every file:
        # (secret, replacement, has_censor_text, vault_identifier)
        self._vault_secret_specs: list[tuple[bytes, bytes, bool, str]] = []
        for secret in self.vault_secrets:
            if not secret or not secret.strip():
                continue
            stripped = secret.strip()
            has_censor_text = stripped in self.censor_text_mapping
            replacement = self.censor_text_mapping.get(stripped, "")
            replacement_bytes = (
                replacement.encode("utf-8") if has_censor_text else DEFAULT_VAULT_REDACTED_BYTES
            )
            vault_identifier = self.secret_mapping.get(stripped, "unknown vault")
            self._vault_secret_specs.append(
                (stripped.encode("utf-8"), replacement_bytes, has_censor_text, vault_identifier)
            )

        if self.verbose:
            logger.info(
                f"Initialized censoring at {format_time()} with {len(self.vault_secrets)} vault secrets"
            )

    def _is_text_file(self, file_path: Path) -> bool:
        """Check if file is likely a text file.

        Known text extensions force a scan (fast path, and a safety net for text
        files embedding binary blobs). Other files — no extension or unknown one —
        are classified by sniffing their first kilobyte. Binary files are skipped:
        the byte-level patterns cannot match them and redacting binary content
        would corrupt it.
        """
        if file_path.suffix.lower() in TEXT_FILE_EXTENSIONS:
            return True

        try:
            # Read only the first KB to avoid loading large files into memory
            with open(file_path, "rb") as f:
                sample = f.read(TEXT_SAMPLE_SIZE)
        except Exception:
            return False  # If we can't read it, assume it's binary

        if not sample:
            return True  # Empty file is text

        printable_ratio = sum(1 for b in sample if 32 <= b <= 126 or b in (9, 10, 13)) / len(sample)
        return printable_ratio > TEXT_PRINTABLE_RATIO_THRESHOLD

    def _sanitize_file_content(self, file_path: Path) -> CensoringResult:
        """Sanitize file content by replacing sensitive patterns."""
        try:
            # First check if filename itself is sensitive - sanitize these files
            if matches_sensitive_filename(str(file_path)):
                # Replace content with censoring message
                censored_content = (
                    f"Content censored by caliper - sensitive filename: {file_path.name}\n"
                )

                # Write sanitized content back to file (skip if dry run)
                if not self.dry_run:
                    file_path.write_text(censored_content, encoding="utf-8")

                return CensoringResult(
                    file_path,
                    True,
                    f"sensitive filename pattern: {file_path.name}",
                    sanitized=True,
                    safely_redacted=False,
                )

            # Skip non-text files to avoid reading binary content
            if not self._is_text_file(file_path):
                return CensoringResult(file_path, False, "non-text file", safely_redacted=False)

            # Scan raw bytes: files that end up clean (the common case) never pay
            # a UTF-8 decode, and byte offsets stay valid for in-place redaction.
            data = file_path.read_bytes()
            reasons = []

            # Keyword patterns: cheap literal pre-filter, then regex only on
            # patterns that can possibly match this file
            lowered = data.lower()
            all_spans = []
            matched_patterns = set()
            for pattern_idx, literals in enumerate(KEYWORD_PATTERN_REQUIRED_LITERALS):
                if not any(literal in lowered for literal in literals):
                    continue

                pattern = COMPILED_KEYWORD_PATTERNS_BYTES[pattern_idx]
                pattern_matched = False
                for match in pattern.finditer(data):
                    all_spans.append((match.start(), match.end()))
                    pattern_matched = True

                if pattern_matched:
                    matched_patterns.add(pattern_idx)

            keyword_detected = bool(matched_patterns)
            if keyword_detected:
                # Merge overlapping spans to avoid corrupting replacements, then
                # rebuild the content in one pass (repeated slicing would be
                # quadratic in the number of matches)
                merged_spans = _merge_overlapping_spans(all_spans)
                parts = []
                prev_end = 0
                for start, end in merged_spans:
                    parts.append(data[prev_end:start])
                    parts.append(REDACTED_BYTES)
                    prev_end = end
                parts.append(data[prev_end:])
                data = b"".join(parts)

                for pattern_idx in sorted(matched_patterns):
                    reasons.append(f"contains keyword pattern: {KEYWORD_PATTERNS[pattern_idx]}")

            # Track whether only safe censor_text replacements were made
            has_safe_replacements = False
            has_unsafe_replacements = False
            sanitized = keyword_detected

            # Always check for vault secrets, independent of keyword pattern detection
            for secret, replacement, has_censor_text, vault_identifier in self._vault_secret_specs:
                if secret in data:
                    data = data.replace(secret, replacement)
                    sanitized = True

                    if has_censor_text:
                        # Expected vault content with censor_text - add specific reason
                        has_safe_replacements = True
                        reasons.append(f"replaced with censor_text from {vault_identifier}")
                    else:
                        # Unexpected vault content - add to reasons for reporting
                        has_unsafe_replacements = True
                        reasons.append(f"contains vault secret: {vault_identifier}")

            if sanitized:
                # Determine if this was safely redacted (only censor_text, no keywords/unexpected vault)
                safely_redacted = (
                    has_safe_replacements and not has_unsafe_replacements and not keyword_detected
                )

                # Write sanitized content back to original file (skip if dry run)
                if not self.dry_run:
                    try:
                        file_path.write_bytes(data)
                    except PermissionError:
                        # Handle read-only files by making them writable
                        try:
                            # Make file writable
                            file_path.chmod(file_path.stat().st_mode | stat.S_IWUSR)
                            file_path.write_bytes(data)
                        except Exception:
                            # If we still can't write, abort this file export
                            raise

                reason = reasons[0] if reasons else "sensitive content detected"
                return CensoringResult(
                    file_path, True, reason, sanitized=True, safely_redacted=safely_redacted
                )

            return CensoringResult(file_path, False, "content check passed", safely_redacted=False)

        except Exception as e:
            logger.warning(f"Error sanitizing file {file_path}: {e}")
            return CensoringResult(
                file_path, True, f"sanitization failed: {e}", safely_redacted=False
            )

    def censor_files(self, file_paths: list[Path]) -> tuple[list[Path], list[CensoringResult]]:
        """
        Apply censoring to a list of file paths, sanitizing content where possible.

        Args:
            file_paths: List of file paths to check

        Returns:
            tuple: (processed_files, censoring_results)
                processed_files contains original paths for clean files,
                sanitized paths for files with content replacements,
                and excludes files with sensitive filenames
        """
        processed_files = []
        results = []
        start_time = time.monotonic()

        for file_path in file_paths:
            if not file_path.is_file():
                # Skip directories and non-existent files
                processed_files.append(file_path)
                continue

            result = self._sanitize_file_content(file_path)
            results.append(result)

            if not result.censored:
                # Clean file, include original
                processed_files.append(file_path)
            elif result.sanitized:
                # File had content sanitized in-place, include original path
                processed_files.append(file_path)
                if self.verbose:
                    logger.info(f"Sanitized: {result}")
            else:
                # File excluded entirely (e.g., sensitive filename)
                if self.verbose:
                    logger.info(f"Excluded: {result}")

        self.last_duration = time.monotonic() - start_time

        return processed_files, results


def apply_censoring_to_artifacts(
    artifact_paths: list[Path],
    censoring_enabled: bool = True,
    verbose: bool = False,
    vault_secrets: set[str] | None = None,
    secret_mapping: dict[str, str] | None = None,
    censor_text_mapping: dict[str, str] | None = None,
    dry_run: bool = False,
) -> tuple[list[Path], list[CensoringResult]]:
    """
    Apply censoring to artifact paths, sanitizing sensitive content in-place.

    This function processes artifacts by:
    - Replacing sensitive content patterns with "Content censored by caliper" in-place
    - Replacing vault secrets with "*******" or censor_text if available in-place
    - Excluding files with sensitive filename patterns (.pem, .key, files with "secret" in name, etc.)

    Args:
        artifact_paths: List of artifact file paths
        censoring_enabled: Whether to apply censoring
        verbose: Enable verbose logging
        vault_secrets: Set of secret strings to censor
        secret_mapping: Dict mapping secret strings to vault/content identifiers
        censor_text_mapping: Dict mapping secret strings to censor_text replacements
        dry_run: Skip file modifications while preserving analysis

    Returns:
        tuple: (processed_paths, censoring_results)
            processed_paths contains original paths for clean and sanitized files,
            and excludes files with sensitive filenames
    """
    if not censoring_enabled:
        if verbose:
            logger.info("Censoring disabled, allowing all artifacts")
        return artifact_paths, []

    # Apply censoring using keyword and filename patterns
    censor = ArtifactCensor(
        vault_secrets=vault_secrets or set(),
        secret_mapping=secret_mapping or {},
        censor_text_mapping=censor_text_mapping or {},
        verbose=verbose,
        dry_run=dry_run,
    )
    processed_paths, results = censor.censor_files(artifact_paths)

    # Log summary
    sanitized_count = len([r for r in results if r.sanitized])
    excluded_count = len([r for r in results if r.censored and not r.sanitized])
    clean_count = len([r for r in results if not r.censored])

    logger.info(
        f"Censoring complete at {format_time()} in {format_duration(censor.last_duration or 0.0)}: "
        f"{clean_count} clean, {sanitized_count} sanitized, {excluded_count} excluded"
    )

    return processed_paths, results
