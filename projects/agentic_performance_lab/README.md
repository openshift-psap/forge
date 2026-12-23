# Agent Sandbox and OpenShell foundation

This FORGE project adds one deployment step. Its `prepare` command installs the
Agent Sandbox controller and OpenShell Gateway, then verifies the Sandbox CRD,
controller readiness, Gateway readiness and endpoint, and generated Gateway
certificates. It creates only the controller and Gateway namespaces.

The command requires an explicit kubeconfig, context and expected HTTPS API
server, with `oc`, `helm` and `openssl` available on `PATH`. It installs only
pinned assets and writes readiness evidence under the FORGE artifact directory.
The asset versions and checksums are pinned in `toolbox/installer.py`.
The prepare phase delegates deployment to the task-based
`toolbox/install_admin_foundation` command; `toolbox/installer.py` supplies its
asset and rendering helpers.
Within that command, `main.py` sequences the Forge tasks, `validation.py` checks
configuration, target and permissions, `plan.py` renders and reviews manifests,
`install.py` applies resources, and `readiness.py` verifies the checkpoint.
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

This checkpoint does not configure Gateway user authentication or create
workload namespaces. It does not deploy agents, backends, the simulator, the
driver or telemetry.

Until workload namespaces are provisioned, the Gateway watches Sandbox objects
only in its own namespace. The next phase must move that namespace scope and its
read permissions before requesting workload sandboxes.
