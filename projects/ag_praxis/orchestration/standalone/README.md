# Standalone Praxis lifecycle

Use this entry point inside the Forge ag_praxis project to prepare a source-built Praxis gateway with file-backed authentication, PostgreSQL 18 and an llm-d inference simulator. Between benchmark runs, cleanup retains the application, credentials, namespace and PVCs. The managed one-turn entry point has its own lifecycle.

## Prepare

From the Forge repository root, use a Forge Python environment and an authenticated OpenShift CLI. Keep the kubeconfig on disk. The Forge task runtime records its environment in the artifact directory. Start with a clean environment as shown below.

```bash
export ARTIFACT_DIR=$(mktemp -d)
mkdir -p "$ARTIFACT_DIR/000__ci_metadata"
# Copy a reviewed, nonsecret settings file with the structure illustrated below.
cp "$SITE_SETTINGS" "$ARTIFACT_DIR/000__ci_metadata/variable_overrides.yaml"
env -i HOME="$HOME" PATH="$PATH" KUBECONFIG="$KUBECONFIG" ARTIFACT_DIR="$ARTIFACT_DIR" \
  python -m projects.ag_praxis.orchestration.standalone_cli prepare
```

Example site settings (replace the worker hostnames and image reference):

```yaml
multiturn.lifecycle: reuse
multiturn.stack.praxis_node: worker-a
multiturn.stack.simulator_node: worker-b
multiturn.stack.praxis_image: registry.example.org/team/praxis@sha256:<built-image-digest>
multiturn.stack.simulator_itl_ms: 30
```

Forge loads [`config.d/multiturn.yaml`](../config.d/multiturn.yaml) as the `multiturn` section. Set `multiturn.namespace` to select the deployment namespace. Prepare derives the HTTPS endpoint from the Praxis Service and that namespace. With the defaults, the base URL is `https://praxis.praxis-multi-turn.svc:8080`.

The client reads its bearer token from the `token` key of `multiturn.connection.client_secret` (default `praxis-file-client`). Use `multiturn.connection.ca_configmap` to select the service CA ConfigMap (default `postgres-service-ca`). OpenShift injects the bundle under `service-ca.crt`. Both PostgreSQL and Praxis mount that key. When updating an existing site settings file, remove the `endpoint`, `client_secret_key` and `ca_key` overrides under `multiturn.connection`.

Prepare checks the ready Service endpoints, placement and images, mounted file-auth configuration, matching client credential, PVCs, and a read-only SQL query over verified TLS. The results PVC can be Pending until its first consumer. Each phase gets a fresh artifact directory with the same site overrides.

For a fresh application, select `multiturn.lifecycle: provision`. Provide an available PostgreSQL 18 and simulator image, a pullable source-built Praxis image and optionally the name of an existing image pull Secret. Provision creates the namespace as needed. Supply operator-provided storage classes in `multiturn.stack.postgres_storage_class` and `multiturn.stack.results_storage_class`, or precreate the corresponding claims. PostgreSQL needs an empty data volume at first initialization. The OpenShift service CA provides serving certificates. Credentials are generated at prepare time and submitted as Secret manifests on stdin with command output suppressed. No credential values belong in the settings file.

Provision checks existing objects, creates missing resources, waits for PostgreSQL and the simulator, starts Praxis and verifies readiness. A repeated prepare refuses conflicting objects or changes to an existing declared deployment. Use reuse for an application deployed outside this provisioner.

## Select a build and inspect the deployment

Both `prepare` and the offline `render` command accept the same options. With the site settings and artifact directory above, use either `--praxis-version TAG` to replace the tag or digest in the configured Praxis repository, or `--praxis-image REGISTRY/REPOSITORY:TAG` (also accepts `@sha256:…`) to select a full image reference. A command-line selection takes precedence for that invocation. A tag is the literal tag pushed to the registry. For a source build, use its published build tag or digest. The operator must supply registry access and a build compatible with the selected configuration, file-auth filter, Responses API and PostgreSQL history.

From the repository root, inspect a build before preparing it:

```bash
read -rp 'Exact image tag in the configured Praxis registry repository: ' tag
phase=projects.ag_praxis.orchestration.standalone_cli
env -i HOME="$HOME" PATH="$PATH" ARTIFACT_DIR="$ARTIFACT_DIR" \
  python -m "$phase" render --praxis-version "$tag" > public-manifests.yaml
less public-manifests.yaml
```

Pass the same option to `prepare` when ready. For repeated runs, keep the full image reference in `multiturn.stack.praxis_image`. The simulator and PostgreSQL images use `multiturn.stack.simulator_image` and `multiturn.stack.postgres_image`. PostgreSQL 18, the expected container entry points, and the existing Service and mount contracts are prerequisites. Reuse verifies the requested tag against the Pod specification or a selected digest against the image reference/runtime identity. A tag can move in a registry. Use a digest to reproduce a benchmark.

### Customize exact manifest contents

The four Jinja templates cover PostgreSQL, the simulator, the Praxis Deployment and the gateway/authentication ConfigMaps. Copy the complete set to a versioned site directory and edit the relevant file. For example, edit simulator arguments in `simulator.yaml.j2`, Praxis CPU/memory in `praxis.yaml.j2`, or the gateway filter chain in `file-auth.yaml.j2`. Keep the selected image variables, resource names, namespace, required ports, mounts and readiness contract. Use trusted templates containing public configuration and Secret references only. Provision generates credentials separately.

```bash
site=$(mktemp -d)
cp projects/ag_praxis/toolbox/multiturn_stack/templates/*.yaml.j2 "$site/"
vi "$site/praxis.yaml.j2"
env -i HOME="$HOME" PATH="$PATH" ARTIFACT_DIR="$ARTIFACT_DIR" \
  python -m "$phase" render --templates-dir "$site" > public-manifests.yaml
less public-manifests.yaml
```

Pass `--templates-dir "$site"` to prepare, or persist the absolute directory on the machine running Forge in `multiturn.stack.templates_dir`. Render shows the public resources that provisioning can create. Operator-provided PVCs and generated Secret payloads are omitted. Provision creates missing resources and rejects conflicting existing objects. With custom templates, reuse additionally compares the declared public fields with the live resources. To upgrade a retained gateway, arrange a rollout through its owning deployment first, then verify with reuse. A different tag alone cannot start a rollout on the retained stack.

## Simulator settings

Set `multiturn.stack.simulator_itl_ms: 15` to render `--inter-token-latency=15ms` on a new simulator. The default is 30 ms. Reuse checks the live container argument and reports a mismatch. To change a retained deployment, update that single argument via its owner, wait for the simulator rollout and then run prepare with the matching override. The requested simulator delay and the client's observed streaming interval are separate measurements.

## Cleanup

```bash
env -i HOME="$HOME" PATH="$PATH" ARTIFACT_DIR="$(mktemp -d)" \
  python -m projects.ag_praxis.orchestration.standalone_cli cleanup
```

Cleanup records the Forge phase result and makes zero cluster calls. This lifecycle owns no per-run Jobs. Workload execution, result collection and per-run Job cleanup belong to a subsequent change.
