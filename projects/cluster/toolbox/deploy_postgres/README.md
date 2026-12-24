# Deploy PostgreSQL on OpenShift

Provision one PostgreSQL server per namespace behind `Service/postgres:5432`.
Supply a PostgreSQL 18 image compatible with the SCL/RHEL `run-postgresql` entrypoint,
an existing filesystem PVC, and an existing Secret with nonempty `password` and `instance` keys.
Keep the instance identifier stable for the lifetime of the data. The init container checks
the on-disk marker before startup and refuses an unmarked nonempty volume.
OpenShift service CA supplies the serving certificate and injects the CA bundle.

From the Forge checkout, with the target namespace and storage prepared:

```bash
./bin/run_toolbox cluster deploy-postgres \
  --namespace "$NAMESPACE" --image "$POSTGRES_IMAGE" --pvc "$PVC_NAME" \
  --credential-secret-name "$DB_SECRET_NAME" --ca-configmap "$CA_CONFIGMAP" \
  --username "$DB_USER" --database "$DATABASE"
```

Pass only the Secret's name to `--credential-secret-name`. The Pod reads both keys through
`secretKeyRef`. The database container requests one CPU and 1Gi of memory. Forge leaves
CPU and memory limits to namespace policy and preserves existing resources on retry.

The toolbox creates or verifies the Service, CA ConfigMap and single-replica Deployment.
Provisioning rejects conflicting objects and Pods using the PVC outside that Deployment.
It checks the Pod controller chain during startup and reports pending reasons in the Forge
task log. Existing matching resources are retained. For an existing externally managed
server, use the caller's read-only verification workflow. To review manifests offline,
call the package's `render()` function with the same arguments.

## Troubleshooting a run

Compare the desired objects under the deploy-postgres run directory's \`src/\` with
the observed state under \`artifacts/postgres/\`. The three source files are
\`service-postgres.yaml\`, \`configmap-ca.yaml\` and \`deployment-postgres.yaml\`.
The CA source requests injection. It contains no injected bundle. Forge saves paths
and UIDs in the successful task context. Offline \`render()\` still returns objects.

Two final \`@always\` tasks run on success and after a task failure. The first saves
raw YAML, descriptions and logs for the verified Service, Deployment and owned
ReplicaSets and Pods. It requests up to 200 lines from the server and init container,
including previous logs after restarts. The second records the named PVC's binding
and capacity in \`pvc.yaml\`. An early failure can leave only source files and PVC
status. Missing permissions or unavailable logs can leave incomplete diagnostics.

Diagnostics skip Secrets and live ConfigMaps, but everything else is captured
verbatim. Inspect the captured logs before sharing artifacts.
For failed tasks, start with \`task.log\` and check \`task-always.log\` for collection errors.
