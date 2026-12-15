from __future__ import annotations

import csv
import inspect
import json
import re
import sqlite3
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from lynchpin.core.errors import MaterializationError

from lynchpin.ingest.bookmarks_materialize import (
    BOOKMARK_EVENTS_SCHEMA_VERSION,
    _discover_bookmark_files,
    materialize_bookmarks,
)
from lynchpin.ingest.communications_materialize import (
    COMMUNICATION_EVENTS_SCHEMA_VERSION,
    materialize_communication_events,
)
from lynchpin.ingest.personal_signals_materialize import (
    PERSONAL_DAILY_SIGNALS_SCHEMA_VERSION,
    SPOTIFY_DAILY_SCHEMA_VERSION,
    materialize_personal_daily_signals,
    materialize_spotify_daily,
)
from lynchpin.sources.bookmarks import iter_bookmarks
from lynchpin.sources.communications import iter_communication_events
from lynchpin.sources.personal_signals import iter_spotify_daily_signals


def test_materialize_bookmarks_reads_chromium_and_firefox(monkeypatch, tmp_path):
    root = tmp_path / "bookmarks"
    chrome = root / "historical" / "machine"
    chrome.mkdir(parents=True)
    (chrome / "chrome_bookmarks.json").write_text(
        json.dumps(
            {
                "roots": {
                    "bookmark_bar": {
                        "type": "folder",
                        "children": [
                            {
                                "type": "url",
                                "name": "Example",
                                "url": "https://example.com/",
                                "date_added": "13228166792370662",
                            }
                        ],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    firefox = root / "historical" / "ff"
    firefox.mkdir(parents=True)
    db = firefox / "places.sqlite"
    con = sqlite3.connect(db)
    con.executescript(
        """
        create table moz_places(id integer primary key, url text, title text);
        create table moz_bookmarks(id integer primary key, guid text, fk integer, type integer, parent integer, title text, dateAdded integer);
        insert into moz_places values(1, 'https://mozilla.org/', 'Mozilla');
        insert into moz_bookmarks values(10, 'menu________', null, 2, 0, 'menu', 0);
        insert into moz_bookmarks values(11, 'mozillaGuid1', 1, 1, 10, 'Mozilla', 1624545525000000);
        """
    )
    con.close()
    cfg = type("Cfg", (), {"browser_bookmarks_root": root, "libraries_root": tmp_path / "libraries"})()
    monkeypatch.setattr("lynchpin.ingest.bookmarks_materialize.get_config", lambda: cfg)
    monkeypatch.setattr("lynchpin.sources.bookmarks.get_config", lambda: cfg)
    monkeypatch.setattr("lynchpin.ingest.bookmarks_materialize.discover_profile_history_dbs", lambda: [])

    manifest = materialize_bookmarks(root=root)
    rows = list(iter_bookmarks(root / "processed/bookmarks.ndjson"))

    assert manifest["row_count"] == 2
    assert manifest["schema_version"] == BOOKMARK_EVENTS_SCHEMA_VERSION
    assert manifest["input_file_count"] == 2
    assert manifest["input_latest_mtime"] is not None
    assert {row.browser for row in rows} == {"chrome", "firefox"}
    assert {row.domain for row in rows} == {"example.com", "mozilla.org"}


def test_bookmark_native_identity_and_occurrences_survive_replay(monkeypatch, tmp_path):
    from lynchpin.mcp.tools import personal

    root = tmp_path / "exports"
    exported = root / "profile-a" / "Bookmarks"
    exported.parent.mkdir(parents=True)
    urls = [
        "http://example.test:8080/a?keep=1#one",
        "https://example.test:8080/a?keep=1#one",
        "https://example.test:8081/a?keep=1#one",
        "https://example.test:8080/a?keep=1#two",
        "https://example.test:8080/a?keep=2#one",
        "https://[::1/a",
    ]
    children = [
        {"type": "folder", "name": folder, "children": [
            {"type": "url", "id": str(index), "name": "same", "url": url, "date_added": "13228166792370662"}
        ]}
        for index, (folder, url) in enumerate(
            [("first", urls[0]), ("second", urls[0])] + [("first", url) for url in urls[1:]], 1
        )
    ]
    exported.write_text(json.dumps({"roots": {"bookmark_bar": {"type": "folder", "children": children}}}))
    archived = root / "profile-b" / "Bookmarks"
    archived.parent.mkdir()
    archived.write_text(exported.read_text())
    monkeypatch.setattr("lynchpin.ingest.bookmarks_materialize.discover_profile_history_dbs", lambda: [])
    monkeypatch.setattr(personal, "_ensure_source_materialized_for_read", lambda _name: {"status": "ready"})
    monkeypatch.setattr("lynchpin.sources.bookmarks.bookmarks_path", lambda root=None: root_path)
    root_path = root / "processed/bookmarks.ndjson"

    first = materialize_bookmarks(root=root)
    ids = [row.bookmark_id for row in iter_bookmarks(root_path)]
    second = materialize_bookmarks(root=root)
    page = personal.bookmarks_search(source="browser", limit=100)
    rows = page["rows"]

    assert first["row_count"] == second["row_count"] == 14
    assert len(ids) == len(set(ids)) == 14
    assert {row["url"] for row in rows} == set(urls)
    assert len([row for row in rows if row["url"] == urls[0]]) == 4
    assert {row["folder"] for row in rows if row["url"] == urls[0]} == {"bookmark_bar/first", "bookmark_bar/second"}
    assert {row["profile"] for row in rows} == {"profile-a", "profile-b"}
    assert all(row["source_path"] and row["bookmark_id"] for row in rows)


def _chromium_bookmarks(*nodes: dict) -> str:
    return json.dumps({"roots": {"bookmark_bar": {"type": "folder", "name": "Bookmarks bar", "children": list(nodes)}}})


def _firefox_places_db(path, *, guid: str, url: str, added: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.executescript(
        """
        create table moz_places(id integer primary key, url text, title text);
        create table moz_bookmarks(id integer primary key, guid text, fk integer, type integer, parent integer, title text, dateAdded integer);
        insert into moz_bookmarks values(2, 'menu________', null, 2, 0, 'menu', 0);
        """
    )
    con.execute("insert into moz_places values(1, ?, 'Synthetic')", (url,))
    con.execute("insert into moz_bookmarks values(7, ?, 1, 1, 2, 'Synthetic', ?)", (guid, added))
    con.commit()
    con.close()


def _firefox_backup(path, *, guid: str, url: str, added: int) -> None:
    import lz4.block

    payload = {"guid": "root________", "title": "", "children": [
        {"guid": "menu________", "title": "menu", "children": [
            {"guid": guid, "title": "Synthetic", "uri": url, "dateAdded": added},
        ]},
    ]}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"mozLz40\0" + lz4.block.compress(json.dumps(payload).encode()))


def test_repeated_copies_of_one_profile_collapse_to_one_occurrence(monkeypatch, tmp_path):
    # Anti-vacuity: fails (5 rows instead of 2) if the occurrence identity
    # includes the file it was read from, or if a Firefox backup's profile is
    # taken to be its ``bookmarkbackups`` directory.
    root = tmp_path / "exports"
    chrome = root / "profile-a"
    chrome.mkdir(parents=True)
    node = {"type": "url", "id": "5", "guid": "chrome-guid-5", "name": "Same", "url": "https://copy.example/a", "date_added": "13228166792370662"}
    (chrome / "Bookmarks").write_text(_chromium_bookmarks(node))
    (chrome / "Bookmarks.bak").write_text(_chromium_bookmarks(node))
    firefox = root / "ff-profile"
    _firefox_places_db(firefox / "places.sqlite", guid="ff-guid-7", url="https://copy.example/b", added=1624545525000000)
    for name in ("bookmarks-2026-01-01_1_a.jsonlz4", "bookmarks-2026-01-02_1_b.jsonlz4"):
        _firefox_backup(firefox / "bookmarkbackups" / name, guid="ff-guid-7", url="https://copy.example/b", added=1624545525000000)
    monkeypatch.setattr("lynchpin.ingest.bookmarks_materialize.discover_profile_history_dbs", lambda: [])

    manifest = materialize_bookmarks(root=root)
    rows = list(iter_bookmarks(root / "processed/bookmarks.ndjson"))

    assert manifest["input_file_count"] == 5
    assert manifest["row_count"] == 2
    assert sorted((row.browser, row.profile, row.url) for row in rows) == [
        ("chrome", "profile-a", "https://copy.example/a"),
        ("firefox", "ff-profile", "https://copy.example/b"),
    ]


def test_daily_bookmark_activity_counts_an_addition_once_across_occurrences(monkeypatch, tmp_path):
    # Anti-vacuity: fails (bookmark_count 2) if daily activity counts
    # occurrence rows instead of bookmarking acts.
    from lynchpin.sources.bookmarks import daily_bookmark_activity

    root = tmp_path / "exports"
    node = {"type": "url", "id": "3", "name": "Imported", "url": "https://import.example/", "date_added": "13228166792370662"}
    for browser in ("chrome-profile", "edge-profile"):
        (root / browser).mkdir(parents=True)
        (root / browser / "Bookmarks").write_text(_chromium_bookmarks(node))
    target = root / "processed/bookmarks.ndjson"
    monkeypatch.setattr("lynchpin.ingest.bookmarks_materialize.discover_profile_history_dbs", lambda: [])
    monkeypatch.setattr("lynchpin.sources.bookmarks.bookmarks_path", lambda root=None: target)

    assert materialize_bookmarks(root=root)["row_count"] == 2
    [day] = daily_bookmark_activity(start=date(2020, 1, 1), end=date(2030, 1, 1), ensure=False)
    assert (day.bookmark_count, day.domain_count, day.top_domain) == (1, 1, "import.example")


def test_unreadable_archived_export_is_recorded_without_blocking_the_product(monkeypatch, tmp_path):
    # Anti-vacuity: fails with MaterializationError if an unreadable archived
    # export aborts the build, and fails the manifest assertion if it is
    # skipped without being recorded.
    root = tmp_path / "exports"
    good = root / "profile-a" / "Bookmarks"
    good.parent.mkdir(parents=True)
    good.write_text(_chromium_bookmarks({"type": "url", "id": "1", "name": "Kept", "url": "https://kept.example/", "date_added": "13228166792370662"}))
    corrupt_json = root / "profile-b" / "Bookmarks"
    corrupt_json.parent.mkdir()
    corrupt_json.write_text("{")
    rootless = root / "profile-c" / "Bookmarks"
    rootless.parent.mkdir()
    rootless.write_text("[]")
    corrupt_lz4 = root / "ff" / "bookmarkbackups" / "bookmarks-2026-01-01_1_x.jsonlz4"
    corrupt_lz4.parent.mkdir(parents=True)
    corrupt_lz4.write_bytes(b"mozLz40\0not-an-lz4-block")
    monkeypatch.setattr("lynchpin.ingest.bookmarks_materialize.discover_profile_history_dbs", lambda: [])

    manifest = materialize_bookmarks(root=root)

    assert manifest["row_count"] == 1
    assert [row.url for row in iter_bookmarks(root / "processed/bookmarks.ndjson")] == ["https://kept.example/"]
    assert sorted(item["path"] for item in manifest["unreadable_input_files"]) == sorted(
        str(path) for path in (corrupt_json, rootless, corrupt_lz4)
    )
    assert all(item["error"].split(":", 1)[0] in {"JSONDecodeError", "ValueError"} for item in manifest["unreadable_input_files"])


def test_discover_bookmark_files_finds_supported_names_once(tmp_path):
    root = tmp_path / "bookmarks"
    nested = root / "profile"
    nested.mkdir(parents=True)
    expected = {
        nested / "chrome_bookmarks.json",
        nested / "Bookmarks",
        nested / "DefaultBookmarks.bak",
        nested / "places.sqlite",
        nested / "bookmarks.html",
        nested / "bookmarks-2026.jsonlz4",
    }
    for path in expected | {nested / "not-bookmarks.json", nested / "Bookmarks.txt"}:
        path.write_text("fixture", encoding="utf-8")

    from unittest.mock import patch
    with patch("lynchpin.ingest.bookmarks_materialize.discover_profile_history_dbs", return_value=[]):
        assert set(_discover_bookmark_files((root,))) == expected


def test_active_profile_bookmark_is_queryable_and_unreadable_snapshot_refuses(monkeypatch, tmp_path):
    from lynchpin.mcp.tools import personal

    root = tmp_path / "exports"
    root.mkdir()
    profile = tmp_path / "chrome" / "Default"
    profile.mkdir(parents=True)
    history = profile / "History"
    history.touch()
    active = profile / "Bookmarks"
    active.write_text(json.dumps({"roots": {"bookmark_bar": {"type": "folder", "children": [
        {"type": "url", "id": "41", "name": "Native title", "url": "https://active.example/a#fragment", "date_added": "13228166792370662"}
    ]}}}))
    monkeypatch.setattr("lynchpin.ingest.bookmarks_materialize.discover_profile_history_dbs", lambda: [(history, "chrome")])
    target = root / "processed/bookmarks.ndjson"
    monkeypatch.setattr("lynchpin.sources.bookmarks.bookmarks_path", lambda root=None: target)
    monkeypatch.setattr(personal, "_ensure_source_materialized_for_read", lambda _name: {"status": "ready"})
    assert materialize_bookmarks(root=root)["row_count"] == 1
    row = personal.bookmarks_search(source="browser")["rows"][0]
    # The profile is the live-profile label, not the shared "Default"
    # directory name every browser's default profile has.
    assert (row["source"], row["url"], row["title"], row["folder"], row["profile"]) == (
        "active_chromium_bookmarks", "https://active.example/a#fragment", "Native title", "bookmark_bar", "chrome"
    )
    original = target.read_bytes()
    active.write_text("{")
    with pytest.raises(MaterializationError, match="active profile bookmarks unreadable"):
        materialize_bookmarks(root=root)
    assert target.read_bytes() == original



def test_materialize_communications_reads_outlook_csv(monkeypatch, tmp_path):
    exports = tmp_path / "exports"
    outlook = exports / "accounts" / "outlook" / "raw"
    outlook.mkdir(parents=True)
    csv_path = outlook / "sent.CSV"
    with csv_path.open("w", encoding="cp1250", newline="") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=[
                "Temat",
                "Treść",
                "Od: (imię/nazwisko)",
                "Od: (adres)",
                "Do: (imię/nazwisko)",
                "Do: (adres)",
            ],
        )
        writer.writeheader()
        writer.writerow(
            {
                "Temat": "Build",
                "Treść": "Sent: Mon, 06 Sep 2021 10:16:00 +0200\nBody",
                "Od: (imię/nazwisko)": "Me",
                "Od: (adres)": "me@example.com",
                "Do: (imię/nazwisko)": "You",
                "Do: (adres)": "you@example.com",
            }
        )
    cfg = type(
        "Cfg",
        (),
        {
            "data_root": exports,
            "accounts_root": exports / "accounts",
            "libraries_root": tmp_path / "libraries",
            "teams_root": tmp_path / "teams",
            "fbmessenger_gdpr_root": tmp_path / "messenger",
            "fbmessenger_db": tmp_path / "messenger.sqlite",
            "themotte_root": tmp_path / "themotte",
            "themotte_username": "operator",
        },
    )()
    monkeypatch.setattr("lynchpin.ingest.communications_materialize.get_config", lambda: cfg)
    monkeypatch.setattr("lynchpin.sources.communications.get_config", lambda: cfg)

    manifest = materialize_communication_events()
    rows = list(iter_communication_events(exports / "state/lynchpin/communications/communication_events.ndjson"))

    assert manifest["row_count"] == 1
    assert manifest["schema_version"] == COMMUNICATION_EVENTS_SCHEMA_VERSION
    assert manifest["input_file_count"] == 1
    assert manifest["input_latest_mtime"] is not None
    assert rows[0].source == "outlook"
    assert rows[0].direction == "outbound"
    assert rows[0].timestamp is not None


def test_materialize_spotify_daily_product(monkeypatch, tmp_path):
    streams = [
        SimpleNamespace(
            end_time=datetime(2026, 5, 1, 3, 30, tzinfo=timezone.utc),
            artist="A",
            track="One",
            ms_played=60_000,
        ),
        SimpleNamespace(
            end_time=datetime(2026, 5, 1, 3, 45, tzinfo=timezone.utc),
            artist="A",
            track="Two",
            ms_played=120_000,
        ),
    ]
    calls = []

    def iter_streams(*, start=None, end=None):
        calls.append((start, end))
        return iter(streams)

    monkeypatch.setattr("lynchpin.sources.spotify.iter_streams", iter_streams)
    spotify_streams = tmp_path / "streaming_history.ndjson"
    spotify_streams.write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(
        "lynchpin.ingest.personal_signals_materialize.spotify_daily_input_files",
        lambda: (spotify_streams,),
    )

    output = tmp_path / "derived" / "spotify" / "daily.ndjson"
    manifest = materialize_spotify_daily(output=output)
    rows = list(iter_spotify_daily_signals(output))

    assert calls == [(None, None)]
    assert manifest["row_count"] == 1
    assert manifest["schema_version"] == SPOTIFY_DAILY_SCHEMA_VERSION
    assert manifest["input_file_count"] == 1
    assert manifest["input_latest_mtime"] is not None
    assert manifest["covered_dates"] == ["2026-04-30"]
    assert rows[0].date.isoformat() == "2026-04-30"
    assert rows[0].track_count == 2
    assert rows[0].minutes_played == 3.0
    assert rows[0].top_artists == ("A",)


def test_unbounded_spotify_daily_covers_days_without_plays(monkeypatch, tmp_path):
    streams = [
        SimpleNamespace(end_time=datetime(2026, 5, d, 12, tzinfo=timezone.utc), artist="A", track="T", ms_played=60_000)
        for d in (1, 4)
    ]
    monkeypatch.setattr("lynchpin.sources.spotify.iter_streams", lambda **_kw: iter(streams))
    monkeypatch.setattr(
        "lynchpin.ingest.personal_signals_materialize.spotify_daily_input_files", lambda: (),
    )

    manifest = materialize_spotify_daily(output=tmp_path / "daily.ndjson")

    assert manifest["row_count"] == 2
    assert manifest["covered_dates"] == ["2026-05-01", "2026-05-02", "2026-05-03", "2026-05-04"]


def test_materialize_spotify_daily_merges_requested_window(monkeypatch, tmp_path):
    streams = [
        SimpleNamespace(
            end_time=datetime(2026, 5, 2, 10, 0, tzinfo=timezone.utc),
            artist="B",
            track="New",
            ms_played=180_000,
        ),
    ]
    calls = []

    def iter_streams(*, start=None, end=None):
        calls.append((start, end))
        return iter(streams)

    monkeypatch.setattr("lynchpin.sources.spotify.iter_streams", iter_streams)
    spotify_streams = tmp_path / "streaming_history.ndjson"
    spotify_streams.write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(
        "lynchpin.ingest.personal_signals_materialize.spotify_daily_input_files",
        lambda: (spotify_streams,),
    )

    output = tmp_path / "derived" / "spotify" / "daily.ndjson"
    output.parent.mkdir(parents=True)
    output.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "date": "2026-05-01",
                        "track_count": 1,
                        "minutes_played": 1.0,
                        "unique_artists": 1,
                        "unique_tracks": 1,
                        "top_artists": ["A"],
                        "top_tracks": ["Old before"],
                    }
                ),
                json.dumps(
                    {
                        "date": "2026-05-02",
                        "track_count": 9,
                        "minutes_played": 99.0,
                        "unique_artists": 1,
                        "unique_tracks": 1,
                        "top_artists": ["old-window"],
                        "top_tracks": ["Old window"],
                    }
                ),
                json.dumps(
                    {
                        "date": "2026-05-03",
                        "track_count": 1,
                        "minutes_played": 1.0,
                        "unique_artists": 1,
                        "unique_tracks": 1,
                        "top_artists": ["C"],
                        "top_tracks": ["Old after"],
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    output.with_suffix(".manifest.json").write_text(
        json.dumps(
            {
                "covered_dates": ["2026-05-01", "2026-05-02", "2026-05-03"],
                "first_date": "2026-05-01",
                "last_date": "2026-05-03",
                "schema_version": SPOTIFY_DAILY_SCHEMA_VERSION,
            }
        )
        + "\n",
        encoding="utf-8",
    )

    manifest = materialize_spotify_daily(
        output=output,
        start=date(2026, 5, 2),
        end=date(2026, 5, 3),
    )
    rows = list(iter_spotify_daily_signals(output))

    assert calls == [(date(2026, 5, 2), date(2026, 5, 3))]
    assert [row.date for row in rows] == [date(2026, 5, 1), date(2026, 5, 2), date(2026, 5, 3)]
    assert [row.track_count for row in rows] == [1, 1, 1]
    assert rows[1].top_artists == ("B",)
    assert rows[1].minutes_played == 3.0
    assert manifest["covered_dates"] == ["2026-05-01", "2026-05-02", "2026-05-03"]
    assert manifest["window_start"] == "2026-05-02"
    assert manifest["window_end"] == "2026-05-03"


def test_materialize_personal_daily_signals_records_used_product_high_water(monkeypatch, tmp_path):
    upstream = tmp_path / "activity_content_daily.ndjson"
    upstream.write_text("{}\n", encoding="utf-8")
    rows = [("activity_content", datetime(2026, 5, 1, tzinfo=timezone.utc).date(), "focused_minutes", 42.0, {})]

    monkeypatch.setattr(
        "lynchpin.ingest.personal_signals_materialize._personal_daily_signal_rows_with_inputs",
        lambda: (rows, (upstream,)),
    )

    output = tmp_path / "personal_daily_signals.ndjson"
    manifest = materialize_personal_daily_signals(output=output)

    assert manifest["row_count"] == 1
    assert manifest["source_counts"] == {"activity_content": 1}
    assert manifest["schema_version"] == PERSONAL_DAILY_SIGNALS_SCHEMA_VERSION
    assert manifest["input_file_count"] == 1
    assert manifest["input_latest_mtime"] is not None
    assert manifest["covered_dates"] == ["2026-05-01"]


def test_materialize_personal_daily_signals_merges_window_and_tracks_precise_coverage(monkeypatch, tmp_path):
    from lynchpin.ingest._manifest import atomic_write_indexed_ndjson

    output = tmp_path / "personal_daily_signals.ndjson"
    indexed_rows = [{
        "source": "activity_content",
        "date": "2026-05-01",
        "metric": "focused_minutes",
        "value": 10,
        "dimensions": {},
    }]
    offsets = atomic_write_indexed_ndjson(
        output,
        indexed_rows,
        date_getter=lambda row: date.fromisoformat(row["date"]),
    )
    output.with_suffix(".manifest.json").write_text(
        json.dumps(
            {
                "schema_version": PERSONAL_DAILY_SIGNALS_SCHEMA_VERSION,
                "row_order": "logical_date",
                "row_offsets": offsets,
                "row_counts": {"2026-05-01": 1},
                "covered_dates": ["2026-05-01"],
                "first_date": "2026-05-01",
                "last_date": "2026-05-01",
                "input_file_count": 0,
            }
        ),
        encoding="utf-8",
    )
    replacement = [("keylog", date(2026, 5, 2), "keypress_count", 42.0, {})]
    monkeypatch.setattr(
        "lynchpin.ingest.personal_signals_materialize._window_personal_daily_signal_rows_with_inputs",
        lambda start, end: (replacement, ()),
    )

    manifest = materialize_personal_daily_signals(
        output=output,
        start=date(2026, 5, 2),
        end=date(2026, 5, 4),
    )
    rows = [json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()]

    assert [(row["source"], row["date"], row["value"]) for row in rows] == [
        ("activity_content", "2026-05-01", 10.0),
        ("keylog", "2026-05-02", 42.0),
    ]
    assert manifest["covered_dates"] == ["2026-05-01", "2026-05-02", "2026-05-03"]
    assert manifest["window_semantics"] == "start inclusive, end exclusive"


def test_personal_daily_signals_empty_tail_preserves_indexed_history(monkeypatch, tmp_path):
    output = tmp_path / "personal_daily_signals.ndjson"
    initial = [("keylog", date(2026, 5, 1), "keypress_count", 10.0, {})]
    monkeypatch.setattr(
        "lynchpin.ingest.personal_signals_materialize._personal_daily_signal_rows_with_inputs",
        lambda: (initial, ()),
    )
    materialize_personal_daily_signals(output=output)
    monkeypatch.setattr(
        "lynchpin.ingest.personal_signals_materialize._window_personal_daily_signal_rows_with_inputs",
        lambda _start, _end: ([], ()),
    )

    manifest = materialize_personal_daily_signals(
        output=output,
        start=date(2026, 5, 2),
        end=date(2026, 5, 4),
    )

    assert len(output.read_text(encoding="utf-8").splitlines()) == 1
    assert manifest["row_count"] == 1
    assert manifest["row_counts"] == {"2026-05-01": 1}


def test_personal_daily_signals_writer_rejects_missing_declared_carrier(monkeypatch, tmp_path):
    from lynchpin.ingest import personal_signals_materialize as materializer

    output = tmp_path / "personal_daily_signals.ndjson"
    initial = [("keylog", date(2026, 5, 1), "keypress_count", 1.0, {})]
    monkeypatch.setattr(materializer, "_personal_daily_signal_rows_with_inputs", lambda: (initial, ()))
    manifest = materialize_personal_daily_signals(output=output)
    manifest["carrier_file"] = "missing.generation"
    output.with_suffix(".manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setattr(
        materializer,
        "_window_personal_daily_signal_rows_with_inputs",
        lambda _start, _end: ([], ()),
    )

    with pytest.raises(MaterializationError, match="declared carrier generation"):
        materialize_personal_daily_signals(
            output=output,
            start=date(2026, 5, 2),
            end=date(2026, 5, 4),
        )


def test_personal_daily_signals_manifest_failure_keeps_reader_on_previous_generation(monkeypatch, tmp_path):
    from lynchpin.ingest import personal_signals_materialize as materializer
    from lynchpin.sources.personal_signals import iter_personal_daily_signals

    output = tmp_path / "personal_daily_signals.ndjson"
    real_write_manifest = materializer.write_manifest
    initial = [
        ("keylog", date(2026, 5, day), "keypress_count", float(day), {})
        for day in (1, 2, 3)
    ]
    monkeypatch.setattr(materializer, "_personal_daily_signal_rows_with_inputs", lambda: (initial, ()))
    old_manifest = materialize_personal_daily_signals(output=output)
    old_carrier = output.with_name(old_manifest["carrier_file"])
    old_bytes = old_carrier.read_bytes()

    replacement = [
        ("keylog", date(2026, 5, 2), "keypress_count", 200.0, {"detail": "longer replacement row"}),
        ("keylog", date(2026, 5, 3), "keypress_count", 30.0, {}),
    ]
    monkeypatch.setattr(
        materializer,
        "_window_personal_daily_signal_rows_with_inputs",
        lambda _start, _end: (replacement, ()),
    )

    def fail_manifest(*_args, **_kwargs):
        raise OSError("injected manifest publication failure")

    monkeypatch.setattr(materializer, "write_manifest", fail_manifest)
    try:
        materialize_personal_daily_signals(
            output=output,
            start=date(2026, 5, 2),
            end=date(2026, 5, 4),
        )
    except OSError as exc:
        assert "injected manifest publication failure" in str(exc)
    else:
        raise AssertionError("injected manifest failure did not reach the caller")

    selected = list(
        iter_personal_daily_signals(
            output,
            start=date(2026, 5, 3),
            end=date(2026, 5, 4),
            ensure=False,
        )
    )
    assert [(row.date, row.value) for row in selected] == [(date(2026, 5, 3), 3.0)]
    assert old_carrier.read_bytes() == old_bytes

    monkeypatch.setattr(materializer, "write_manifest", real_write_manifest)
    new_manifest = materialize_personal_daily_signals(
        output=output,
        start=date(2026, 5, 2),
        end=date(2026, 5, 4),
    )
    new_carrier = output.with_name(new_manifest["carrier_file"])
    new_bytes = new_carrier.read_bytes()
    offsets = new_manifest["row_offsets"]
    for raw_offset in offsets.values():
        assert raw_offset == 0 or new_bytes[raw_offset - 1 : raw_offset] == b"\n"
    assert [json.loads(line)["date"] for line in new_bytes.splitlines()] == [
        "2026-05-01",
        "2026-05-02",
        "2026-05-03",
    ]
    assert new_bytes[: offsets["2026-05-02"]] == old_bytes[: offsets["2026-05-02"]]


def test_personal_daily_signals_reader_pins_carrier_before_concurrent_publish(monkeypatch, tmp_path):
    from pathlib import Path

    from lynchpin.ingest import personal_signals_materialize as materializer
    from lynchpin.sources.personal_signals import iter_personal_daily_signals

    output = tmp_path / "personal_daily_signals.ndjson"
    initial = [("keylog", date(2026, 5, day), "keypress_count", float(day), {}) for day in (1, 2, 3)]
    monkeypatch.setattr(materializer, "_personal_daily_signal_rows_with_inputs", lambda: (initial, ()))
    old_manifest = materialize_personal_daily_signals(output=output)
    old_carrier = output.with_name(old_manifest["carrier_file"])
    replacement = [
        ("keylog", date(2026, 5, 2), "keypress_count", 200.0, {"detail": "longer replacement row"}),
        ("keylog", date(2026, 5, 3), "keypress_count", 30.0, {}),
    ]
    monkeypatch.setattr(
        materializer,
        "_window_personal_daily_signal_rows_with_inputs",
        lambda _start, _end: (replacement, ()),
    )

    original_open = Path.open
    published = False

    def publish_before_open(path, *args, **kwargs):
        nonlocal published
        if path == old_carrier and not published:
            published = True
            materialize_personal_daily_signals(
                output=output,
                start=date(2026, 5, 2),
                end=date(2026, 5, 4),
            )
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", publish_before_open)
    pinned_rows = list(
        iter_personal_daily_signals(
            output,
            start=date(2026, 5, 3),
            end=date(2026, 5, 4),
            ensure=False,
        )
    )
    assert published
    assert [(row.date, row.value) for row in pinned_rows] == [(date(2026, 5, 3), 3.0)]

    monkeypatch.setattr(Path, "open", original_open)
    current_rows = list(
        iter_personal_daily_signals(
            output,
            start=date(2026, 5, 3),
            end=date(2026, 5, 4),
            ensure=False,
        )
    )
    assert [(row.date, row.value) for row in current_rows] == [(date(2026, 5, 3), 30.0)]


def test_personal_daily_signal_inputs_fall_back_to_raw_roots(tmp_path) -> None:
    from lynchpin.ingest.personal_signals_materialize import _personal_daily_signal_input_files
    from lynchpin.materialization import MaterializedDataset

    keylog_root = tmp_path / "keylog" / "logs"
    keylog_root.mkdir(parents=True)

    inputs = _personal_daily_signal_input_files(
        {
            "keylog": MaterializedDataset(
                name="keylog",
                status="ready",
                authority="fixture",
                query_surface="fixture",
                materialized_paths=(),
                raw_roots=(keylog_root,),
                row_count=1,
                first_date=date(2026, 5, 1),
                last_date=date(2026, 5, 1),
                materialization_hint="fixture",
                reason="fixture",
            )
        },
        {"keylog"},
    )

    assert inputs == (keylog_root,)


def test_personal_daily_signal_inputs_prefer_materialized_paths(tmp_path) -> None:
    from lynchpin.ingest.personal_signals_materialize import _personal_daily_signal_input_files
    from lynchpin.materialization import MaterializedDataset

    raw_root = tmp_path / "keylog" / "logs"
    raw_root.mkdir(parents=True)
    product = tmp_path / "activity_content_daily.ndjson"
    product.write_text("{}\n", encoding="utf-8")

    inputs = _personal_daily_signal_input_files(
        {
            "activity_content": MaterializedDataset(
                name="activity_content",
                status="ready",
                authority="fixture",
                query_surface="fixture",
                materialized_paths=(product,),
                raw_roots=(raw_root,),
                row_count=1,
                first_date=date(2026, 5, 1),
                last_date=date(2026, 5, 1),
                materialization_hint="fixture",
                reason="fixture",
            )
        },
        {"activity_content"},
    )

    assert inputs == (product,)


@pytest.mark.parametrize("bounded", [True, False])
def test_window_personal_daily_signal_inputs_include_overlapping_zero_row_sources(tmp_path, monkeypatch, bounded) -> None:
    from lynchpin.ingest.personal_signals_materialize import (
        _personal_daily_signal_rows_with_inputs,
        _window_personal_daily_signal_rows_with_inputs,
    )
    from lynchpin.materialization import MaterializedDataset

    product = tmp_path / "keylog_daily.ndjson"
    product.write_text("", encoding="utf-8")
    unrelated = tmp_path / "temporal_signals.ndjson"
    unrelated.write_text("", encoding="utf-8")

    monkeypatch.setattr("lynchpin.sources.keylog.daily_activity", lambda *, start, end: [])
    monkeypatch.setattr(
        "lynchpin.materialization.audit_materialization",
        lambda: [
            MaterializedDataset(
                name="keylog",
                status="ready",
                authority="fixture",
                query_surface="fixture",
                materialized_paths=(product,),
                raw_roots=(),
                row_count=0,
                first_date=date(2026, 5, 1),
                last_date=date(2026, 5, 1),
                materialization_hint="fixture",
                reason="fixture",
            ),
            MaterializedDataset(
                name="temporal_signals",
                status="ready",
                authority="fixture",
                query_surface="fixture",
                materialized_paths=(unrelated,),
                raw_roots=(),
                row_count=0,
                first_date=date(2026, 5, 1),
                last_date=date(2026, 5, 1),
                materialization_hint="fixture",
                reason="fixture",
            ),
        ],
        raising=False,
    )

    if bounded:
        rows, inputs = _window_personal_daily_signal_rows_with_inputs(
            date(2026, 5, 1),
            date(2026, 5, 2),
        )
    else:
        rows, inputs = _personal_daily_signal_rows_with_inputs()

    assert rows == []
    assert inputs == (product,)


def test_personal_daily_signal_rows_include_keylog_metrics(monkeypatch) -> None:
    from dataclasses import dataclass

    from lynchpin.materialization import MaterializedDataset
    from lynchpin.ingest.personal_signals_materialize import _window_personal_daily_signal_rows

    @dataclass
    class KeylogRow:
        date: date
        event_count: int
        keypress_count: int
        changed_keypress_count: int
        session_count: int
        first_ts: datetime | None = None
        last_ts: datetime | None = None

    monkeypatch.setattr(
        "lynchpin.sources.keylog.daily_activity",
        lambda *, start, end: [
            KeylogRow(
                date=date(2026, 5, 1),
                event_count=7,
                keypress_count=5,
                changed_keypress_count=4,
                session_count=2,
            )
        ],
    )

    rows = _window_personal_daily_signal_rows(
        date(2026, 5, 1),
        date(2026, 5, 2),
        {
            "keylog": MaterializedDataset(
                name="keylog",
                status="ready",
                authority="fixture",
                query_surface="fixture",
                materialized_paths=(),
                raw_roots=(),
                row_count=1,
                first_date=date(2026, 5, 1),
                last_date=date(2026, 5, 1),
                materialization_hint="fixture",
                reason="fixture",
            )
        },
    )

    assert rows == [
        ("keylog", date(2026, 5, 1), "keypress_count", 5.0, {}),
        ("keylog", date(2026, 5, 1), "changed_keypress_count", 4.0, {}),
        ("keylog", date(2026, 5, 1), "event_count", 7.0, {}),
        ("keylog", date(2026, 5, 1), "session_count", 2.0, {}),
    ]


def test_personal_daily_signal_rows_clip_source_window_to_real_coverage(monkeypatch) -> None:
    """Regression test for lynchpin-ee9.

    keylog.daily_activity() (like several other per-day readers) builds a
    dense, zero-filled row for every day in the range it's asked about,
    regardless of whether keylog was actually capturing that day. A full
    default-window run of materialize_personal_daily_signals asks
    _window_personal_daily_signal_rows about the *union* of every ready
    source's bounds -- which can be much wider than any single source's
    own real coverage. Without clipping, this manufactures placeholder
    rows for dates outside a source's real capture window (confirmed:
    23,016 of 24,136 keylog rows in daily_signals.ndjson were zero-value
    placeholders predating keylog's real 2025-10-06 capture start).

    This test simulates that shape directly: keylog's real coverage is
    2026-05-10..2026-05-12, but the outer window requested spans
    2010-01-01..2026-05-15. The fake reader below emits one row per day
    for whatever range it's called with (reproducing the dense-fill
    behavior) -- the fix must call it only with the clipped
    2026-05-10..2026-05-15 range, not the full outer window.
    """
    from dataclasses import dataclass

    from lynchpin.materialization import MaterializedDataset
    from lynchpin.ingest.personal_signals_materialize import _window_personal_daily_signal_rows

    @dataclass
    class KeylogRow:
        date: date
        event_count: int
        keypress_count: int
        changed_keypress_count: int
        session_count: int
        first_ts: datetime | None = None
        last_ts: datetime | None = None

    calls: list[tuple[date, date]] = []

    def fake_daily_activity(*, start: date, end: date):
        # keylog.daily_activity()'s real end semantics are inclusive
        # (lynchpin.core.parse.iter_dates), matching the _inclusive_end()
        # conversion the production code applies before calling it.
        calls.append((start, end))
        cursor = start
        while cursor <= end:
            yield KeylogRow(
                date=cursor,
                event_count=1,
                keypress_count=1,
                changed_keypress_count=1,
                session_count=1,
            )
            cursor += timedelta(days=1)

    monkeypatch.setattr("lynchpin.sources.keylog.daily_activity", fake_daily_activity)

    rows = _window_personal_daily_signal_rows(
        date(2010, 1, 1),
        date(2026, 5, 15),
        {
            "keylog": MaterializedDataset(
                name="keylog",
                status="ready",
                authority="fixture",
                query_surface="fixture",
                materialized_paths=(),
                raw_roots=(),
                row_count=3,
                first_date=date(2026, 5, 10),
                last_date=date(2026, 5, 12),
                materialization_hint="fixture",
                reason="fixture",
            )
        },
    )

    # The dense reader must only have been asked about keylog's own real
    # coverage (inclusive end = last real day), never the full 2010..2026
    # outer window.
    assert calls == [(date(2026, 5, 10), date(2026, 5, 12))]

    keylog_dates = sorted({day for source, day, *_ in rows if source == "keylog"})
    assert keylog_dates == [date(2026, 5, 10), date(2026, 5, 11), date(2026, 5, 12)]
    assert date(2010, 1, 1) not in keylog_dates


def test_personal_daily_signal_rows_include_rich_physiology_metrics(monkeypatch) -> None:
    from lynchpin.materialization import MaterializedDataset
    from lynchpin.ingest.personal_signals_materialize import _window_personal_daily_signal_rows

    health = SimpleNamespace(
        date=date(2026, 5, 1),
        steps=9000,
        stress_avg=42.0,
        stress_count=4,
        heart_rate_avg=71.0,
        heart_rate_resting=62.0,
        hrv_rmssd_avg=38.5,
        hrv_count=3,
        spo2_avg=97.0,
        spo2_count=2,
        vitality_score=88.0,
        calories=2400.0,
    )
    sleep_entry = SimpleNamespace(
        date=date(2026, 5, 1),
        total_minutes=420.0,
        avg_score=82.0,
        quality_label="good",
    )
    sleep_arch = SimpleNamespace(
        date=date(2026, 5, 1),
        sleep_id="sleep-1",
        total_min=430.0,
        awake_min=10.0,
        light_min=250.0,
        deep_min=80.0,
        rem_min=90.0,
        deep_pct=18.6,
        rem_pct=20.9,
        stage_transitions=7,
        first_rem_min=95.0,
    )

    monkeypatch.setattr("lynchpin.sources.health.daily_health_summary", lambda *, start, end: [health])
    monkeypatch.setattr("lynchpin.sources.sleep.entries_in_range", lambda *, start, end: [sleep_entry])
    monkeypatch.setattr(
        "lynchpin.sources.sleep_composite.composite_minutes_by_date",
        lambda **_kw: {date(2026, 5, 1): 465.0},
    )
    monkeypatch.setattr("lynchpin.sources.sleep.sleep_architecture", lambda *, start, end: [sleep_arch])

    rows = _window_personal_daily_signal_rows(
        date(2026, 5, 1),
        date(2026, 5, 2),
        {
            "health": MaterializedDataset(
                name="health",
                status="ready",
                authority="fixture",
                query_surface="fixture",
                materialized_paths=(),
                raw_roots=(),
                row_count=1,
                first_date=date(2026, 5, 1),
                last_date=date(2026, 5, 1),
                materialization_hint="fixture",
                reason="fixture",
            ),
            "sleep": MaterializedDataset(
                name="sleep",
                status="ready",
                authority="fixture",
                query_surface="fixture",
                materialized_paths=(),
                raw_roots=(),
                row_count=1,
                first_date=date(2026, 5, 1),
                last_date=date(2026, 5, 1),
                materialization_hint="fixture",
                reason="fixture",
            ),
        },
    )

    assert ("health", date(2026, 5, 1), "stress_avg", 42.0, {"count": 4}) in rows
    assert ("health", date(2026, 5, 1), "resting_heart_rate", 62.0, {}) in rows
    assert ("health", date(2026, 5, 1), "hrv_rmssd", 38.5, {"count": 3}) in rows
    assert ("health", date(2026, 5, 1), "spo2_avg", 97.0, {"count": 2}) in rows
    assert ("health", date(2026, 5, 1), "vitality_score", 88.0, {"calories": 2400.0}) in rows
    assert ("sleep", date(2026, 5, 1), "sleep_score", 82.0, {}) in rows
    # Composite main-episode minutes, not the canonical record's 420.
    assert ("sleep", date(2026, 5, 1), "sleep_minutes", 465.0, {"quality": "good"}) in rows
    assert ("sleep", date(2026, 5, 1), "sleep_deep_pct", 18.6, {"sleep_id": "sleep-1"}) in rows
    assert ("sleep", date(2026, 5, 1), "sleep_stage_transitions", 7.0, {"sleep_id": "sleep-1"}) in rows
    assert ("sleep", date(2026, 5, 1), "sleep_first_rem_minutes", 95.0, {"sleep_id": "sleep-1"}) in rows


def test_personal_daily_signal_rows_translate_half_open_window_for_inclusive_readers(monkeypatch) -> None:
    from lynchpin.materialization import MaterializedDataset
    from lynchpin.ingest.personal_signals_materialize import _window_personal_daily_signal_rows

    calls: list[tuple[str, date, date, bool | None]] = []

    def ready_source(name: str) -> MaterializedDataset:
        return MaterializedDataset(
            name=name,
            status="ready",
            authority="fixture",
            query_surface="fixture",
            materialized_paths=(),
            raw_roots=(),
            row_count=1,
            first_date=date(2026, 5, 1),
            last_date=date(2026, 5, 1),
            materialization_hint="fixture",
            reason="fixture",
        )

    def empty_daily(source: str):
        def inner(*, start, end, ensure=None):
            calls.append((source, start, end, ensure))
            return []

        return inner

    monkeypatch.setattr("lynchpin.sources.web.daily_browsing", empty_daily("webhistory"))
    monkeypatch.setattr("lynchpin.sources.health.daily_health_summary", empty_daily("health"))
    monkeypatch.setattr("lynchpin.sources.keylog.daily_activity", empty_daily("keylog"))
    monkeypatch.setattr("lynchpin.sources.sleep.entries_in_range", empty_daily("sleep"))
    monkeypatch.setattr("lynchpin.sources.sleep_composite.composite_minutes_by_date", lambda **_kw: {})
    monkeypatch.setattr("lynchpin.sources.sleep.sleep_architecture", empty_daily("sleep_architecture"))
    monkeypatch.setattr("lynchpin.sources.substance.daily_summary", empty_daily("substance"))

    rows = _window_personal_daily_signal_rows(
        date(2026, 5, 1),
        date(2026, 5, 2),
        {
            "webhistory": ready_source("webhistory"),
            "health": ready_source("health"),
            "keylog": ready_source("keylog"),
            "sleep": ready_source("sleep"),
            "substance": ready_source("substance"),
        },
    )

    assert rows == []
    assert calls == [
        ("webhistory", date(2026, 5, 1), date(2026, 5, 1), False),
        ("health", date(2026, 5, 1), date(2026, 5, 1), None),
        ("keylog", date(2026, 5, 1), date(2026, 5, 1), None),
        ("sleep", date(2026, 5, 1), date(2026, 5, 1), None),
        ("sleep_architecture", date(2026, 5, 1), date(2026, 5, 1), None),
        ("substance", date(2026, 5, 1), date(2026, 5, 1), None),
    ]


def test_personal_daily_signal_rows_include_wykop_metrics(monkeypatch) -> None:
    from dataclasses import dataclass

    from lynchpin.materialization import MaterializedDataset
    from lynchpin.ingest.personal_signals_materialize import _window_personal_daily_signal_rows

    @dataclass
    class WykopRow:
        date: date
        comments: int
        own_chars: int
        total_chars: int
        upvotes: int
        downvotes: int
        comment_ids: tuple[int, ...] = ()

    calls = []

    def fake_daily_activity(*, start, end):
        calls.append((start, end))
        return [
            WykopRow(
                date=date(2026, 5, 1),
                comments=2,
                own_chars=30,
                total_chars=45,
                upvotes=3,
                downvotes=1,
            )
        ]

    monkeypatch.setattr("lynchpin.sources.wykop.daily_activity", fake_daily_activity)

    rows = _window_personal_daily_signal_rows(
        date(2026, 5, 1),
        date(2026, 5, 2),
        {
            "wykop": MaterializedDataset(
                name="wykop",
                status="ready",
                authority="fixture",
                query_surface="fixture",
                materialized_paths=(),
                raw_roots=(),
                row_count=1,
                first_date=date(2026, 5, 1),
                last_date=date(2026, 5, 1),
                materialization_hint="fixture",
                reason="fixture",
            )
        },
    )

    assert calls == [(date(2026, 5, 1), date(2026, 5, 1))]
    assert rows == [
        ("wykop", date(2026, 5, 1), "comment_count", 2.0, {}),
        ("wykop", date(2026, 5, 1), "own_chars", 30.0, {}),
        ("wykop", date(2026, 5, 1), "total_chars", 45.0, {}),
        ("wykop", date(2026, 5, 1), "upvote_count", 3.0, {}),
        ("wykop", date(2026, 5, 1), "downvote_count", 1.0, {}),
    ]


def test_daily_signal_contract_sources_have_materializer_branches() -> None:
    from lynchpin.core.source_contracts import DAILY_SIGNAL_SOURCE_NAMES
    from lynchpin.ingest.personal_signals_materialize import _window_personal_daily_signal_rows

    source = inspect.getsource(_window_personal_daily_signal_rows)
    materialized_sources = set(re.findall(r'_clip_window\(audit_by_name, "([^"]+)"', source))

    assert set(DAILY_SIGNAL_SOURCE_NAMES) <= materialized_sources


def test_retired_personal_temporal_schema_preserves_selected_generation(monkeypatch, tmp_path):
    from lynchpin.ingest import personal_signals_materialize as materializer

    output = tmp_path / "personal_daily_signals.ndjson"
    rows = [("activity_content", date(2026, 5, 1), "focused_minutes", 10.0, {})]
    monkeypatch.setattr(materializer, "_personal_daily_signal_rows_with_inputs", lambda: (rows, ()))
    materialize_personal_daily_signals(output=output)
    manifest_path = output.with_suffix(".manifest.json")
    manifest = json.loads(manifest_path.read_text())
    manifest["schema_version"] = PERSONAL_DAILY_SIGNALS_SCHEMA_VERSION - 1
    manifest_path.write_text(json.dumps(manifest))
    before = (output.read_bytes(), manifest_path.read_bytes())
    monkeypatch.setattr(materializer, "_window_personal_daily_signal_rows_with_inputs", lambda start, end: ([], ()))
    with pytest.raises(MaterializationError):
        materialize_personal_daily_signals(output=output, start=date(2026, 5, 2), end=date(2026, 5, 4))
    assert (output.read_bytes(), manifest_path.read_bytes()) == before
    result = materialize_personal_daily_signals(output=output)
    assert result["schema_version"] == PERSONAL_DAILY_SIGNALS_SCHEMA_VERSION


@pytest.mark.parametrize("change, expected", [("append", False), ("add", False), ("remove", False), ("temporary", True)])
def test_daily_signal_manifest_tracks_keylog_files_and_membership(tmp_path, change, expected):
    from lynchpin.ingest.personal_signals_materialize import _manifest, _personal_daily_signal_input_files
    from lynchpin.ingest._manifest import write_manifest
    from lynchpin.materialization import _manifest_declared_input_files, _manifest_inputs_current

    root = tmp_path / "custom-keyboard" / "logs"
    root.mkdir(parents=True)
    capture = root / "2026-05-01.jsonl"
    capture.write_text("{}\n")
    inputs = _personal_daily_signal_input_files(
        {"keylog": SimpleNamespace(materialized_paths=(), raw_roots=(root,))}, {"keylog"},
    )
    fields = _manifest(dataset="fixture", output=tmp_path / "daily.ndjson", row_count=0,
                       first_date=None, last_date=None, input_files=inputs)
    target = tmp_path / "daily.manifest.json"
    write_manifest(target, fields)
    manifest = json.loads(target.read_text())
    paths = _manifest_declared_input_files(manifest)
    assert paths == (capture,)
    assert _manifest_inputs_current(manifest, paths)
    if change == "append":
        with capture.open("a") as handle:
            handle.write("{}\n")
    elif change == "add":
        (root / "2026-05-02.jsonl").write_text("{}\n")
    elif change == "remove":
        capture.unlink()
    else:
        (root / "unrelated.tmp").write_text("temporary")
    assert _manifest_inputs_current(manifest, paths) is expected


def test_daily_signal_manifest_distinguishes_empty_and_missing_keylog_collection(tmp_path):
    from lynchpin.ingest.personal_signals_materialize import _manifest
    from lynchpin.ingest._manifest import write_manifest
    from lynchpin.materialization import _manifest_inputs_current

    root = tmp_path / "empty-keyboard"
    root.mkdir()
    fields = _manifest(dataset="fixture", output=tmp_path / "daily.ndjson", row_count=0,
                       first_date=None, last_date=None, input_files=(root,))
    target = tmp_path / "daily.manifest.json"
    write_manifest(target, fields)
    manifest = json.loads(target.read_text())
    assert _manifest_inputs_current(manifest, ())
    root.rmdir()
    assert not _manifest_inputs_current(manifest, ())



def test_daily_materializer_records_captured_keyboard_bytes_when_source_changes(tmp_path, monkeypatch):
    from lynchpin.ingest import personal_signals_materialize as materializer
    from lynchpin import materialization
    from lynchpin.core.input_snapshot import read_input_path

    root = tmp_path / "keyboard"
    root.mkdir()
    raw = root / "2026-05-01.jsonl"
    raw.write_text("{}\n")
    original_size = raw.stat().st_size
    row = materialization.MaterializedDataset(
        name="keylog", status="ready", authority="fixture", query_surface="fixture",
        materialized_paths=(), raw_roots=(root,), row_count=1,
        first_date=date(2026, 5, 1), last_date=date(2026, 5, 1),
        covered_dates=(date(2026, 5, 1),), materialization_hint="fixture", reason="fixture",
    )
    monkeypatch.setattr(materialization, "audit_materialization", lambda: [row])
    def rows(*_args):
        assert read_input_path(raw) != raw
        raw.write_text("{}\n{}\n")
        assert read_input_path(raw).read_text() == "{}\n"
        return [("keylog", date(2026, 5, 1), "keypress_count", 1.0, {})]
    monkeypatch.setattr(materializer, "_window_personal_daily_signal_rows", rows)
    output = tmp_path / "daily.ndjson"
    materializer.materialize_personal_daily_signals(output=output)
    manifest = json.loads(output.with_suffix(".manifest.json").read_text())
    version = next(item for item in manifest["input_versions"] if item["path"] == str(raw))
    assert version["stat"][1] == original_size
    assert json.loads(output.read_text())["value"] == 1.0
    assert not materialization._manifest_inputs_current(
        manifest, materialization._manifest_declared_input_files(manifest),
    )


@pytest.mark.parametrize("source", ["reddit", "wykop", "themotte"])
def test_daily_materializer_captures_account_directory_inputs(tmp_path, monkeypatch, source):
    from lynchpin.ingest import personal_signals_materialize as materializer
    from lynchpin import materialization
    from lynchpin.sources import reddit, wykop, themotte

    root = tmp_path / "account"
    root.mkdir()
    if source == "reddit":
        raw = root / "comments.csv"
        raw.write_text("id,date,subreddit,body,permalink,parent,gildings\nc1,2026-05-01T12:00:00Z,fixture,original,/c1,p1,0\n")
        def read_rows():
            return list(reddit._read_comment_csv(raw))
    elif source == "wykop":
        raw = root / "wykop_links_commented.jsonl"
        raw.write_text(json.dumps({"comment_id": 1, "comment_created_at": "2026-05-01 12:00:00", "comment_content": "original"}) + "\n")
        def read_rows():
            return list(wykop.iter_comments(root=root))
    else:
        raw = root / themotte.MESSAGE_FILENAME
        raw.write_text(json.dumps({"id": "1", "created_at": "2026-05-01T12:00:00Z", "author": "fixture", "recipient": "peer", "body": "original", "url": "https://example.test/1"}) + "\n")
        def read_rows():
            return list(themotte.iter_messages(root=root.parent, username=root.name))
    original_size = raw.stat().st_size
    row = materialization.MaterializedDataset(
        name=source, status="ready", authority="fixture", query_surface="fixture",
        materialized_paths=(root,), raw_roots=(root,), row_count=1,
        first_date=date(2026, 5, 1), last_date=date(2026, 5, 1),
        covered_dates=(date(2026, 5, 1),), materialization_hint="fixture", reason="fixture",
    )
    monkeypatch.setattr(materialization, "audit_materialization", lambda: [row])
    def rows(*_args):
        raw.write_text("broken live input")
        assert len(read_rows()) == 1
        return [(source, date(2026, 5, 1), "count", 1.0, {})]
    monkeypatch.setattr(materializer, "_window_personal_daily_signal_rows", rows)
    output = tmp_path / "daily.ndjson"
    materializer.materialize_personal_daily_signals(output=output)
    manifest = json.loads(output.with_suffix(".manifest.json").read_text())
    assert str(root) not in manifest["input_files"]
    version = next(item for item in manifest["input_versions"] if item["path"] == str(raw))
    assert version["stat"][1] == original_size
    assert manifest["absent_input_files"]


def test_daily_manifest_invalidates_when_optional_input_appears(tmp_path):
    from lynchpin.ingest.personal_signals_materialize import _manifest
    from lynchpin.ingest._manifest import write_manifest
    from lynchpin.materialization import _manifest_inputs_current

    absent = tmp_path / "optional.jsonl"
    fields = _manifest(dataset="fixture", output=tmp_path / "daily.ndjson", row_count=0,
                       first_date=None, last_date=None, input_files=(absent,))
    target = tmp_path / "daily.manifest.json"
    write_manifest(target, fields)
    manifest = json.loads(target.read_text())
    assert _manifest_inputs_current(manifest, ())
    absent.write_text("{}\n")
    assert not _manifest_inputs_current(manifest, ())



def test_spotify_daily_with_an_older_schema_rebuilds_fully(monkeypatch, tmp_path):
    import json
    from datetime import date

    output = tmp_path / "daily.ndjson"
    output.write_text("", encoding="utf-8")
    output.with_suffix(".manifest.json").write_text(json.dumps({"schema_version": 0}), encoding="utf-8")
    calls = []

    def iter_streams(*, start=None, end=None):
        calls.append((start, end))
        return iter(())

    monkeypatch.setattr("lynchpin.sources.spotify.iter_streams", iter_streams)
    monkeypatch.setattr("lynchpin.ingest.personal_signals_materialize.spotify_daily_input_files", lambda: ())

    materialize_spotify_daily(output=output, start=date(2026, 1, 1), end=date(2026, 1, 8))

    assert calls == [(None, None)]
