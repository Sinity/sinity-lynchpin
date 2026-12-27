"""Canonical source-product catalog for production convergence."""

from __future__ import annotations

from ..core.source_contracts import DAILY_SIGNAL_SOURCE_NAMES
from ..ingest.temporal_signals_materialize import TEMPORAL_INPUT_PRODUCTS
from .handlers import CANONICAL_ONLY_PRODUCTS, WINDOWLESS_PRODUCTS, source_handler_definitions
from .specs import ArtifactRef, Dependency, ProductSpec, ResourceHints


_HANDLERS = source_handler_definitions()
_DEPENDENCIES: dict[str, tuple[str, ...]] = {
    "communications": ("facebook_messenger",),
    "spotify_daily": ("spotify",),
    "activitywatch_event_index": ("activitywatch",),
    "activitywatch_derived": ("activitywatch", "activitywatch_event_index"),
    "activity_content": ("activitywatch_derived", "title_metadata"),
    "personal_daily_signals": (
        "activity_content",
        "activitywatch_derived",
        "title_metadata",
        "communications",
    ),
    "sleep_productivity": ("activitywatch_derived",),
    "temporal_signals": ("activitywatch_derived",),
}
# Sources these products also read. Writing one after its consumer would leave
# the consumer stale in the same pass, but its failure must not block the rest.
_RETAINED_INPUTS: dict[str, tuple[str, ...]] = {
    "personal_daily_signals": DAILY_SIGNAL_SOURCE_NAMES,
    "temporal_signals": TEMPORAL_INPUT_PRODUCTS,
}
# These handlers promote the shared DuckDB substrate as part of their normal
# materialization.  A promotion has one writer lock, so letting both enter the
# same execution wave turns an ordinary plan into a deterministic lock race.
_SUBSTRATE_PROMOTION_PRODUCTS = frozenset({"github_context"})


def _dependencies(name: str) -> tuple[Dependency, ...]:
    required = _DEPENDENCIES.get(name, ())
    retained = tuple(
        item for item in _RETAINED_INPUTS.get(name, ())
        if f"source:{item}" in _HANDLERS and item not in required
    )
    return (*map(Dependency, required), *(Dependency(item, required=False) for item in retained))


def _spec(name: str) -> ProductSpec:
    window_policy = "unbounded" if name in WINDOWLESS_PRODUCTS else "bounded"
    raw_permission = "none" if name in CANONICAL_ONLY_PRODUCTS else "owner-native"
    reads = tuple(f"canonical-product:{dependency}" for dependency in _DEPENDENCIES.get(name, ()))
    if raw_permission != "none":
        reads = (*reads, f"owner-native:{name}")
    exclusive = [f"canonical-product:{name}"]
    if name in _SUBSTRATE_PROMOTION_PRODUCTS:
        exclusive.append("substrate-promotion")
    return ProductSpec(
        product=name,
        version="typed-source-v1",
        handler=f"source:{name}",
        input_generation="source-contract-v1",
        output=ArtifactRef(name, "canonical-product", name, "typed-source-v1"),
        dependencies=_dependencies(name),
        payload={"product": name},
        raw_read_permission=raw_permission,
        phase="source-materialize",
        resources=ResourceHints(
            reads=reads,
            writes=(f"canonical-product:{name}",),
            exclusive=tuple(exclusive),
        ),
        window_policy=window_policy,
    )


PRODUCT_SPECS: tuple[ProductSpec, ...] = tuple(_spec(name.removeprefix("source:")) for name in sorted(_HANDLERS))
PRODUCT_CATALOG: dict[str, ProductSpec] = {spec.product: spec for spec in PRODUCT_SPECS}


def product_catalog() -> tuple[ProductSpec, ...]:
    """Return the deterministic typed catalog."""

    return PRODUCT_SPECS


def handler_registry():
    """Return the code-owned source handler registry."""

    from .executor import ClosedHandlerRegistry

    return ClosedHandlerRegistry(_HANDLERS)


__all__ = ["PRODUCT_CATALOG", "PRODUCT_SPECS", "handler_registry", "product_catalog"]
