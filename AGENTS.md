# FORGE CI Framework — Agent Instructions

## Project Overview

FORGE is a CI/CD testing framework that orchestrates Kubernetes workloads on OpenShift clusters.
It uses a Python DSL to define tasks, apply manifests, and collect artifacts for debugging.

Key paths:
- `projects/` — individual project test harnesses
- `projects/NAME/orchestration` — upper layer of the test harness (config, prepare, test, cleanup)
- `projects/NAME/toolbox` — lower layer of the test harness (toolbox of scripts altering the state of the cluster, using the DSL language)
- `projects/NAME/test` — unit testing of the test harness
- `projects/core/dsl/` — shared DSL (task execution, k8s utilities, shell helpers)
- `fournos/gitops/` — Tekton pipelines and GitOps base workflows (irrelevant for most Forge work — do not explore unless explicitly asked)
- `projects/fournos_launcher/` — Fournos launcher orchestration (irrelevant for most Forge work — do not explore unless explicitly asked)
- `docs/` — project documentation

## Architectural Boundaries & Layering
This codebase enforces strict directory-based module layering. When modifying a file, look at its directory path to determine its allowed dependencies. You are strictly forbidden from creating circular dependencies or importing from higher-level layers.

* **Orchestration Layer (`projects/NAME/orchestration/`):**
  - *Allowed:* May import from `projects/*/toolbox/`, `projects/caliper/orchestration`, and `projects/core/sitemap`.
  - *Constraint:* You may only import public exports (defined in `__init__.py` or explicitly public functions). Do not deep-import internal files.
  - *Constraint:* NEVER import from `projects/caliper/engine`.
  - *Responsibilities:* Coordinate CI phases and read lightweight metadata. Put metrics capture, resource cleanup, and other multi-step cluster operations in toolboxes so their logs and artifacts follow the DSL conventions.
  - *Component boundaries:* Use the component's public CLI entrypoint when an operation would otherwise require importing internal engine functions.

* **Toolbox Layer (`projects/NAME/toolbox/`):**
  - *Allowed:* Agnostic utilities, standard library and external pip dependencies, `projects/core/dsl`, `projects/core/sitemap`, and other projects' `projects/*/toolbox/` commands.
  - *Constraint:* NEVER import from `projects/*/orchestration/` or `projects/core/library`.

* **Caliper Layer (`projects/caliper/`):**
  - *Allowed:* `projects/caliper/orchestration` may import from `projects/core/library/`.
  - *Standalone:* `projects/caliper/engine` NEVER imports from any other `project/*`.

If a requested change requires violating these directory boundaries, reject the task and state that the architecture forbids it.

## Security: Secret Handling (CRITICAL)

**NEVER write secrets or sensitive data to artifact directories, logs, or files.**

### Rules

1. **Never persist secrets to `ARTIFACT_DIR`.**
   The `oc_apply(path, manifest)` helper writes the manifest YAML to disk before applying it.
   If the manifest contains sensitive data (passwords, tokens, pull-secrets, certificates, API keys),
   it MUST NOT be written to any path under `env.ARTIFACT_DIR`.

2. **Use `oc("apply", "-f", "-", input_text=..., handled_secretly=True)` for secrets.**
   Apply secrets via stdin or a dedicated helper that does not persist the payload.
   Never use the standard `oc_apply()` for Secret-kind manifests.

3. **Never log secret values.**
   Do not print, log, or include in error messages: passwords, tokens, bearer credentials,
   TLS keys, pull-secret `.dockerconfigjson`, or any `data:`/`stringData:` field from a Secret.

4. **Check the `kind:` field.**
   Before calling `oc_apply(artifact_path, manifest)`, verify that `manifest.get("kind") != "Secret"`.
   If it is a Secret, use a non-persisting apply path.

5. **Artifact directories are public.**
   Treat everything under `ARTIFACT_DIR` as if it will be published on the internet.
   Only write non-sensitive operational data (CRs, logs, pod descriptions, events).
   Pod/Deployment and other resources are safe to store, as they must not contain secrets. See point 9.
   Kubernetes Secret objects should never be stored in the artifacts. Kubernetes Secret descriptions can be safely stored.

7. **Use the vault module.**
    Use the project `projects.core.library.vault` module to access the secrets, stored in files. Consider all the content of these files as secret.

8. **Never pass secrets via environment variables**
    For transparency and post-mortem troubleshooting, the environment variables are saved to disk at multiple locations. Do not use environment variables to pass a secret between two components. There might be few exceptions to this rule (MLFlow, AWS), but they must be handled with care.

9. **Never pass secrets via Pod environment variables**
   The Pod definition will be stored in public artifacts. Do no use plain text Pod environment variables to pass secrets to the Pod. Instead, use Secret resources and Pod environment variables that reference this secret.

10. **Never create secrets from literal values in commands.**
   Do not pass secret material through command-line arguments or other command text, including
   `--from-literal`, because commands may be captured in logs or artifacts. Write the secret to a
   securely created temporary file outside `ARTIFACT_DIR` and use `--from-file`. Never log the
   secret contents or the command containing them.

### Safe Patterns

```python
# GOOD: Apply a Secret without persisting to disk
def apply_secret(manifest: dict) -> None:
    """Apply a Secret manifest via stdin — nothing written to disk."""
    import yaml
    from projects.core.dsl.utils.k8s import oc

    oc("apply", "-f", "-", input_text=yaml.safe_dump(manifest, sort_keys=False))


# GOOD: Guard before using oc_apply
def safe_oc_apply(artifact_path, manifest):
    if manifest.get("kind") == "Secret":
        raise ValueError(
            f"Refusing to write Secret '{manifest['metadata']['name']}' to artifacts. "
            "Use apply_secret() instead."
        )
    oc_apply(artifact_path, manifest)


# GOOD: Pass secret data by file path; the value must never appear in command text
run_command(
    "create",
    "secret",
    "generic",
    "example-secret",
    "--from-file=SECRET_VALUE=/secure/temp/path",
)
```

### Forbidden Patterns

```python
# BAD: Writing a pull-secret to artifacts
src_dir = env.ARTIFACT_DIR / "src"
oc_apply(src_dir / "image-pull-secret.yaml", secret_manifest)  # LEAKS CREDENTIALS

# BAD: Logging secret content
logger.info(f"Applying secret: {manifest}")  # LEAKS if manifest has sensitive data

# BAD: Including tokens in error messages
raise RuntimeError(f"Failed to auth with token {token}")  # LEAKS TOKEN

# BAD: Passing secret material as a command-line literal; command text may be logged
run_command(
    "create", "secret", "generic", "example-secret", "--from-literal=SECRET_VALUE=" + secret
)
```

## Error Handling: Never Swallow Exceptions

**Never catch-and-warn silently.** A `logger.warning(...)` inside a bare `except` gets buried in logs and failures go unnoticed for weeks.

### Rules

1. **Raise typed exceptions.** Use `ValueError`, `FileNotFoundError`, `RuntimeError` — not `logger.warning()` + `return ""`.
   Missing required config, vault data, resources, and invalid parsed output are errors. Let the caller decide whether a failure is recoverable.

2. **Register visible notifications for operational failures.**
   Use `ci.add_notification_file(name, message)` so failures appear in GitHub notifications,
   not just in log streams nobody reads.

3. **Bootstrap edge cases belong in the project, not shared libraries.**
   If a new nightly test has no previous MLflow run yet, the *project orchestration* should
   handle that gracefully (e.g., catch the exception and treat it as "no previous version").
   Shared/library code should raise — callers decide policy.

### Forbidden

```python
# BAD: Exception swallowed, failure invisible
try:
    upload_traces(data)
except Exception:
    logger.warning("Upload failed; continuing", exc_info=True)

# BAD: Returning empty string instead of raising
if connection is None:
    return ""  # caller has no idea something broke
```

### Correct

```python
# GOOD: Raise so caller can decide
if connection is None:
    raise ValueError("MLflow connection failed — check vault config")

# GOOD: If truly optional, still make it visible
try:
    upload_traces(data)
except Exception:
    logger.exception("Trace upload failed")
    ci.add_notification_file("trace-upload-failed", "Profiler trace upload failed — check logs")
    raise
```

## Layer Isolation: Toolbox Independence

Toolbox scripts are the **lower layer** — standalone, reusable cluster-state commands.
Orchestration is the **upper layer** — CI phases, config, presets.

### Rules

1. **Toolbox must never import from orchestration.**
   No `from projects.NAME.orchestration.runtime_config import cfg` in toolbox code.
   No `from projects.library.core import config` in toolbox code.
   All inputs come through the `run()` entrypoint parameters for strong isolation.

2. **Pass all values explicitly via `run()` parameters.**
   Treat a toolbox call as a CLI invocation. Declare typed parameters and put optional defaults in the entrypoint signature. Use a file with a defined schema, such as a Pydantic model, for structured settings. Simple key/value maps such as pod environment variables are fine.

3. **Manifests and templates live with their toolbox command.**
   Use `projects/NAME/toolbox/COMMAND_NAME/manifests/` or `templates/`. Keep shared platform manifests in the owning project’s `library/manifests/`.

4. **Reuse toolbox commands and DSL helpers.**
   Check for an existing operation before adding raw `oc` or `shell.run` calls. Use multiline strings for shell scripts with several commands and reuse helpers for repeated pod execution or file transfers.

5. **Document toolbox usage through the standard runner.**
   Show `./bin/run_toolbox <project> <script> ...` in READMEs and docstrings.

### Forbidden

```python
# BAD: Toolbox importing orchestration config
from projects.llamastack.orchestration.runtime_config import cfg

hpa_cfg = cfg.get_hpa_config()
min_replicas = hpa_cfg.get("min_replicas", 1)
```

### Correct

```python
# GOOD: All config passed through entrypoint
@entrypoint
def run(*, min_replicas: int = 1, max_replicas: int = 4, memory_target: int = 75):
    """
    Configure HPA for the deployment.

    Args:
        min_replicas: Minimum replica count
        max_replicas: Maximum replica count
        memory_target: Target memory utilization percentage
    """
    return execute_tasks(locals())
```

## Kubernetes Operations and Readiness

### Rules

1. **Never use `time.sleep(N)` to wait for cluster state changes.**
   Arbitrary sleeps are unreliable — too short in slow environments, wasted time in fast ones.

2. **Use `@retry` to poll for readiness.**

```python
# GOOD: Poll until resource is ready
@retry(attempts=60, delay=30, backoff=1.0)
@task
def wait_until_ready(args, ctx):
    status = oc_get_json("datasciencecluster", "default-dsc")["status"]["phase"]
    return status == "Ready"
```

3. **Reuse existing wait toolbox scripts.**
   Before writing a new wait loop, check `projects/rhoai/toolbox/`, `projects/rhaiis/toolbox/`,
   `projects/core/` — many wait patterns already exist.

4. **Use idiomatic Kubernetes commands.**
   Prefer `oc scale <kind>/<name> --replicas=N` for scaling. Wait for a rollout only if the next operation requires it.

## Project Configuration

`config.project.get_config()` returns typed values from YAML. Do not cast.

```python
# BAD: YAML already returns int
replicas = int(config.project.get_config("runtime.replicas"))


# BAD: Custom bool coercion for YAML values
def _as_bool(value):
    return value.strip().lower() not in ("false", "0", "no")


# GOOD: Trust YAML types
replicas = config.project.get_config("runtime.replicas")


# BAD: Default value hides a missing key, print=False hides what the run used
forge_pull_sha = config.project.get_config(
    "nightly.fjob.env.PULL_PULL_SHA", None, print=False, warn=False
)


# GOOD: Placeholder declared in project YAML (`PULL_PULL_SHA: null` under
# `fjob.env`), fetch is logged
forge_pull_sha = config.project.get_config("nightly.fjob.env.PULL_PULL_SHA")
```

If a config value has the wrong type, fix the YAML — not the code.

- Keep external identifiers such as repositories, images, and sources in project YAML so jobs can override them through `configOverrides`.
- Read typed settings through `config.project.get_config()`. Let missing required keys raise an error, avoid overlay classes that repeat YAML defaults, and declare config dependencies with `@requires` where supported.
- **Do not pass default values to `get_config()`.** More often than not, a default silently masks a missing key. If a setting is genuinely optional, declare a placeholder in the project YAML (`key: null`, `key: {}`) so the key always exists, the optionality is visible in the config, and the fetch is logged. Optional-ness belongs in the YAML, not in Python signatures.
- **Log single-value fetches.** Never pass `print=False` when fetching a single value: the `get_config: <path> --> <value>` log line is the traceability record of what the run actually used. `print=False` is reserved for secrets (`handled_secretly=True`) and framework-internal reference resolution.
- **Shared config sections use `__defaults`.** A `config.d/` chunk can inherit a component-owned base file: `__defaults: <path relative to FORGE_HOME>` (e.g. `projects/core/nightly/base_config.yaml`); the chunk then defines only the keys it needs to update. A defaults file declaring `__extra_keys_allowed: false` at its top level closes its schema: chunks may only set declared keys (typos fail at config load), `null` placeholders accept any type and mark free-form values, and a nested `__extra_keys_allowed: true` re-opens a subtree.
- **Components can ship presets with their defaults.** A component that owns a defaults file can also ship a `presets.yaml` next to it (declaring `__multiple: true`, one preset per top-level key, e.g. `projects/core/agentic_review/presets.yaml`). Every project whose chunk pulls the defaults gets these presets in its registry automatically; the project's own `presets.d/` overrides them by redefining the name. A chunk can opt out with `__include_presets: false` next to its `__defaults` reference. This keeps a component's config schema and the presets that drive it from drifting apart across projects.
- Move large blocks of static text, SQL, or mappings out of Python and into YAML.

## Don't Duplicate Framework Behavior

Before implementing preset handling, vault init, phase registration, or PR arg parsing —
check what `config.init()`, `ci_base`, and core library already provide.

- Preset application: handled by `config.init()`
- Common preset values: define them in a base preset and use `extends: [base-preset]`
- Config overrides: handled by `config.project.apply_config_overrides()`
- Secret paths: resolve them through the vault API
- `/test` directives: handled at framework level

Duplicating framework behavior leads to drift and subtle bugs. Allow projects to select vaults by preset and attach their own CI phase hooks or decorators.

## CI and CLI Entrypoints

- Keep standard CI phases such as prepare, test, and cleanup in `ci.py`. Use `cli.py` for manual or developer workflows.
- Consume or validate every value in list arguments such as `project.args`. Raise an error for unsupported extra arguments.

## Environment Variable Hygiene

If you temporarily set an environment variable, restore it in a `finally` block.

```python
# GOOD: Cleanup in finally
old_value = os.environ.get("MLFLOW_WORKSPACE")
try:
    os.environ["MLFLOW_WORKSPACE"] = workspace
    # ... do work ...
finally:
    if old_value is None:
        os.environ.pop("MLFLOW_WORKSPACE", None)
    else:
        os.environ["MLFLOW_WORKSPACE"] = old_value
```

## Pull Requests: A Tracking Issue Is Required

**Every PR must reference an existing tracking issue — a GitHub issue or a Jira issue.**
A PR without a tracking issue has no agreed problem statement, no acceptance criteria, and
nowhere to record follow-ups.

### Rules

1. **Check for the issue before creating the PR.**
   Before opening a PR, confirm an issue exists that describes the problem and the intended change.

2. **No issue yet? Create it first.**
   If no issue exists, create one (or ask the user to create it) with the problem statement,
   the proposed change, and acceptance criteria. Do not open the PR until it has an issue
   number — do not backfill the issue after the PR is up.

3. **Link the issue in the PR body.**
   Use `Fixes #NNN` when the PR closes a GitHub issue, or `Refs #NNN` for partial work.
   For Jira, include the issue key (e.g. `PSAP-123`, `RHAIRFE-45`, `INFERENG-67`), or a full
   browse URL such as `https://issues.redhat.com/browse/RHEL-123` for any project.
   Jira issues are usually private, so the reference is matched as text and is not resolved
   or verified by CI.
   Never leave placeholders such as `Fixes #TBD` or "no issue" in a PR that is ready for review.

4. **One issue per PR.** If a change spans multiple issues, link each one with `Refs`,
   or split the PR so each maps to a single issue.

### Ready to merge

Every PR carries a `Ready to merge` checklist item in its description. The author ticks
the box to confirm the PR can be merged by a bot when ready; until then a `ready-to-merge`
commit status stays `pending`.

**AI agents must NEVER tick this box.** It is the human author's explicit confirmation
that a bot may merge the PR: an agent ticking it would void the very safeguard it
exists for.

### Enforcement

The `Require tracking issue` GitHub Actions workflow checks the PR body on open, edit, and
synchronize, and posts a `tracking-issue` commit status: `pending` while no issue is
referenced, `success` once one is. It accepts GitHub issue references
(`Fixes #NNN`, `Refs #NNN`, `Fix: #NNN`, issue URLs), Jira keys for the PSAP, RHAIRFE, and
INFERENG projects, and Jira browse URLs for any project (string match only; Jira issues
are private and are not resolved).

When no valid reference — and no explicit skip — is present, the workflow appends
`Fix: TICKET-MISSING` to the PR description. The author replaces it with the real
reference, and the workflow removes the placeholder automatically once a reference (or an
explicit skip) is present. Never leave the placeholder in a PR that is ready for review.

An explicit `Fix: SKIP` (case-insensitive: `SKIP`/`SKIPPED`) is accepted when a change
genuinely does not need a tracking issue (e.g. a typo fix). Do not use a skip to dodge
creating an issue that should exist.

The workflow also appends the `Ready to merge` checklist item when missing and posts a
`ready-to-merge` commit status, `pending` until the author ticks the box.

It applies to every PR regardless of the tool or agent used. Once the
checks are required by branch protection, a PR without an issue reference (or an explicit
skip) or with an unticked box cannot merge.

### Forbidden

```
# BAD: PR opened with no tracking issue
gh pr create --title "fix(rhaiis): ..." --body "Fixes a bug."

# BAD: Placeholder left in the body
Fixes #TBD

# BAD: Issue opened only after the PR is already up for review
```

### Correct

```
# GOOD: issue created/found first, then referenced from the PR body
Fixes #412

# GOOD: Jira tracking issue key
PSAP-123

# GOOD: change that genuinely needs no tracking issue
Fix: SKIP
```

## GitHub Interaction Rules

When creating or posting any content to GitHub (issues, PR descriptions, comments, replies, etc.):

### Rules

1. **Always identify as an agent.**
   Every piece of content posted to GitHub by an agent must clearly state that it was written by
   an agent, not a human. This includes issue bodies, PR descriptions, comments, and replies.
   Include an explicit marker such as `[Agent generated]` at the start of the content.

2. **Never use first person.**
   Do not use "I", "me", "my", or "mine" when writing comment text. Use impersonal phrasing instead
   (e.g., "This change introduces…", "The suggestion is…", "This was addressed in…").

3. **Discourage using agents to reply to human comments.**
   When asked to reply to a comment written by a human, warn the user that human comments
   deserve a human reply. Suggest that the user write the response themselves. Only proceed
   with an agent-generated reply if the user explicitly confirms after the warning.

4. **Do not change PR state or modify existing comments.**
   Agents may post new comments or replies only under Rules 1–3.
   This includes:
   - Do not resolve review comments.
   - Do not close, merge, or approve PRs.
   - Do not tick the `Ready to merge` checkbox in a PR description — that is the
     author's explicit confirmation that a bot may merge the PR.
   - Do not trigger CI tests (e.g., `/test fournos ...` or any `/test` directive).
   - Do not add labels, change assignees, or modify PR metadata.
   Agents are read-and-comment only — all state changes must be performed by the user.

### Examples

```
# BAD: No identification, uses first person
I think this looks good, I'll merge it.

# BAD: No identification
This change looks correct and has been addressed.

# GOOD: Identified, impersonal, with disclaimer
[Agent response] This change appears correct. The issue raised in the
previous comment has been addressed in commit abc123.

# GOOD: Warning before replying to a human comment
"This comment was written by a human reviewer. Human comments are best
answered by a human. Consider writing the reply yourself. Proceed with
an agent-generated reply?"
```

## Code Style: Early Returns Over Nesting

Keep indentation levels low. Use early returns (guard clauses) instead of nested `if` blocks.

```python
# BAD: Unnecessary nesting
def get_title(context):
    if context.pr_number:
        title = fetch_title(context.pr_number)
        if title:
            return f"PR #{context.pr_number}: {title}"
    return ""


# GOOD: Early returns, flat structure
def get_title(context):
    if not context.pr_number:
        return ""

    title = fetch_title(context.pr_number)
    if not title:
        return ""

    return f"PR #{context.pr_number}: {title}"
```

## Linter: Unused Import Removal

The project's linter (run as a post-save hook) **automatically removes unused imports**.
When extracting code into a new function or moving code between functions, verify that
every `import` the moved code depends on is actually used in its original location.
If the import is only needed by the extracted function, add it inside that function
(or at the top of the file if it is used in multiple places). Do not assume an import
will survive just because it exists in the file — the linter will erase it if the
remaining code in its scope no longer references it.

## Legacy support

Overall, we do not want legacy support. Do not implement legacy fallback, unless explicitly requested by the user.
