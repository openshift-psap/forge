# Caliper

Artifact post-processing: parse labeled test trees, visualize, KPIs, export to OpenSearch / S3 / MLflow.

**Specification**: [specs/009-artifact-post-processing/spec.md](../../specs/009-artifact-post-processing/spec.md)

## CLI

- `--artifacts-dir` (`--base-dir`): root directory of the **test artifact tree** (where `__caliper_test_metadata__.yaml` lives). Manifest YAML is discovered here unless `--postprocess-config` points elsewhere.
- `--plugin-module` (`--plugin`): dotted Python **import path** for the plugin module (`get_plugin()`), overriding `plugin_module` in the manifest when both are set.

```bash
caliper --artifacts-dir /path/to/artifacts parse
caliper --plugin-module my_package.caliper_plugin --artifacts-dir /path visualize \
  --output-dir ./out --report-group default
```

Install optional backends: `pip install -e '.[caliper]'`

## Regression detectors

Set `regression_config["SCALAR_RELATIVE_CHANGE"]["detector"]` in your plugin's
`AnalysisConfig`. The available detectors are `mean`, `median`,
`geometric_mean`, and `otava`. The default is `mean`. Geometric mean requires
positive finite values. Curve KPIs use the area-under-curve comparison.

Install `forge[otava]` or run `pip install -e '.[caliper,otava]'` from the
Forge checkout to enable Otava. Caliper builds a separate series for each
matching KPI and workload. Otava uses at least four finite, earlier observations
with timezone-aware timestamps and can use multiple runs of the same build.
`max_baseline_points` limits the number of previous observations.

Otava finds the most recent significant change in the series through the run under
analysis. Caliper applies the plugin's direction and threshold rules to the means
of the segments on either side of that change. A detected regression can keep
appearing while that change remains the most recent one in the historical window.

## Commands

| Command | Purpose |
|---------|---------|
| `parse` | Traverse, parse, write parse cache |
| `visualize` | Plots + HTML from unified model |
| `kpi generate` / `import` / `export` / `analyze` | Canonical KPI pipeline |
| `artifacts export` | File upload to S3 / MLflow |
| `ai-eval-export` | AI evaluation JSON |

See [quickstart.md](../../specs/009-artifact-post-processing/quickstart.md) and [plan.md](../../specs/009-artifact-post-processing/plan.md).
