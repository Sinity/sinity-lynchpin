"""Entity relations serve one coherent product, not every retained promotion."""

from __future__ import annotations

from datetime import date
from pathlib import Path

from lynchpin.substrate.connection import apply_schema, connect
from lynchpin.substrate.personal import (
    _resolved_rows,
    promote_personal_daily_signals,
    resolved_product_relation,
)
from lynchpin.substrate.snapshots import serving_relation


def _commit(conn, refresh_id: str, sha: str, recorded: str) -> None:
    conn.execute(
        "INSERT INTO commit_fact (sha, repo, authored_at, refresh_id) VALUES (?, 'r', '2026-01-02', ?)",
        [sha, refresh_id],
    )
    conn.execute(
        "INSERT OR REPLACE INTO substrate_source_status (refresh_id, source, status, recorded_at) "
        "VALUES (?, 'commits', 'ok', ?)",
        [refresh_id, recorded],
    )


def test_snapshot_relation_serves_one_promotion(tmp_path: Path) -> None:
    with connect(tmp_path / "sub.duckdb") as conn:
        apply_schema(conn)
        _commit(conn, "old", "a", "2026-01-01 00:00:00+00")
        _commit(conn, "new", "a", "2026-01-02 00:00:00+00")
        _commit(conn, "new", "b", "2026-01-02 00:00:00+00")
        relation, params, refresh_id = serving_relation(conn, "commit_fact", caller="test")
        rows = conn.execute(f"SELECT sha, refresh_id FROM {relation} ORDER BY sha", params).fetchall()

    assert refresh_id == "new"
    assert rows == [("a", "new"), ("b", "new")]


def test_product_relation_matches_typed_resolved_reader(tmp_path: Path) -> None:
    def signal(day: int, value: float):
        return ("web", date(2026, 1, day), "visits", value, {})

    with connect(tmp_path / "sub.duckdb") as conn:
        apply_schema(conn)
        promote_personal_daily_signals(
            conn, refresh_id="base", rows=[signal(10, 1.0), signal(15, 2.0), signal(16, 3.0), signal(25, 4.0)],
        )
        promote_personal_daily_signals(
            conn, refresh_id="fix", previous_refresh_id="base",
            replacement_start=date(2026, 1, 15), replacement_end=date(2026, 1, 17),
            rows=[signal(15, 20.0)],
        )
        columns = ("source", "date", "metric", "value", "dimension_key", "refresh_id")
        relation, params = resolved_product_relation(
            conn, product="personal_daily_signals", refresh_id="fix", table="personal_daily_signal",
            columns=columns, key_columns=("source", "date", "metric", "dimension_key"),
        )
        via_sql = conn.execute(f"SELECT date, value FROM {relation} ORDER BY date", params).fetchall()
        typed = _resolved_rows(
            conn, product="personal_daily_signals", refresh_id="fix", table="personal_daily_signal",
            columns=columns, key=lambda row: (row[0], row[1], row[2], row[4]),
        )
        raw_count = conn.execute("SELECT COUNT(*) FROM personal_daily_signal").fetchone()[0]

    assert via_sql == sorted((row[1], row[3]) for row in typed)
    assert via_sql == [(date(2026, 1, 10), 1.0), (date(2026, 1, 15), 20.0), (date(2026, 1, 25), 4.0)]
    assert raw_count == 5


def test_product_relation_drops_tombstoned_keys(tmp_path: Path) -> None:
    with connect(tmp_path / "sub.duckdb") as conn:
        apply_schema(conn)
        conn.execute("CREATE TABLE t (k VARCHAR, date DATE, v INT, refresh_id VARCHAR)")
        conn.execute(
            "INSERT INTO t VALUES ('a', '2026-01-01', 1, 'base'), ('b', '2026-01-01', 2, 'base'), "
            "('a', '2026-01-01', 3, 'next')"
        )
        conn.execute(
            "INSERT INTO substrate_product_lineage (product, refresh_id, predecessor_refresh_id, mode) "
            "VALUES ('p', 'base', NULL, 'full'), ('p', 'next', 'base', 'incremental')"
        )
        conn.execute(
            "INSERT INTO substrate_product_tombstone (product, refresh_id, natural_key) VALUES ('p', 'next', 'b')"
        )
        relation, params = resolved_product_relation(
            conn, product="p", refresh_id="next", table="t",
            columns=("k", "date", "v", "refresh_id"), key_columns=("k",),
        )
        rows = conn.execute(f"SELECT k, v FROM {relation}", params).fetchall()

    assert rows == [("a", 3)]
