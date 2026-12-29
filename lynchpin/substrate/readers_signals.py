"""Read-only substrate readers for cross-source signal MCP tools.

Extracted from the former signal tool implementation to keep tool functions thin and
the SQL in the typed reader layer. All functions are SELECT-only.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import duckdb


# ── source_correlation ────────────────────────────────────────────────────────


def load_source_co_occurrence(
    conn: "duckdb.DuckDBPyConnection",
    *,
    refresh_id: str,
) -> list[tuple[Any, ...]]:
    """Return (source_a, source_b, co_occurring_days) cross-source co-occurrence rows."""
    from lynchpin.substrate.graph import _logical_graph_relation

    relation, params = _logical_graph_relation(
        conn,
        refresh_id=refresh_id,
        table="evidence_node",
        columns=("id", "source", "project", "date"),
        key_columns=("id",),
    )
    return conn.execute(
        f"""
        WITH source_days AS (
            SELECT DISTINCT source, project, date
            FROM {relation}
            WHERE project IS NOT NULL
        )
        SELECT a.source AS source_a, b.source AS source_b,
               COUNT(*) AS co_occurring_days
        FROM source_days a
        JOIN source_days b ON a.project=b.project AND a.date=b.date AND a.source<b.source
        GROUP BY a.source, b.source
        HAVING COUNT(*) >= 3
        ORDER BY co_occurring_days DESC
        """,
        params,
    ).fetchall()


# ── operator_day_correlation ──────────────────────────────────────────────────


def load_operator_day_window(
    conn: "duckdb.DuckDBPyConnection",
    *,
    refresh_id: str,
) -> tuple[date | None, date | None, int]:
    """Return (min_date, max_date, count) for operator_day at refresh_id."""
    from .personal import load_operator_day_rows

    rows = load_operator_day_rows(conn, refresh_id=refresh_id, columns=["date"])
    dates = [row["date"] for row in rows]
    return min(dates) if dates else None, max(dates) if dates else None, len(dates)


def load_operator_day_lag_correlation(
    conn: "duckdb.DuckDBPyConnection",
    *,
    refresh_id: str,
    metric_a: str,
    metric_b: str,
    lag: int,
) -> tuple[Any, ...] | None:
    """Return (pearson_r, n) for a specific lag between two operator_day metrics."""
    from .personal import load_operator_day_rows

    # Resolve the same dated product as row readers, including predecessor
    # dates and empty replacement windows. DuckDB retains Pearson semantics.
    rows = load_operator_day_rows(
        conn, refresh_id=refresh_id, columns=["date", metric_a, metric_b],
    )
    by_date = {row["date"]: row for row in rows}
    pairs = []
    for row in rows:
        other = by_date.get(row["date"] + timedelta(days=lag))
        if other is not None and row[metric_a] is not None and other[metric_b] is not None:
            pairs.append((other[metric_b], row[metric_a]))
    return conn.execute(
        "SELECT corr(b, a), COUNT(*) FROM (SELECT unnest(?::DOUBLE[]) AS b, unnest(?::DOUBLE[]) AS a)",
        [[pair[0] for pair in pairs], [pair[1] for pair in pairs]],
    ).fetchone()


# ── operator_rhythm (personal.py) ─────────────────────────────────────────────


def load_commit_timestamps_in_range(
    conn: "duckdb.DuckDBPyConnection",
    *,
    refresh_id: str,
    start: date,
    end: date,
    project: str | None = None,
) -> list[Any]:
    """Return authored_at timestamps for commits in date range."""
    proj_filter = " AND project = ?" if project else ""
    params: list[Any] = [refresh_id, start, end]
    if project:
        params.append(project)
    return [
        r[0]
        for r in conn.execute(
            f"SELECT authored_at FROM commit_fact "
            f"WHERE refresh_id = ? AND authored_at::DATE BETWEEN ? AND ?"
            f"{proj_filter}",
            params,
        ).fetchall()
    ]


def load_pressure_timestamps_in_range(
    conn: "duckdb.DuckDBPyConnection",
    *,
    refresh_id: str,
    start: date,
    end: date,
) -> list[Any]:
    """Return start_ts timestamps for machine_episode evidence nodes in date range."""
    from lynchpin.substrate.graph import _logical_graph_relation

    relation, params = _logical_graph_relation(
        conn,
        refresh_id=refresh_id,
        table="evidence_node",
        columns=("id", "kind", "start_ts", "date"),
        key_columns=("id",),
    )
    params.extend([start, end])
    return [
        r[0]
        for r in conn.execute(
            f"SELECT start_ts FROM {relation} "
            "WHERE kind = 'machine_episode' "
            "AND start_ts IS NOT NULL AND start_ts::DATE BETWEEN ? AND ?",
            params,
        ).fetchall()
    ]


# ── activity_semantic_daily (personal.py) ─────────────────────────────────────


#: Title-classification columns the semantic distribution can group by.
ACTIVITY_TITLE_DIMENSIONS = ("activity", "attention_level", "content_type", "platform", "topic_category")


def load_activity_title_usage_by_dimension(
    conn: "duckdb.DuckDBPyConnection",
    *,
    start: date,
    end: date,
    dimension: str,
    refresh_id: str | None = None,
) -> list[tuple[Any, ...]]:
    """Return (first_date, dim_value, focused_seconds) grouped by dimension.

    ``focused_seconds`` is each title's lifetime total, bucketed by its first
    observed date; it bounds, rather than measures, time inside the window.
    """
    if dimension not in ACTIVITY_TITLE_DIMENSIONS:
        raise ValueError(f"dimension must be one of {ACTIVITY_TITLE_DIMENSIONS}, got {dimension!r}")
    if refresh_id is None:
        row = conn.execute(
            "SELECT refresh_id FROM substrate_product_lineage WHERE product='activity_title_usage' "
            "ORDER BY materialized_at DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return []
        refresh_id = str(row[0])
    from .personal import _resolved_rows
    rows = _resolved_rows(
        conn, product="activity_title_usage", refresh_id=refresh_id,
        table="activity_title_usage",
        columns=("title_hash", "app", "normalized_title", "example_title", "focused_seconds", "span_count",
                 "first_date", "last_date", "matched", "classification_source", "confidence", "activity",
                 "content_type", "attention_level", "topic_category", "platform"),
        key=lambda row: f"{row[0]}\x1f{row[1]}",
    )
    index = {name: i for i, name in enumerate((
        "title_hash", "app", "normalized_title", "example_title", "focused_seconds", "span_count",
        "first_date", "last_date", "matched", "classification_source", "confidence", "activity",
        "content_type", "attention_level", "topic_category", "platform",
    ))}[dimension]
    totals: dict[tuple[Any, Any], float] = {}
    for row in rows:
        if row[6] <= end and row[7] >= start:
            key = (row[6], row[index] or "unknown")
            totals[key] = totals.get(key, 0.0) + float(row[4])
    return sorted(((day, label, seconds) for (day, label), seconds in totals.items()),
                  key=lambda row: (row[0], -row[2]))


__all__ = [
    "ACTIVITY_TITLE_DIMENSIONS",
    "load_source_co_occurrence",
    "load_operator_day_window",
    "load_operator_day_lag_correlation",
    "load_commit_timestamps_in_range",
    "load_pressure_timestamps_in_range",
    "load_activity_title_usage_by_dimension",
]
