"""Named replay sources that all provide the same k6 span-record format."""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class PreparedSource:
    name: str
    revision: str | None
    sessions: list[list[dict]]


SourceFactory = Callable[[Path], PreparedSource]
SOURCE_REGISTRY: dict[str, SourceFactory] = {}


def register(name: str, factory: SourceFactory) -> None:
    """Register a source adapter that emits replay sessions in the shared wire format."""
    if not name or name in SOURCE_REGISTRY:
        raise ValueError(f"Invalid or duplicate replay source: {name!r}")
    SOURCE_REGISTRY[name] = factory


def prepare(name: str, cache: str | Path) -> PreparedSource:
    try:
        factory = SOURCE_REGISTRY[name]
    except KeyError as error:
        raise ValueError(
            f"Unknown replay source {name!r}; choose one of {', '.join(sorted(SOURCE_REGISTRY))}"
        ) from error
    return factory(Path(cache).expanduser())


def _exgentic(cache: Path, *, omit_usage_cost: bool = False) -> PreparedSource:
    from projects.mlflow.toolbox.run_k6_workload import dataset

    return PreparedSource(
        "Exgentic/traces-v2",
        dataset.REVISION,
        dataset.prepare(cache, omit_usage_cost=omit_usage_cost),
    )


def _exgentic_no_usage_cost(cache: Path) -> PreparedSource:
    return _exgentic(cache, omit_usage_cost=True)


def _synthetic(_cache: Path) -> PreparedSource:
    from projects.mlflow.toolbox.run_k6_workload.synthetic import prepare

    return PreparedSource("synthetic", None, prepare())


register("exgentic", _exgentic)
register("exgentic-no-usage-cost", _exgentic_no_usage_cost)
register("synthetic", _synthetic)
