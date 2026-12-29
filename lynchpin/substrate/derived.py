"""Derived substrate view row readers."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING, Any

from lynchpin.substrate._filters import add_in_filter, build_where

if TYPE_CHECKING:
    import duckdb

# ---------------------------------------------------------------------------
# project_day_correlation  (Arc 2.4)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ProjectDayCorrelationRow:
    project: str
    date: date
    refresh_id: str
    commit_count: int
    github_item_count: int
    focus_count: int
    terminal_count: int
    raw_log_count: int
    commit_shas: tuple[str, ...]
    github_node_ids: tuple[str, ...]
    focus_minutes: float
    shell_minutes: float
    source_count: int


def load_project_day_correlations(
    conn: "duckdb.DuckDBPyConnection",
    *,
    refresh_id: str | None = None,
    start: date | None = None,
    end: date | None = None,
    projects: tuple[str, ...] | None = None,
    min_source_count: int | None = None,
    limit: int | None = None,
    offset: int = 0,
) -> list[ProjectDayCorrelationRow]:
    """Read project_day_correlation rows. Filters compose with AND.

    ``min_source_count=2`` surfaces only project-days with cross-source support.
    ``focus_seconds`` and ``shell_seconds`` from the view are divided by 60
    to produce ``focus_minutes`` / ``shell_minutes`` on the returned dataclass.
    DuckDB ARRAY_AGG results (Python list) are converted to tuple; NULL arrays
    become empty tuples.
    """
    from lynchpin.substrate.graph import _logical_graph_relation
    from lynchpin.substrate.snapshots import best_materialized_refresh_id

    if refresh_id is None:
        refresh_id = best_materialized_refresh_id(
            conn,
            "project_day_correlation",
            caller="load_project_day_correlations",
            start=start,
            end=end,
            projects=projects,
        )
        if refresh_id is None:
            return []

    relation = "project_day_correlation"
    params: list[Any] = []
    if refresh_id is not None:
        relation, params = _logical_graph_relation(
            conn,
            refresh_id=refresh_id,
            table="project_day_correlation",
            columns=(
                "project",
                "date",
                "refresh_id",
                "commit_count",
                "github_item_count",
                "focus_count",
                "terminal_count",
                "raw_log_count",
                "commit_shas",
                "github_node_ids",
                "focus_seconds",
                "shell_seconds",
                "source_count",
            ),
            key_columns=("project", "date"),
        )
    clauses: list[str] = []

    if start is not None and end is not None:
        clauses.append("date BETWEEN ? AND ?")
        params.extend([start, end])
    elif start is not None:
        clauses.append("date >= ?")
        params.append(start)
    elif end is not None:
        clauses.append("date <= ?")
        params.append(end)
    add_in_filter("project", projects, clauses, params)
    if min_source_count is not None:
        clauses.append("source_count >= ?")
        params.append(min_source_count)

    where = build_where(clauses, params)
    sql = f"""
        SELECT
            project, date, refresh_id,
            commit_count,
            github_item_count, focus_count, terminal_count,
            raw_log_count,
            commit_shas, github_node_ids,
            focus_seconds, shell_seconds, source_count
        FROM {relation}
        {where}
        ORDER BY date, project
    """
    if offset < 0:
        raise ValueError("offset must be non-negative")
    if limit is not None:
        if limit < 1:
            raise ValueError("limit must be positive")
        sql += " LIMIT ? OFFSET ?"
        params.extend((limit, offset))
    elif offset:
        raise ValueError("offset requires limit")
    rows = conn.execute(sql, params).fetchall()

    results: list[ProjectDayCorrelationRow] = []
    for (
        proj,
        row_date,
        rid,
        commit_count,
        github_item_count,
        focus_count,
        terminal_count,
        raw_log_count,
        commit_shas,
        github_node_ids,
        focus_seconds,
        shell_seconds,
        source_count,
    ) in rows:
        results.append(
            ProjectDayCorrelationRow(
                project=proj,
                date=row_date,
                refresh_id=rid,
                commit_count=commit_count or 0,
                github_item_count=github_item_count or 0,
                focus_count=focus_count or 0,
                terminal_count=terminal_count or 0,
                raw_log_count=raw_log_count or 0,
                commit_shas=tuple(s for s in (commit_shas or []) if s is not None),
                github_node_ids=tuple(
                    s for s in (github_node_ids or []) if s is not None
                ),
                focus_minutes=(focus_seconds or 0.0) / 60.0,
                shell_minutes=(shell_seconds or 0.0) / 60.0,
                source_count=source_count or 0,
            )
        )
    return results


__all__ = ["ProjectDayCorrelationRow", "load_project_day_correlations"]
