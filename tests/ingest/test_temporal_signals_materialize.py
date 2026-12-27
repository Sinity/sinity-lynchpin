from __future__ import annotations

import json
from datetime import date, timedelta
from types import SimpleNamespace

from lynchpin.ingest.temporal_signals_materialize import (
    TEMPORAL_SIGNALS_SCHEMA_VERSION,
    materialize_temporal_signals,
)
from lynchpin.sources.temporal_signals import iter_temporal_signals


def test_temporal_query_reuses_one_observation_and_refreshes_next_query(monkeypatch) -> None:
    from lynchpin.sources import temporal_signals, terminal, health

    counts = {"terminal": 0, "health": 0}
    generation = {"value": 1}

    def fake(source):
        def load(*, start, end, **kwargs):
            counts[source] += 1
            return [SimpleNamespace(date=start, error_rate=float(generation["value"]),
                                    command_count=generation["value"],
                                    hrv_rmssd_avg=float(generation["value"]),
                                    heart_rate_resting=float(generation["value"]))]
        return load

    monkeypatch.setattr(terminal, "daily_terminal_activity", fake("terminal"))
    monkeypatch.setattr(health, "daily_health_summary", fake("health"))
    day = date(2026, 5, 1)
    observed = []

    def inspect(start, end):
        first = (temporal_signals._load_error_rate(start, end),
                 temporal_signals._load_hrv(start, end))
        second = (temporal_signals._load_command_count(start, end),
                  temporal_signals._load_resting_hr(start, end))
        observed.append((first, second))
        return {}

    specs = (temporal_signals.SignalSpec("inspect", "observe", inspect),)
    temporal_signals.detect_temporal_signals(start=day, end=day, specs=specs)
    assert counts == {"terminal": 1, "health": 1}
    generation["value"] = 2
    temporal_signals.detect_temporal_signals(start=day, end=day, specs=specs)
    assert counts == {"terminal": 2, "health": 2}
    assert observed[0][0][0] != observed[1][0][0]


def test_materialize_temporal_signals_merges_window_and_tracks_covered_dates(monkeypatch, tmp_path) -> None:
    from lynchpin.ingest._manifest import atomic_write_indexed_ndjson

    output = tmp_path / "signals.ndjson"
    indexed_rows = [{
        "kind": "temporal_anomaly",
        "signal": "old",
        "event_date": "2026-05-01",
        "summary": "old",
        "payload": {"value": 1},
    }]
    offsets = atomic_write_indexed_ndjson(
        output,
        indexed_rows,
        date_getter=lambda row: date.fromisoformat(row["event_date"]),
    )
    output.with_suffix(".manifest.json").write_text(
        json.dumps({
            "row_order": "logical_date",
            "row_offsets": offsets,
            "row_counts": {"2026-05-01": 1},
            "last_date": "2026-05-01",
            "covered_dates": ["2026-05-01"],
        }),
        encoding="utf-8",
    )
    detector_calls = []
    ensure_calls = []

    def fake_detect_temporal_signals(*, start, end, ensure_inputs=True, failed=None):
        detector_calls.append((start, end, ensure_inputs))
        return (
            SimpleNamespace(
                kind="temporal_trend",
                signal="deep_work_min",
                event_date=date(2026, 5, 2),
                summary="rising",
                payload={"direction": "rising"},
            ),
        )

    monkeypatch.setattr(
        "lynchpin.ingest.temporal_signals_materialize.detect_temporal_signals",
        fake_detect_temporal_signals,
    )
    monkeypatch.setattr(
        "lynchpin.ingest.temporal_signals_materialize._temporal_input_files",
        lambda start, end: (),
    )
    monkeypatch.setattr(
        "lynchpin.materialization.ensure_materialized",
        lambda name, *, window: ensure_calls.append((name, window)),
    )
    monkeypatch.setattr("lynchpin.materialization.audit_materialization", lambda: ())

    manifest = materialize_temporal_signals(
        output=output,
        start=date(2026, 5, 2),
        end=date(2026, 5, 4),
    )
    rows = list(iter_temporal_signals(output))

    assert [(row.kind, row.signal, row.event_date) for row in rows] == [
        ("temporal_anomaly", "old", date(2026, 5, 1)),
        ("temporal_trend", "deep_work_min", date(2026, 5, 2)),
    ]
    assert manifest["covered_dates"] == ["2026-05-01", "2026-05-02", "2026-05-03"]
    assert manifest["schema_version"] == TEMPORAL_SIGNALS_SCHEMA_VERSION
    assert manifest["window_semantics"] == "[start, end) — start inclusive, end exclusive"
    assert detector_calls == [(date(2026, 5, 2), date(2026, 5, 3), False)]
    assert ensure_calls == [
        (name, (date(2026, 5, 2) - timedelta(days=28), date(2026, 5, 4)))
        for name in (
            "activitywatch_derived",
            "atuin",
            "webhistory",
            "browser_bookmarks",
            "communications",
            "arbtt",
            "google_takeout",
            "sleep",
            "health",
        )
    ]


def test_temporal_signals_empty_tail_preserves_indexed_history(monkeypatch, tmp_path) -> None:
    output = tmp_path / "signals.ndjson"
    event = SimpleNamespace(
        kind="temporal_trend",
        signal="deep_work_min",
        event_date=date(2026, 5, 1),
        summary="stable",
        payload={"value": 1},
    )
    monkeypatch.setattr(
        "lynchpin.ingest.temporal_signals_materialize._ensure_temporal_inputs",
        lambda *_args: None,
    )
    monkeypatch.setattr(
        "lynchpin.ingest.temporal_signals_materialize.detect_temporal_signals",
        lambda **_kwargs: (event,),
    )
    materialize_temporal_signals(start=date(2026, 5, 1), end=date(2026, 5, 2), output=output)
    monkeypatch.setattr(
        "lynchpin.ingest.temporal_signals_materialize.detect_temporal_signals",
        lambda **_kwargs: (),
    )

    manifest = materialize_temporal_signals(start=date(2026, 5, 2), end=date(2026, 5, 4), output=output)

    assert len(output.read_text(encoding="utf-8").splitlines()) == 1
    assert manifest["row_count"] == 1
    assert manifest["row_counts"] == {"2026-05-01": 1}


def test_temporal_signals_indexes_legacy_sorted_history_once(monkeypatch, tmp_path) -> None:
    output = tmp_path / "signals.ndjson"
    old_rows = [
        {
            "kind": "temporal_trend",
            "signal": "old",
            "event_date": day,
            "summary": "old",
            "payload": {},
        }
        for day in ("2026-05-01", "2026-05-02")
    ]
    output.write_text("".join(json.dumps(row) + "\n" for row in old_rows), encoding="utf-8")
    output.with_suffix(".manifest.json").write_text(
        json.dumps({
            "last_date": "2026-05-03",
            "covered_dates": ["2026-05-01", "2026-05-02", "2026-05-03"],
            "row_count": 2,
        }),
        encoding="utf-8",
    )
    new_event = SimpleNamespace(
        kind="temporal_trend",
        signal="new",
        event_date=date(2026, 5, 4),
        summary="new",
        payload={},
    )
    monkeypatch.setattr(
        "lynchpin.ingest.temporal_signals_materialize._ensure_temporal_inputs",
        lambda *_args: None,
    )
    monkeypatch.setattr(
        "lynchpin.ingest.temporal_signals_materialize.detect_temporal_signals",
        lambda **_kwargs: (new_event,),
    )
    monkeypatch.setattr(
        "lynchpin.ingest.temporal_signals_materialize._temporal_input_files",
        lambda *_args: (),
    )

    manifest = materialize_temporal_signals(
        start=date(2026, 5, 4), end=date(2026, 5, 5), output=output
    )

    assert [row.signal for row in iter_temporal_signals(output)] == ["old", "old", "new"]
    assert manifest["row_counts"] == {
        "2026-05-01": 1,
        "2026-05-02": 1,
        "2026-05-04": 1,
    }
    assert set(manifest["row_offsets"]) == set(manifest["row_counts"])


def test_temporal_inputs_refresh_only_activitywatch_tail(monkeypatch) -> None:
    from lynchpin.ingest.temporal_signals_materialize import _ensure_temporal_inputs

    calls = []
    monkeypatch.setattr(
        "lynchpin.materialization.audit_materialization",
        lambda: (
            SimpleNamespace(
                name="activitywatch_derived",
                status="ready",
                tail_stale=True,
                first_date=date(2024, 2, 15),
                last_date=date(2026, 5, 3),
            ),
        ),
    )
    monkeypatch.setattr(
        "lynchpin.materialization.ensure_materialized",
        lambda name, *, window: calls.append((name, window)),
    )

    _ensure_temporal_inputs(date(2026, 5, 1), date(2026, 5, 5))

    assert calls[0] == ("activitywatch_derived", (date(2026, 5, 3), date(2026, 5, 6)))
    assert all(window == (date(2026, 5, 1), date(2026, 5, 6)) for _, window in calls[1:])


def test_temporal_inputs_do_not_rebuild_before_known_product_coverage(monkeypatch) -> None:
    from lynchpin.ingest.temporal_signals_materialize import _ensure_temporal_inputs

    calls = []
    rows = (
        SimpleNamespace(
            name="activitywatch_derived",
            status="ready",
            tail_stale=False,
            first_date=date(2024, 2, 15),
            last_date=date(2026, 8, 20),
        ),
        SimpleNamespace(
            name="health",
            status="ready",
            tail_stale=False,
            first_date=date(2022, 12, 11),
            last_date=date(2026, 7, 31),
        ),
    )
    monkeypatch.setattr("lynchpin.materialization.audit_materialization", lambda: rows)
    monkeypatch.setattr(
        "lynchpin.materialization.ensure_materialized",
        lambda name, *, window: calls.append((name, window)),
    )

    _ensure_temporal_inputs(date(2011, 11, 1), date(2026, 8, 20))

    assert ("activitywatch_derived", (date(2024, 2, 15), date(2026, 8, 21))) in calls
    assert ("health", (date(2022, 12, 11), date(2026, 8, 1))) in calls


def test_iter_temporal_signals_converges_default_materialization(monkeypatch, tmp_path) -> None:
    from lynchpin.sources import temporal_signals

    product = tmp_path / "signals.ndjson"
    product.write_text(
        json.dumps(
            {
                "kind": "changepoint",
                "signal": "focus",
                "event_date": "2026-05-24",
                "summary": "focus changed",
                "payload": {},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    calls = []

    def fake_ensure_materialized(name, *, window=None):
        calls.append((name, window))

    monkeypatch.setattr(temporal_signals, "temporal_signals_path", lambda root=None: product)
    monkeypatch.setattr("lynchpin.materialization.ensure_materialized", fake_ensure_materialized)

    rows = list(temporal_signals.iter_temporal_signals(start=date(2026, 5, 24), end=date(2026, 5, 25)))

    assert [row.summary for row in rows] == ["focus changed"]
    assert calls == [("temporal_signals", (date(2026, 5, 24), date(2026, 5, 25)))]

    calls.clear()
    assert [row.summary for row in temporal_signals.iter_temporal_signals(product)] == ["focus changed"]
    assert calls == []


def test_explicit_temporal_plan_uses_retained_inputs(monkeypatch, tmp_path):
    from lynchpin.ingest import temporal_signals_materialize as materializer

    def unexpected_refresh(*args):
        raise AssertionError("explicit plan must own upstream refreshes")

    monkeypatch.setattr(materializer, "_ensure_temporal_inputs", unexpected_refresh)
    monkeypatch.setattr(materializer, "detect_temporal_signals", lambda **kwargs: [])
    monkeypatch.setattr(materializer, "_temporal_input_files", lambda *args: ())
    result = materializer.materialize_temporal_signals(
        start=date(2026, 1, 1), end=date(2026, 1, 2),
        output=tmp_path / "temporal.ndjson", ensure_inputs=False,
    )
    assert result["row_count"] == 0


def test_temporal_activitywatch_inputs_track_selected_graph_not_live_database(monkeypatch, tmp_path):
    from lynchpin import materialization
    from lynchpin.core.cache import input_versions, manifest_versions_current
    from lynchpin.ingest.temporal_signals_materialize import _temporal_input_files

    database = tmp_path / "live.db"
    event_index = tmp_path / "events.ndjson"
    partition = tmp_path / "derived.ndjson"
    manifest = tmp_path / "manifest.json"
    for path in (database, event_index, partition, manifest):
        path.write_text("original")
    unrelated = tmp_path / "keylog_analysis.json"
    unrelated.write_text("unconsumed")
    directory = tmp_path / "logs"
    directory.mkdir()
    rows = [SimpleNamespace(name=name, materialized_paths=paths, raw_roots=())
            for name, paths in (
                ("activitywatch", (database,)),
                ("activitywatch_event_index", (event_index,)),
                ("activitywatch_derived", (partition, manifest)),
                ("keylog", (directory, unrelated)),
            )]
    monkeypatch.setattr(materialization, "audit_materialization", lambda: rows)
    monkeypatch.setattr(materialization, "materialized_dataset_overlaps",
                        lambda row, **kwargs: row.name != "activitywatch_derived")
    paths = _temporal_input_files(date(2026, 5, 1), date(2026, 5, 2))
    assert set(paths) == {partition, manifest}
    recorded = {"input_versions": input_versions(paths)}
    database.write_text("new live capture")
    database.with_name("live.db-wal").write_text("new frames")
    event_index.write_text("new indexed capture")
    unrelated.write_text("new unconsumed analysis")
    assert manifest_versions_current(recorded, paths)
    partition.write_text("changed selected product")
    assert not manifest_versions_current(recorded, paths)
    recorded = {"input_versions": input_versions(paths)}
    manifest.write_text("new selected generation")
    assert not manifest_versions_current(recorded, paths)


def test_unreadable_signal_keeps_its_events_in_a_replaced_tail(monkeypatch, tmp_path) -> None:
    from lynchpin.ingest import temporal_signals_materialize as materializer
    from lynchpin.sources import temporal_signals

    offline = False

    def broken(_start, _end):
        if offline:
            raise RuntimeError("source offline")
        return {date(2026, 5, 2): 1.0}

    specs = tuple(
        temporal_signals.SignalSpec(name, name, loader)
        for name, loader in (("broken", broken), ("working", lambda _start, _end: {date(2026, 5, 2): 1.0}))
    )
    monkeypatch.setattr(temporal_signals, "default_signal_specs", lambda **_kwargs: specs)
    summary = "first"
    monkeypatch.setattr(temporal_signals, "_detect_for_signal", lambda spec, *_args, **_kwargs: [
        temporal_signals.TemporalEvent("temporal_anomaly", spec.name, date(2026, 5, 2), summary, {})])
    monkeypatch.setattr(materializer, "_temporal_input_files", lambda *_args: ())
    output = tmp_path / "signals.ndjson"

    def refresh():
        manifest = materialize_temporal_signals(
            start=date(2026, 5, 1), end=date(2026, 5, 4), output=output, ensure_inputs=False)
        return manifest, {row.signal: row.summary for row in iter_temporal_signals(output, ensure=False)}

    manifest, rows = refresh()
    assert manifest["unavailable_signals"] == {}
    assert rows == {"broken": "first", "working": "first"}
    offline, summary = True, "second"
    for _repeat in range(2):
        manifest, rows = refresh()
        assert manifest["unavailable_signals"] == {"broken": "RuntimeError: source offline"}
        assert manifest["row_count"] == 2
        assert rows == {"broken": "first", "working": "second"}
