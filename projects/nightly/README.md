# Shared nightly Forge project

The `nightly` project runs the common version check and artifact export for a
selected Forge project. Set `nightly.project` on its FournosJob. The target
project supplies its nightly configuration in
`projects/<project>/nightly_resolvers/nightly.yaml`.

The target file follows a fixed contract. It must define:

- `nightly.source`, naming one entry in `nightly.sources`
- `nightly.sources.<source>.receiver`, plus any settings that receiver requires
- `nightly.verifier` and its verifier-specific settings under `nightly`
- `nightly.submit_and_wait` with `cluster`, `version_key`, `pipeline`,
  `preset`, and `owner`
- `caliper.export.backend.mlflow.config.workspace`, `experiment`, and
  `run_naming.single_run`

The file shape is:

```yaml
nightly:
  source: <source-name>
  sources:
    <source-name>:
      receiver: <dotted-class-path>
      # receiver-specific settings
  verifier: <dotted-class-path>
  # verifier-specific settings
  submit_and_wait:
    cluster: <cluster>
    version_key: <config.key>
    pipeline: <pipeline>
    preset: <preset>
    owner: <owner>

caliper:
  export:
    backend:
      mlflow:
        config:
          workspace: <workspace>
          experiment: <nightly-status-experiment>
          run_naming:
            single_run: <run-name-template>
```

Missing required sections or MLflow settings fail during initialization. The
shared runner submits and waits for a child FJob using the target project's
settings. Its own export uses the target's MLflow workspace, experiment, and
run name. The nightly runner has no Slack channel; the child job uses the
target project's normal CI configuration.

Example FournosJob fields:

```yaml
spec:
  pipeline: nightly
  configOverrides:
    nightly.project: mcp_gateway
  executionEngine:
    forge:
      project: nightly
```
