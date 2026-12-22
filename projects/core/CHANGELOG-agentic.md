# Agentic Framework Changelog

## 2026-12-19 - Failure Review Hardening

Addresses the code review findings on the prognosis change (PR #579).

### Verdict parsing and classification
- The `VERDICT:` line is matched against the whole line: `VERDICT: permanent | flake`
  or trailing commentary no longer yields a label, and a verdict without a non-empty
  `JUSTIFICATION:` is rejected. Off-format responses degrade to no classification
  header, as before.
- With several failures analyzed, the phase classification requires unanimous
  verdicts: a lone, missing, or conflicting verdict keeps the phase
  `internal_error` (a warning is logged).
- The numeric exit code is part of the analysis context, next to the category
  and the reason.

### Exit code guarantee
- A scalar non-zero return is normalized to exit code 1 before the agent
  classification is applied — the process exit code no longer depends on
  whether the model returned a verdict.

### Artifact read confinement
- The files the model asks to read (`NEED_FILES` requests) are confined to
  `ARTIFACT_DIR` and `FORGE_HOME`: an absolute path or a `..` traversal
  resolving anywhere else (symlinks followed) aborts the analysis with
  `status: error`. Previously an absolute path in a file request was opened
  as-is.

### Exit-record analysis mode
- A failing CI phase that wrote no `FAILURE.txt` (e.g. the test phase
  succeeded and postprocessing returned an `internal_error`) is now analyzed
  on its exit record — return code, category, reason — mirroring the exception
  path. It gets a prognosis and a `classification:` header like any other
  failure.

### Preset error handling
- The skeleton, minimal, and inference playbooks CLIs catch `CIError` when
  applying presets (raised by the config for an unknown preset), restoring the
  logged failure path instead of a raw traceback.

### Configuration
- The model settings moved under `agentic_review.model`: `model.model_key`,
  `model.vault.name`, `model.vault.content`, and `model.max_tokens`
  (previously the flat `agentic_review.model_key`, `vault_name`,
  `vault_content`, and `max_tokens`).

## 2026-12-18 - Failure Prognosis: Permanent vs Flake Classification

### New Features
- **Failure Prognosis**: the On-Failure Agent now assesses whether a failure is
  `permanent`, a `flake`, or `indeterminate` — will it reproduce if the test runs
  again in the same conditions?
- **Exit Status as Analysis Context**: the `(exit_code, ExitCategory, reason)`
  record of the failing CI phase is passed to the analysis queries. The category
  is a prior for the analysis; `internal_error` (the default unclassified bucket)
  tells the agent to categorize the failure from the evidence.
- **Agent-Classified Exit Categories**: an unclassified (`internal_error`) failure
  with a confident prognosis is reclassified in the exit status, so the step
  notification reads `agent_permanent_failure` or `agent_flake_failure` instead of
  `internal_error`. Categories the phase raised deliberately (`test_failure`,
  `config_error`, ...) are trusted over the agent's opinion and never overridden.
  On the exception path the classification is saved as an extra exit record before
  the phase's own one (`ExitStatus.primary`, the first record, is what the
  notifications render).
- **Machine-Readable Verdict**: the `FAILURE_REVIEW` notification file now
  starts with a header consumers can parse:

```
**<failure directory>**

classification: <permanent|flake|indeterminate>

<synthetic summary>
```

  The notification carries only the classification. The full prognosis —
  verdict plus the justification citing the evidence — is saved to
  `000__ci_metadata/failure_prognosis_<failure directory>.txt`, out of the
  notification noise.

  When the failure directory is the artifact root (exception mode), the path
  line is skipped instead of rendering a stray `.`.

### Details
- The verdict is emitted by a dedicated `Failure Prognosis` query closing the
  analysis sequence, grounded in the root cause, the detailed file analysis and
  the exit status — not in the failure symptom alone.
- The prognosis is a final-phase query: it runs *after* the requested artifact
  files are read, so it sees the detailed file analysis instead of the
  first-pass `NEED_FILES` requests. Mistaking those file requests for missing
  files skewed the verdict of the first live run (MLflow run `e1f3959a`).
- The verdict is advisory for the exit *code*: it changes the recorded category
  and the message, never the return code.
- The prognosis also lands in the agent log (`🔮 Prognosis: ...`), the
  structured analysis (`structured_analysis["prognosis"]`), and the JSON output
  of the failure-review CLI (`result["analyses"][i]["prognosis"]`).
- A response that does not follow the strict `VERDICT:`/`JUSTIFICATION:`
  format yields no classification header (a warning is logged) — the summary
  is still written.
- **Analysis robustness** (from a live run whose final report claimed missing
  files):
  - `NEED_FILES` markers are stripped from the stored analysis results and
    replaced with an explicit note — raw markers leaking into downstream
    prompts were read as missing-file evidence.
  - An empty model response is retried once and never stored: a model that
    exhausted its token budget on hidden reasoning returned 0 chars, silently
    dropping the detailed file analysis.
  - `max_tokens` comes from the vault model config (default 16384, gateway
    accepts up to 1048576) instead of the hardcoded 4096 that truncated
    outputs.
  - Bare-filename file requests resolve through a filename search over the
    artifact tree, so `variable_overrides.yaml` finds
    `000__ci_metadata/variable_overrides.yaml`.

## 2026-06-24 - Configurable Agentic Processing

### New Features
- **Agentic Agent Review System**: Automated failure analysis and config review using LLM
  - **On-Failure Agent**: Automatically analyzes test failures when CI commands fail
  - **Config Review Agent**: Reviews configuration changes for potential issues
- **Configurable Models**: Select AI models and enable/disable agents per environment
- **CLI Model Override**: `--model-key` parameter for failure analysis

### Configuration
```yaml
agentic:
  enabled: true                    # Enable agent review system
  model_key: default         # AI model for analysis
  on_failure:
    enabled: true                  # Auto-analyze test failures
  config_review:
    enabled: true                  # Review configuration changes
```

### Benefits
- **Automated Failure Analysis**: AI automatically investigates test failures and provides root cause analysis
- **Proactive Config Review**: Catch configuration issues before deployment

### Programmatic Usage

**On-Failure Agent Decorator**:
```python
@agent_review_on_failure
def test(ctx) -> int:
    return test_toolbox_run()
```

**Config Review Trigger**:
```python
trigger_config_review_for_ci(env.BASE_ARTIFACT_DIR, async_mode=True)
```

### CLI Usage
```bash
# Use configured model
python projects/core/agentic/on_failure/cli.py --base-artifact-dir /path/to/artifacts

# Override model
python projects/core/agentic/on_failure/cli.py --model-key custom-model --base-artifact-dir /path/to/artifacts
```
