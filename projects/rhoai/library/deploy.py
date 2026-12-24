from __future__ import annotations

import base64
import json
import logging
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from projects.cluster.toolbox.cluster_deploy_operator import main as cluster_deploy_operator
from projects.cluster.toolbox.deploy_custom_catalog import main as deploy_custom_catalog
from projects.cluster.toolbox.wait_for_crds import main as wait_for_crds_command
from projects.core.dsl.utils.k8s import oc, oc_get_json
from projects.core.library import vault
from projects.core.library.config import requires
from projects.rhoai.toolbox.apply_datasciencecluster.utils import ensure_dsci

logger = logging.getLogger(__name__)

RHOAI_CUSTOM_CATALOG_VAULTS = [
    "psap-rhoai-rc",
    "psap-forge-staging-image-pull",
]

# Ownership marker stamped on the custom CatalogSource by deploy_custom_catalog.
# Cleanup deletes CatalogSources carrying this label only, so a catalog forge
# did not create can never be removed, and leftovers are caught even when the
# catalog name changed between runs.
FORGE_MANAGED_BY_LABEL = "app.kubernetes.io/managed-by"
FORGE_MANAGED_BY_SELECTOR = f"{FORGE_MANAGED_BY_LABEL}=forge"


@requires(custom_catalog_enabled="platform.rhoai.custom_catalog.enabled")
def list_mandatory_vaults(_cfg) -> list[str]:
    """Return extra mandatory vaults needed when custom catalog is enabled."""

    if _cfg.custom_catalog_enabled:
        return list(RHOAI_CUSTOM_CATALOG_VAULTS)

    return []


RHOAI_PULL_SECRET_NAMESPACE = "openshift-config"
RHOAI_PULL_SECRET_NAME = "pull-secret"
RHOAI_CATALOG_REGISTRIES = ("quay.io/rhoai",)
RHOAI_REGISTRIES = (
    "registry.stage.redhat.io/rhaii",
    "registry.stage.redhat.io/rhaii-early-access",
)


class _RhoaiCustomCatalogPullSecretVaultConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str
    content: str


class _RhoaiCustomCatalogPullSecretConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    vault: _RhoaiCustomCatalogPullSecretVaultConfig


class _RhoaiCustomCatalogPullSecretInput(BaseModel):
    model_config = ConfigDict(extra="ignore")

    pull_secret: _RhoaiCustomCatalogPullSecretConfig


class RhoaiCustomCatalogConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    enabled: bool = False
    name: str
    namespace: str
    image: str | None = None
    display_name: str | None = None
    publisher: str | None = None
    force_pull_secret_update: bool = False
    pull_secret: _RhoaiCustomCatalogPullSecretConfig
    staging_pull_secret: _RhoaiCustomCatalogPullSecretConfig | None = None


class RhoaiOperatorConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    custom_catalog: RhoaiCustomCatalogConfig
    namespace: str
    datasciencecluster_name: str
    components: list[str] = Field(default_factory=list)
    required_crds_before_dsc: list[str] = Field(default_factory=list)
    required_crds_after_dsc: list[str] = Field(default_factory=list)


def custom_catalog_pull_secret_path(custom_catalog: dict[str, Any]) -> Path:
    catalog = _RhoaiCustomCatalogPullSecretInput.model_validate(custom_catalog)
    secret_path = vault.get_vault_content_path(
        catalog.pull_secret.vault.name,
        catalog.pull_secret.vault.content,
    )
    if secret_path is None:
        raise RuntimeError(
            f"RHOAI custom catalog pull secret is required but not available. "
            f"Vault '{catalog.pull_secret.vault.name}' with content "
            f"'{catalog.pull_secret.vault.content}' is MANDATORY when using custom catalog. "
            f"Please ensure the vault is properly configured and accessible."
        )
    return secret_path


def operator_spec_by_package(platform: dict[str, Any], package: str) -> dict[str, Any]:
    operators = platform["operators"]
    if isinstance(operators, dict):
        if package in operators:
            spec = dict(operators[package])
            spec["package"] = spec.pop("name", None) or package
            return spec
        raise KeyError(f"Unknown operator package: {package}")

    for operator_spec in operators:
        if operator_spec["package"] == package:
            return operator_spec
    raise KeyError(f"Unknown operator package: {package}")


def ensure_operator_subscription(operator_spec: dict[str, str]) -> dict[str, object]:
    if not operator_spec.get("enabled", True):
        logger.info(f"Operator {operator_spec['package']} is disabled, skipping subscription")
        return {}

    return cluster_deploy_operator.run(
        package_name=operator_spec["package"],
        target_namespace=operator_spec["namespace"],
        source_name=operator_spec["source"],
        channel=operator_spec["channel"],
        source_namespace=operator_spec.get("source_namespace", "openshift-marketplace"),
        display_name=operator_spec.get("display_name", operator_spec["package"]),
        starting_csv=operator_spec.get("starting_csv", ""),
        artifact_dirname_suffix=f"_{operator_spec['package']}",
    )


def deploy_rhoai_custom_catalog(*, custom_catalog: RhoaiCustomCatalogConfig) -> int:
    if not custom_catalog.enabled:
        logger.info("RHOAI custom catalog disabled; using default catalog source")
        return 0

    if not custom_catalog.image:
        raise RuntimeError("RHOAI custom catalog is enabled but no image was configured")

    return deploy_custom_catalog.run(
        catalog_source_name=custom_catalog.name,
        catalog_namespace=custom_catalog.namespace,
        catalog_image=custom_catalog.image,
        display_name=custom_catalog.display_name or custom_catalog.name,
        publisher=custom_catalog.publisher or "",
        artifact_dirname_suffix="rhoai",
    )


def cleanup_rhoai_custom_catalog(*, rhoai: dict[str, Any]) -> None:
    """Delete the forge-managed custom CatalogSource, if any.

    Runs regardless of `custom_catalog.enabled` so that leftovers from a
    previous run are removed even when the current run used the default
    catalog. Only CatalogSources labeled as forge-managed are deleted; the
    catalog namespace (typically the shared `openshift-marketplace`) is kept.
    """
    rhoai_config = RhoaiOperatorConfig.model_validate(rhoai)
    custom_catalog = rhoai_config.custom_catalog

    result = oc(
        "delete",
        "catalogsource",
        "-l",
        FORGE_MANAGED_BY_SELECTOR,
        "-n",
        custom_catalog.namespace,
        "--ignore-not-found=true",
        check=False,
        log_stdout=False,
    )
    if not result.success:
        raise RuntimeError(
            f"Failed to delete the forge-managed CatalogSource in namespace "
            f"{custom_catalog.namespace}: {result.stderr.strip()}"
        )

    deleted = [
        line
        for line in result.stdout.strip().splitlines()
        if line.strip() and not line.startswith("No resources found")
    ]
    if not deleted:
        logger.info(
            "No forge-managed CatalogSource in namespace %s, nothing to clean up",
            custom_catalog.namespace,
        )
    else:
        logger.info(
            "Deleted forge-managed CatalogSource(s) in namespace %s: %s",
            custom_catalog.namespace,
            ", ".join(deleted),
        )


def rhoai_operator_spec(
    *,
    custom_catalog: RhoaiCustomCatalogConfig,
    operator_spec: dict[str, str],
) -> dict[str, str]:
    if not custom_catalog.enabled:
        return operator_spec

    updated_spec = dict(operator_spec)
    updated_spec["source"] = custom_catalog.name
    updated_spec["source_namespace"] = custom_catalog.namespace
    return updated_spec


def prepare_rhcl_operator(platform: dict[str, Any]) -> None:
    operator_spec = operator_spec_by_package(platform, "rhcl-operator")
    ensure_operator_subscription(operator_spec)


def _decode_pull_secret(secret_data: dict[str, Any]) -> str:
    encoded = secret_data.get("data", {}).get(".dockerconfigjson")
    if not encoded:
        raise RuntimeError("openshift-config/pull-secret is missing .dockerconfigjson data")

    return base64.b64decode(encoded).decode("utf-8")


def _read_vault_pull_secret(pull_secret_path: Path) -> str | dict[str, Any]:
    raw_content = pull_secret_path.read_text(encoding="utf-8").strip()
    if not raw_content:
        raise RuntimeError(f"RHOAI pull secret file is empty: {pull_secret_path}")

    try:
        parsed = json.loads(raw_content)
    except json.JSONDecodeError:
        return raw_content

    if isinstance(parsed, dict) and "auths" in parsed:
        return parsed

    return raw_content


def _apply_vault_pull_secret(
    *,
    current_secret: dict[str, Any],
    pull_secret_path: Path,
    registries: tuple[str, ...],
    temp_path: Path,
) -> dict[str, Any]:
    pull_secret_payload = _read_vault_pull_secret(pull_secret_path)

    if isinstance(pull_secret_payload, dict):
        merged_secret = _merge_pull_secret_auths(current_secret, pull_secret_payload)
        temp_path.write_text(json.dumps(merged_secret, indent=2, sort_keys=True), encoding="utf-8")
        return merged_secret

    encoded_auth = base64.b64encode(pull_secret_payload.encode("utf-8")).decode("utf-8")
    vault_auths = {registry: {"auth": encoded_auth} for registry in registries}
    merged_secret = _merge_pull_secret_auths(current_secret, {"auths": vault_auths})
    temp_path.write_text(json.dumps(merged_secret, indent=2, sort_keys=True), encoding="utf-8")
    return merged_secret


def _current_pull_secret_json() -> dict[str, Any]:
    current_secret = oc_get_json(
        "secret",
        name=RHOAI_PULL_SECRET_NAME,
        namespace=RHOAI_PULL_SECRET_NAMESPACE,
    )
    decoded_secret = _decode_pull_secret(current_secret)
    try:
        return json.loads(decoded_secret)
    except json.JSONDecodeError as exc:
        raise RuntimeError("openshift-config/pull-secret is not valid dockerconfigjson") from exc


def _normalize_registry_key(registry: str) -> str:
    return registry.removeprefix("https://").removeprefix("http://").rstrip("/")


def _auth_entry_covers_registry(auth_key: str, required_registry: str) -> bool:
    auth_key = _normalize_registry_key(auth_key)
    required_registry = _normalize_registry_key(required_registry)
    return auth_key == required_registry or required_registry.startswith(f"{auth_key}/")


def _registries_present(
    pull_secret: dict[str, Any], registries: tuple[str, ...] = RHOAI_REGISTRIES
) -> bool:
    auth_keys = tuple(pull_secret.get("auths", {}).keys())
    return all(
        any(_auth_entry_covers_registry(auth_key, registry) for auth_key in auth_keys)
        for registry in registries
    )


def _merge_pull_secret_auths(
    current_secret: dict[str, Any], pull_secret_payload: dict[str, Any]
) -> dict[str, Any]:
    merged_secret = dict(current_secret)
    merged_auths = dict(current_secret.get("auths", {}))
    merged_auths.update(pull_secret_payload.get("auths", {}))
    merged_secret["auths"] = merged_auths
    return merged_secret


# How long to wait for the machine config controller to render the new machine configs
# after a pull secret update, before concluding that the update does not change the
# nodes (no rollout to wait for).
MCP_RENDER_OBSERVATION_SECONDS = 300


def _mcp_config_names() -> dict[str, str | None]:
    """Map each MachineConfigPool to the machine config it is rolling out."""
    pools = oc_get_json("mcp")["items"]
    return {
        pool["metadata"]["name"]: pool.get("status", {}).get("configuration", {}).get("name")
        for pool in pools
    }


def _pools_updated(pools: list[dict[str, Any]]) -> bool:
    """True when every MachineConfigPool has its latest machine config rolled out.

    An empty pool list is treated as NOT updated: an OCP cluster always has pools,
    so an empty answer means the state is not readable (yet).
    """
    if not pools:
        return False

    for pool in pools:
        conditions = {
            condition.get("type"): condition.get("status")
            for condition in pool.get("status", {}).get("conditions", [])
        }
        if conditions.get("Updated") != "True":
            return False
    return True


def wait_for_rhoai_pull_secret_ready(
    *,
    mcp_config_before: dict[str, str | None] | None = None,
    timeout_seconds: int = 1800,
    poll_interval_seconds: int = 15,
) -> None:
    """Wait until a cluster pull secret update has actually reached the nodes.

    Polls until:
    - the updated pull secret contains the required registries, and
    - the machine config controller rendered a NEW machine config for EVERY pool
      (each pool's status.configuration.name moved away from ``mcp_config_before``)
      and every MachineConfigPool rolled it out (Updated=True).

    ``mcp_config_before`` must be captured before the pull secret is written. Without
    it, the Updated=True check reads the state of the PREVIOUS machine config and
    succeeds before the MCO even notices the change, so pods created right after the
    update pull with the old credentials and fail with ErrImagePull.

    Requiring every pool matters: a pool still on the previous machine config also
    reports Updated=True, so a wait satisfied by "any pool changed" can return while
    the other pools' nodes still hold the old pull secret.

    When no pool rendered a new config within MCP_RENDER_OBSERVATION_SECONDS of the
    update, the update is assumed not to change the nodes (identical secret content)
    and the wait continues on the current state only. Once any pool has rendered, the
    remaining pools are waited for until ``timeout_seconds``.

    When ``mcp_config_before`` is None, only the current state is checked.
    """
    deadline = time.monotonic() + timeout_seconds
    render_deadline = time.monotonic() + MCP_RENDER_OBSERVATION_SECONDS
    any_render_observed = mcp_config_before is None
    render_escape_triggered = mcp_config_before is None
    last_error: str | None = None

    while time.monotonic() < deadline:
        try:
            pull_secret = _current_pull_secret_json()
            if not _registries_present(pull_secret, (*RHOAI_CATALOG_REGISTRIES, *RHOAI_REGISTRIES)):
                raise RuntimeError("required RHOAI registries are not yet present in pull secret")

            pools = oc_get_json("mcp")["items"]

            if not render_escape_triggered:
                config_now = {
                    pool["metadata"]["name"]: pool.get("status", {})
                    .get("configuration", {})
                    .get("name")
                    for pool in pools
                }
                stale_pools = [
                    pool
                    for pool, config in config_now.items()
                    if config == mcp_config_before.get(pool)
                ]

                if stale_pools:
                    if not any_render_observed and time.monotonic() >= render_deadline:
                        logger.warning(
                            "No machine config change observed within %ss of the pull secret "
                            "update — the update does not change the nodes, continuing",
                            MCP_RENDER_OBSERVATION_SECONDS,
                        )
                        render_escape_triggered = True
                    else:
                        raise RuntimeError(
                            "machine config controller has not rendered the new pull secret yet "
                            f"for pools: {', '.join(stale_pools)}"
                        )
                elif not any_render_observed:
                    any_render_observed = True
                    logger.info(
                        "Machine config controller rendered a new config for pools: %s",
                        ", ".join(
                            pool
                            for pool, config in config_now.items()
                            if config != mcp_config_before.get(pool)
                        ),
                    )

            if not _pools_updated(pools):
                raise RuntimeError("machine config pools are still updating")

            logger.info(
                "RHOAI pull secret now contains %s and machine config pools are updated",
                ", ".join(RHOAI_REGISTRIES),
            )
            return
        except RuntimeError as exc:
            last_error = str(exc)
            logger.info("Waiting for RHOAI pull secret propagation: %s", last_error)
            time.sleep(poll_interval_seconds)

    raise RuntimeError(
        f"Timed out waiting for RHOAI registries pull secret propagation: {last_error}"
    )


def prepare_rhoai_pull_secret(custom_catalog: RhoaiCustomCatalogConfig) -> None:
    pull_secret_path = vault.get_vault_content_path(
        custom_catalog.pull_secret.vault.name,
        custom_catalog.pull_secret.vault.content,
    )
    if pull_secret_path is None:
        raise RuntimeError(
            f"RHOAI custom catalog is enabled, but the required pull secret is not available. "
            f"Vault '{custom_catalog.pull_secret.vault.name}' with content "
            f"'{custom_catalog.pull_secret.vault.content}' is MANDATORY when using custom catalog. "
            f"Please ensure the vault is properly configured and accessible."
        )

    current_secret = _current_pull_secret_json()
    original_secret = current_secret
    required_registries = (*RHOAI_CATALOG_REGISTRIES, *RHOAI_REGISTRIES)

    if (
        _registries_present(current_secret, required_registries)
        and not custom_catalog.force_pull_secret_update
    ):
        logger.info(
            "RHOAI registries already present in cluster pull secret: %s",
            ", ".join(required_registries),
        )
        return

    logger.info(
        "Adding %s to cluster pull secret from %s",
        ", ".join(required_registries),
        pull_secret_path,
    )
    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as temp_file:
        temp_file.write(json.dumps(current_secret, indent=2, sort_keys=True))
        temp_path = Path(temp_file.name)

    try:
        mcp_config_before = _mcp_config_names()
        current_secret = _apply_vault_pull_secret(
            current_secret=current_secret,
            pull_secret_path=pull_secret_path,
            registries=RHOAI_CATALOG_REGISTRIES,
            temp_path=temp_path,
        )

        if custom_catalog.staging_pull_secret is not None:
            staging_pull_secret_path = vault.get_vault_content_path(
                custom_catalog.staging_pull_secret.vault.name,
                custom_catalog.staging_pull_secret.vault.content,
            )
            if staging_pull_secret_path is None:
                raise RuntimeError(
                    f"RHOAI custom catalog is enabled with staging pull secret configured, but the "
                    f"required staging pull secret is not available. "
                    f"Vault '{custom_catalog.staging_pull_secret.vault.name}' with content "
                    f"'{custom_catalog.staging_pull_secret.vault.content}' is MANDATORY when staging pull secret is configured. "
                    f"Please ensure the vault is properly configured and accessible."
                )

            current_secret = _apply_vault_pull_secret(
                current_secret=current_secret,
                pull_secret_path=staging_pull_secret_path,
                registries=RHOAI_REGISTRIES,
                temp_path=temp_path,
            )
        oc(
            "set",
            "data",
            f"secret/{RHOAI_PULL_SECRET_NAME}",
            "-n",
            RHOAI_PULL_SECRET_NAMESPACE,
            f"--from-file=.dockerconfigjson={temp_path}",
        )
    finally:
        temp_path.unlink(missing_ok=True)

    # When the merged content is identical (force_pull_secret_update with an unchanged
    # secret), the MCO renders no new machine config: skip the render observation.
    secret_content_changed = current_secret != original_secret

    wait_for_rhoai_pull_secret_ready(
        mcp_config_before=mcp_config_before if secret_content_changed else None,
    )


def ensure_required_crds_before_dsc(rhoai: RhoaiOperatorConfig) -> None:
    wait_for_crds_command.run(
        crd_names=rhoai.required_crds_before_dsc,
        display_name="RHOAI pre-DSC CRDs",
    )


def prepare_rhoai_operator(
    *,
    platform: dict[str, Any],
    rhoai: dict[str, Any],
    icsp_applier: Callable[[], None],
) -> None:
    rhoai_config = RhoaiOperatorConfig.model_validate(rhoai)

    prepare_rhcl_operator(platform)
    if rhoai_config.custom_catalog.enabled:
        prepare_rhoai_pull_secret(rhoai_config.custom_catalog)
        icsp_applier()
    deploy_rhoai_custom_catalog(custom_catalog=rhoai_config.custom_catalog)
    operator_spec = operator_spec_by_package(platform, "rhods-operator")
    operator_spec = rhoai_operator_spec(
        custom_catalog=rhoai_config.custom_catalog,
        operator_spec=operator_spec,
    )
    ensure_operator_subscription(operator_spec)
    ensure_required_crds_before_dsc(rhoai_config)
    ensure_dsci()
