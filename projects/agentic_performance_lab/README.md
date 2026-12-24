# Agent Sandbox and OpenShell foundation

This FORGE project adds one deployment step. Its `prepare` command installs the
Agent Sandbox controller and OpenShell Gateway, then verifies the Sandbox CRD,
controller readiness, Gateway readiness and endpoint, and generated Gateway
certificates. It creates only the controller and Gateway namespaces.

The command requires an explicit kubeconfig, context and expected HTTPS API
server, with `oc`, `helm` and `openssl` available on `PATH`. It installs only
pinned assets and writes readiness evidence under the FORGE artifact directory.
The prepare phase calls five toolbox commands in order.

1. `plan_admin_foundation` renders the manifests and checks the target, permissions, and review.
2. `install_agent_sandbox_controller` applies the reviewed controller and waits for the Sandbox CRD.
3. `create_openshell_gateway_namespace` creates the reviewed Gateway namespace.
4. `install_openshell_gateway` installs the reviewed Helm release and waits for the Gateway.
5. `verify_admin_foundation` checks readiness and records the evidence.

The matching `cleanup` command removes the resources owned by that installation
in reverse order: uninstall the Gateway release, delete its namespace, remove the
controller objects, and delete its namespace. It verifies the result and keeps
the cluster-wide `sandboxes.agents.x-k8s.io` CRD because other installations may
use it. Cleanup requires `deployment.cluster_scoped_install_authorized: true`
and preflights ownership and delete permissions before its first cluster change.
You can rerun cleanup if teardown stops partway through.

Look in each toolbox run's artifact directory for its task log and JSON results.
Install results identify the applied resources, and the readiness report records
the observed controller and Gateway state. Cleanup records the Helm release
result and which reviewed objects are confirmed absent. Failures name the affected
operation and include a safe reason when available.

The planner owns the release pins, Helm templates, and review artifacts. Each
install command takes the explicit cluster target and the approved review hash.
Use `./bin/run_toolbox agentic_performance_lab <command> --help` for its arguments.
Cluster scoped installation is enabled by
`deployment.cluster_scoped_install_authorized` in the project configuration.
`deployment.apply` selects install (`true`) or render-only review (`false`), and
`deployment.allow_auto_apply` controls whether `prepare` can apply without a
separately supplied review hash. Both values are recorded in the execution
metadata along with the effective configuration; Forge also records applied
presets. The foundation report records the source Git commit and whether the
working tree was clean.

Readiness thresholds are explicit: the Sandbox CRD must be `Established`, the
controller Deployment and Gateway StatefulSet must each have at least one ready
replica, the Gateway Service must have at least one ready endpoint, and both
generated TLS Secrets must contain a valid certificate and matching key trusted
by the included CA.

Run it from the Forge checkout:

```bash
./projects/agentic_performance_lab/bootstrap.sh \
  --target-kubeconfig /path/to/kubeconfig \
  --target-context 'explicit-context-name' \
  --target-api-server https://api.example.com:6443 \
  prepare
```

For a reviewed install, first run with `deployment.apply: false`. Take the
`review_sha256` from `admin-foundation/admin-foundation-review.json`, set
`deployment.apply: true` and `deployment.allow_auto_apply: false`, and pass
`prepare --review-sha256 <hash>` on the same target. Use the same source commit
and deployment settings for both runs.

Clean up a successful install by passing the readiness report and the same
review hash from that `prepare` run:

```bash
./projects/agentic_performance_lab/bootstrap.sh \
  --target-kubeconfig /path/to/kubeconfig \
  --target-context 'explicit-context-name' \
  --target-api-server https://api.example.com:6443 \
  cleanup \
  --install-report /path/to/prepare/artifacts/admin-foundation/admin-foundation-readiness.json \
  --review-sha256 <install-review-sha256>
```

`cleanup` is an explicit cluster operation. It refuses to delete objects unless
the recorded names, target identity, and Forge ownership labels match the
successful install report. The cleanup report is written under the current FORGE
artifact directory.

This checkpoint does not configure Gateway user authentication or create
workload namespaces. It does not deploy agents, backends, the simulator, the
driver or telemetry.

Until workload namespaces are provisioned, the Gateway watches Sandbox objects
only in its own namespace. The next phase must move that namespace scope and its
read permissions before requesting workload sandboxes.
