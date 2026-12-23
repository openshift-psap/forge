# AG Praxis

Performance testing of the MaaS gateway authz/data-plane path (ext-proc /
Authorino / maas-api) with the FORGE CI framework. The harness deploys RHOAI
and MaaS on the target cluster, registers a simulated model behind the
gateway, and benchmarks the `maas/praxis` endpoint with GuidellM.

See `orchestration/presets.d/presets.yaml` for the available presets
(`praxis`, `maas-default`, `auth_caching`, `5k`, ...) and
`orchestration/config.d/*.yaml` for the configuration schema.

## Run on a temporary IBM Cloud cluster

Submit a FournosJob with `forge-cloud-cluster` to provision an OpenShift
cluster, run the normal AG Praxis prepare, preflight, and test phases against
it, and tear down the cluster afterwards. The cluster kubeconfig is handed off
through the private workspace, and Caliper exports from the public workspace.
The resolver includes the `ibmcloud-ipi` vault for this pipeline.
See [projects/ibmcloud_cluster](../ibmcloud_cluster/README.md) for the full
pipeline, vault, and workspace contract.

```yaml
apiVersion: fournos.dev/v1
kind: FournosJob
metadata:
  generateName: ag-praxis-ibmcloud-
spec:
  pipeline: forge-cloud-cluster
  clusterless: true
  exclusive: false
  executionEngine:
    forge:
      project: ag_praxis
      args: [praxis]
      configOverrides:
        ibmcloud.base_domain: clusters.example.com
        ibmcloud.release.image: "quay.io/openshift-release-dev/ocp-release@sha256:REPLACE_ME"
```

Set a domain configured in IBM CIS and a digest-pinned OpenShift payload. The
provisioning defaults (eu-gb, 3 `bxf-8x32` control-plane nodes, 3 `bxf-16x64`
workers) are in `orchestration/config.d/ibmcloud.yaml` and can be overridden
through the normal `configOverrides` (`ibmcloud.region`, `ibmcloud.zones`,
`ibmcloud.control_plane.count`, ...). The RHOAI/MaaS platform is installed
from scratch by the prepare phase, exactly as on a pinned cluster; a
`cluster_ibmcloud` preset can be added later if the ephemeral clusters ever
need cluster-specific platform settings.
