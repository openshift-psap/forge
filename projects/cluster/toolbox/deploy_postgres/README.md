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
