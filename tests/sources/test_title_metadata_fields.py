"""Both readers of a title row, the source and the substrate, agree on its fields."""

from __future__ import annotations

import json
from dataclasses import asdict, fields
from pathlib import Path
from typing import Any

import pytest

from lynchpin.sources.title_metadata import TitleClassification, iter_title_classifications
from lynchpin.substrate.connection import apply_schema, connect
from lynchpin.substrate.personal import promote_title_classifications_from_path

OLD: dict[str, Any] = {
    "title_hash": "h1", "app": "editor", "normalized_title": "Notes",
    "activity": "writing", "confidence": 0.9,
}
FULL: dict[str, Any] = {
    **OLD, "raw_title": "Notes *", "subject": "subject", "content_type": "text",
    "attention_level": "focused", "topic_category": "topic", "platform": "desktop",
    "mode": "edit", "app_kind": "editor", "tool": "tool", "domain": "example.org",
    "domain_category": "reference", "is_ai_tool": False, "is_ai_active": False,
    "productivity_score": 0.0, "focus_score": 0.5, "classification_source": "rules",
    "model_version": "v1",
}


def _both(tmp_path: Path, *rows: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    path = tmp_path / "titles.ndjson"
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    names = [field.name for field in fields(TitleClassification)]
    with connect(tmp_path / "sub.duckdb") as conn:
        apply_schema(conn)
        promote_title_classifications_from_path(conn, refresh_id="r", path=str(path))
        stored = conn.execute(f"SELECT {', '.join(names)} FROM title_classification ORDER BY title_hash").fetchall()
    return [asdict(row) for row in iter_title_classifications(path)], [
        dict(zip(names, row, strict=True)) for row in stored
    ]


@pytest.mark.parametrize(
    ("payload", "extra"),
    [
        # Before: BinderException, as no row in the file had these columns.
        pytest.param(OLD, None, id="old-row"),
        pytest.param(FULL, None, id="all-optional-fields"),
        pytest.param({**OLD, "domain": "example.org"}, None, id="old-row-with-one-optional-field"),
        pytest.param({**FULL, "future_field": {"a": 1}, "future_flag": False},
                     {"future_field": {"a": 1}, "future_flag": False}, id="unknown-future-field"),
        # Before: the source read None and the substrate stored "".
        pytest.param({**FULL, "subject": ""}, None, id="empty-optional-text"),
    ],
)
def test_both_paths_read_one_classification(tmp_path: Path, payload: dict[str, Any], extra: Any) -> None:
    [read], [stored] = _both(tmp_path, payload)

    assert read.pop("extra") == extra
    # The substrate keeps known fields only; extras stay with the title product.
    assert json.loads(stored.pop("extra")) == {}
    assert stored == read
    for name in read.keys() - payload.keys() - {"raw_title"}:
        assert read[name] is None
    if "productivity_score" in payload:
        assert (read["productivity_score"], read["is_ai_tool"]) == (0.0, False)


def test_most_confident_row_represents_a_repeated_title(tmp_path: Path) -> None:
    _, stored = _both(
        tmp_path, {**OLD, "activity": "low", "confidence": 0.2}, {**OLD, "activity": "high"},
        {key: value for key, value in OLD.items() if key != "confidence"}, {**OLD, "title_hash": None},
    )
    assert [(row["title_hash"], row["activity"]) for row in stored] == [("h1", "high")]


def test_the_table_stores_exactly_the_declared_fields(tmp_path: Path) -> None:
    """A field added to TitleClassification needs its column, and the reverse."""
    with connect(tmp_path / "sub.duckdb") as conn:
        apply_schema(conn)
        columns = {row[0] for row in conn.execute("DESCRIBE title_classification").fetchall()}
    assert columns - {"refresh_id", "materialized_at"} == {field.name for field in fields(TitleClassification)}
