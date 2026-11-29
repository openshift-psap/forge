# Proposal: opt-in private-image vault for inference playbooks

Status: accepted; implemented using the existing `vaults.test` override.

This proposal is stacked on [Forge PR #322](https://github.com/openshift-psap/forge/pull/322),
whose source branch is `thameem-abbas/forge:feat/combined-temp`. The starting
revision is `6a6165c63b480b58955b98d6a213716e4d92e87a`.

## Observed problem

[Inference Playbooks PR #151](https://github.com/openshift-psap/inference-playbooks/pull/151)
pinned that Forge revision for a public/controller-selected-image run. Its
[Prow job](https://prow.ci.openshift.org/view/gs/test-platform-results-public/pr-logs/pull/openshift-psap_inference-playbooks/151/pull-ci-openshift-psap-inference-playbooks-main-forge/2127067105193889792)
failed during Fournos secret resolution, before a benchmark PipelineRun was
created:

```text
Secret 'vault-psap-forge-private-images' (ref 'psap-forge-private-images') not found in namespace psap-secrets
```

At the starting revision:

- `projects/inference_playbooks/orchestration/config.d/vaults.yaml` lists
  `psap-forge-private-images` under `test-optional`.
- The project's `orchestration/ci.py` registers `vault.phase_vault_list_all`
  with the Fournos resolver.
- `projects/core/library/vault.py` combines mandatory and optional categories.
- `projects/core/ci_entrypoint/fournos_resolve.py` writes that combined list to
  `FournosJob.spec.secretRefs`, without preserving optionality.

Consequently, the hub requires the private-image vault even for this recipe,
which has no private-image binding.

## Intended behavior and acceptance criteria

- Default inference-playbooks runs omit `psap-forge-private-images` from their
  resolved Fournos secret references and can pass that resolution step when
  the private-image vault is absent.
- Explicit opt-in requests the private-image vault for runs that need it.
- An opted-in run with a missing required vault fails with an actionable error.
- Existing HF and export vault selection continues to work.
- Focused regression coverage demonstrates the default and opted-in paths,
  including failure when an opted-in dependency is unavailable.

## Decision

Private-image runs explicitly request the vault with:

```text
/var vaults.test: [psap-forge-private-images]
```

The project defaults omit the private-image vault. Existing Forge configuration
handling includes the opted-in vault in Fournos secret references and validates
it as mandatory during the test phase. Private recipes without opt-in fail with
guidance before loading the image binding.

See [the hosted private-image guide](../../projects/inference_playbooks/PRIVATE_IMAGES.md)
for setup and per-run usage. Regression coverage is in
`projects/inference_playbooks/tests/test_private_vault_opt_in.py`.
