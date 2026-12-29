"""Tests for project-day correlations."""

from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any


UTC = timezone.utc


# ---------------------------------------------------------------------------
# Test helpers
# ---------------------------------------------------------------------------


def _dt(y: int, m: int, d: int, h: int = 12) -> datetime:
    return datetime(y, m, d, h, 0, 0, tzinfo=UTC)


def _insert_node(
    conn,
    *,
    refresh_id: str,
    node_id: str,
    kind: str,
    source: str,
    date_val: date,
    project: str | None,
    payload: dict[str, Any] | None = None,
) -> None:
    payload_json = json.dumps(payload) if payload is not None else None
    conn.execute(
        """
        INSERT INTO evidence_node (
            refresh_id, id, kind, source, date, project,
            summary, payload, caveats
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            refresh_id,
            node_id,
            kind,
            source,
            date_val,
            project,
            f"{kind} summary",
            payload_json,
            "[]",
        ],
    )


def _insert_build(conn, *, refresh_id: str) -> None:
    conn.execute(
        """
        INSERT INTO evidence_graph_build (
            refresh_id, start_date, end_date, mode, projects,
            node_count, edge_count, caveats, generated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            refresh_id,
            date(2026, 5, 1),
            date(2026, 5, 7),
            "materialized",
            [],
            0,
            0,
            "[]",
            _dt(2026, 5, 7),
        ],
    )


# ---------------------------------------------------------------------------
# Arc 2.4 — project_day_correlation
# ---------------------------------------------------------------------------


class TestProjectDayCorrelation:
    def test_page_limit_and_offset_keep_date_project_order(self, tmp_path: Path) -> None:
        from lynchpin.substrate.connection import apply_schema, connect
        from lynchpin.substrate.derived import load_project_day_correlations

        db = tmp_path / "sub.duckdb"
        with connect(db) as conn:
            apply_schema(conn)
            _insert_build(conn, refresh_id="r1")
            for day, project in ((3, "zeta"), (2, "beta"), (2, "alpha")):
                _insert_node(
                    conn, refresh_id="r1", node_id=f"{day}:{project}", kind="commit",
                    source="git", date_val=date(2026, 5, day), project=project,
                )
            assert load_project_day_correlations(conn, refresh_id="r1", projects=("missing",), limit=1) == []
            first = load_project_day_correlations(conn, refresh_id="r1", limit=1)
            second = load_project_day_correlations(conn, refresh_id="r1", limit=1, offset=1)
            exact = load_project_day_correlations(conn, refresh_id="r1", limit=3)

        assert [(row.date.day, row.project) for row in first + second] == [
            (2, "alpha"), (2, "beta"),
        ]
        assert len(exact) == 3

    def test_counts_by_kind(self, tmp_path: Path) -> None:
        """Promote a graph with mixed kinds; assert counts come back accurate."""
        from lynchpin.substrate.connection import apply_schema, connect
        from lynchpin.substrate.derived import load_project_day_correlations

        db = tmp_path / "sub.duckdb"
        with connect(db) as conn:
            apply_schema(conn)
            _insert_build(conn, refresh_id="r1")

            day = date(2026, 5, 3)
            _insert_node(
                conn,
                refresh_id="r1",
                node_id="c1",
                kind="commit",
                source="git",
                date_val=day,
                project="lynchpin",
            )
            _insert_node(
                conn,
                refresh_id="r1",
                node_id="c2",
                kind="commit",
                source="git",
                date_val=day,
                project="lynchpin",
            )
            _insert_node(
                conn,
                refresh_id="r1",
                node_id="note1",
                kind="raw_log",
                source="raw_log",
                date_val=day,
                project="lynchpin",
            )
            _insert_node(
                conn,
                refresh_id="r1",
                node_id="gh1",
                kind="github_issue",
                source="github",
                date_val=day,
                project="lynchpin",
            )
            _insert_node(
                conn,
                refresh_id="r1",
                node_id="t1",
                kind="terminal_session",
                source="terminal",
                date_val=day,
                project="lynchpin",
            )

            rows = load_project_day_correlations(conn, refresh_id="r1")

        assert len(rows) == 1
        row = rows[0]
        assert row.project == "lynchpin"
        assert row.date == day
        assert row.commit_count == 2
        assert row.raw_log_count == 1
        assert row.github_item_count == 1
        assert row.terminal_count == 1

    def test_focus_rollup_does_not_add_to_its_spans(self, tmp_path: Path) -> None:
        from lynchpin.substrate.connection import apply_schema, connect
        from lynchpin.substrate.derived import load_project_day_correlations

        with connect(tmp_path / "sub.duckdb") as conn:
            apply_schema(conn)
            _insert_build(conn, refresh_id="r1")
            day = date(2026, 5, 3)
            _insert_node(
                conn, refresh_id="r1", node_id="span", kind="focus_span",
                source="activitywatch", date_val=day, project="lynchpin",
                payload={"duration_s": 1800},
            )
            _insert_node(
                conn, refresh_id="r1", node_id="day", kind="focus_day",
                source="activitywatch", date_val=day, project="lynchpin",
                payload={"duration_s": 3600},
            )
            _insert_node(
                conn, refresh_id="r1", node_id="span-only", kind="focus_span",
                source="activitywatch", date_val=day, project="polylogue",
                payload={"duration_s": 600},
            )
            rows = {row.project: row for row in load_project_day_correlations(conn, refresh_id="r1")}

        assert rows["lynchpin"].focus_minutes == 60.0
        assert rows["lynchpin"].focus_count == 2
        assert rows["polylogue"].focus_minutes == 10.0


    def test_aggregates_commit_shas(self, tmp_path: Path) -> None:
        """commit nodes' payload.commit values aggregate into commit_shas."""
        from lynchpin.substrate.connection import apply_schema, connect
        from lynchpin.substrate.derived import load_project_day_correlations

        db = tmp_path / "sub.duckdb"
        with connect(db) as conn:
            apply_schema(conn)
            _insert_build(conn, refresh_id="r1")

            day = date(2026, 5, 4)
            _insert_node(
                conn,
                refresh_id="r1",
                node_id="c1",
                kind="commit",
                source="git",
                date_val=day,
                project="sinex",
                payload={"commit": "abc123"},
            )
            _insert_node(
                conn,
                refresh_id="r1",
                node_id="c2",
                kind="commit",
                source="git",
                date_val=day,
                project="sinex",
                payload={"commit": "def456"},
            )

            rows = load_project_day_correlations(
                conn, refresh_id="r1", projects=("sinex",)
            )

        assert len(rows) == 1
        row = rows[0]
        assert row.commit_count == 2
        assert set(row.commit_shas) == {"abc123", "def456"}

    def test_filters_null_project(self, tmp_path: Path) -> None:
        """Nodes with project=NULL are excluded from the view."""
        from lynchpin.substrate.connection import apply_schema, connect
        from lynchpin.substrate.derived import load_project_day_correlations

        db = tmp_path / "sub.duckdb"
        with connect(db) as conn:
            apply_schema(conn)
            _insert_build(conn, refresh_id="r1")

            day = date(2026, 5, 5)
            _insert_node(
                conn,
                refresh_id="r1",
                node_id="c1",
                kind="commit",
                source="git",
                date_val=day,
                project=None,
            )  # NULL project
            _insert_node(
                conn,
                refresh_id="r1",
                node_id="c2",
                kind="commit",
                source="git",
                date_val=day,
                project="sinex",
            )

            rows = load_project_day_correlations(conn, refresh_id="r1")

        assert len(rows) == 1
        assert rows[0].project == "sinex"

    def test_min_source_count_filter(self, tmp_path: Path) -> None:
        """min_source_count=2 returns only cross-source project-days."""
        from lynchpin.substrate.connection import apply_schema, connect
        from lynchpin.substrate.derived import load_project_day_correlations

        db = tmp_path / "sub.duckdb"
        with connect(db) as conn:
            apply_schema(conn)
            _insert_build(conn, refresh_id="r1")

            day = date(2026, 5, 6)
            # lynchpin: git only (source_count=1)
            _insert_node(
                conn,
                refresh_id="r1",
                node_id="c1",
                kind="commit",
                source="git",
                date_val=day,
                project="lynchpin",
            )
            # sinex: git + raw log (source_count=2)
            _insert_node(
                conn,
                refresh_id="r1",
                node_id="c2",
                kind="commit",
                source="git",
                date_val=day,
                project="sinex",
            )
            _insert_node(
                conn,
                refresh_id="r1",
                node_id="note1",
                kind="raw_log",
                source="raw_log",
                date_val=day,
                project="sinex",
            )

            rows = load_project_day_correlations(
                conn, refresh_id="r1", min_source_count=2
            )

        assert len(rows) == 1
        assert rows[0].project == "sinex"
        assert rows[0].source_count == 2

    def test_focus_minutes_aggregation(self, tmp_path: Path) -> None:
        """focus_day nodes with payload.duration_s sum into focus_minutes (÷60)."""
        from lynchpin.substrate.connection import apply_schema, connect
        from lynchpin.substrate.derived import load_project_day_correlations

        db = tmp_path / "sub.duckdb"
        with connect(db) as conn:
            apply_schema(conn)
            _insert_build(conn, refresh_id="r1")

            day = date(2026, 5, 7)
            _insert_node(
                conn,
                refresh_id="r1",
                node_id="f1",
                kind="focus_day",
                source="activitywatch",
                date_val=day,
                project="lynchpin",
                payload={"duration_s": 3600.0},
            )  # 60 minutes
            _insert_node(
                conn,
                refresh_id="r1",
                node_id="f2",
                kind="focus_day",
                source="activitywatch",
                date_val=day,
                project="lynchpin",
                payload={"duration_s": 1800.0},
            )  # 30 minutes

            rows = load_project_day_correlations(conn, refresh_id="r1")

        assert len(rows) == 1
        row = rows[0]
        assert row.focus_count == 2
        assert abs(row.focus_minutes - 90.0) < 0.01

    def test_date_range_filter(self, tmp_path: Path) -> None:
        """Date range filter excludes out-of-window project-days."""
        from lynchpin.substrate.connection import apply_schema, connect
        from lynchpin.substrate.derived import load_project_day_correlations

        db = tmp_path / "sub.duckdb"
        with connect(db) as conn:
            apply_schema(conn)
            _insert_build(conn, refresh_id="r1")

            for d_val, proj in [
                (date(2026, 5, 1), "p1"),
                (date(2026, 5, 3), "p2"),
                (date(2026, 5, 7), "p3"),
            ]:
                _insert_node(
                    conn,
                    refresh_id="r1",
                    node_id=f"c_{proj}",
                    kind="commit",
                    source="git",
                    date_val=d_val,
                    project=proj,
                )

            rows = load_project_day_correlations(
                conn,
                refresh_id="r1",
                start=date(2026, 5, 2),
                end=date(2026, 5, 5),
            )

        assert len(rows) == 1
        assert rows[0].project == "p2"
