"""Adapt the RHOAI catalog toolbox result to the nightly image receiver."""

from projects.core.library import config
from projects.core.nightly.base_receiver import ImageReceiver, ResolvedImage
from projects.rhoai.library.deploy import custom_catalog_pull_secret_path
from projects.rhoai.toolbox.resolve_catalog_image.main import run as resolve_catalog_image


class QuayCatalogReceiver(ImageReceiver):
    def get_latest_version(self) -> str:
        return self.resolve().version

    def resolve(self) -> ResolvedImage:
        catalog = config.project.get_config("platform.rhoai.custom_catalog")
        result = resolve_catalog_image(
            repository=self.receiver_config["repository"],
            tag=self.receiver_config["tag"],
            product_version_prefix=self.receiver_config["product_version_prefix"],
            pull_secret_path=str(custom_catalog_pull_secret_path(catalog)),
        )
        return ResolvedImage(
            version=result.digest,
            overrides={
                "platform.rhoai.custom_catalog.image": result.image,
                "cpt.kpi.labels.product_version": result.product_version,
            },
        )
