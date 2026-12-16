"""The explicit Takeout migration publishes only a generation that preserves the published one."""

from __future__ import annotations

import json
from pathlib import Path

import pytest


def _gmail(path: Path, ids: list[str]) -> Path:
    path.write_text("".join(json.dumps({"message_id": value}) + "\n" for value in ids), encoding="utf-8")
    return path


def _products(rows: int, first: str, last: str) -> dict:
    return {"products": {"my_activity": {"row_count": rows, "first_date": first, "last_date": last}}}


def test_preservation_requires_every_message_and_no_lost_product_coverage(tmp_path, monkeypatch):
    from lynchpin.ingest import google_takeout_migrate as migrate

    monkeypatch.setattr(migrate, "gmail_manifest_path", lambda: tmp_path / "missing.json")
    previous = _gmail(tmp_path / "old.ndjson", ["a", "b"])
    kept = _gmail(tmp_path / "kept.ndjson", ["a", "b", "c"])
    lost = _gmail(tmp_path / "lost.ndjson", ["a", "c"])

    ok = migrate.verify_preservation(
        previous_products=_products(10, "2020-01-01", "2020-02-01"),
        staged_products=_products(400, "2019-12-01", "2026-08-01"),
        previous_gmail=previous, staged_gmail=kept, staged_gmail_manifest={},
    )
    assert ok["preserved"] and ok["gmail"]["staged_rows"] == 3

    missing_message = migrate.verify_preservation(
        previous_products=_products(10, "2020-01-01", "2020-02-01"),
        staged_products=_products(10, "2020-01-01", "2020-02-01"),
        previous_gmail=previous, staged_gmail=lost, staged_gmail_manifest={},
    )
    assert not missing_message["preserved"] and missing_message["gmail"]["previous_ids_missing"] == 1

    shrunk = migrate.verify_preservation(
        previous_products=_products(10, "2020-01-01", "2020-02-01"),
        staged_products=_products(10, "2020-01-05", "2020-02-01"),
        previous_gmail=previous, staged_gmail=kept, staged_gmail_manifest={},
    )
    assert shrunk["product_failures"] == ["my_activity"]


def test_a_generation_that_loses_messages_leaves_the_published_carrier(tmp_path, monkeypatch):
    from lynchpin.core.errors import MaterializationError
    from lynchpin.ingest import google_takeout_migrate as migrate

    products_dir = tmp_path / "takeout-products"
    products_dir.mkdir()
    (products_dir / "manifest.json").write_text(json.dumps(_products(1, "2020-01-01", "2020-01-01")))
    (products_dir / "my_activity.ndjson").write_text("published\n")
    gmail = _gmail(tmp_path / "events.ndjson", ["a", "b"])
    monkeypatch.setattr(migrate, "google_takeout_products_dir", lambda: products_dir)
    monkeypatch.setattr(migrate, "gmail_events_path", lambda: gmail)
    monkeypatch.setattr(migrate, "gmail_manifest_path", lambda: tmp_path / "events.manifest.json")
    monkeypatch.setattr(migrate, "preview", lambda: {})
    monkeypatch.setattr(migrate, "materialize_google_takeout_inventory", lambda: {})

    def products(*, output_dir):
        output_dir.mkdir(parents=True)
        (output_dir / "my_activity.ndjson").write_text("staged\n")
        manifest = _products(5, "2019-01-01", "2026-01-01")
        (output_dir / "manifest.json").write_text(json.dumps(manifest))
        return manifest

    def gmail_events(*, output):
        _gmail(output, ["a"])
        return {"row_count": 1}

    monkeypatch.setattr(migrate, "materialize_google_takeout_products", products)
    monkeypatch.setattr(migrate, "materialize_gmail_events", gmail_events)

    with pytest.raises(MaterializationError):
        migrate.apply(receipt_root=tmp_path / "repairs")

    assert (products_dir / "my_activity.ndjson").read_text() == "published\n"
    assert [json.loads(line)["message_id"] for line in gmail.read_text().splitlines()] == ["a", "b"]
    receipt = json.loads(next((tmp_path / "repairs").glob("*/receipt.json")).read_text())
    assert receipt["published"] is False
    assert not list(tmp_path.glob(".takeout-migration-*"))
