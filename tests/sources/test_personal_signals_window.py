from __future__ import annotations

import json
from datetime import date
from types import SimpleNamespace

from lynchpin.sources import personal_signals


def test_spotify_daily_window_ends_at_the_last_logical_day(monkeypatch, tmp_path):
    manifest = tmp_path / "streaming_history.manifest.json"
    manifest.write_text(json.dumps({"last_logical_date": "2025-12-17"}))
    exported = SimpleNamespace(
        status="ready", first_date=date(2013, 2, 12), last_date=date(2025, 12, 18),
        materialized_paths=(tmp_path / "streaming_history.ndjson", manifest),
    )
    monkeypatch.setattr("lynchpin.materialization.audit_dataset", lambda name: exported)

    window = personal_signals.spotify_daily_window(start=date(2011, 1, 30), end=date(2026, 11, 27))

    assert window == (date(2013, 2, 12), date(2025, 12, 18))
