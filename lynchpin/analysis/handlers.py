"""Closed handler identities for the analysis materialization DAG."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from types import MappingProxyType
from typing import Any

_HANDLER_NAMES = (
    "write_keylog_analysis",
    "write_anomaly_crossref_report",
    "write_life_phase_report",
    "write_productivity_predictors_report",
    "write_substance_health_report",
    "write_burnout_warning_report",
    "write_quota_advisory",
    "_promote_operator_day",
    "run_active_project_snapshot",
    "run_active_code_inventory",
    "run_active_python_complexity",
    "run_active_python_import_graph",
    "run_active_rust_graph",
    "run_active_git_facts",
    "run_active_work_packages",
    "run_project_velocity_windows",
    "run_active_symbol_index",
    "run_active_symbol_diffs",
    "run_active_ci_health",
    "run_substrate_promote",
    "run_current_state_analysis",
    "_run_narrative",
    "run_active_github_frontier",
)


def _invoke(function: Callable[..., Any], args: tuple[Any, ...], kwargs: Mapping[str, Any]) -> Any:
    return function(*args, **dict(kwargs))


class AnalysisHandlerRegistry:
    """Immutable registry assembled only from the checked-in handler table."""

    def __init__(self) -> None:
        from . import materialize

        functions = {name: getattr(materialize, name) for name in _HANDLER_NAMES}
        self._handlers = MappingProxyType(functions)

    def resolve(self, identity: str) -> Callable[..., Any]:
        try:
            return self._handlers[identity.removeprefix("analysis:")]
        except KeyError as exc:
            raise KeyError(f"unregistered analysis handler: {identity}") from exc


def handler_registry() -> AnalysisHandlerRegistry:
    return AnalysisHandlerRegistry()


__all__ = ["AnalysisHandlerRegistry", "handler_registry"]
