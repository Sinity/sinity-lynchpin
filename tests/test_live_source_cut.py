"""A run reads, verifies and publishes one cut of each continuously written source."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from lynchpin.core.cache import input_versions
from lynchpin.core.input_snapshot import input_snapshot, read_input_path, reference_time
from lynchpin.core.io import latest_mtime_iso


def _wal_database(path):
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE events (id INTEGER)")
    conn.execute("INSERT INTO events VALUES (1)")
    conn.commit()
    return conn


def test_live_sqlite_reads_its_preparation_cut_while_the_writer_commits(tmp_path):
    from lynchpin.materialization import _manifest_inputs_current

    database = tmp_path / "sqlite.db"
    wal = tmp_path / "sqlite.db-wal"
    writer = _wal_database(database)
    try:
        assert wal.stat().st_size > 0
        with input_snapshot() as snapshot:
            snapshot.capture_sqlite(database)
            paths = (database, wal)
            manifest = {
                "input_file_count": 2,
                "input_latest_mtime": latest_mtime_iso(paths),
                "input_versions": input_versions(paths),
            }
            writer.execute("INSERT INTO events VALUES (2)")
            writer.commit()
            with closing(sqlite3.connect(f"{read_input_path(database).as_uri()}?mode=ro", uri=True)) as reader:
                assert reader.execute("SELECT count(*) FROM events").fetchone() == (1,)
            assert _manifest_inputs_current(manifest, paths)
        assert not _manifest_inputs_current(manifest, paths)
    finally:
        writer.close()


def test_irc_logs_are_cut_at_their_pinned_length_and_membership(monkeypatch, tmp_path):
    from lynchpin.sources import irc_raw

    channel = tmp_path / "_raw" / "#chan"
    channel.mkdir(parents=True)
    current = channel / "2026-01-01.log"
    current.write_text("2026-01-01 10:00:00\talice\thello\n", encoding="utf-8")
    monkeypatch.setattr(irc_raw, "irc_raw_root", lambda: tmp_path / "_raw")

    with input_snapshot():
        files = irc_raw.irc_log_files()
        with current.open("a", encoding="utf-8") as handle:
            handle.write("2026-01-01 10:01:00\tbob\tlater\n")
        (channel / "2026-01-02.log").write_text("2026-01-02 10:00:00\tcarol\tnext\n", encoding="utf-8")
        (tmp_path / "_raw" / "#new").mkdir()
        (tmp_path / "_raw" / "#new" / "2026-01-02.log").write_text(
            "2026-01-02 10:00:00\tdave\tnew\n", encoding="utf-8",
        )
        assert irc_raw.irc_log_files() == files == (current,)
        assert [message.text for message in irc_raw.iter_raw_messages()] == ["hello"]
    assert len(irc_raw.irc_log_files()) == 3


def test_network_ttl_is_judged_at_the_cut_not_at_publication(monkeypatch, tmp_path):
    from lynchpin import materialization
    from lynchpin.sources.github_context import GITHUB_CONTEXT_SCHEMA_VERSION

    product = tmp_path / "context.ndjson"
    manifest = tmp_path / "context.manifest.json"
    product.write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(materialization, "github_context_path", lambda: product)
    monkeypatch.setattr(materialization, "github_context_manifest_path", lambda: manifest)
    # The run refreshed the product just after its cut; publication is two
    # hours later, well past the six-minute network contract.
    refreshed = datetime.now(timezone.utc) - timedelta(hours=2)
    manifest.write_text(json.dumps({
        "row_count": 1,
        "first_date": "2026-01-01",
        "last_date": "2026-01-01",
        "materialized_at": refreshed.isoformat(),
        "ttl_seconds": 360,
        "schema_version": GITHUB_CONTEXT_SCHEMA_VERSION,
    }), encoding="utf-8")
    cfg = SimpleNamespace(derived_root=tmp_path)

    with input_snapshot() as snapshot:
        snapshot.observed_at = refreshed - timedelta(seconds=1)
        assert reference_time() == snapshot.observed_at
        assert materialization._github_context_dataset(cfg).status == "ready"
    assert materialization._github_context_dataset(cfg).status == "partial"
