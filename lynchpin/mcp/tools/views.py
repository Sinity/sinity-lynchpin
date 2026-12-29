"""View-backed MCP tools: project days, evidence walks and URL references.

NOTE: do NOT add ``from __future__ import annotations`` here.
FastMCP's Tool.from_function introspects parameter annotations at decoration
time with issubclass(param.annotation, Context); PEP 563 string annotations
cause ``issubclass('str', Context)`` → TypeError.
"""

from dataclasses import asdict
from datetime import date
from typing import TYPE_CHECKING, Any

from lynchpin.substrate.integrity import integrity_caveats, measure_graph_integrity, unavailable_graph_integrity
from lynchpin.mcp.tools._utils import (
    best_materialized_refresh_id,
    dataclass_to_json_dict,
    ensure_substrate_materialized_for_read,
    half_open_date_window,
    json_safe as _json_safe,
    pinned_materialization_for_read,
)


if TYPE_CHECKING:
    from duckdb import DuckDBPyConnection


def _graph_integrity(graph: Any = None, refresh_id: str | None = None) -> dict[str, Any]:
    if graph is not None and graph.graph_integrity is not None:
        return graph.graph_integrity
    return unavailable_graph_integrity(refresh_id)


def _graph_caveats(graph: Any = None, refresh_id: str | None = None) -> list[dict[str, Any]]:
    caveats = graph.caveats if graph is not None else integrity_caveats(
        unavailable_graph_integrity(refresh_id)
    )
    return [asdict(caveat) for caveat in caveats]


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


def project_day_correlations(
    refresh_id: str | None = None,
    start: str | None = None,
    end: str | None = None,
    projects: list[str] | None = None,
    min_source_count: int | None = None,
) -> list[dict[str, Any]]:
    """Query the project_day_correlation view.

    Uses ``lynchpin.substrate.derived.load_project_day_correlations``.

    Parameters:
        refresh_id:       filter to a specific evidence-graph build.
        start:            ISO date string (inclusive lower bound on date column).
        end:              ISO date string (inclusive upper bound on date column).
        projects:         list of project names to include; None = all.
        min_source_count: only return rows backed by at least N distinct sources.
                          Use 2 for cross-source-verified project-days.

    Returns list of dicts with keys: project, date, refresh_id, commit_count,
    github_item_count, focus_count,
    terminal_count, raw_log_count, commit_shas,
    github_node_ids, focus_minutes, shell_minutes,
    source_count.
    """
    from datetime import date as _date

    from lynchpin.substrate.connection import connect, substrate_path
    from lynchpin.substrate.derived import load_project_day_correlations

    start_d: _date | None = _date.fromisoformat(start) if start else None
    end_d: _date | None = _date.fromisoformat(end) if end else None
    projs: tuple[str, ...] | None = tuple(projects) if projects else None

    if refresh_id is None:
        ensure_substrate_materialized_for_read(
            caller="project_day_correlations",
            window=half_open_date_window(start_d, end_d),
        )
    path = substrate_path()
    with connect(path, read_only=True) as conn:
        # Default to the best refresh_id so MCP callers don't get duplicate
        # (project, date) rows across multiple promotion runs.
        if refresh_id is None:
            refresh_id = best_materialized_refresh_id(
                conn,
                "project_day_correlation",
                caller="project_day_correlations",
                start=start_d,
                end=end_d,
                projects=projs,
            )
            if refresh_id is None:
                return []
        rows = load_project_day_correlations(
            conn,
            refresh_id=refresh_id,
            start=start_d,
            end=end_d,
            projects=projs,
            min_source_count=min_source_count,
        )
        if not rows:
            return []
        integrity = measure_graph_integrity(conn, refresh_id)

    return [
        {**dataclass_to_json_dict(row), "graph_integrity": integrity}
        for row in rows
    ]


def project_day_correlations_page(
    refresh_id: str | None = None,
    start: str | None = None,
    end: str | None = None,
    projects: list[str] | None = None,
    limit: int = 100,
    offset: int = 0,
    expected_publication_id: str | None = None,
) -> dict[str, Any]:
    """Read a bounded project-day page from one serving publication."""
    from lynchpin.mcp.tools.substrate import QueryPublicationMismatch
    from lynchpin.substrate.connection import serving_generation, substrate_path
    from lynchpin.substrate.derived import load_project_day_correlations

    if limit < 1 or limit > 10_000:
        raise ValueError("limit must be between 1 and 10000")
    if offset < 0:
        raise ValueError("offset must be non-negative")
    start_d = date.fromisoformat(start) if start else None
    end_d = date.fromisoformat(end) if end else None
    projs = tuple(projects) if projects else None
    if refresh_id is None:
        ensure_substrate_materialized_for_read(
            caller="project_day_correlations",
            window=half_open_date_window(start_d, end_d),
        )
    with serving_generation(substrate_path()) as serving:
        if expected_publication_id is not None and serving.publication_id != expected_publication_id:
            raise QueryPublicationMismatch(
                expected_publication_id=expected_publication_id,
                actual_publication_id=serving.publication_id,
            )
        conn = serving.connection
        selected_refresh_id = refresh_id or best_materialized_refresh_id(
            conn,
            "project_day_correlation",
            caller="project_day_correlations",
            start=start_d,
            end=end_d,
            projects=projs,
        )
        rows = [] if selected_refresh_id is None else load_project_day_correlations(
            conn, refresh_id=selected_refresh_id, start=start_d, end=end_d,
            projects=projs, limit=limit + 1, offset=offset,
        )
        selected = rows[:limit]
        integrity = measure_graph_integrity(conn, selected_refresh_id) if selected else None
        coverage = _project_day_timeline_coverage(conn, selected_refresh_id, start_d, end_d, projs)
    truncated = len(rows) > limit
    return {
        "rows": [
            {**dataclass_to_json_dict(row), "graph_integrity": integrity}
            for row in selected
        ],
        "coverage": coverage,
        "refresh_id": selected_refresh_id,
        "publication_id": serving.publication_id,
        "limit": limit,
        "offset": offset,
        "returned_count": len(selected),
        "truncated": truncated,
        "next_offset": offset + len(selected) if truncated else None,
    }



def _project_day_timeline_coverage(
    conn: "DuckDBPyConnection",
    refresh_id: str | None,
    start: date | None,
    end: date | None,
    projects: tuple[str, ...] | None,
) -> dict[str, Any]:
    from lynchpin.substrate._filters import add_date_filter, add_in_filter, build_where
    from lynchpin.substrate.graph import _logical_graph_relation

    first_date = last_date = None
    coverage_count = matched_count = 0
    warning = None
    if refresh_id is None:
        warning = (
            "no promoted evidence-graph generation covers the requested timeline window"
            if start is not None or end is not None
            else "no promoted evidence-graph generation is available"
        )
    else:
        relation, scope_params = _logical_graph_relation(
            conn,
            refresh_id=refresh_id,
            table="project_day_correlation",
            columns=("project", "date", "refresh_id"),
            key_columns=("project", "date"),
        )
        project_clauses: list[str] = []
        add_in_filter("project", projects, project_clauses, scope_params)
        date_clauses: list[str] = []
        date_params: list[Any] = []
        add_date_filter("date", start, end, date_clauses, date_params)
        match_filter = f" FILTER ({build_where(date_clauses, date_params)})" if date_clauses else ""
        counts = conn.execute(
            f"""
            SELECT MIN(date), MAX(date), COUNT(*), COUNT(*){match_filter}
              FROM {relation}
              {build_where(project_clauses, scope_params)}
            """,
            [*date_params, *scope_params],
        ).fetchone()
        assert counts is not None  # An ungrouped aggregate always returns one row.
        first_date, last_date, coverage_count, matched_count = counts

        if end is not None and last_date is not None and end > last_date:
            warning = (
                "requested end exceeds materialized project-day correlation coverage; "
                "use lynchpin_project(action='commits') for live git"
            )
        elif matched_count == 0 and end is not None:
            warning = "no materialized project-day correlation rows matched the requested window"

    return {
        "source_mode": "substrate",
        "coverage_start": first_date.isoformat() if first_date else None,
        "coverage_end": last_date.isoformat() if last_date else None,
        "coverage_row_count": coverage_count,
        "matched_row_count": matched_count,
        "freshness_warning": warning,
    }



def walk_evidence(
    start_id: str,
    edge_kinds: list[str] | None = None,
    max_depth: int = 3,
    max_nodes: int = 200,
    direction: str = "out",
    refresh_id: str | None = None,
) -> dict[str, Any]:
    """Generic BFS walk over the evidence graph from a starting node.

    Cycle-safe, bidirectional, hard-capped (depth ≤ 5, nodes 1–1000).
    Replaces the need for raw SQL exploration of evidence_edge for
    "what's connected to X?" questions.

    Parameters:
        start_id:    evidence_node.id to start from.
        edge_kinds:  filter edges by relation. None = all.
        max_depth:   BFS depth limit (clamped to 5).
        max_nodes:   total node visit cap (clamped to 1–1000, including start).
        direction:   "out", "in", or "both".
        refresh_id:  substrate snapshot. Defaults to latest evidence_graph build.

    Returns:
        {
            "start_id", "direction", "edge_kinds", "max_depth", "max_nodes",
            "truncated": whether the depth/node cap omitted reachable nodes,
            "reason": str | None,
            "nodes": [{"id", "kind", "source", "date", "project", "summary",
                       "depth", "parent_edge_source", "parent_edge_target",
                       "parent_edge_relation", "direction_followed"}, ...],
            "edges": [{"source_id", "target_id", "relation", "evidence", "weight"}, ...],
        }
    """
    from lynchpin.graph.walk import walk_evidence as _walk
    from lynchpin.substrate.connection import connect, substrate_path
    from lynchpin.substrate.graph import load_evidence_graph

    materialization = (
        ensure_substrate_materialized_for_read(caller="walk_evidence")
        if refresh_id is None
        else pinned_materialization_for_read(caller="walk_evidence", refresh_id=refresh_id)
    )
    path = substrate_path()
    with connect(path, read_only=True) as conn:
        if refresh_id is None:
            refresh_id = best_materialized_refresh_id(conn, "evidence_node", caller="walk_evidence")
            if refresh_id is None:
                return {
                    "start_id": start_id, "direction": direction,
                    "edge_kinds": edge_kinds, "max_depth": max_depth,
                    "max_nodes": max_nodes, "truncated": False,
                    "materialization": materialization,
                    "reason": "no evidence_graph build available",
                    "nodes": [], "edges": [],
                    "graph_integrity": _graph_integrity(refresh_id=refresh_id),
                    "caveats": _graph_caveats(refresh_id=refresh_id),
                }
        graph = load_evidence_graph(conn, refresh_id=refresh_id)

    if graph is None:
        return {
            "start_id": start_id, "direction": direction,
            "edge_kinds": edge_kinds, "max_depth": max_depth,
            "max_nodes": max_nodes, "truncated": False,
            "materialization": materialization,
            "reason": f"evidence_graph build {refresh_id!r} not found",
            "nodes": [], "edges": [],
            "graph_integrity": _graph_integrity(refresh_id=refresh_id),
            "caveats": _graph_caveats(refresh_id=refresh_id),
        }

    result = _walk(
        graph, start_id,
        edge_kinds=edge_kinds,  # type: ignore[arg-type]
        max_depth=int(max_depth), max_nodes=int(max_nodes),
        direction=direction,  # type: ignore[arg-type]
    )

    return {
        "start_id": result.start_id,
        "direction": result.direction,
        "edge_kinds": list(result.edge_kinds) if result.edge_kinds else None,
        "max_depth": result.max_depth,
        "max_nodes": result.max_nodes,
        "truncated": result.truncated,
        "materialization": materialization,
        "reason": result.reason,
        "graph_integrity": _graph_integrity(graph, refresh_id),
        "caveats": _graph_caveats(graph, refresh_id),
        "nodes": [
            {
                "id": step.node.id, "kind": step.node.kind,
                "source": step.node.source,
                "date": _json_safe(step.node.date),
                "project": step.node.project, "summary": step.node.summary,
                "depth": step.depth,
                "parent_edge_source": step.parent_edge.source_id if step.parent_edge else None,
                "parent_edge_target": step.parent_edge.target_id if step.parent_edge else None,
                "parent_edge_relation": step.parent_edge.relation if step.parent_edge else None,
                "direction_followed": step.direction_followed,
            }
            for step in result.steps
        ],
        "edges": [
            {
                "source_id": edge.source_id, "target_id": edge.target_id,
                "relation": edge.relation, "evidence": edge.evidence,
                "weight": edge.weight,
            }
            for edge in result.edges
        ],
    }


def url_crossref(
    start: str,
    end: str,
    min_sources: int = 2,
    sources: str = "reddit,irc,wykop,raindrop",
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Aggregate URL mentions across personal sources, surface cross-channel hits.

    Streams URL-bearing rows from reddit (own + extrinsic quoted blocks split
    apart), IRC (operator vs ambient), wykop (links + comments + entries),
    raindrop bookmarks, and web history visits — normalizes each URL (strip
    utm/fbclid, lowercase host, drop www, https-only) — collapses by URL.

    Parameters:
    - ``start`` / ``end``: ISO date range (inclusive).
    - ``min_sources``: minimum distinct source count for a URL to be returned.
      Default 2 surfaces URLs that crossed channels (mentioned somewhere AND
      bookmarked or visited). Pass 1 for the full ranking.
    - ``sources``: comma-separated subset of
      ``reddit,irc,wykop,raindrop,web`` — defaults to the four text-mention
      sources, excluding ``web`` because the visit firehose is huge.
    - ``limit``: max rows returned, ranked by total mention count.

    Each row carries:
    - ``url``, ``domain``, ``total_mentions``
    - ``by_source`` map (irc=N, reddit=N, …)
    - ``by_role`` map (own/quoted/mention/visit/bookmark/link counts)
    - ``first_seen`` / ``last_seen`` ISO timestamps
    - ``sample_snippets`` (up to 3 distinct context strings)

    The ``own`` vs ``quoted`` role split is important: a URL in a reddit
    blockquote is something sinity was responding to, not something sinity
    shared. Same for ``mention`` (ambient IRC) vs ``own`` (operator IRC).
    """
    from datetime import date

    from lynchpin.analysis.url_crossref import (
        aggregate_by_url,
        iter_url_mentions,
    )

    src_set = {s.strip() for s in sources.split(",") if s.strip()}
    mentions = iter_url_mentions(
        start=date.fromisoformat(start),
        end=date.fromisoformat(end),
        sources=src_set,
    )
    aggs = aggregate_by_url(mentions)
    filtered = [a for a in aggs if len(a.by_source) >= min_sources][:limit]
    return [
        {
            "url": a.url,
            "domain": a.domain,
            "total_mentions": a.total_mentions,
            "by_source": a.by_source,
            "by_role": a.by_role,
            "first_seen": a.first_seen.isoformat() if a.first_seen else None,
            "last_seen": a.last_seen.isoformat() if a.last_seen else None,
            "sample_snippets": list(a.sample_snippets),
        }
        for a in filtered
    ]
