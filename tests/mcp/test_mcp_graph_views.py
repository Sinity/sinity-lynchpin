from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

import duckdb
import pytest

from lynchpin.core.evidence_graph import EvidenceEdge, EvidenceGraph, EvidenceNode
from tests.mcp.conftest import setup_substrate


def test_project_day_correlations_returns_empty_on_empty_substrate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    setup_substrate(tmp_path, monkeypatch)

    from lynchpin.mcp.tools.views import project_day_correlations

    assert project_day_correlations() == []


def test_project_day_page_bounds_and_continuation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    setup_substrate(tmp_path, monkeypatch)
    from lynchpin.mcp.tools.substrate import QueryPublicationMismatch
    from lynchpin.mcp.tools.views import project_day_correlations_page
    from lynchpin.substrate.connection import connect, substrate_path

    with connect(substrate_path()) as conn:
        conn.execute("INSERT OR REPLACE INTO substrate_meta VALUES ('publication_id', 'fixture-publication')")
        conn.execute("INSERT OR REPLACE INTO substrate_meta VALUES ('publication_at', '2026-05-03T00:00:00+00:00')")
        for day in (1, 2):
            conn.execute(
                "INSERT INTO evidence_node (refresh_id, id, kind, source, date, project, summary, caveats) "
                "VALUES ('rid', ?, 'commit', 'git', ?, 'lynchpin', 'fixture', '[]')",
                [f"node:{day}", date(2026, 5, day)],
            )

    empty = project_day_correlations_page(refresh_id="rid", projects=["missing"], limit=1)
    first = project_day_correlations_page(refresh_id="rid", limit=1)
    second = project_day_correlations_page(
        refresh_id=first["refresh_id"], limit=1, offset=first["next_offset"],
        expected_publication_id=first["publication_id"],
    )
    exact = project_day_correlations_page(refresh_id="rid", limit=2)
    assert empty["returned_count"] == 0 and empty["truncated"] is False
    assert first["returned_count"] == 1 and first["truncated"] is True
    assert first["publication_id"] == "fixture-publication"
    assert first["next_offset"] == 1
    assert [row["date"] for row in first["rows"] + second["rows"]] == ["2026-05-01", "2026-05-02"]
    assert second["truncated"] is False
    assert exact["returned_count"] == 2 and exact["truncated"] is False
    with pytest.raises(QueryPublicationMismatch):
        project_day_correlations_page(refresh_id="rid", expected_publication_id="wrong")


def test_project_day_correlations_returns_dataclass_dict(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = setup_substrate(tmp_path, monkeypatch)
    from lynchpin.substrate.connection import bootstrap_candidate_generation

    db_path.unlink()
    with bootstrap_candidate_generation() as generation:
        with duckdb.connect(str(generation.candidate)) as conn:
            conn.execute(
                "INSERT INTO substrate_promotion_run "
                "(refresh_id, status, reason, window_start, window_end, mode, counts, started_at, finished_at) "
                "VALUES ('bootstrap', 'ok', NULL, NULL, NULL, 'test', '{}', now(), now())"
            )
            conn.execute(
                "INSERT INTO substrate_source_status "
                "(refresh_id, source, kind, status, reason, row_count, window_start, window_end, recorded_at) "
                "VALUES ('bootstrap', 'fixture', 'stage', 'ok', NULL, 1, NULL, NULL, now())"
            )

    from lynchpin.mcp.tools.views import project_day_correlations

    result = project_day_correlations()
    assert isinstance(result, list)
    if result:
        assert {"project", "date", "commit_count", "source_count"}.issubset(result[0])


def test_closure_chain_walks_returns_list(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    setup_substrate(tmp_path, monkeypatch)

    from lynchpin.mcp.tools.views import closure_chain_walks

    assert closure_chain_walks() == []


def test_context_pack_diff_defaults_to_successful_promotion_runs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup_substrate(tmp_path, monkeypatch)

    from lynchpin.substrate.connection import connect, substrate_path

    with connect(substrate_path()) as conn:
        conn.execute(
            """
            INSERT INTO substrate_promotion_run
            (refresh_id, status, reason, window_start, window_end, mode, counts, started_at, finished_at)
            VALUES
              ('rid-old', 'ok', NULL, DATE '2026-05-01', DATE '2026-05-02',
               'materialized', '{}', TIMESTAMPTZ '2026-06-05 10:00:00+00',
               TIMESTAMPTZ '2026-06-05 10:01:00+00'),
              ('rid-new', 'ok', NULL, DATE '2026-05-02', DATE '2026-05-03',
               'materialized', '{}', TIMESTAMPTZ '2026-06-05 11:00:00+00',
               TIMESTAMPTZ '2026-06-05 11:01:00+00')
            """
        )
        conn.execute(
            """
            INSERT INTO substrate_source_status (
                refresh_id, source, kind, status, reason, row_count,
                window_start, window_end, recorded_at
            )
            VALUES
              ('rid-old', 'commits', 'stage', 'ok', NULL, 0,
               DATE '2026-05-01', DATE '2026-05-02', TIMESTAMPTZ '2026-06-05 10:01:00+00'),
              ('rid-new', 'commits', 'stage', 'ok', NULL, 0,
               DATE '2026-05-02', DATE '2026-05-03', TIMESTAMPTZ '2026-06-05 11:01:00+00'),
              ('rid-narrow', 'machine', 'continuous', 'ok', NULL, 0,
               DATE '2026-06-05', DATE '2026-06-05', TIMESTAMPTZ '2026-06-05 12:00:00+00')
            """
        )

    from lynchpin.mcp.tools.views import context_pack_diff

    result = context_pack_diff()

    assert result["refresh_a"] == "rid-old"
    assert result["refresh_b"] == "rid-new"


def test_project_day_correlations_materializes_substrate_before_read(monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import date

    calls = []

    def fake_ensure_substrate_materialized_for_read(*, caller, window=None):
        calls.append((caller, window))
        return {"name": "evidence_graph_substrate", "status": "ready", "caller": caller}

    class Conn:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

    monkeypatch.setattr(
        "lynchpin.mcp.tools.views.ensure_substrate_materialized_for_read",
        fake_ensure_substrate_materialized_for_read,
    )
    monkeypatch.setattr("lynchpin.substrate.connection.substrate_path", lambda: "fixture.duckdb")
    monkeypatch.setattr("lynchpin.substrate.connection.connect", lambda *_args, **_kwargs: Conn())
    monkeypatch.setattr("lynchpin.mcp.tools.views.best_materialized_refresh_id", lambda *_args, **_kwargs: "rid")
    monkeypatch.setattr("lynchpin.substrate.derived.load_project_day_correlations", lambda *_args, **_kwargs: [])

    from lynchpin.mcp.tools.views import project_day_correlations

    assert project_day_correlations(start="2026-05-01", end="2026-05-03") == []
    assert calls == [("project_day_correlations", (date(2026, 5, 1), date(2026, 5, 4)))]


def test_project_day_correlations_pinned_refresh_id_does_not_materialize(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_if_materialized(*_args, **_kwargs):
        raise AssertionError("explicit refresh_id reads must not converge materialization")

    class Conn:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

    monkeypatch.setattr(
        "lynchpin.mcp.tools.views.ensure_substrate_materialized_for_read",
        fail_if_materialized,
    )
    monkeypatch.setattr("lynchpin.substrate.connection.substrate_path", lambda: "fixture.duckdb")
    monkeypatch.setattr("lynchpin.substrate.connection.connect", lambda *_args, **_kwargs: Conn())
    monkeypatch.setattr("lynchpin.substrate.derived.load_project_day_correlations", lambda *_args, **_kwargs: [])

    from lynchpin.mcp.tools.views import project_day_correlations

    assert project_day_correlations(refresh_id="pinned") == []


def test_walk_evidence_reports_materialization_when_no_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    def fake_ensure_substrate_materialized_for_read(*, caller, window=None):
        calls.append(caller)
        return {"name": "evidence_graph_substrate", "status": "ready", "caller": caller}

    class Conn:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

    monkeypatch.setattr(
        "lynchpin.mcp.tools.views.ensure_substrate_materialized_for_read",
        fake_ensure_substrate_materialized_for_read,
    )
    monkeypatch.setattr("lynchpin.substrate.connection.substrate_path", lambda: "fixture.duckdb")
    monkeypatch.setattr("lynchpin.substrate.connection.connect", lambda *_args, **_kwargs: Conn())
    monkeypatch.setattr("lynchpin.mcp.tools.views.best_materialized_refresh_id", lambda *_args, **_kwargs: None)

    from lynchpin.mcp.tools.views import walk_evidence

    result = walk_evidence("node:missing")

    assert calls == ["walk_evidence"]
    assert result["reason"] == "no evidence_graph build available"
    assert result["materialization"]["caller"] == "walk_evidence"
    assert result["graph_integrity"]["orphaned_edges"] is None
    assert result["graph_integrity"]["total_edges"] is None
    assert result["graph_integrity"]["measured"] is False
    assert result["caveats"][0]["status"] == "missing"


def test_walk_evidence_pinned_refresh_id_does_not_materialize(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_if_materialized(*_args, **_kwargs):
        raise AssertionError("explicit refresh_id reads must not converge materialization")

    class Conn:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

    monkeypatch.setattr(
        "lynchpin.mcp.tools.views.ensure_substrate_materialized_for_read",
        fail_if_materialized,
    )
    monkeypatch.setattr("lynchpin.substrate.connection.substrate_path", lambda: "fixture.duckdb")
    monkeypatch.setattr("lynchpin.substrate.connection.connect", lambda *_args, **_kwargs: Conn())
    monkeypatch.setattr("lynchpin.substrate.graph.load_evidence_graph", lambda *_args, **_kwargs: None)

    from lynchpin.mcp.tools.views import walk_evidence

    result = walk_evidence("node:missing", refresh_id="pinned")

    assert result["reason"] == "evidence_graph build 'pinned' not found"
    assert result["materialization"]["status"] == "pinned"


def test_walk_evidence_view_honors_inclusive_node_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = EvidenceGraph(
        start=date(2026, 5, 1),
        end=date(2026, 5, 31),
        generated_at=datetime(2026, 5, 25, 12, 0, 0),
        nodes=(
            EvidenceNode(
                id="a", kind="commit", source="test", date=date(2026, 5, 25),
                project="p", summary="a",
            ),
            EvidenceNode(
                id="b", kind="commit", source="test", date=date(2026, 5, 25),
                project="p", summary="b",
            ),
        ),
        edges=(EvidenceEdge(source_id="a", target_id="b", relation="references", evidence="a->b"),),
    )

    class Conn:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

    monkeypatch.setattr(
        "lynchpin.mcp.tools.views.pinned_materialization_for_read",
        lambda **_kwargs: {"status": "pinned"},
    )
    monkeypatch.setattr("lynchpin.substrate.connection.substrate_path", lambda: "fixture.duckdb")
    monkeypatch.setattr("lynchpin.substrate.connection.connect", lambda *_args, **_kwargs: Conn())
    monkeypatch.setattr("lynchpin.substrate.graph.load_evidence_graph", lambda *_args, **_kwargs: graph)

    from lynchpin.mcp.tools.views import walk_evidence

    result = walk_evidence("a", refresh_id="fixture-refresh", max_nodes=1)

    assert [node["id"] for node in result["nodes"]] == ["a"]
    assert result["max_nodes"] == 1
    assert result["truncated"] is True


def test_evidence_timeline_keeps_rows_and_coverage_when_publication_advances(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup_substrate(tmp_path, monkeypatch).unlink()
    from contextlib import contextmanager

    from lynchpin.mcp.tools.public import lynchpin_evidence
    from lynchpin.substrate import connection

    def publish(days: tuple[int, ...], *, bootstrap: bool = False) -> None:
        with connection.candidate_generation(
            bootstrap=bootstrap, rebuild_indexes=not bootstrap,
            changed_products=("timeline-fixture",),
        ) as generation:
            with duckdb.connect(str(generation.candidate)) as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO substrate_promotion_run "
                    "(refresh_id, status, reason, window_start, window_end, mode, counts, started_at, finished_at) "
                    "VALUES ('rid', 'ok', NULL, NULL, NULL, 'test', '{}', now(), now())"
                )
                conn.execute(
                    "INSERT INTO substrate_source_status "
                    "(refresh_id, source, kind, status, reason, row_count, window_start, window_end, recorded_at) "
                    "VALUES ('rid', 'fixture', 'stage', 'ok', NULL, 1, NULL, NULL, now()) "
                    "ON CONFLICT DO NOTHING"
                )
                conn.execute("DELETE FROM evidence_node")
                for day in days:
                    conn.execute(
                        "INSERT INTO evidence_node (refresh_id, id, kind, source, date, project, summary, caveats) "
                        "VALUES ('rid', ?, 'commit', 'git', ?, 'sample', 'fixture', '[]')",
                        [f"node:{day}", date(2026, 5, day)],
                    )

    publish((1, 2, 3), bootstrap=True)
    real_serving_generation = connection.serving_generation
    with real_serving_generation() as serving:
        first_publication = serving.publication_id
    opens = 0

    @contextmanager
    def publish_after_first_pin(path=None):
        nonlocal opens
        opens += 1
        with real_serving_generation(path) as serving:
            yield serving
        if opens == 1:
            publish((10, 11, 12))

    monkeypatch.setattr(connection, "serving_generation", publish_after_first_pin)
    first = lynchpin_evidence(
        action="timeline", refresh_id="rid", start="2026-05-01", end="2026-05-02",
        project="sample", limit=1,
    )
    assert first["ok"] is True, first
    assert opens == 1
    assert [row["date"] for row in first["data"]] == ["2026-05-01"]
    assert first["meta"]["publication_id"] == first_publication
    assert first["meta"]["coverage_start"] == "2026-05-01"
    assert first["meta"]["coverage_end"] == "2026-05-03"
    assert first["meta"]["coverage_row_count"] == 3
    assert first["meta"]["matched_row_count"] == 2
    assert first["meta"]["next_offset"] == 1

    stale = lynchpin_evidence(
        action="timeline", refresh_id="rid", start="2026-05-01", end="2026-05-02",
        project="sample", limit=1, offset=first["meta"]["next_offset"],
        expected_publication_id=first_publication,
    )
    assert stale["ok"] is False
    assert stale["error_code"] == "tool_error"
    assert "QueryPublicationMismatch" in stale["message"]
    fresh = lynchpin_evidence(action="timeline", refresh_id="rid", project="sample", limit=1)
    assert fresh["ok"] is True, fresh
    assert fresh["meta"]["publication_id"] != first_publication
    assert [row["date"] for row in fresh["data"]] == ["2026-05-10"]
    assert fresh["meta"]["coverage_row_count"] == 3
