# Agent Sandbox and OpenShell foundation

This FORGE project adds one deployment step. Its `prepare` command installs the
Agent Sandbox controller and OpenShell Gateway, then verifies the Sandbox CRD,
controller readiness, Gateway readiness and endpoint, and generated Gateway
certificates. It creates only the controller and Gateway namespaces.

The command requires an explicit kubeconfig, context and expected HTTPS API
server, with `oc`, `helm` and `openssl` available on `PATH`. It installs only
pinned assets and writes readiness evidence under the FORGE artifact directory.
Cluster scoped installation is enabled by
`deployment.cluster_scoped_install_authorized` in the project configuration.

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
