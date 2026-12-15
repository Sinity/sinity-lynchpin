"""Materialize canonical products for export-style datasets."""

from __future__ import annotations

import argparse
import csv
import io
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from ..core.config import get_config
from ..core.io import latest_mtime_iso
from ..core.primitives import logical_date
from ..sources.exports_messenger import (
    MessengerMessage,
    iter_fbmessenger_messages,
    iter_fbmessenger_sqlite,
    iter_fbmessenger_threads,
)
from ..sources.exports_raindrop import iter_raindrop_bookmarks, list_raindrop_exports, raindrop_snapshot
from ..sources.spotify import iter_streams
from ._manifest import atomic_write_ndjson, atomic_write_text, write_manifest


SPOTIFY_STREAMS_SCHEMA_VERSION = 3
REDDIT_CANONICAL_SCHEMA_VERSION = 2
RAINDROP_BOOKMARKS_SCHEMA_VERSION = 4
MESSENGER_CANONICAL_SCHEMA_VERSION = 3


def spotify_streams_path() -> Path:
    return get_config().accounts_root / "spotify/processed/streaming_history.ndjson"


def reddit_canonical_dir() -> Path:
    return get_config().accounts_root / "reddit/processed/canonical"


def raindrop_bookmarks_path() -> Path:
    return get_config().accounts_root / "raindrop/processed/bookmarks.csv"


def messenger_canonical_dir() -> Path:
    return get_config().accounts_root / "facebook-messenger/processed/canonical"


def materialize_all() -> dict[str, Any]:
    return {
        "spotify": materialize_spotify(),
        "reddit": materialize_reddit(),
        "raindrop": materialize_raindrop(),
        "facebook_messenger": materialize_messenger(),
    }


def materialize_spotify() -> dict[str, Any]:
    cfg = get_config()
    roots = _spotify_roots(cfg.accounts_root / "spotify/processed")
    out = spotify_streams_path()
    out.parent.mkdir(parents=True, exist_ok=True)

    rows: dict[tuple[str, str, str, int], dict[str, Any]] = {}
    for root in roots:
        for stream in iter_streams(root=root):
            if stream.end_time is None:
                continue
            key = (
                stream.end_time.isoformat(),
                stream.artist,
                stream.track,
                stream.ms_played,
            )
            rows[key] = {
                "end_time": stream.end_time.isoformat(),
                "artist": stream.artist,
                "track": stream.track,
                "ms_played": stream.ms_played,
                "platform": stream.platform,
                "context": stream.context,
                "source_file": stream.source_file,
            }

    basic_matched, basic_unmatched = _drop_basic_plays_repeating_extended(rows)
    ordered = [rows[key] for key in sorted(rows)]
    _write_ndjson(out, ordered)
    source_files = sorted({Path(str(row["source_file"])) for row in ordered if row.get("source_file")})
    return _write_manifest(
        out.with_suffix(".manifest.json"),
        "spotify.streaming_history",
        ordered,
        product_path=out,
        source_files=source_files,
        schema_version=SPOTIFY_STREAMS_SCHEMA_VERSION,
        extra={
            # Daily products bucket plays by logical day; their window ends here.
            "last_logical_date": (
                max(logical_date(datetime.fromisoformat(str(row["end_time"]))) for row in ordered).isoformat()
                if ordered else None
            ),
            "basic_plays_matched_extended": basic_matched,
            "basic_plays_unmatched": basic_unmatched,
        },
    )


def _is_basic_spotify_file(source_file: str) -> bool:
    # Basic account-data files are StreamingHistory*.json (minute precision);
    # extended files are Streaming_History*.json (second precision).
    return Path(source_file).name.startswith("StreamingHistory")


def _drop_basic_plays_repeating_extended(rows: dict[Any, dict[str, Any]]) -> tuple[int, int]:
    """Remove basic-history plays that repeat an extended-history play.

    The basic files repeat the last year of the extended history at minute
    precision. A basic play matches an extended one by (end minute, track,
    ms_played); unmatched basic plays stay as their own plays. Returns
    ``(matched, unmatched)`` basic play counts.
    """
    def identity(row: dict[str, Any]) -> tuple[str, str, int]:
        end = datetime.fromisoformat(str(row["end_time"]))
        if end.tzinfo is not None:
            end = end.astimezone(timezone.utc)
        return (end.strftime("%Y-%m-%dT%H:%M"), str(row["track"]), int(row["ms_played"]))

    extended: dict[tuple[str, str, int], int] = {}
    basic_keys = []
    for key, row in rows.items():
        if _is_basic_spotify_file(str(row.get("source_file") or "")):
            basic_keys.append(key)
        else:
            ident = identity(row)
            extended[ident] = extended.get(ident, 0) + 1
    matched = 0
    for key in basic_keys:
        ident = identity(rows[key])
        if extended.get(ident, 0) > 0:
            # Each extended play absorbs at most one basic repetition.
            extended[ident] -= 1
            del rows[key]
            matched += 1
    return matched, len(basic_keys) - matched


def materialize_reddit() -> dict[str, Any]:
    cfg = get_config()
    source_root = cfg.accounts_root / "reddit/processed"
    out_dir = reddit_canonical_dir()
    out_dir.mkdir(parents=True, exist_ok=True)

    reports: dict[str, Any] = {}
    rows_by_filename: dict[str, list[dict[str, str]]] = {}
    input_roots = _export_roots(source_root)
    filenames = sorted(
        {path.name for root in input_roots for path in root.rglob("*.csv")}
    )
    for filename in filenames:
        inputs = sorted(
            path
            for root in input_roots
            for path in root.rglob(filename)
            if path.is_file()
        )
        rows = _coalesce_csv_rows(inputs)
        rows_by_filename[filename] = rows
        first_date, last_date = _row_date_bounds(rows)
        output = out_dir / filename
        _write_csv(output, rows)
        reports[filename] = {
            "first_date": first_date,
            "input_files": len(inputs),
            "input_latest_mtime": latest_mtime_iso(inputs),
            "last_date": last_date,
            "row_count": len(rows),
            "path": str(output),
        }
    _merge_reddit_arctic_shift(
        reports,
        source_root=source_root,
        output_dir=out_dir,
        rows_by_filename=rows_by_filename,
    )
    _write_reddit_manifest(
        out_dir / "manifest.json",
        reports,
        product_path=out_dir,
        source_files=_reddit_input_files(source_root),
    )
    return {"path": str(out_dir), "files": reports}


def _raindrop_folder(metadata: dict[str, Any], collections: dict[int, str]) -> str:
    collection = metadata.get("collection")
    collection_id = collection.get("$id") if isinstance(collection, dict) else metadata.get("collectionId")
    try:
        return collections.get(int(collection_id), "") if collection_id is not None else ""
    except (TypeError, ValueError):
        return ""


def materialize_raindrop() -> dict[str, Any]:
    """Coalesce CSV observations and one complete native API bundle."""
    out = raindrop_bookmarks_path()
    out.parent.mkdir(parents=True, exist_ok=True)
    rows: dict[tuple[str, str], dict[str, str]] = {}
    exports = list_raindrop_exports()
    snapshot = raindrop_snapshot(get_config().raindrop_dir)
    for export in exports:
        for bookmark in iter_raindrop_bookmarks(export.path, ensure=False):
            key = (str(bookmark.id), bookmark.url)
            # Export discovery is newest first. Retained older observations
            # must not overwrite current details for the same identity/URL.
            if key in rows:
                continue
            rows[key] = {
                "id": str(bookmark.id),
                "title": bookmark.title,
                "note": bookmark.note,
                "excerpt": bookmark.excerpt,
                "url": bookmark.url,
                "folder": bookmark.folder,
                "tags": ",".join(bookmark.tags),
                "created": bookmark.created.isoformat() if bookmark.created else "",
                "cover": bookmark.cover or "",
                "favorite": "true" if bookmark.favorite else "false",
                "source_file": str(export.path),
                "observed_at": export.mtime.isoformat(),
            }
    if snapshot is not None:
        from .raindrop_archive import retained_collection_paths
        from ..sources.raindrop_live import iter_retained_bookmarks
        collections = retained_collection_paths(snapshot=snapshot)
        marker = json.loads((snapshot / "EXPORT-MANIFEST.json").read_text())
        observed = datetime.fromisoformat(str(marker.get("exported_at") or f"{snapshot.name[:10]}T00:00:00Z").replace("Z", "+00:00"))
        if observed.tzinfo is None:
            observed = observed.replace(tzinfo=timezone.utc)
        for bookmark in iter_retained_bookmarks(snapshot=snapshot):
            metadata = bookmark.metadata
            key = (str(bookmark.id), str(metadata.get("link") or ""))
            current = rows.get(key)
            api_row = {
                "id": str(bookmark.id), "url": key[1],
                "title": str(metadata.get("title") or ""),
                "note": str(metadata.get("note") or ""),
                "excerpt": str(metadata.get("excerpt") or ""),
                "folder": _raindrop_folder(metadata, collections),
                "tags": ",".join(metadata.get("tags") or []),
                "tags_json": json.dumps(metadata.get("tags") or []),
                "created": bookmark.created.isoformat() if bookmark.created else "",
                "cover": str(metadata.get("cover") or ""),
                "favorite": "true" if metadata.get("important") or metadata.get("favorite") else "false",
                "source_file": str(snapshot), "observed_at": observed.isoformat(),
            }
            # Compare observation dates, not creation/modification dates.
            # A historical API package cannot overwrite a newer CSV.
            if current is None or observed >= datetime.fromisoformat(current["observed_at"]):
                current = api_row
                rows[key] = current
            current.update({
                "updated": bookmark.updated.isoformat() if bookmark.updated else "",
                "state": bookmark.state,
                "metadata_json": json.dumps(metadata, ensure_ascii=False, sort_keys=True),
                "highlights_json": json.dumps(bookmark.highlights, ensure_ascii=False, sort_keys=True),
                "api_source": str(snapshot), "api_observed_at": observed.isoformat(),
            })
    if not exports and snapshot is None:
        from ..core.errors import SourceUnavailableError
        raise SourceUnavailableError("raindrop", reason="no CSV observations or complete API snapshot")
    ordered = [rows[key] for key in sorted(rows)]
    _write_csv(out, ordered)
    source_files = [export.path for export in exports] + (sorted(snapshot.iterdir()) if snapshot else [])
    return _write_manifest(
        out.with_suffix(".manifest.json"),
        "raindrop.bookmarks",
        ordered,
        product_path=out,
        source_files=source_files,
        schema_version=RAINDROP_BOOKMARKS_SCHEMA_VERSION,
    )


def materialize_messenger() -> dict[str, Any]:
    cfg = get_config()
    out_dir = messenger_canonical_dir()
    out_dir.mkdir(parents=True, exist_ok=True)
    inputs = _messenger_thread_files(cfg.fbmessenger_gdpr_root)

    thread_rows: dict[str, dict[str, Any]] = {}
    for thread in iter_fbmessenger_threads(paths=inputs):
        identity = thread.thread_id or thread.source
        thread_rows[identity] = {
            "thread_name": thread.thread_name,
            "thread_id": identity,
            "participants": thread.participants,
            "source": thread.source,
        }

    gdpr_messages = list(iter_fbmessenger_messages(paths=inputs))
    sqlite_messages: list[MessengerMessage] = []
    db = Path(cfg.fbmessenger_db)
    if db.is_file():
        sqlite_threads, sqlite_messages = iter_fbmessenger_sqlite(db)
        for thread in sqlite_threads:
            thread_rows[thread.thread_id] = {
                "thread_name": thread.thread_name,
                "thread_id": thread.thread_id,
                "participants": thread.participants,
                "source": thread.source,
            }
    # The inputs share no thread or sender identity (GDPR uses export paths
    # and display names; the SQLite uses provider ids). A message both
    # captured has the same millisecond time and text; each GDPR occurrence
    # absorbs at most one SQLite copy.
    gdpr_occurrences: dict[tuple[int, str], int] = {}
    for message in gdpr_messages:
        if message.timestamp is not None:
            key = (_epoch_ms(message.timestamp), message.text or "")
            gdpr_occurrences[key] = gdpr_occurrences.get(key, 0) + 1
    sqlite_unique: list[MessengerMessage] = []
    matched = 0
    for message in sqlite_messages:
        key = (_epoch_ms(message.timestamp), message.text or "") if message.timestamp else None
        if key is not None and gdpr_occurrences.get(key, 0) > 0:
            gdpr_occurrences[key] -= 1
            matched += 1
            continue
        sqlite_unique.append(message)

    message_rows: dict[tuple[str, str], dict[str, Any]] = {}
    for message in [*gdpr_messages, *sqlite_unique]:
        stamp = message.timestamp.isoformat() if message.timestamp else ""
        thread_identity = getattr(message, "thread_id", "") or message.source
        locator = getattr(message, "source_locator", "")
        native_id = getattr(message, "message_id", "")
        identity = f"native:{native_id}" if native_id else f"locator:{locator or message.source}"
        key = (thread_identity, identity)
        message_rows[key] = {
            "thread_name": message.thread_name,
            "thread_id": thread_identity,
            "message_id": native_id or None,
            "source_locator": locator or message.source,
            "participants": message.participants,
            "sender": message.sender,
            "timestamp": stamp,
            "text": message.text,
            "kind": message.kind,
            "is_unsent": message.is_unsent,
            "media_count": message.media_count,
            "reaction_count": message.reaction_count,
            "source": message.source,
        }

    threads = [thread_rows[key] for key in sorted(thread_rows)]
    messages = [message_rows[key] for key in sorted(message_rows)]
    threads_path = out_dir / "threads.ndjson"
    messages_path = out_dir / "messages.ndjson"
    _write_ndjson(threads_path, threads)
    _write_ndjson(messages_path, messages)
    manifest = _write_manifest(
        out_dir / "manifest.json",
        "facebook_messenger.messages",
        messages,
        product_path=messages_path,
        source_files=[*inputs, *([db] if db.is_file() else [])],
        schema_version=MESSENGER_CANONICAL_SCHEMA_VERSION,
        extra={
            "thread_count": len(threads),
            "inputs": {
                "gdpr": _messenger_input_summary(gdpr_messages, present=bool(inputs)),
                "sqlite": {
                    **_messenger_input_summary(sqlite_messages, present=db.is_file()),
                    "matched_gdpr": matched,
                },
            },
        },
    )
    return manifest


def _epoch_ms(value: datetime) -> int:
    return round(value.timestamp() * 1000)


def _messenger_input_summary(messages: list[MessengerMessage], *, present: bool) -> dict[str, Any]:
    dates = [m.timestamp.date().isoformat() for m in messages if m.timestamp is not None]
    return {
        "present": present,
        "message_count": len(messages),
        "first_date": min(dates) if dates else None,
        "last_date": max(dates) if dates else None,
    }


def _spotify_roots(root: Path) -> list[Path]:
    roots: list[Path] = []
    for path in _export_roots(root):
        if (path / "Spotify Account Data").exists() or (path / "Spotify Extended Streaming History").exists():
            roots.append(path)
    return roots


def _export_roots(root: Path) -> list[Path]:
    if not root.exists():
        return []
    return [
        path
        for path in sorted(root.iterdir())
        if path.is_dir() and _is_dated_export_dir(path)
    ]


def _reddit_input_files(root: Path) -> tuple[Path, ...]:
    dated = tuple(
        path
        for export_root in _export_roots(root)
        for path in sorted(export_root.rglob("*.csv"))
        if path.is_file()
    )
    arctic = tuple(
        path
        for path in sorted(root.parent.glob("arctic-shift/*/*.jsonl"))
        if path.is_file()
    )
    return dated + arctic


def _merge_reddit_arctic_shift(
    reports: dict[str, Any],
    *,
    source_root: Path,
    output_dir: Path,
    rows_by_filename: dict[str, list[dict[str, str]]],
) -> None:
    arctic_root = source_root.parent / "arctic-shift"
    comment_paths = sorted(arctic_root.glob("*/comments.jsonl"))
    submission_paths = sorted(arctic_root.glob("*/submissions.jsonl"))
    for filename, paths, normalize in (
        ("comments.csv", comment_paths, _normalize_arctic_comment),
        ("posts.csv", submission_paths, _normalize_arctic_submission),
    ):
        if not paths:
            continue
        rows = _coalesce_reddit_rows(
            (
                *rows_by_filename.get(filename, ()),
                *(normalize(row, path) for path in paths for row in _read_jsonl(path)),
            )
        )
        first_date, last_date = _row_date_bounds(rows)
        output = output_dir / filename
        _write_csv(output, rows)
        reports[filename] = {
            **reports.get(filename, {}),
            "first_date": first_date,
            "input_files": len(
                [path for path in _reddit_input_files(source_root) if path.name == filename]
                + paths
            ),
            "input_latest_mtime": latest_mtime_iso(
                [path for path in _reddit_input_files(source_root) if path.name == filename]
                + paths
            ),
            "last_date": last_date,
            "row_count": len(rows),
            "path": str(output),
        }


def _read_jsonl(path: Path) -> Iterable[dict[str, Any]]:
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                yield json.loads(line)


def _coalesce_reddit_rows(rows: Iterable[dict[str, Any]]) -> list[dict[str, str]]:
    """Merge Reddit records by stable item id, preferring later sources.

    Arctic-Shift is appended after the GDPR exports so its recovered text wins
    when Reddit returned ``[removed]`` or the export is otherwise stale.
    """
    by_key: dict[tuple[str, str, str], dict[str, str]] = {}
    for row in rows:
        cleaned = {str(key): str(value or "") for key, value in row.items() if key is not None}
        identifier = cleaned.get("id", "")
        key = (identifier, "", "") if identifier else (
            "", cleaned.get("permalink", ""), cleaned.get("date", "")
        )
        if not any(key):
            key = ("", cleaned.get("source_file", ""), str(len(by_key)))
        by_key[key] = cleaned
    return [by_key[key] for key in sorted(by_key)]


def _normalize_arctic_comment(row: dict[str, Any], path: Path) -> dict[str, Any]:
    return {
        "id": row.get("id", ""),
        "permalink": _reddit_url(row.get("permalink", "")),
        "date": _utc_timestamp(row.get("created_utc")),
        "ip": "",
        "subreddit": row.get("subreddit", ""),
        "gildings": row.get("gilded", ""),
        "link": _reddit_url(row.get("permalink", "")),
        "parent": row.get("parent_id", ""),
        "body": row.get("body", ""),
        "media": "",
        "source_file": str(path),
    }


def _normalize_arctic_submission(row: dict[str, Any], path: Path) -> dict[str, Any]:
    return {
        "id": row.get("id", ""),
        "permalink": _reddit_url(row.get("permalink", "")),
        "date": _utc_timestamp(row.get("created_utc", row.get("created"))),
        "ip": "",
        "subreddit": row.get("subreddit", ""),
        "gildings": row.get("gilded", ""),
        "title": row.get("title", ""),
        "url": row.get("url", "") or _reddit_url(row.get("permalink", "")),
        "body": row.get("selftext", ""),
        "source_file": str(path),
    }


def _reddit_url(value: Any) -> str:
    text = str(value or "")
    return f"https://www.reddit.com{text}" if text.startswith("/") else text


def _utc_timestamp(value: Any) -> str:
    if value in (None, ""):
        return ""
    return datetime.fromtimestamp(float(value), tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _is_dated_export_dir(path: Path) -> bool:
    try:
        datetime.strptime(path.name, "%Y-%m-%d")
    except ValueError:
        return False
    return True


def _messenger_thread_files(root: Path) -> list[Path]:
    files: list[Path] = []
    for messages_dir in sorted(root.glob("*/messages")) if root.exists() else []:
        files.extend(
            path for path in sorted(messages_dir.glob("*.json")) if path.is_file()
        )
    return files


def _coalesce_csv_rows(paths: Iterable[Path]) -> list[dict[str, str]]:
    rows: dict[tuple[str, str, str], dict[str, str]] = {}
    for path in paths:
        with path.open("r", encoding="utf-8", newline="") as handle:
            reader = csv.DictReader(handle)
            for row in reader:
                cleaned = {str(key): str(value or "") for key, value in row.items() if key is not None}
                key = (
                    cleaned.get("id", ""),
                    cleaned.get("permalink", ""),
                    cleaned.get("date", ""),
                )
                if not any(key):
                    key = (path.name, str(len(rows)), "")
                cleaned["source_file"] = str(path)
                rows[key] = cleaned
    return [rows[key] for key in sorted(rows)]


def _write_csv(path: Path, rows: list[dict[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fields: list[str] = []
    for row in rows:
        for key in row:
            if key not in fields:
                fields.append(key)
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=fields)
    writer.writeheader()
    for row in rows:
        writer.writerow(row)
    atomic_write_text(path, buffer.getvalue())


def _write_ndjson(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_ndjson(path, rows, dumps=lambda row: json.dumps(row, ensure_ascii=True, sort_keys=True))


def _write_manifest(
    path: Path,
    dataset: str,
    rows: list[dict[str, Any]],
    *,
    product_path: Path,
    source_files: Iterable[Path] = (),
    schema_version: int,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    source_paths = tuple(source_files)
    dates = [
        parsed.date()
        for row in rows
        for parsed in [_row_datetime(row)]
        if parsed is not None
    ]
    manifest = {
        "dataset": dataset,
        "schema_version": schema_version,
        "materialized_path": str(product_path),
        "row_count": len(rows),
        "first_date": min(dates).isoformat() if dates else None,
        "last_date": max(dates).isoformat() if dates else None,
        "input_files": [str(path) for path in source_paths],
        "input_file_count": _path_count(source_paths),
        "input_latest_mtime": latest_mtime_iso(source_paths),
    }
    if extra:
        manifest.update(extra)
    write_manifest(path, manifest)
    return manifest


def _write_reddit_manifest(
    path: Path,
    reports: dict[str, Any],
    *,
    product_path: Path,
    source_files: Iterable[Path] = (),
) -> dict[str, Any]:
    source_paths = tuple(source_files)
    first_date, last_date = _report_date_bounds(reports.values())
    manifest = {
        "dataset": "reddit.canonical_csv",
        "schema_version": REDDIT_CANONICAL_SCHEMA_VERSION,
        "materialized_path": str(product_path),
        "file_count": len(reports),
        "first_date": first_date,
        "last_date": last_date,
        "row_count": sum(int(report.get("row_count") or 0) for report in reports.values()),
        "input_files": [str(path) for path in source_paths],
        "input_file_count": _path_count(source_paths),
        "input_latest_mtime": latest_mtime_iso(source_paths),
        "files": reports,
    }
    write_manifest(path, manifest)
    return manifest


def _row_date_bounds(rows: Iterable[dict[str, Any]]) -> tuple[str | None, str | None]:
    dates = [
        parsed.date()
        for row in rows
        for parsed in [_row_datetime(row)]
        if parsed is not None
    ]
    return (
        min(dates).isoformat() if dates else None,
        max(dates).isoformat() if dates else None,
    )


def _report_date_bounds(reports: Iterable[dict[str, Any]]) -> tuple[str | None, str | None]:
    first: str | None = None
    last: str | None = None
    for report in reports:
        report_first = report.get("first_date")
        report_last = report.get("last_date")
        if isinstance(report_first, str) and report_first and (first is None or report_first < first):
            first = report_first
        if isinstance(report_last, str) and report_last and (last is None or report_last > last):
            last = report_last
    return first, last


def _row_datetime(row: dict[str, Any]) -> datetime | None:
    for key in ("end_time", "created", "timestamp", "date"):
        value = row.get(key)
        if not isinstance(value, str) or not value:
            continue
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            pass
        try:
            return datetime.strptime(value, "%Y-%m-%d %H:%M:%S UTC").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def _path_count(paths: Iterable[Path]) -> int:
    return sum(1 for path in paths if path.exists())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Materialize canonical export datasets")
    parser.add_argument(
        "dataset",
        nargs="?",
        choices=("all", "spotify", "reddit", "raindrop", "facebook-messenger"),
        default="all",
    )
    args = parser.parse_args(argv)
    if args.dataset == "all":
        report = materialize_all()
    elif args.dataset == "spotify":
        report = materialize_spotify()
    elif args.dataset == "reddit":
        report = materialize_reddit()
    elif args.dataset == "raindrop":
        report = materialize_raindrop()
    else:
        report = materialize_messenger()
    sys.stdout.write(json.dumps(report, indent=2, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
