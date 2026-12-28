"""Materialized substrate snapshot selection helpers."""

from __future__ import annotations

import logging
import re
from datetime import date
from pathlib import Path
from typing import Any

_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _table_exists(conn: Any, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM information_schema.tables WHERE table_name = ?",
        [table],
    ).fetchone()
    return row is not None


def _table_row_count(conn: Any, table: str) -> int:
    row = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
    return int(row[0]) if row else 0


def _table_columns(conn: Any, table: str) -> set[str]:
    return {str(row[0]) for row in conn.execute(f"DESCRIBE {table}").fetchall()}


def latest_materialized_snapshot(
    conn: Any,
    *,
    caller: str,
    ledger_path: Path | None = None,
) -> tuple[str, Any] | None:
    """Return the latest published substrate snapshot id and timestamp.

    ``substrate_promotion_run`` is the snapshot boundary. Individual
    ``substrate_source_status`` rows are component observations, so a later
    narrow source status should not replace the latest successful promotion run
    in broad readiness/runtime reports. A degraded publication is still a
    serving generation: its source caveats are recorded separately and it is
    preferable to silently serving an older generation. The status-table
    fallback keeps older minimal substrates and tests readable.
    """

    _ = caller, ledger_path
    try:
        has_promotion_run = _table_exists(conn, "substrate_promotion_run")
        promotion_run_count = (
            _table_row_count(conn, "substrate_promotion_run") if has_promotion_run else 0
        )
    except Exception:
        has_promotion_run = False
        promotion_run_count = 0
    if has_promotion_run and promotion_run_count > 0:
        row = conn.execute(
            "SELECT refresh_id, finished_at FROM substrate_promotion_run "
            "WHERE status IN ('ok', 'degraded') "
            "ORDER BY finished_at DESC LIMIT 1"
        ).fetchone()
        return (str(row[0]), row[1]) if row else None

    try:
        row = conn.execute(
            "SELECT refresh_id, MAX(recorded_at) AS recorded_at "
            "FROM substrate_source_status "
            "GROUP BY refresh_id "
            "ORDER BY recorded_at DESC LIMIT 1"
        ).fetchone()
    except Exception:
        return None
    return (str(row[0]), row[1]) if row else None


def latest_promotion_snapshot(
    conn: Any,
    *,
    caller: str,
    ledger_path: Path | None = None,
) -> tuple[str, Any, str, str | None] | None:
    """Return the latest recorded promotion attempt, regardless of outcome.

    Successful promotion runs remain the canonical materialized snapshot
    boundary. This helper is for status/readiness surfaces that must explain a
    partially populated substrate after a DAG failed late.
    """

    _ = caller, ledger_path
    try:
        has_promotion_run = _table_exists(conn, "substrate_promotion_run")
        promotion_run_count = (
            _table_row_count(conn, "substrate_promotion_run") if has_promotion_run else 0
        )
    except Exception:
        has_promotion_run = False
        promotion_run_count = 0
    if has_promotion_run and promotion_run_count > 0:
        row = conn.execute(
            "SELECT refresh_id, finished_at, status, reason "
            "FROM substrate_promotion_run "
            "ORDER BY finished_at DESC LIMIT 1"
        ).fetchone()
        return (str(row[0]), row[1], str(row[2]), row[3]) if row else None

    try:
        row = conn.execute(
            "SELECT refresh_id, MAX(recorded_at) AS recorded_at "
            "FROM substrate_source_status "
            "GROUP BY refresh_id "
            "ORDER BY recorded_at DESC LIMIT 1"
        ).fetchone()
    except Exception:
        return None
    return (str(row[0]), row[1], "ok", None) if row else None


def ordered_materialized_refresh_ids(
    conn: Any,
    *,
    caller: str,
    ledger_path: Path | None = None,
) -> list[str]:
    """Return materialized substrate snapshot IDs ordered oldest to newest."""

    _ = caller, ledger_path
    try:
        has_promotion_run = _table_exists(conn, "substrate_promotion_run")
        promotion_run_count = (
            _table_row_count(conn, "substrate_promotion_run") if has_promotion_run else 0
        )
    except Exception:
        has_promotion_run = False
        promotion_run_count = 0
    if has_promotion_run and promotion_run_count > 0:
        rows = conn.execute(
            "SELECT refresh_id FROM substrate_promotion_run "
            "WHERE status IN ('ok', 'degraded') "
            "ORDER BY finished_at"
        ).fetchall()
        return [str(row[0]) for row in rows]

    try:
        rows = conn.execute(
            "SELECT refresh_id, MAX(recorded_at) AS recorded_at "
            "FROM substrate_source_status "
            "GROUP BY refresh_id "
            "ORDER BY recorded_at"
        ).fetchall()
    except Exception:
        return []
    return [str(row[0]) for row in rows]


def latest_materialized_refresh_id(
    conn: Any,
    *,
    caller: str,
    ledger_path: Path | None = None,
) -> str | None:
    """Return the latest materialized substrate refresh_id."""

    row = latest_materialized_snapshot(conn, caller=caller, ledger_path=ledger_path)
    return row[0] if row else None



def best_materialized_refresh_id(
    conn: Any,
    table: str,
    *,
    caller: str,
    ledger_path: Path | None = None,
    start: date | None = None,
    end: date | None = None,
    projects: tuple[str, ...] | None = None,
) -> str | None:
    """Return the highest-coverage materialized refresh_id for a table.

    Multiple materialization scopes populate the same fact tables. A recent
    current-state materialization can be narrower than an older DAG
    materialization, so ordinary read defaults prefer table coverage first and
    recency second. When a window is supplied, select a candidate reaching its
    end date and return no candidate when the requested end is uncovered.
    Degraded partitions retain their validated rows and source caveats; failed
    or unavailable partitions cannot qualify through an earlier ready status.
    """

    _ = caller, ledger_path
    if not _IDENTIFIER_RE.fullmatch(table):
        raise ValueError(f"invalid substrate table identifier: {table!r}")

    from lynchpin.core.substrate_sources import source_for_substrate_table

    source_name = source_for_substrate_table(table)

    # Evidence-graph tables are logical overlays of incremental graph builds.
    # Their physical row counts and event dates describe only the newest tail,
    # while the build metadata describes the complete serving window (including
    # sparse days with no events). Select the newest ready build whose declared
    # window covers the request before considering any legacy table fallback.
    if source_name == "evidence_graph" and _table_exists(conn, "evidence_graph_build"):
        clauses = ["readiness.source = 'evidence_graph'", "readiness.status IN ('ok', 'empty')"]
        params: list[Any] = []
        if start is not None:
            clauses.append("graph.start_date <= ?")
            params.append(start)
        if end is not None:
            clauses.append("graph.end_date >= ?")
            params.append(end)
        if projects:
            clauses.append("(len(graph.projects) = 0 OR list_has_all(graph.projects, ?))")
            params.append(list(projects))
        else:
            clauses.append("len(graph.projects) = 0")
        rows = conn.execute(
            "SELECT graph.refresh_id, graph.start_date, graph.end_date, "
            "graph.generated_at FROM evidence_graph_build AS graph "
            "JOIN substrate_source_status AS readiness "
            "ON readiness.refresh_id = graph.refresh_id "
            "WHERE " + " AND ".join(clauses) + " "
            "ORDER BY graph.generated_at DESC",
            params,
        ).fetchall()
        if rows:
            if table == "analysis_claim" and start is None and end is None and not projects:
                from lynchpin.substrate.graph import _graph_lineage, _logical_graph_relation

                # Unbounded claim browsing keeps its coverage-first policy,
                # using the resolved graph rather than tail row counts.
                ranked: list[tuple[int, Any, str]] = []
                superseded = {
                    partition_id
                    for row in rows
                    for partition_id, _ in _graph_lineage(conn, refresh_id=str(row[0]))[1:]
                }
                for row in rows:
                    if str(row[0]) in superseded:
                        continue
                    relation, relation_params = _logical_graph_relation(
                        conn, refresh_id=str(row[0]), table=table,
                        columns=("claim_id",), key_columns=("claim_id",),
                    )
                    count = conn.execute(
                        f"SELECT COUNT(*) FROM {relation}", relation_params,
                    ).fetchone()[0]
                    ranked.append((int(count), row[3], str(row[0])))
                return max(ranked)[2]
            return str(rows[0][0])
        return None

    order_expr = _fallback_order_expr(conn, table)
    source_status_known = False

    try:
        status_row = conn.execute(
            "SELECT COUNT(*) FROM substrate_source_status WHERE source = ?",
            [source_name],
        ).fetchone()
        source_status_known = bool(status_row and status_row[0])
        status_columns = _table_columns(conn, "substrate_source_status")
        table_columns = _table_columns(conn, table)
        status_fields = ["refresh_id", "status", "recorded_at"]
        has_declared_window = {
            "window_start",
            "window_end",
        }.issubset(status_columns)
        legacy_graph_window = (
            source_name == "evidence_graph"
            and not has_declared_window
            and "date" in table_columns
        )
        if has_declared_window:
            status_fields.extend(("window_start", "window_end"))
        candidates = conn.execute(
            f"SELECT {', '.join(status_fields)} FROM substrate_source_status "
            "WHERE source = ? "
            "ORDER BY recorded_at DESC",
            [source_name],
        ).fetchall()
        if candidates:
            # The newest status row is authoritative when one source emitted
            # more than one component status for the same refresh.
            status_by_id: dict[str, tuple[Any, ...]] = {}
            for candidate in candidates:
                status_by_id.setdefault(str(candidate[0]), candidate[1:])

            scoped = start is not None or end is not None or bool(projects)
            eligible: list[tuple[str, str, Any]] = []
            for refresh_id, values in status_by_id.items():
                status, recorded_at, *window = values
                if status not in {"ok", "empty", "degraded"}:
                    continue
                if scoped and (start is not None or end is not None):
                    if has_declared_window:
                        window_start, window_end = window
                        product_lineage = LINEAGE_PARTITION_TABLES.get(table, "")
                        has_lineage = (
                            product_lineage.startswith("substrate_product_lineage:")
                            and _table_exists(conn, "substrate_product_lineage")
                            and conn.execute(
                                "SELECT 1 FROM substrate_product_lineage WHERE product = ? AND refresh_id = ?",
                                [product_lineage.removeprefix("substrate_product_lineage:"), refresh_id],
                            ).fetchone() is not None
                        )
                        if has_lineage:
                            from lynchpin.substrate.personal import _lineage

                            intervals = []
                            for partition, _ in _lineage(
                                conn, product=product_lineage.removeprefix("substrate_product_lineage:"),
                                refresh_id=refresh_id,
                            ):
                                ancestor = status_by_id.get(partition)
                                if ancestor is not None:
                                    lower, upper = ancestor[2:]
                                    if lower is not None and upper is not None and lower < upper:
                                        intervals.append((lower, upper))
                            # Ready predecessor windows remain covered by the
                            # logical product. Merge adjacent intervals without
                            # claiming coverage across an unscanned gap.
                            merged: list[tuple[date, date]] = []
                            for lower, upper in sorted(intervals):
                                if merged and lower <= merged[-1][1]:
                                    merged[-1] = (merged[-1][0], max(merged[-1][1], upper))
                                else:
                                    merged.append((lower, upper))
                            if not any(
                                (start is None or lower <= start < upper)
                                and (end is None or lower < end <= upper)
                                for lower, upper in merged
                            ):
                                continue
                        else:
                            if start is not None and (window_start is None or window_start > start):
                                continue
                            if end is not None and (window_end is None or window_end < end):
                                continue
                    elif legacy_graph_window:
                        span = conn.execute(
                            f"SELECT MIN(date), MAX(date) FROM {table} WHERE refresh_id = ?",
                            [refresh_id],
                        ).fetchone()
                        if not span or span[0] is None or span[1] is None:
                            continue
                        if start is not None and span[0] > start:
                            continue
                        if end is not None and span[1] < end:
                            continue
                    else:
                        continue
                eligible.append((refresh_id, str(status), recorded_at))

            if projects:
                if "project" not in table_columns:
                    eligible = []
                else:
                    matching = conn.execute(
                        f"SELECT refresh_id, COUNT(DISTINCT project) "
                        f"FROM {table} WHERE refresh_id IN "
                        f"({','.join('?' * len(eligible))}) AND project IN "
                        f"({','.join('?' * len(projects))}) GROUP BY refresh_id",
                        [item[0] for item in eligible] + list(projects),
                    ).fetchall() if eligible else []
                    project_counts = {str(row[0]): int(row[1]) for row in matching}
                    required_projects = len(set(projects))
                    eligible = [
                        item for item in eligible
                        if project_counts.get(item[0], 0) == required_projects
                    ]

            if eligible:
                ids = [item[0] for item in eligible]
                placeholders = ",".join("?" * len(ids))
                row_counts = conn.execute(
                    f"SELECT refresh_id, COUNT(*) AS rc FROM {table} "
                    f"WHERE refresh_id IN ({placeholders}) GROUP BY refresh_id",
                    ids,
                ).fetchall()
                counts = {str(row[0]): int(row[1]) for row in row_counts}
                # A committed lineage delta may inherit rows or only remove
                # keys. Its physical cardinality is not product availability.
                product_lineage = LINEAGE_PARTITION_TABLES.get(table, "")
                product = product_lineage.removeprefix("substrate_product_lineage:")
                valid: list[tuple[str, str, Any]] = []
                for item in eligible:
                    if counts.get(item[0], 0) > 0 or item[1] == "empty":
                        valid.append(item)
                    elif product_lineage.startswith("substrate_product_lineage:"):
                        from lynchpin.substrate.personal import _lineage

                        # The native resolver rejects missing predecessors and
                        # cycles without counting or loading the inherited rows.
                        _lineage(conn, product=product, refresh_id=item[0])
                        valid.append(item)
                eligible = valid
                if eligible:
                    # A lineage partition's physical rows are only what it
                    # replaced; its resolved product includes every
                    # predecessor, so the newest eligible head is current and
                    # row count says nothing about coverage.
                    lineage_head = LINEAGE_PARTITION_TABLES.get(table, "").startswith(
                        "substrate_product_lineage:"
                    )
                    if scoped or lineage_head:
                        selected = max(eligible, key=lambda item: item[2])
                    else:
                        selected = max(
                            eligible,
                            key=lambda item: (counts.get(item[0], 0), item[2]),
                        )
                    return selected[0]
    except Exception:
        pass
    if source_status_known:
        logging.getLogger(__name__).warning(
            f"best_materialized_refresh_id({table!r}): source_status rows exist for "
            f"{source_name!r}, but none point to promoted rows in {table!r}"
        )
        return None

    if start is not None or end is not None or projects:
        return None

    row = conn.execute(
        f"SELECT refresh_id, COUNT(*) AS rc FROM {table} "
        f"GROUP BY refresh_id ORDER BY rc DESC, {order_expr} DESC LIMIT 1"
    ).fetchone()

    if row:
        logging.getLogger(__name__).warning(
            f"best_materialized_refresh_id({table!r}): no refresh_id with source_status "
            f"'{source_name}:ok' found; using highest-coverage materialization "
            f"{row[0]!r} (row_count={row[1]})"
        )
    return str(row[0]) if row else None


def recorded_coverage(
    conn: Any, source: str, *, refresh_id: str | None = None,
) -> tuple[str, date, date] | None:
    """Return ``(refresh_id, start, end)`` as the newest usable status declares it."""
    row = conn.execute(
        "SELECT refresh_id, window_start, window_end FROM ("
        "SELECT *, ROW_NUMBER() OVER (PARTITION BY refresh_id ORDER BY recorded_at DESC) AS age "
        "FROM substrate_source_status WHERE source = ? AND (? IS NULL OR refresh_id = ?)"
        ") WHERE age = 1 AND status IN ('ok', 'empty', 'degraded') "
        "AND window_start IS NOT NULL AND window_end IS NOT NULL "
        "ORDER BY recorded_at DESC LIMIT 1",
        [source, refresh_id, refresh_id],
    ).fetchone()
    return (str(row[0]), row[1], row[2]) if row else None


def require_best_materialized_refresh_id(
    conn: Any,
    table: str,
    *,
    caller: str,
    tool: str,
    ledger_path: Path | None = None,
    start: date | None = None,
    end: date | None = None,
    projects: tuple[str, ...] | None = None,
) -> str:
    """Return the best materialized refresh id or raise when no data exists."""

    refresh_id = best_materialized_refresh_id(
        conn,
        table,
        caller=caller,
        ledger_path=ledger_path,
        start=start,
        end=end,
        projects=projects,
    )
    if refresh_id is None:
        if (start is not None or end is not None) and conn.execute(
            f"SELECT 1 FROM {table} LIMIT 1"
        ).fetchone():
            raise RuntimeError(
                f"{tool}: substrate table {table!r} has rows, but no promoted generation covers "
                f"the requested window [{start or 'open'}, {end or 'open'}). "
                "Inspect `materialization_status` / `substrate_readiness_report` for its coverage."
            )
        raise RuntimeError(
            f"{tool} requires substrate table {table!r}, but no promoted rows exist. "
            "Run `python -m lynchpin.cli.materialize --all --promote --start YYYY-MM-DD --end YYYY-MM-DD` "
            "and inspect `materialization_status` / `substrate_readiness_report`."
        )
    return refresh_id


def _fallback_order_expr(conn: Any, table: str) -> str:
    columns = {str(row[0]) for row in conn.execute(f"DESCRIBE {table}").fetchall()}
    if "materialized_at" in columns:
        return "MAX(materialized_at)"
    if "recorded_at" in columns:
        return "MAX(recorded_at)"
    if "date" in columns:
        return "MAX(date), COUNT(*)"
    return "refresh_id"


#: Tables whose ``refresh_id`` rows are partitions of a lineage chain. One
#: refresh_id holds only the rows that promotion replaced; the coherent product
#: at a refresh is resolved through its predecessors (and, for personal
#: products, tombstones) by the typed readers.
LINEAGE_PARTITION_TABLES: dict[str, str] = {
    "machine_cgroup_memory_sample": "substrate_product_lineage:machine_cgroup_memory_sample",
    "machine_gpu_sample": "substrate_product_lineage:machine_gpu_sample",
    "machine_kill_event": "substrate_product_lineage:machine_kill_event",
    "machine_metric_sample": "substrate_product_lineage:machine_metric_sample",
    "machine_network_sample": "substrate_product_lineage:machine_network_sample",
    "machine_process_io_delta_sample": "substrate_product_lineage:machine_process_io_delta_sample",
    "machine_process_memory_sample": "substrate_product_lineage:machine_process_memory_sample",
    "machine_service_state": "substrate_product_lineage:machine_service_state",
    "personal_daily_signal": "substrate_product_lineage:personal_daily_signals",
    "operator_day": "substrate_product_lineage:operator_day",
    "title_classification": "substrate_product_lineage:title_metadata",
    "activity_content_day": "substrate_product_lineage:activity_content_day",
    "activity_content_bucket": "substrate_product_lineage:activity_content_bucket",
    "activity_title_usage": "substrate_product_lineage:activity_title_usage",
    "evidence_node": "evidence_graph_build",
    "evidence_edge": "evidence_graph_build",
    "project_day_correlation": "evidence_graph_build",
    "analysis_claim": "evidence_graph_build",
}


def raw_table_grain(conn: Any, tables: set[str]) -> dict[str, dict[str, str]]:
    """Describe what one row of each referenced raw relation stands for.

    Raw tables retain every promoted refresh rather than one current snapshot,
    so a raw SQL result can mix generations or revisions of one logical key.
    """
    grain: dict[str, dict[str, str]] = {}
    for table in sorted(tables):
        row = conn.execute(
            "SELECT table_type FROM information_schema.tables "
            "WHERE table_schema = 'main' AND table_name = ?",
            [table],
        ).fetchone()
        if row is None:
            continue
        if row[0] != "BASE TABLE":
            grain[table] = {"history": "view", "note": "grain follows the view definition"}
        elif "refresh_id" not in _table_columns(conn, table):
            grain[table] = {"history": "unversioned"}
        elif table in LINEAGE_PARTITION_TABLES:
            grain[table] = {
                "history": "lineage_partitions",
                "lineage": LINEAGE_PARTITION_TABLES[table],
                "note": "refresh_id = X holds only that partition; typed readers resolve the product at X",
            }
            if table == "operator_day":
                grain[table]["zeros"] = (
                    "a counter of 0 is unknown, not zero, when its source is absent from sources_present; "
                    "generations published before 2026-12-28 also omit sources that were quiet that day"
                )
        else:
            grain[table] = {
                "history": "retained_refreshes",
                "note": "rows from every retained refresh_id; filter refresh_id for one promotion",
            }
    return grain


# Logical keys of graph-backed relations served through the graph overlay.
_GRAPH_RELATION_KEYS: dict[str, tuple[tuple[str, ...], str | None]] = {
    "evidence_node": (("id",), "date"),
    "evidence_edge": (("source_id", "target_id", "relation"), None),
    "analysis_claim": (("claim_id",), "date"),
    "project_day_correlation": (("project", "date"), "date"),
}

# Natural keys of lineage-partitioned products resolved through their lineage.
_PRODUCT_RELATION_KEYS: dict[str, tuple[str, ...]] = {
    "personal_daily_signal": ("source", "date", "metric", "dimension_key"),
}


def serving_relation(
    conn: Any,
    table: str,
    *,
    caller: str,
    start: date | None = None,
    end: date | None = None,
) -> tuple[str, list[Any], str | None]:
    """Return ``(relation_sql, params, refresh_id)`` serving one coherent product.

    Raw tables retain every promotion, so selecting from them directly repeats
    each logical row once per retained refresh. Snapshot tables are filtered
    to the serving refresh; lineage-partitioned and graph-overlay tables are
    resolved at that refresh through their typed readers' rules. With no
    qualifying refresh the relation is empty and ``refresh_id`` is ``None``.
    """
    if not _IDENTIFIER_RE.fullmatch(table):
        raise ValueError(f"invalid substrate table identifier: {table!r}")
    columns = tuple(str(row[0]) for row in conn.execute(f"DESCRIBE {table}").fetchall())
    if "refresh_id" not in columns:
        return table, [], None
    refresh_id = best_materialized_refresh_id(conn, table, caller=caller, start=start, end=end)
    if refresh_id is None:
        return f"(SELECT * FROM {table} WHERE FALSE)", [], None
    if table in _GRAPH_RELATION_KEYS:
        from lynchpin.substrate.graph import _logical_graph_relation

        keys, cutoff = _GRAPH_RELATION_KEYS[table]
        relation, params = _logical_graph_relation(
            conn, refresh_id=refresh_id, table=table, columns=columns,
            key_columns=keys, cutoff_column=cutoff,
        )
        return relation, params, refresh_id
    if table in _PRODUCT_RELATION_KEYS:
        from lynchpin.substrate.personal import resolved_product_relation

        product = LINEAGE_PARTITION_TABLES[table].removeprefix("substrate_product_lineage:")
        relation, params = resolved_product_relation(
            conn, product=product, refresh_id=refresh_id, table=table,
            columns=columns, key_columns=_PRODUCT_RELATION_KEYS[table],
        )
        return relation, params, refresh_id
    if table.startswith("machine_") and table in LINEAGE_PARTITION_TABLES:
        from lynchpin.substrate.machine_lineage import machine_relation

        return machine_relation(conn, table, refresh_id), [], refresh_id
    if table in LINEAGE_PARTITION_TABLES:
        raise ValueError(f"{table} has no resolved entity reader")
    return f"(SELECT * FROM {table} WHERE refresh_id = ?)", [refresh_id], refresh_id
