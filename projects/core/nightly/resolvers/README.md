# Nightly image selection

Use a shared receiver under `nightly.sources.<source>.receiver`. This example
pins the current image behind the `odh-stable` tag in the child job.

```yaml
receiver:
  class: projects.core.nightly.resolvers.quay_receiver.QuayReceiver
  repository: opendatahub/mlflow
  tag: odh-stable
  image_key: images.mlflow
```

For GHCR, use `projects.core.nightly.resolvers.ghcr_receiver.GHCRReceiver`.
Both receivers expect a registry repository without the hostname. Omitting
`tag` selects the literal tag `latest`. The receiver returns the manifest
digest for the nightly comparison and sets the child job's `image_key` to
`registry/repository@sha256:…`. Set `nightly.forge.version_key` separately
to record the comparison version.

## Custom selection

Subclass the receiver for your registry and configure the subclass's dotted
path in the project. Override `candidate_tags()` to yield tags in priority
order. The first published tag wins. Only a manifest HTTP 404 advances to the
next tag. Authentication, transport and invalid digest errors fail resolution.

Override `build_result(tag, digest)` when a project compares a version other
than the digest. The MCP Gateway receiver checks recent commit tags and passes
the bare SHA to its installer. The MLflow release receiver compares release
names and pins the image by digest. Both use `github_repo` for the source
repository and `repository` for the image path.

The RHOAI catalog receiver keeps the authenticated toolbox tasks for reading
product metadata. Both the toolbox and the public receivers use the registry
helpers in `projects.core.library.oci_registry`.

For a source build with no registry lookup, use
`projects.core.nightly.resolvers.github_commit_receiver.GitHubCommitReceiver`
with `github_repo`, `branch` (default `master`) and the child setting `ref_key`.
