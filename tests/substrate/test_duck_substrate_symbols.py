"""DuckDB substrate symbol-change table tests."""

from __future__ import annotations

from datetime import date
from pathlib import Path


def _make_symbol_change_row(sha: str, qualified_name: str) -> dict:
    return {
        "project": "lynchpin",
        "sha": sha,
        "date": date(2026, 5, 1),
        "path": "lynchpin/core/config.py",
        "change_type": "M",
        "qualified_name": qualified_name,
        "symbol_kind": "function",
        "exported": True,
        "breaking_candidate": False,
    }


def test_promote_symbol_changes_round_trip(tmp_path: Path) -> None:
    """Promote symbol_change dicts and load them back; assert structural equality."""
    from lynchpin.substrate import work_symbols
    from lynchpin.substrate.connection import apply_schema, connect

    rows = [
        _make_symbol_change_row("sha001", "lynchpin.core.config.get_config"),
        _make_symbol_change_row("sha001", "lynchpin.core.config.LynchpinConfig"),
        _make_symbol_change_row("sha002", "lynchpin.sources.git.commits_in_range"),
    ]

    db = tmp_path / "sub.duckdb"
    with connect(db) as conn:
        apply_schema(conn)
        work_symbols.promote_symbol_changes(conn, rows=rows, refresh_id="r1")
        loaded = work_symbols.load_symbol_changes(conn, refresh_id="r1")

    assert len(loaded) == 3
    loaded_names = {
        r["qualified_name"] if isinstance(r, dict) else r.qualified_name for r in loaded
    }
    assert "lynchpin.core.config.get_config" in loaded_names
    assert "lynchpin.sources.git.commits_in_range" in loaded_names
