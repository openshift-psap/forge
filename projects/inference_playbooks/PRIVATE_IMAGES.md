# Hosted private serving images

This implementation targets Forge PR #322 and the matching Inference Playbooks
contract-v3 importer. Public recipes continue to use the existing v1/v2 contracts.

Declare `image_visibility: private` and `image_env: RHOAI_36_RC_IMAGE` directly in
the recipe's serving block or selected platform override. Commit only the logical
name and generated `private.invalid/runtime:RHOAI_36_RC_IMAGE` placeholders.
One Deployment, LeaderWorkerSet, or LLMInferenceService is supported.

## Hub setup

Provision the `psap-forge-private-images` vault through the existing
Fournos vault mounting mechanism. Its `images.json` file maps logical names to
private image references. `PSAP_FORGE_PRIVATE_IMAGES_SECRET_PATH` points at the
mounted directory outside `ARTIFACT_DIR`. Never pass the image value in a job
environment variable, command argument, recipe, PR comment, or shared config.
The vault is requested only when explicitly enabled for a run.

The reference lives on the Forge hub. Registry pull credentials belong on the
target GPU cluster. This change does not provision either secret.

## Per-run opt-in

Add this directive to the run's PR trigger comment when selecting a private-image
recipe:

```text
/var vaults.test: [psap-forge-private-images]
```

The existing `vaults.test` setting requests the hub mount and makes the vault
mandatory during test-phase initialization. If other test vaults are already
requested, include them in the same list: this override replaces `vaults.test`.
The default HF and export vault selections are independent of this override.

Default public/controller-selected-image runs do not request the private-image
vault. A private recipe without opt-in fails before loading the image binding and
reports the required directive. Once opted in, a missing hub secret, mounted vault
file, or requested image binding fails the run. Keep image references in the vault;
the directive contains only its logical name.

## Execution and evidence

The checked submission boundary verifies the committed source and placeholder
bundle before substituting the image in memory for the secret-handled raw POST.
Public source/submission artifacts remain placeholders. Contract v3 records only
the logical binding, plus any separately checked CI placement override.

Readiness and resource API output are secret-handled. Runtime captures collect
observed image digests in memory and construct approved Pod records before writing.
Only serving configuration, storage/security fields and readiness/image-ID facts
enter those records. Annotations, conditions, termination messages and other
diagnostic fields are omitted. Controller captures retain resource identity;
the verified submitted bundle owns desired configuration.
Private Pod logs and image-status log blocks are omitted. Ready image IDs become
`private`, a withholding marker rather than a fabricated digest. Mismatched
serving images or heterogeneous serving digests fail capture.

Execution artifacts use a separate staging directory. Only explicitly registered
public inputs, test metadata and constructed runtime facts can publish. Native
reports become typed `private-metrics-v1` projections, retaining supported numeric
measurements and units, original-byte checksums and an explicit omitted-field
count. They are not complete raw reports. Caliper KPI-equivalence tests cover both
harnesses. Full Jobs become `private-invocation-v1` records of parsed concurrency
levels and original Job checksums; the matching importer uses those for workload
completeness. The optional `allocation.json` record is constructed only from
sanitized run-owned serving roles, replica counts and GPU resource requests, and
is registered through the same publication checks. Raw logs, diagnostics,
endpoints and unregistered files never copy from staging into the public tree.

Every selected file and relative path is checked for private references,
registry/repository identifiers and observed digests before any publication.
Registry authorities already declared by the public harness configuration may be
shared with the private serving image. Only that exact authority (including port)
is exempted; private repositories, references and digests remain protected.
Bare tags are not substring-scanned against public protocol markers such as
`apps/v1` or `private`; image fields must match the selected placeholder. Failed
checks and failed/interrupted workloads never publish the selected payload.
Persistent restricted diagnostic storage requires separate provisioning;
temporary staging does not provide retention.

The matching Playbooks importer checks v3 against the tested recipe and overrides,
retains pre-release attribution, and omits the private digest. RC results may be
displayed under their intended GA platform without asserting a final GA image was
tested. Public replay validates sanitized configuration and measurements, not the
withheld identity.

## Local proof

Run `python -m pytest projects/inference_playbooks/tests -q`. In the Playbooks
worktree, set `FORGE_PRIVATE_COMPAT_REPO` to this worktree and run
`python -m pytest tests/test_forge_bundle_contract.py -q` for producer/importer
compatibility. These are synthetic proofs, not live cluster benchmarks.
