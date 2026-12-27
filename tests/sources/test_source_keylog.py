"""Tests for sources/keylog.py."""

import json
import weakref
from collections import deque
from datetime import date, datetime, timezone
from types import SimpleNamespace

from lynchpin.sources import keylog


def test_daily_activity_does_not_retain_each_event_timestamp(monkeypatch):
    class TrackedDatetime(datetime):
        pass

    recent = deque(maxlen=8)
    peak_retained = 0

    def stream(*, start, end, ensure):
        nonlocal peak_retained
        for i in range(100):
            ts = TrackedDatetime.fromtimestamp(start.timestamp() + i, tz=start.tzinfo)
            recent.append(weakref.ref(ts))
            peak_retained = max(peak_retained, sum(ref() is not None for ref in recent))
            yield keylog.KeylogEvent(
                ts=ts, event="press", session="fixture", window=None,
                keycode="KEY_A", changed=True,
            )

    monkeypatch.setattr(keylog, "events", stream)
    rows = keylog.daily_activity(start=date(2026, 4, 22), end=date(2026, 4, 23))
    assert peak_retained <= 4
    assert rows[0].event_count == rows[0].keypress_count == rows[0].changed_keypress_count == 100
    assert rows[0].session_count == 1
    assert (keylog._instant(rows[0].last_ts) - keylog._instant(rows[0].first_ts)).total_seconds() == 99
    assert len(rows) == 1


def test_daily_activity_preserves_first_equal_instant_endpoint(monkeypatch):
    start, _ = keylog.date_to_dt_range(date(2026, 4, 22), date(2026, 4, 22))
    values = [40, 0, 40, 20]
    records = [keylog.KeylogEvent(
        ts=datetime.fromtimestamp(start.timestamp() + value, tz=start.tzinfo),
        event="press", session=None, window=None, keycode=None, changed=False,
    ) for value in values]
    monkeypatch.setattr(keylog, "events", lambda **_kw: iter(records))
    row = keylog.daily_activity(start=date(2026, 4, 22), end=date(2026, 4, 22))[0]
    assert row.first_ts is records[1].ts and row.last_ts is records[0].ts


def test_keylog_log_files_materializes_requested_window(tmp_path, monkeypatch):
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "2026-03-15.jsonl").write_text("{}\n", encoding="utf-8")
    cfg = SimpleNamespace(keylog_root=tmp_path)
    calls = []

    def fake_ensure(name, *, cfg, window=None):
        calls.append((name, cfg, window))

    monkeypatch.setattr(keylog, "get_config", lambda: cfg)
    monkeypatch.setattr("lynchpin.materialization.ensure_materialized", fake_ensure)

    files = keylog.log_files(start=date(2026, 3, 15), end=date(2026, 3, 15))

    assert files == [logs / "2026-03-15.jsonl"]
    assert calls == [("keylog", cfg, (date(2026, 3, 15), date(2026, 3, 16)))]


def test_keylog_log_file_index_sees_new_daily_file(tmp_path, monkeypatch):
    logs = tmp_path / "logs"
    logs.mkdir()
    first = logs / "2026-03-15.jsonl"
    second = logs / "2026-03-16.jsonl"
    first.write_text("{}\n", encoding="utf-8")
    cfg = SimpleNamespace(keylog_root=tmp_path)

    monkeypatch.setattr(keylog, "get_config", lambda: cfg)
    monkeypatch.setattr("lynchpin.materialization.ensure_materialized", lambda *_args, **_kwargs: None)

    assert keylog.log_files(start=date(2026, 3, 15), end=date(2026, 3, 16)) == [first]

    second.write_text("{}\n", encoding="utf-8")

    assert keylog.log_files(start=date(2026, 3, 15), end=date(2026, 3, 16)) == [first, second]


def test_keylog_counts_press_metadata_separately_from_snapshot_text(tmp_path, monkeypatch):
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "2026-03-15.jsonl").write_text(
        "\n".join([
            json.dumps({
                "ts": "2026-03-15T10:00:00.000Z",
                "event": "press",
                "session": "s1",
                "window": "unknown",
                "keycode": "KEY_A",
                "changed": True,
            }),
            json.dumps({
                "ts": "2026-03-15T10:00:01.000Z",
                "event": "snapshot",
                "session": "s1",
                "window": "unknown",
                "buffer": "hello text content",
            }),
        ]) + "\n"
    )
    monkeypatch.setattr(keylog, "get_config", lambda: SimpleNamespace(keylog_root=tmp_path))

    start = datetime(2026, 3, 15, 9, 59, tzinfo=timezone.utc)
    end = datetime(2026, 3, 15, 10, 1, tzinfo=timezone.utc)

    events = list(keylog.events(start=start, end=end))
    assert len(events) == 2
    assert keylog.keypress_count(start=start, end=end) == 1
    assert not hasattr(events[1], "text")

    snapshots = list(keylog.text_snapshots(start=start, end=end))
    assert len(snapshots) == 1
    assert snapshots[0].text == "hello text content"


def test_keylog_low_level_readers_can_skip_nested_materialization(tmp_path, monkeypatch):
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "2026-03-15.jsonl").write_text(
        "\n".join([
            json.dumps({
                "ts": "2026-03-15T10:00:00Z",
                "event": "press",
            }),
            json.dumps({
                "ts": "2026-03-15T10:00:01Z",
                "event": "snapshot",
                "buffer": "hello",
            }),
        ]) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(keylog, "get_config", lambda: SimpleNamespace(keylog_root=tmp_path))
    monkeypatch.setattr(
        "lynchpin.materialization.ensure_materialized",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("caller already converged keylog materialization")
        ),
    )

    start = datetime(2026, 3, 15, 9, 59, tzinfo=timezone.utc)
    end = datetime(2026, 3, 15, 10, 2, tzinfo=timezone.utc)

    assert keylog.keypress_count(start=start, end=end, ensure=False) == 1
    assert [row.text for row in keylog.text_snapshots(start=start, end=end, ensure=False)] == ["hello"]
    assert keylog.has_coverage(start=start, end=end, ensure=False)


def test_keylog_events_parse_modifier_state_metadata(tmp_path, monkeypatch):
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "2026-03-15.jsonl").write_text(
        "\n".join([
            json.dumps({
                "ts": "2026-03-15T10:00:00.000Z",
                "event": "press",
                "keycode": "KEY_RETURN",
                "modifiers": ["KEY_LEFTMETA", "control", "ignored"],
            }),
            json.dumps({
                "ts": "2026-03-15T10:00:01.000Z",
                "event": "press",
                "keycode": "KEY_H",
                "modifier_state": {"SUPER": True, "SHIFT": False, "ALT": True},
            }),
        ]) + "\n"
    )
    monkeypatch.setattr(keylog, "get_config", lambda: SimpleNamespace(keylog_root=tmp_path))

    rows = list(
        keylog.events(
            start=datetime(2026, 3, 15, 9, 59, tzinfo=timezone.utc),
            end=datetime(2026, 3, 15, 10, 2, tzinfo=timezone.utc),
            kinds={"press"},
        )
    )

    assert rows[0].modifiers == ("CTRL", "SUPER")
    assert rows[1].modifiers == ("ALT", "SUPER")


def test_keylog_daily_activity_summarizes_sessions(tmp_path, monkeypatch):
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "2026-03-15.jsonl").write_text(
        "\n".join([
            json.dumps({"ts": "2026-03-15T10:00:00Z", "event": "press", "session": "a", "changed": True}),
            json.dumps({"ts": "2026-03-15T10:01:00Z", "event": "press", "session": "b", "changed": False}),
        ]) + "\n"
    )
    monkeypatch.setattr(keylog, "get_config", lambda: SimpleNamespace(keylog_root=tmp_path))

    day = keylog.daily_activity(start=datetime(2026, 3, 15).date(), end=datetime(2026, 3, 15).date())[0]
    assert day.keypress_count == 2
    assert day.changed_keypress_count == 1
    assert day.session_count == 2


def test_keylog_daily_activity_scans_multi_day_window_once(monkeypatch):
    calls = []

    def fake_events(*, start, end, kinds=None, ensure=True):
        calls.append((start, end, kinds))
        yield keylog.KeylogEvent(
            ts=datetime(2026, 3, 15, 10, tzinfo=timezone.utc),
            event="press",
            session="a",
            window=None,
            keycode="KEY_A",
            changed=True,
        )
        yield keylog.KeylogEvent(
            ts=datetime(2026, 3, 17, 10, tzinfo=timezone.utc),
            event="snapshot",
            session="b",
            window=None,
            keycode=None,
            changed=None,
        )

    monkeypatch.setattr(keylog, "events", fake_events)

    rows = keylog.daily_activity(
        start=datetime(2026, 3, 15).date(),
        end=datetime(2026, 3, 17).date(),
    )

    assert len(calls) == 1
    assert [row.date.isoformat() for row in rows] == [
        "2026-03-15",
        "2026-03-17",
    ]
    assert rows[0].keypress_count == 1
    assert rows[1].event_count == 1


def test_keypress_timestamps_reuse_unchanged_files_and_refresh_appends(tmp_path, monkeypatch):
    logs = tmp_path / 'logs'
    logs.mkdir()
    path = logs / '2026-03-15.jsonl'
    path.write_text(json.dumps({'ts': '2026-03-15T10:00:00Z', 'event': 'press'}) + '\n')
    monkeypatch.setattr(keylog, 'get_config', lambda: SimpleNamespace(keylog_root=tmp_path))
    reads = []
    reader = keylog.read_jsonl_with

    def read(path, *args, **kwargs):
        reads.append(path)
        yield from reader(path, *args, **kwargs)

    monkeypatch.setattr(keylog, 'read_jsonl_with', read)
    start = datetime(2026, 3, 15, 9, tzinfo=timezone.utc)
    end = datetime(2026, 3, 15, 11, tzinfo=timezone.utc)
    assert len(keylog.keypress_timestamps(start=start, end=end, ensure=False)) == 1
    assert keylog.keypress_count(start=start, end=end, ensure=False) == 1
    assert reads == [path]
    with path.open('a') as handle:
        handle.write(json.dumps({'ts': '2026-03-15T10:01:00Z', 'event': 'press'}) + '\n')
    assert len(keylog.keypress_timestamps(start=start, end=end, ensure=False)) == 2
    assert reads == [path, path]


def test_keylog_readers_filter_repeated_hour_by_instant(tmp_path, monkeypatch):
    from zoneinfo import ZoneInfo
    from lynchpin.core import parse

    zone = ZoneInfo('Europe/Warsaw')
    monkeypatch.setattr(parse, 'local_tz', lambda: zone)
    logs = tmp_path / 'logs'
    logs.mkdir()
    records = [
        {'ts': f'2025-10-26T0{hour}:15:00+00:00', 'event': kind, 'buffer': 'neutral' if kind == 'snapshot' else None}
        for hour in [0, 1] for kind in ['press', 'snapshot']
    ]
    (logs / '2025-10-26.jsonl').write_text('\n'.join(json.dumps(r) for r in records) + '\n')
    monkeypatch.setattr(keylog, 'get_config', lambda: SimpleNamespace(keylog_root=tmp_path))
    start = datetime(2025, 10, 26, 2, 0, tzinfo=zone, fold=1)
    end = datetime(2025, 10, 26, 2, 30, tzinfo=zone, fold=1)
    assert len(list(keylog.events(start=start, end=end, kinds={'press'}, ensure=False))) == 1
    assert len(keylog.keypress_timestamps(start=start, end=end, ensure=False)) == 1
    assert len(list(keylog.text_snapshots(start=start, end=end, ensure=False))) == 1


def test_uncaptured_days_are_absent_and_captured_quiet_days_are_zero(tmp_path, monkeypatch):
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "2026-03-15.jsonl").write_text(
        json.dumps({"ts": "2026-03-15T10:00:00Z", "event": "press", "changed": False}) + "\n")
    (logs / "2026-03-17.jsonl").write_text("")
    monkeypatch.setattr(keylog, "get_config", lambda: SimpleNamespace(keylog_root=tmp_path))

    first = datetime(2026, 3, 15).date()
    rows = keylog.daily_activity(start=first, end=datetime(2026, 3, 18).date())
    assert [(row.date.day, row.event_count) for row in rows] == [(15, 1), (17, 0)]

    stored = [
        (source, first.replace(day=day), value)
        for day in (15, 16, 17)
        for source, value in (("health", 0.0), ("keylog", 0.0), ("keylog", 5.0 if day == 15 else 0.0))
    ]
    kept = list(keylog.drop_unrecorded_days(stored, key=lambda row: row))
    assert [(row[0], row[1].day) for row in kept] == [
        ("health", 15), ("keylog", 15), ("keylog", 15), ("health", 16),
        ("health", 17), ("keylog", 17), ("keylog", 17),
    ]
