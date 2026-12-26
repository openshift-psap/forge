# Agent Sandbox and OpenShell deployment slice

This project currently deploys the shared Agent Sandbox controller and the
OpenShell Gateway, then creates one Forge run namespace, one OpenShell workspace,
and one real backend sandbox through the authenticated Gateway. `prepare` verifies
the Sandbox CRD and infrastructure readiness, provisions a temporary mTLS operator identity,
proves authenticated access to the Gateway,
waits for the backend sandbox, and performs a write/read/remove operation on its
`/sandbox` workspace mount.

`cleanup` performs the matching teardown in reverse order. It verifies the install
report, target identity, review hash, ownership labels, Gateway authentication, and
that the workspace contains no unexpected sandboxes; then it deletes the backend
sandbox and workspace, uninstalls the workspace chart, removes the run namespace,
uninstalls the Gateway, and removes the controller resources. It retains the shared
`sandboxes.agents.x-k8s.io` CRD.

## Required target configuration

Before `prepare`, set the explicit target in `orchestration/config.yaml`:

```yaml
target:
  kubeconfig: /absolute/path/to/kubeconfig
  context: explicit-context-name
  expected_api_server: https://api.example.com:6443
```

Forge configures this dedicated performance-test Gateway without an external OIDC
provider. After installing the Gateway and its server certificates, `prepare`
creates a short-lived operator client certificate, stores it in the dedicated
Gateway namespace, creates a separate CA-only Secret for the Gateway, and enables
mTLS. It also projects only the Gateway CA into an installation-owned Secret in
the run namespace for sandbox supervisors; the generated client certificate and
private key stay in the Gateway namespace. The operator private-key Secret is not mounted in the Gateway pod. Forge
applies it through the cluster API and reads it into a temporary,
permission-restricted directory only while making Gateway API calls. It is not
written to project YAML, Vault, logs, or artifacts. The Gateway's operator identity is limited to this test Gateway and is
removed when `cleanup` deletes its namespace; it is not an agent credential or a
production identity. The cluster identity also needs Service/Pod read access and
`create pods/portforward` in the Gateway namespace.

The target CNI must enforce both ingress and egress `NetworkPolicy`. After the
cluster administrator confirms enforcement, set:

```yaml
deployment:
  network_policy_enforcement_confirmed: true
```

`prepare` refuses to apply until this attestation is true. The OpenShell workspace
chart supplies namespace-scoped sandbox RBAC and a NetworkPolicy, but Kubernetes
does not enforce that policy when the CNI lacks NetworkPolicy support.

The backend sandbox resource configuration uses OpenShell's portable `cpu` and
`memory` values. With the Kubernetes runtime, OpenShell applies each value as
both the container request and limit, so the example reserves and caps the same
amount. The generated install inventory records these runtime resources separately
from the static Gateway and controller pod resources.

The OpenShell workspace chart is pinned to version `0.1.8` and its reviewed
SHA-256 in `orchestration/config.yaml`. `prepare` verifies that digest before
rendering or applying the chart. With the digest pinned and
`deployment.allow_auto_apply: true`, `prepare` can apply in one run after the
cluster target and NetworkPolicy enforcement have been explicitly configured.

## Prepare and cleanup

Run from the Forge checkout with the project's dependencies installed:

```bash
./projects/agentic_performance_lab/bootstrap.sh prepare
```

For a render-only review, set `deployment.apply: false`, run `prepare`, and inspect
`admin-foundation/admin-foundation-review.json`. To apply that exact plan, set
`deployment.apply: true` and pass the report's hash with `--review-sha256 <hash>`
on the same target and with the same rendered inputs. This explicit review also
works when automatic apply is enabled.

Cleanup uses the successful or interrupted apply report and the same review hash:

```bash
./projects/agentic_performance_lab/bootstrap.sh cleanup \
  --install-report /absolute/path/to/admin-foundation-readiness.json \
  --review-sha256 <install-review-sha256>
```

An interrupted apply writes `NOT_READY` with the reviewed inventory when planning
completed. Cleanup accepts that report and removes only the resources whose
ownership and target can still be verified. If planning failed before producing an
inventory, no deployment mutation was allowed and cleanup cannot proceed from that
incomplete report.

Both phases require `oc` and `helm` on the Forge runner's `PATH`. Each cluster
command uses the explicit kubeconfig, context, and expected API server. Toolbox
logs and JSON artifacts contain resource metadata and readiness results, never
private key bytes or Gateway Secret data.

## Current scope

This slice creates one backend sandbox as a real Gateway-managed workload. It does
not yet deploy the requested OpenClaw/Hermes agents, additional backend sandboxes,
the simulator, idle driver, telemetry, or the final per-workload allow/deny
connectivity checks. Those are the next deployment steps.
