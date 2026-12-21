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

Example site settings for the upstream v0.12.1 build. For reuse, set the digest of the deployment you intend to verify.

```yaml
multiturn.lifecycle: reuse
multiturn.stack.praxis.image: ghcr.io/praxis-proxy/ai@sha256:62efd7f9f6b28a516927bed3154e6e143dc82b4630b0cd07eb9d4dd9da9de87c
platform.sim.inter_token_latency: "30ms"
```

Forge loads [`config.d/multiturn.yaml`](../config.d/multiturn.yaml) as the `multiturn` section. Set `multiturn.namespace` to select the deployment namespace. Prepare derives the HTTPS endpoint from the Praxis Service and that namespace. With the defaults, the base URL is `https://praxis.praxis-multi-turn.svc:8080`.

The client reads its bearer token from the `token` key of `multiturn.connection.client_secret` (default `praxis-file-client`). Use `multiturn.connection.ca_configmap` to select the service CA ConfigMap (default `postgres-service-ca`). OpenShift injects the bundle under `service-ca.crt`. Both PostgreSQL and Praxis mount that key. When updating an existing site settings file, remove the `endpoint`, `client_secret_key` and `ca_key` overrides under `multiturn.connection`.

OpenShift schedules the Pods. A bound local PostgreSQL PV constrains its consumer to the volume’s node. For a placement-sensitive run, check `oc -n praxis-multi-turn get pods -o wide` (substitute your namespace).

Prepare checks the ready Service endpoints and their backing Pod identities and images, mounted file-auth configuration, matching client credential, PVCs, and a read-only SQL query over verified TLS. The results PVC can be Pending until its first consumer. Each phase gets a fresh artifact directory with the same site overrides.

For a fresh application, select `multiturn.lifecycle: provision`. Use a public Praxis build. The simulator uses the project image from `platform.sim.image`. Set it to the deployed digest for a reproducible run. A null `multiturn.stack.postgres.image` selects the toolbox’s pinned CentOS Stream 10 PostgreSQL 18 image. For reuse of a retained RHEL PostgreSQL 18 Pod, set `multiturn.stack.postgres.image` to its deployed image reference or resolved digest. [PostgreSQL image family](https://github.com/sclorg/postgresql-container)

Image pulls use the cluster’s normal configuration. Provision creates the namespace as needed. Supply operator-provided storage classes in `multiturn.stack.postgres.storage.class` and `multiturn.stack.results.storage.class`, or precreate the corresponding claims. Set the requested capacities with `multiturn.stack.postgres.storage.size` and `multiturn.stack.results.storage.size` (both default to `20Gi`). PostgreSQL needs an empty data volume at first initialization. The OpenShift service CA provides serving certificates. Credentials are generated at prepare time and submitted as Secret manifests on stdin with command output suppressed. No credential values belong in the settings file.

Provision checks existing objects, creates missing resources, waits for PostgreSQL and the simulator, starts Praxis and verifies readiness. A repeated prepare refuses conflicting objects or changes to an existing declared deployment. Use reuse for an application deployed outside this provisioner.

If another process creates the Praxis Service or Deployment between lookup and creation, `prepare-praxis` reads it again on `AlreadyExists`. It continues only if the resource still exists, is not terminating and matches the Forge ownership label and declared fields. For the Service, any existing serving certificate must also belong to its UID. Forge never patches or replaces the competing resource.

For fresh installs, the Praxis and PostgreSQL containers each request one CPU and 1Gi
of memory. Forge sets no CPU or memory limits on either container. Namespace policy may
supply defaults. Repeated prepare and cleanup preserve existing limits. Check the running
Pods' resource settings before comparing benchmark results across installations.

## PostgreSQL lifecycle

For the running Phase 1 database use `multiturn.lifecycle: reuse`. Forge resolves the single
ready Pod through the EndpointSlice for `Service/postgres:5432`, checks its UID and image,
and checks that the database container mounts the bound `postgres-data` PVC at
`/var/lib/pgsql/data`. It then runs the read-only PostgreSQL 18 login check over verified
TLS. A bare Pod and a Pod with a Deployment-generated name use the same checks. Placement
is determined by the cluster and its bound PV.

On a fresh install, provision calls the shared [OpenShift PostgreSQL toolbox](../../../cluster/toolbox/deploy_postgres/README.md).
It creates a single-replica `Deployment/postgres` with a `Recreate` strategy.
The named startup tasks allow about one minute to start and five minutes to become Ready.
A restart of the init or database container aborts provisioning, including when rechecking
a retained Deployment. Reuse verifies current health and allows historical restarts.
Provision stops on an existing bare server or a foreign consumer of the PVC. The change
does not migrate the live database. Cleanup retains the Service, workload, credentials and storage.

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

Pass the same option to `prepare` when ready. For repeated runs, keep the full image reference in `multiturn.stack.praxis.image`. The simulator and PostgreSQL images use `platform.sim.image` and `multiturn.stack.postgres.image`. PostgreSQL 18, the expected container entry points, and the existing Service and mount contracts are prerequisites. Reuse verifies the requested tag against the Pod specification or a selected digest against the image reference/runtime identity. A tag can move in a registry. Use a digest to reproduce a benchmark.

The [gateway manifest](../../toolbox/praxis_standalone/prepare_praxis/templates/praxis.yaml.j2) defines the Praxis Service and Deployment. Offline preview and the prepare command use the same renderer. Two separate configuration files supply the Praxis ConfigMaps:

- [api-key-policy.yaml](../../toolbox/praxis_standalone/multiturn_praxis/config/api-key-policy.yaml) is the static policy. Praxis mounts it from `praxis-file-policy` at `/etc/praxis/api-key-policy.yaml`. It reads the credential hashes from the separately mounted `praxis-file-directory` Secret.
- [praxis.yaml.j2](../../toolbox/praxis_standalone/multiturn_praxis/config/praxis.yaml.j2) renders the gateway configuration with the namespace and listener port. Praxis loads it from `praxis-file-config` at `/etc/praxis/config/praxis.yaml`. Its policy filter points to the mounted policy file via `config_path`.

Offline `render` shows both payloads. Provision feeds the same contents to `oc create configmap --from-file` with a client-side dry run, then creates each missing ConfigMap with its Forge ownership label. Reuse checks the mounted files. Generated credentials are submitted separately. To upgrade a retained gateway, roll it out through its owner, then use `prepare` in reuse mode with the new image.

## Simulator settings

Set `platform.sim.name` to the Deployment and Service name (default `sim-llm`). Praxis uses
`<name>.<namespace>.svc:8000` as its upstream and the same hostname in its trusted endpoint list.
The model sent by GuideLLM is configured separately under `multiturn.connection.model`.

Standalone provisioning calls the shared [simulator toolbox](../../../kserve/toolbox/deploy_k8s_vllm_sim/main.py)
in retain mode. It creates a missing Deployment and Service, or just the missing Service for a
matching Deployment. An existing matching pair stays in place. An orphan Service, an ownership
conflict or a different declared configuration stops provisioning. Use `reuse` to verify the
existing lab simulator without writing to the cluster. The toolbox defaults to replacement for
its existing callers. A newly created Service references the live Deployment UID, which is
only available during provisioning.

Both modes write the intended simulator manifests to \`src/deployment.yaml\` and
\`src/service.yaml\` in the simulator toolbox run directory. Offline preview renders
in memory and omits the live owner reference. The \`minimal\` project uses the shared
toolbox's default replacement and readiness checks. Standalone Praxis requests
retention and checks simulator readiness in \`prepare-praxis\`.

Set `platform.sim.inter_token_latency: "15ms"` to render `--inter-token-latency=15ms` on a new simulator. Standalone and one-turn use the same simulator image and ITL settings. The default ITL is `30ms`. Reuse checks the live container argument and reports a mismatch. To change a retained deployment, update that single argument via its owner, wait for the simulator rollout and then run prepare with the matching override. The requested simulator delay and the client's observed streaming interval are separate measurements.

## Prepare and verify the gateway

[standalone_cli.py](../standalone_cli.py) owns the lifecycle and execution order.
The [standalone toolboxes](../../toolbox/praxis_standalone/) contain the tasks for
stack prerequisites, gateway preparation and verification. Forge discovers commands
one directory below `toolbox/`, so the top-level `multiturn-stack`, `prepare-praxis`
and `verify-praxis` command files only export the corresponding `run` functions.

In `reuse`, the standalone CLI calls `verify-praxis` directly. In `provision`, it prepares the namespace, credentials, claims and configuration, calls the shared PostgreSQL and simulator toolboxes, then runs `prepare-praxis` followed by `verify-praxis`.

The two gateway commands can also run individually from the Forge repository root. Supply the benchmark namespace, the resolved `multiturn.connection` JSON object and the resolved `multiturn.stack` JSON object including the selected `platform.sim` name, image and inter-token latency under `simulator`. The connection contains the client Secret name. Forge reads the credential in the cluster.

```bash
toolbox() {
  env -i HOME="$HOME" PATH="$PATH" PYTHONPATH="$PWD" KUBECONFIG="$KUBECONFIG" ARTIFACT_DIR="$ARTIFACT_DIR" \
    ./bin/run_toolbox ag_praxis "$@"
}
toolbox prepare-praxis --namespace "$NAMESPACE" --connection "$CONNECTION_JSON" --stack "$STACK_JSON"
toolbox verify-praxis --namespace "$NAMESPACE" --connection "$CONNECTION_JSON" --stack "$STACK_JSON"
```

Run `prepare-praxis` after provisioning its dependencies. It waits for the simulator Pod to be Running and Ready, then checks both gateway resources and serving-certificate ownership before the first write. It creates or checks the Service first so OpenShift can issue `praxis-serving-cert`, then creates or checks the Deployment and waits for its rollout. If creation stops after the Service, rerun the same command. It retains the matching Service and certificate and creates the missing Deployment. The read-only verifier checks PostgreSQL storage, simulator settings, the Praxis endpoint, mounted configuration and CA, file-backed credentials, and a PostgreSQL application login over verified TLS. Each check appears by name in Forge's task log.

During standalone provisioning, `prepare-praxis` owns the simulator wait. The shared simulator command defaults to waiting for available replicas for its other callers. Forge reports separate Running and Ready tasks for each standalone Deployment. Startup polls every five seconds for about one minute. Once Running, the simulator gets about ten minutes for its HTTP probe and Praxis gets about five minutes for its TCP probe. Both checks require the same Pod to become Ready and its Deployment rollout to complete.

The task log identifies the selected Pod and reports container waiting reasons and scheduling conditions when available. A restarted container, a terminal Pod, or replacement of the tracked Running Pod fails preparation. These checks use Kubernetes reads. In `reuse`, the CLI continues to call the read-only verifier directly.

### Troubleshooting standalone prepare

Compare the submitted manifests in `src/` with the live snapshots in
`artifacts/<workload>/` under the prepare-praxis run directory. Two final
`@always` tasks read Praxis and the configured simulator on success or task failure.
They capture the Forge-labelled Service and Deployment and the ReplicaSets and
Pods controlled by that Deployment. Inspect Pod YAML for node and image ID,
descriptions for events, and the last 200 log lines of the selected container
(also the previous instance after a restart). Missing resources or denied reads
can leave partial diagnostics. After a task failure, check `task-always.log`
for collection errors.

Diagnostics skip Secrets and ConfigMaps, omit annotations and literal container
settings from YAML, and filter common credentials in text. Review logs before
sharing them. Reuse and cleanup do not run these tasks.

## Cleanup

```bash
env -i HOME="$HOME" PATH="$PATH" ARTIFACT_DIR="$(mktemp -d)" \
  python -m projects.ag_praxis.orchestration.standalone_cli cleanup
```

Cleanup records the Forge phase result and makes zero cluster calls. This lifecycle owns no per-run Jobs. Workload execution, result collection and per-run Job cleanup belong to a subsequent change.
