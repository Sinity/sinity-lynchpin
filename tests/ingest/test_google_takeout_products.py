from __future__ import annotations

import json
import zipfile
from datetime import date, datetime, timezone

from lynchpin.ingest import google_takeout_products
from lynchpin.ingest.google_takeout_products import GOOGLE_TAKEOUT_PRODUCTS_SCHEMA_VERSION
from lynchpin.sources import google_takeout_products as source


def test_materialize_google_takeout_products_ignores_calendar_export(monkeypatch, tmp_path):
    raw = tmp_path / "raw"
    raw.mkdir()
    archive = raw / "takeout.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr(
            "Takeout/Tasks/Tasks.json",
            json.dumps({
                "items": [
                    {
                        "id": "list-1",
                        "title": "Inbox",
                        "items": [
                            {
                                "id": "task-1",
                                "title": "pay invoice",
                                "status": "needsAction",
                                "created": "2026-01-01T00:00:00Z",
                            }
                        ],
                    }
                ]
            }),
        )
        zf.writestr(
            "Takeout/Keep/2026-01-01T00_00_00.000Z.json",
            json.dumps({
                "title": "note",
                "textContent": "body",
                "createdTimestampUsec": "1767225600000000",
                "userEditedTimestampUsec": "1767225600000000",
            }),
        )
        zf.writestr(
            "Takeout/My Activity/Search/MyActivity.html",
            '<div class="outer-cell"><div>Search</div><div>Searched for lynchpin</div>'
            "<div>Jan 1, 2026, 1:00:00 PM UTC</div></div>",
        )
        zf.writestr("Takeout/Calendar/example.ics", "BEGIN:VCALENDAR\nEND:VCALENDAR\n")

    cfg = type("Cfg", (), {"accounts_root": tmp_path / "exports"})()
    calls = []
    monkeypatch.setattr(google_takeout_products, "get_config", lambda: cfg)
    monkeypatch.setattr(source, "get_config", lambda: cfg)
    monkeypatch.setattr(
        "lynchpin.materialization.ensure_materialized",
        lambda name, *, window=None: calls.append((name, window)),
    )

    manifest = google_takeout_products.materialize_google_takeout_products(root=raw)

    assert manifest["input_file_count"] == 1
    assert manifest["input_latest_mtime"] is not None
    assert manifest["schema_version"] == GOOGLE_TAKEOUT_PRODUCTS_SCHEMA_VERSION
    assert manifest["products"]["tasks"]["row_count"] == 1
    assert manifest["products"]["keep_notes"]["row_count"] == 1
    assert manifest["products"]["my_activity"]["row_count"] == 1
    assert manifest["first_date"] == "2026-01-01"
    assert manifest["last_date"] == "2026-01-01"
    assert manifest["products"]["tasks"]["first_date"] == "2026-01-01"
    assert manifest["products"]["tasks"]["last_date"] == "2026-01-01"
    assert manifest["products"]["my_activity"]["first_date"] == "2026-01-01"
    assert manifest["products"]["my_activity"]["last_date"] == "2026-01-01"
    assert "Calendar" not in manifest["supported_products"]
    assert "Calendar" not in manifest["skipped_products"]
    assert list(source.iter_tasks())[0]["title"] == "pay invoice"
    assert list(source.iter_keep_notes())[0]["title"] == "note"
    activity = list(source.iter_my_activity())[0]
    assert activity["title"] == "Searched for lynchpin"
    assert activity["timestamp"] == "2026-01-01T13:00:00+00:00"

    events = list(source.iter_events())
    assert {event.product for event in events} == {"keep_notes", "my_activity", "tasks"}
    my_activity_path = source.google_takeout_products_dir() / "my_activity.ndjson"
    with my_activity_path.open("a", encoding="utf-8") as handle:
        handle.write(
            json.dumps(
                {
                    "product": "my_activity",
                    "service": "Search",
                    "title": "Searched for outside window",
                    "timestamp": "2026-01-02T13:00:00+00:00",
                }
            )
            + "\n"
        )
    filtered_events = list(
        source.iter_events(
            product="my_activity",
            start=date(2026, 1, 1),
            end=date(2026, 1, 2),
            ensure=False,
        )
    )
    assert [event.title for event in filtered_events] == ["Searched for lynchpin"]
    daily = list(source.iter_daily_activity())
    assert any(row.product == "my_activity" and row.event_count == 1 for row in daily)
    assert calls
    assert set(calls) == {("google_takeout", None)}


def test_iter_gmail_reads_materialized_gmail_product(monkeypatch):
    from lynchpin.sources.gmail_takeout import GmailMessage

    def fail_raw_parse():
        raise AssertionError("iter_gmail must not reparse raw Gmail archives")

    monkeypatch.setattr(source, "iter_gmail_messages_deduped", fail_raw_parse, raising=False)
    monkeypatch.setattr(
        "lynchpin.sources.gmail_takeout.iter_materialized_gmail_messages",
        lambda **kwargs: iter((
            GmailMessage(
                message_id="<1@example.com>",
                thread_id="thread-1",
                sender="alice@example.com",
                recipients=("bob@example.com",),
                cc=(),
                timestamp=datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc),
                subject="hello",
                body_preview="body",
                label="Mail",
                archive_source="fixture",
                size_bytes=10,
            ),
        )),
    )

    rows = list(source.iter_gmail())

    assert rows == [
        {
            "product": "gmail",
            "timestamp": "2026-01-01T12:00:00+00:00",
            "message_id": "<1@example.com>",
            "thread_id": "thread-1",
            "sender": "alice@example.com",
            "recipients": ["bob@example.com"],
            "cc": [],
            "subject": "hello",
            "body_preview": "body",
            "label": "Mail",
            "archive_source": "fixture",
            "size_bytes": 10,
        }
    ]


def test_iter_daily_activity_uses_single_windowed_materialization(monkeypatch):
    calls = []
    event = source.GoogleTakeoutEvent(
        product="tasks",
        timestamp=datetime(2026, 5, 5, 12, tzinfo=timezone.utc),
        title="task",
        service=None,
        source_member="fixture",
        payload={},
    )

    def fake_ensure(name, *, window=None):
        calls.append((name, window))

    def fake_events(product=None, *, start=None, end=None, ensure=True):
        assert product is None
        assert start == date(2026, 5, 5)
        assert end == date(2026, 5, 6)
        assert ensure is False
        yield event

    monkeypatch.setattr("lynchpin.materialization.ensure_materialized", fake_ensure)
    monkeypatch.setattr(source, "iter_events", fake_events)

    rows = list(source.iter_daily_activity(start=date(2026, 5, 5), end=date(2026, 5, 6)))

    assert calls == [("google_takeout", (date(2026, 5, 5), date(2026, 5, 6)))]
    assert rows[0].event_count == 1


def _member(path: str):
    from pathlib import Path

    from lynchpin.sources.google_takeout import TakeoutMember

    return TakeoutMember(archive=Path("takeout.tgz"), path=path, product=path.split("/")[1], size_bytes=0)


def test_my_activity_parses_zone_labels_to_instants():
    from lynchpin.ingest import google_takeout_products as products

    assert products._activity_timestamp_iso("Jan 1, 2026, 1:00:00 PM UTC") == "2026-01-01T13:00:00+00:00"
    assert products._activity_timestamp_iso("Dec 5, 2025, 1:00:00 PM CET") == "2025-12-05T12:00:00+00:00"
    assert products._activity_timestamp_iso("Jun 5, 2025, 1:00:00 PM CEST") == "2025-06-05T11:00:00+00:00"


def test_my_activity_unknown_zone_label_fails_loudly():
    import pytest

    from lynchpin.ingest import google_takeout_products as products

    with pytest.raises(ValueError, match="'PST'"):
        products._activity_timestamp_iso("Jan 1, 2026, 1:00:00 PM PST")


def test_my_activity_repeated_titles_stay_separate_and_exports_converge():
    from lynchpin.ingest import google_takeout_products as products

    def card(when: str) -> str:
        return (
            '<div class="outer-cell"><div>Search</div><div>Searched for '
            '<a href="https://example.test/q">example</a></div>'
            f"<div>{when}</div></div>"
        )

    december = (card("Jun 5, 2025, 1:00:00 PM CET") + card("Jun 5, 2025, 2:00:00 PM CET")).encode()
    august = card("Jun 5, 2025, 2:00:00 PM CEST").encode()
    first = list(products._parse_my_activity(_member("Takeout/My Activity/Search/MyActivity.html"), december))
    second = list(products._parse_my_activity(_member("Takeout/My Activity/Search/MyActivity.html"), august))

    # Anti-vacuity: the same title at two instants must give two rows.
    assert len({row["id"] for row in first}) == 2
    assert all(row["timestamp"] for row in first)
    # The same moment rendered in another export's zone is the same entry.
    assert second[0]["timestamp"] == "2025-06-05T12:00:00+00:00"
    assert second[0]["id"] == first[0]["id"]


def test_play_store_unwraps_each_file_and_reads_its_time():
    import json

    import pytest

    from lynchpin.ingest import google_takeout_products as products

    cases = {
        "Installs": {"install": {"doc": {"title": "App"}, "firstInstallationTime": "2024-01-02T00:00:00Z"}},
        "Purchase History": {"purchaseHistory": {"doc": {"title": "App"}, "purchaseTime": "2024-02-03T00:00:00Z"}},
        "Library": {"libraryDoc": {"doc": {"title": "App"}, "acquisitionTime": "2024-03-04T00:00:00Z"}},
    }
    for name, item in cases.items():
        rows = list(products._parse_play_store(_member(f"Takeout/Google Play Store/{name}.json"), json.dumps([item]).encode()))
        assert rows[0]["created_at"] is not None, name

    with pytest.raises(ValueError, match="purchaseHistory"):
        list(products._parse_play_store(
            _member("Takeout/Google Play Store/Purchase History.json"),
            json.dumps([{"purchaseHistory": {"doc": {"title": "App"}}}]).encode(),
        ))
