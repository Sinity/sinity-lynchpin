"""Webhistory ingest pipeline — extract, dedup, merge.

Reads browser data from new sources (browser SQLite DBs, Takeout Chrome History
JSONs), normalizes to raw NDJSON, deduplicates against existing canonical
segments, and regenerates the merged ``full_history.ndjson``.

After this pipeline runs, the read-only ``lynchpin.sources.web`` functions
(``daily_browsing``, ``iter_gestalt_events``, etc.) naturally pick up the new
data from the canonical paths.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from ..core.cache import input_versions
from ..core.config import get_config
from ..core.errors import MaterializationError
from ..core.io import latest_mtime_iso
from ..core.primitives import date_to_dt_range, logical_date
from ..core.parse import as_local
from ..sources.browser_db import ChromiumVisit, iter_browser_db_visits
from ..sources.google_takeout import (
    discover_takeout_archives,
    iter_chrome_history_batches,
)
from ..sources.web import (
    WebHistoryVisit,
    iter_gestalt_events,
    iter_file_visits,
    payload_timestamp,
    normalize_url,
)
from .manifest_windows import merge_manifest_covered_dates
from ._manifest import (
    _read_manifest_dict,
    atomic_write_ndjson,
    atomic_write_text,
    guard_incremental_shrinkage,
    write_manifest,
)

logger = logging.getLogger(__name__)

# Default tolerance for dedup: ±30s catches Chrome recording the same
# page view multiple times (initial typed URL + redirect chain entries).
DEFAULT_DEDUP_TOLERANCE_S = 30
WEBHISTORY_FULL_HISTORY_SCHEMA_VERSION = 1
WEBHISTORY_CHROME_RETENTION_DAYS = 90
WEBHISTORY_SCHEDULE_MAX_AGE_HOURS = 48
WEBHISTORY_RUN_REPORT_NAME = "last_run.json"
# timestamp, url, title, native source tag, canonical segment path
WebHistoryRow = tuple[datetime, str, str, str, str]
_DATE_RANGE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})_to_(\d{4}-\d{2}-\d{2})")

# Canonical historical browser snapshots. Disk-image recovery directories are
# provenance only; ingestion reads from the webhistory ontology.
_HISTORICAL_BROWSER_DB_ROOTS: tuple[Path, ...] = (
    Path("/realm/activity/browser/history/browser-dbs/historical/windows_install_ezode"),
    Path("/realm/activity/browser/history/browser-dbs/historical/jbr_vhdx_michab"),
)

# ── extraction ────────────────────────────────────────────────────────


def _discover_browser_dbs() -> list[tuple[Path, str, str]]:
    """Return [(path, kind, label), ...] for all known browser SQLite DBs."""
    # Non-history DBs that share the "chrome"/"vivaldi" name prefix
    _NON_HISTORY = {"chrome_webdata.db", "vivaldi_webdata.db", "vivaldi_logindata.db",
                    "vivaldi_topsites.db", "vivaldi_favicons.db", "edge_webdata.db"}
    dbs: list[tuple[Path, str, str]] = []
    for root in _HISTORICAL_BROWSER_DB_ROOTS:
        if not root.is_dir():
            continue
        for p in root.iterdir():
            if not p.suffix == ".db":
                continue
            if p.name.lower() in _NON_HISTORY:
                continue
            name = p.name.lower()
            if "firefox" in name or name.startswith("ff_"):
                dbs.append((p, "firefox", f"browser_db:{p.name}"))
            elif any(k in name for k in ("chrome", "edge", "vivaldi", "chromium")):
                dbs.append((p, "chromium", f"browser_db:{p.name}"))
    return dbs


def _discover_takeout_chrome_archives() -> list[Path]:
    return list(discover_takeout_archives())


def _discover_manual_history_exports() -> list[Path]:
    """Return ad hoc browser history exports staged in the user's download dirs."""
    candidates: list[Path] = []
    for root in (
        Path.home() / "Downloads",
        Path.home() / "downloads",
        Path.home() / "Download",
        Path.home() / "download",
    ):
        if not root.is_dir():
            continue
        for name in ("history.json", "history.csv"):
            path = root / name
            if path.is_file():
                candidates.append(path)
    return candidates


def extract_browser_data(
    *,
    raw_dir: Path | None = None,
    dry_run: bool = False,
    start: date | None = None,
    end: date | None = None,
) -> list[dict[str, Any]]:
    """Extract visits from all new browser sources, write raw NDJSON to *raw_dir*.

    Supplying both date bounds selects only live profiles; historical sources
    are acquired only by the explicit unbounded route. Returns source reports.
    """
    cfg = get_config()
    raw_dir = raw_dir or cfg.webhistory_raw_dir
    raw_dir.mkdir(parents=True, exist_ok=True)

    bounded = start is not None and end is not None
    if (start is None) != (end is None) or (bounded and end <= start):
        raise MaterializationError(
            "webhistory",
            reason="live extraction requires an increasing half-open date window",
        )
    reports: list[dict[str, Any]] = []

    if not bounded:
        # Browser SQLite DBs
        for path, kind, label in _discover_browser_dbs():
            visits = list(iter_browser_db_visits(path, kind=kind, source_label=label))
            report = _write_raw_batch(raw_dir, path.name, visits, dry_run=dry_run)
            report["kind"] = kind
            reports.append(report)

    # Live Chromium-family profiles (Chrome retains only ~90 days of visits;
    # snapshotting them into raw on every ingest run is what makes the history
    # durable). The profile DB is locked while the browser runs, so extraction
    # reads a temp copy. Configure via LYNCHPIN_CHROME_PROFILE_DBS.
    from ..sources.chrome_profile import (
        discover_profile_history_dbs,
        snapshot_history_db,
    )

    timestamp_window: dict[str, datetime] = {}
    if start is not None and end is not None:
        lower, upper = date_to_dt_range(start, end - timedelta(days=1))
        timestamp_window = {"start": as_local(lower), "end": as_local(upper)}
    for path, profile_label in discover_profile_history_dbs():
        with snapshot_history_db(path) as snap:
            with snap.open("rb") as handle:
                snapshot_sha256 = hashlib.file_digest(handle, "sha256").hexdigest()
            visits = list(
                iter_browser_db_visits(
                    snap,
                    kind="chromium",
                    source_label=f"live_profile:{profile_label}",
                    **timestamp_window,
                )
            )
        report = _write_raw_batch(
            raw_dir,
            f"live_{profile_label.replace('/', '_')}_history",
            visits,
            dry_run=dry_run,
            snapshot_sha256=snapshot_sha256,
        )
        report["snapshot_sha256"] = snapshot_sha256
        report["kind"] = "live_profile"
        report["profile"] = profile_label
        report["source_path"] = str(path)
        reports.append(report)

    if not bounded:
        for batch in iter_chrome_history_batches():
            report = _write_raw_batch(
                raw_dir,
                f"{batch.archive.stem}_{Path(batch.member).name}",
                list(batch.visits),
                dry_run=dry_run,
            )
            report["kind"] = "takeout_chrome_archive"
            report["archive"] = str(batch.archive)
            report["member"] = batch.member
            reports.append(report)

        for path in _discover_manual_history_exports():
            visits = list(iter_file_visits(path))
            report = _write_raw_batch(
                raw_dir, f"manual_{path.name}", visits, dry_run=dry_run
            )
            report["kind"] = "manual_history_export"
            report["source_path"] = str(path)
            reports.append(report)

    return reports


def _write_raw_batch(
    raw_dir: Path,
    source_name: str,
    visits: list[WebHistoryVisit],
    *,
    dry_run: bool = False,
    snapshot_sha256: str | None = None,
) -> dict[str, Any]:
    """Write a batch of WebHistoryVisit objects as NDJSON to raw_dir."""
    if not visits:
        return {"source": source_name, "visits": 0, "path": None, "written": False}

    visits.sort(key=lambda v: v.timestamp)
    bounds = _visit_date_bounds([v.timestamp for v in visits])
    start = bounds["first_date"]
    end = bounds["last_date"]
    stem = source_name.rsplit(".", 1)[0]
    # Different observations can span the very same logical days. Never
    # replace an earlier live export, including the old four-field batches.
    suffix = f"_snapshot_{snapshot_sha256}" if snapshot_sha256 else ""
    out_path = raw_dir / f"{stem}_{start}_to_{end}{suffix}.ndjson"

    def raw_rows() -> Iterator[dict[str, object]]:
        for v in visits:
            row: dict[str, object] = {
                "iso_time": v.timestamp.isoformat(),
                "url": v.url,
                "title": v.title,
                "source": v.source,
            }
            if snapshot_sha256 and isinstance(v, ChromiumVisit):
                row.update(
                    snapshot_sha256=snapshot_sha256,
                    visit_time=v.visit_time,
                    visit_id=v.visit_id,
                    from_visit=v.from_visit,
                    opener_visit=v.opener_visit,
                )
            yield row

    if not dry_run:
        atomic_write_ndjson(
            out_path, raw_rows(), dumps=lambda row: json.dumps(row, ensure_ascii=False),
            preserve_unchanged=True,
        )

    return {
        "source": source_name,
        "visits": len(visits),
        "path": str(out_path),
        "start": start,
        "end": end,
        **bounds,
        "written": not dry_run,
    }


# ── dedup ─────────────────────────────────────────────────────────────


def _make_dedup_key(norm_url: str, ts: datetime) -> tuple[str, datetime]:
    """Canonical visit identity: (normalized URL, timestamp rounded to second).

    The observation source is deliberately not part of the identity. One
    browser visit is observed by many carriers (the live profile, successive
    Takeout archives, CSV and JSON copies of one manual export), and those
    carriers label it differently, so a source-keyed identity would re-admit
    every re-observation as a new visit. The kept row carries its source as
    provenance instead.
    """
    return (norm_url, ts.replace(microsecond=0))


def dedup_raw_files(
    *,
    raw_dir: Path | None = None,
    data_dir: Path | None = None,
    tolerance_seconds: int = DEFAULT_DEDUP_TOLERANCE_S,
    dry_run: bool = False,
    raw_paths: tuple[Path, ...] | None = None,
    start: date | None = None,
    end: date | None = None,
) -> list[dict[str, Any]]:
    """Dedup raw NDJSON files against existing canonical segments.

    For each raw file not yet represented in the canonical data_dir, deduplicates
    its events against the global seen-set and writes a ``_unique_`` segment.

    Returns a report list.
    """
    cfg = get_config()
    raw_dir = raw_dir or cfg.webhistory_raw_dir
    data_dir = data_dir or cfg.webhistory_dir
    data_dir.mkdir(parents=True, exist_ok=True)

    # Build seen-set from existing canonical segments
    seen: dict[tuple[str, datetime], bool] = {}
    if data_dir.is_dir():
        if start is not None and end is not None:
            # Adjacent logical days can contain a visit within dedup tolerance.
            paths = _candidate_segment_files(
                data_dir, start=start - timedelta(days=1), end=end + timedelta(days=1)
            )
            lower, upper = map(
                as_local, date_to_dt_range(start, end - timedelta(days=1))
            )
            lower -= timedelta(seconds=tolerance_seconds)
            upper += timedelta(seconds=tolerance_seconds)
            visits = (
                visit
                for path in paths
                for visit in iter_file_visits(path)
                if lower <= visit.timestamp < upper
            )
        else:
            visits = iter_gestalt_events(data_dir)
        for visit in visits:
            key = _make_dedup_key(normalize_url(visit.url), visit.timestamp)
            seen[key] = True

    reports: list[dict[str, Any]] = []
    if not raw_dir.is_dir():
        return reports

    for raw_path in sorted(raw_paths if raw_paths is not None else raw_dir.iterdir()):
        if raw_path.suffix not in (".json", ".csv", ".ndjson", ".jsonl"):
            continue
        if "_unique_" in raw_path.name:
            continue

        logger.debug("dedup: %s", raw_path.name)
        visits = list(iter_file_visits(raw_path))

        if not visits:
            continue

        unique: list[WebHistoryVisit] = []
        duplicates = 0
        for v in visits:
            norm = normalize_url(v.url)
            base = v.timestamp.replace(microsecond=0)
            is_dup = False
            for delta in range(-tolerance_seconds, tolerance_seconds + 1):
                key = (norm, base + timedelta(seconds=delta))
                if key in seen:
                    duplicates += 1
                    is_dup = True
                    break
            if is_dup:
                continue
            seen[(norm, base)] = True
            unique.append(v)

        if not unique:
            reports.append(
                {
                    "file": str(raw_path),
                    "unique": 0,
                    "duplicates": duplicates,
                    "kept_path": None,
                }
            )
            continue

        unique.sort(key=lambda v: v.timestamp)
        bounds = _visit_date_bounds([v.timestamp for v in unique])
        start = bounds["first_date"]
        end = bounds["last_date"]
        # The canonical name already has its own content digest. Carrying
        # both digests can exceed the filesystem component length.
        stem = re.sub(r"_snapshot_[0-9a-f]{64}$", "", raw_path.stem).rsplit(".", 1)[0]
        # Date bounds are not a content identity: a later live snapshot can
        # contain new visits on exactly the same dates. Never overwrite the
        # earlier subset that still contributes retained canonical history.
        def serialized_rows() -> Iterator[str]:
            for visit in unique:
                yield json.dumps(
                    {
                        "iso_time": visit.timestamp.isoformat(),
                        "url": visit.url,
                        "title": visit.title,
                        "source": visit.source,
                    },
                    ensure_ascii=False,
                )

        digest = hashlib.sha256()
        for row in serialized_rows():
            digest.update((row + "\n").encode("utf-8"))
        out_path = (
            data_dir / f"{stem}_unique_{start}_to_{end}_{digest.hexdigest()}.ndjson"
        )

        if not dry_run:
            atomic_write_ndjson(out_path, serialized_rows(), dumps=str)

        reports.append(
            {
                "file": str(raw_path),
                "unique": len(unique),
                "duplicates": duplicates,
                "kept_path": str(out_path),
                "start": start,
                "end": end,
                **bounds,
            }
        )

    return reports


# ── merge ─────────────────────────────────────────────────────────────


def build_full_history(
    *,
    data_dir: Path | None = None,
    output: Path | None = None,
    tolerance_seconds: int = DEFAULT_DEDUP_TOLERANCE_S,
    dry_run: bool = False,
    start: date | None = None,
    end: date | None = None,
) -> dict[str, Any]:
    """Merge all canonical (``_unique_``) segments into ``full_history.ndjson``.

    Re-applies the same dedup logic cross-segment so that overlapping exports
    don't produce duplicate entries in the merged output.
    """
    if (start is None) != (end is None):
        raise MaterializationError("webhistory", reason="webhistory materialization requires both start and end")
    if start is not None and end is not None and end <= start:
        raise MaterializationError("webhistory", reason="webhistory materialization end must be after start")
    cfg = get_config()
    data_dir = data_dir or cfg.webhistory_dir
    output = output or cfg.webhistory_ndjson or Path(str(cfg.webhistory_raw_dir).replace("/raw", "/derived")) / "full_history.ndjson"

    if not data_dir.is_dir():
        return {"output": str(output), "row_count": 0, "duplicate_count": 0, "skipped": True}
    excluded_outputs = {output, full_history_manifest_path(output)}
    if cfg.webhistory_ndjson is not None:
        excluded_outputs.update((cfg.webhistory_ndjson, full_history_manifest_path(cfg.webhistory_ndjson)))
    all_input_files = tuple(
        path for path in _candidate_segment_files(data_dir, start=None, end=None)
        if path not in excluded_outputs
    )
    initial_input_versions = input_versions(all_input_files)
    if start is not None and end is not None:
        expanded = _window_inputs_range(
            _read_manifest_dict(full_history_manifest_path(output)),
            initial_input_versions,
            start=start,
            end=end,
        )
        if expanded is None:
            raise MaterializationError(
                "webhistory",
                reason="input history is unverified; a full rebuild is required before bounded refresh",
            )
        start, end = expanded
    input_files = tuple(
        path for path in _candidate_segment_files(data_dir, start=start, end=end)
        if path not in excluded_outputs
    )

    segment_visits = _load_segment_visits(input_files, start=start, end=end)
    if start is not None and end is not None:
        visits = [
            row
            for row in _load_existing_full_history(output)
            if not (start <= logical_date(row[0]) < end)
        ]
        visits.extend(segment_visits)
        covered_dates = _merge_covered_dates(
            manifest=full_history_manifest_path(output),
            rows=visits,
            start=start,
            end=end,
        )
    else:
        visits = segment_visits
        covered_dates = tuple(sorted({logical_date(timestamp) for timestamp, _url, _title, _source, _path in visits}))

    visits.sort(key=lambda item: item[0])

    if not dry_run:
        output.parent.mkdir(parents=True, exist_ok=True)

    seen: dict[tuple[str, datetime], bool] = {}
    row_count = 0
    duplicate_count = 0
    output_source_counts: dict[str, int] = {}

    def deduplicated_rows():
        nonlocal duplicate_count, row_count
        for timestamp, url, title, source, _path in visits:
            norm = normalize_url(url)
            base = timestamp.replace(microsecond=0)
            is_dup = False
            for delta in range(-tolerance_seconds, tolerance_seconds + 1):
                key = (norm, base + timedelta(seconds=delta))
                if key in seen:
                    is_dup = True
                    duplicate_count += 1
                    break
            if is_dup:
                continue
            seen[(norm, base)] = True
            row_count += 1
            output_source_counts[source] = output_source_counts.get(source, 0) + 1
            yield {
                "url": url,
                "title": title,
                "norm": norm,
                "source": source,
                "iso_time": timestamp.isoformat(),
            }

        if not dry_run and start is not None and end is not None:
            guard_incremental_shrinkage(
                full_history_manifest_path(output),
                row_count,
                dataset="webhistory.full_history",
            )

        # Finish the input guard before atomic_write_ndjson publishes its
        # temporary file, so a refused source race retains the serving pair.
        if not dry_run and input_versions(all_input_files) != initial_input_versions:
            raise MaterializationError("webhistory", reason="source segments changed during materialization")

    if dry_run:
        for _row in deduplicated_rows():
            pass
    else:
        atomic_write_ndjson(
            output,
            deduplicated_rows(),
            dumps=lambda row: json.dumps(row, ensure_ascii=False),
        )

    report: dict[str, Any] = {
        "output": str(output),
        "input_visits": len(segment_visits),
        "row_count": row_count,
        "duplicate_count": duplicate_count,
        "dry_run": dry_run,
        "dedup_tolerance_seconds": tolerance_seconds,
        "segments": _segment_inventory_from_visits(segment_visits),
        "source_counts": dict(sorted(output_source_counts.items())),
        "covered_dates": [day.isoformat() for day in covered_dates],
        "covered_date_count": len(covered_dates),
        "window_start": start.isoformat() if start is not None else None,
        "window_end": end.isoformat() if end is not None else None,
        "window_semantics": "start inclusive, end exclusive" if start is not None and end is not None else None,
    }
    input_source_counts: dict[str, int] = {}
    for _timestamp, _url, _title, source, _path in segment_visits:
        input_source_counts[source] = input_source_counts.get(source, 0) + 1
    report["input_source_counts"] = dict(sorted(input_source_counts.items()))
    report["source_duplicate_counts"] = {
        source: max(count - output_source_counts.get(source, 0), 0)
        for source, count in sorted(input_source_counts.items())
    }
    if covered_dates:
        report["first_date"] = covered_dates[0].isoformat()
        report["last_date"] = covered_dates[-1].isoformat()
        report["date_boundary"] = "logical_06:00_local"
    if visits:
        report["first_visit_at"] = visits[0][0].isoformat()
        report["last_visit_at"] = visits[-1][0].isoformat()
        report.update(
            {
                key: value
                for key, value in _visit_date_bounds([timestamp for timestamp, _url, _title, _source, _path in visits]).items()
                if key not in {"first_date", "last_date"}
            }
        )
    report["segment_count"] = len(input_files)
    report["input_files"] = [str(path) for path in all_input_files]
    report["input_file_count"] = len(all_input_files)
    report["input_latest_mtime"] = latest_mtime_iso(all_input_files)
    report["input_versions"] = initial_input_versions

    if not dry_run:
        _write_full_history_manifest(output, report)

    return report


def _window_inputs_range(
    previous: dict[str, Any],
    current_versions: list[dict[str, Any]],
    *,
    start: date,
    end: date,
) -> tuple[date, date] | None:
    previous_versions = previous.get("input_versions")
    if not isinstance(previous_versions, list):
        return None
    old = {
        item["path"]: item
        for item in previous_versions
        if isinstance(item, dict) and isinstance(item.get("path"), str)
    }
    if len(old) != len(previous_versions):
        return None
    current = {item["path"]: item for item in current_versions}
    effective_start, effective_end = start, end
    for path in old.keys() | current.keys():
        if old.get(path) == current.get(path):
            continue
        bounds = _segment_file_bounds(Path(path))
        if bounds is None:
            return None
        effective_start = min(effective_start, bounds[0])
        effective_end = max(effective_end, bounds[1] + timedelta(days=1))
    return effective_start, effective_end


def _load_segment_visits(
    paths: tuple[Path, ...],
    *,
    start: date | None,
    end: date | None,
) -> list[WebHistoryRow]:
    visits: list[WebHistoryRow] = []
    for path in paths:
        for visit in iter_file_visits(path):
            day = logical_date(visit.timestamp)
            if start is not None and end is not None and not (start <= day < end):
                continue
            visits.append((visit.timestamp, visit.url, visit.title, visit.source, str(path)))
    return visits


def _existing_full_history_rows(path: Path) -> Iterator[WebHistoryRow]:
    if not path.exists():
        return
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError as exc:
                raise MaterializationError(
                    "webhistory", reason="canonical history contains malformed JSON"
                ) from exc
            if not isinstance(payload, dict):
                raise MaterializationError(
                    "webhistory", reason="canonical history contains a non-object row"
                )
            timestamp = payload_timestamp(payload)
            if timestamp is None:
                raise MaterializationError(
                    "webhistory",
                    reason="canonical history contains an invalid timestamp",
                )
            yield (
                timestamp,
                str(payload.get("url") or ""),
                str(payload.get("title") or ""),
                str(payload.get("source") or path),
                str(path),
            )


def _load_existing_full_history(path: Path) -> list[WebHistoryRow]:
    return list(_existing_full_history_rows(path))


def _candidate_segment_files(data_dir: Path, *, start: date | None, end: date | None) -> list[Path]:
    files = _canonical_segment_files(data_dir)
    if start is None or end is None:
        return files
    candidates: list[Path] = []
    for path in files:
        bounds = _segment_file_bounds(path)
        if bounds is None:
            candidates.append(path)
            continue
        first, last = bounds
        if first < end and last + timedelta(days=1) > start:
            candidates.append(path)
    return candidates


def _segment_file_bounds(path: Path) -> tuple[date, date] | None:
    matches = _DATE_RANGE_RE.findall(path.stem)
    if not matches:
        return None
    first_raw, last_raw = matches[-1]
    try:
        return date.fromisoformat(first_raw), date.fromisoformat(last_raw)
    except ValueError:
        return None


def _merge_covered_dates(
    *,
    manifest: Path,
    rows: list[WebHistoryRow],
    start: date,
    end: date,
) -> tuple[date, ...]:
    logical_dates = [logical_date(timestamp) for timestamp, _url, _title, _source, _path in rows]
    return merge_manifest_covered_dates(
        manifest=manifest,
        observed_dates=logical_dates,
        start=start,
        end=end,
        verified_bounds=(min(logical_dates), max(logical_dates)) if logical_dates else None,
    )


def _segment_inventory_from_visits(
    visits: list[WebHistoryRow],
) -> list[dict[str, Any]]:
    by_path: dict[str, dict[str, Any]] = {}
    for timestamp, _url, _title, _source, path in visits:
        row = by_path.setdefault(
            path,
            {
                "path": path,
                "input_visit_count": 0,
                "first_visit_at": timestamp.isoformat(),
                "last_visit_at": timestamp.isoformat(),
            },
        )
        row["input_visit_count"] += 1
        if timestamp.isoformat() < row["first_visit_at"]:
            row["first_visit_at"] = timestamp.isoformat()
        if timestamp.isoformat() > row["last_visit_at"]:
            row["last_visit_at"] = timestamp.isoformat()
    return [by_path[path] for path in sorted(by_path)]


def _canonical_segment_files(data_dir: Path) -> list[Path]:
    if not data_dir.is_dir():
        return []
    return [
        *sorted(data_dir.glob("*.jsonl")),
        *sorted(data_dir.glob("*.ndjson")),
        *sorted(data_dir.glob("*.json")),
        *sorted(data_dir.glob("*.csv")),
    ]


def full_history_manifest_path(output: Path | None = None) -> Path:
    if output is not None:
        target = output
    else:
        cfg = get_config()
        target = cfg.webhistory_ndjson or Path(str(cfg.webhistory_raw_dir).replace("/raw", "/derived")) / "full_history.ndjson"
    return target.with_name(f"{target.stem}.manifest.json")


def _write_full_history_manifest(output: Path, report: dict[str, Any]) -> None:
    manifest = {
        "dataset": "webhistory.full_history",
        "schema_version": WEBHISTORY_FULL_HISTORY_SCHEMA_VERSION,
        "materialized_path": str(output),
        **report,
    }
    write_manifest(full_history_manifest_path(output), manifest)


def _visit_date_bounds(timestamps: list[datetime]) -> dict[str, str]:
    """Return logical coverage bounds plus raw timestamp-date diagnostics."""
    logical_dates = [logical_date(timestamp) for timestamp in timestamps]
    return {
        "first_date": min(logical_dates).isoformat(),
        "last_date": max(logical_dates).isoformat(),
        "first_timestamp_date": min(timestamps).date().isoformat(),
        "last_timestamp_date": max(timestamps).date().isoformat(),
        "date_boundary": "logical_06:00_local",
    }


# ── orchestration ─────────────────────────────────────────────────────


def _bounded_baseline(
    data_dir: Path, output: Path
) -> tuple[tuple[Path, ...], list[dict[str, Any]], list[dict[str, Any]]]:
    """Require an unchanged retained canonical base before any live writes."""
    manifest_path = full_history_manifest_path(output)
    manifest = _read_manifest_dict(manifest_path)
    paths = tuple(
        path
        for path in _candidate_segment_files(data_dir, start=None, end=None)
        if path not in {output, manifest_path}
    )
    versions = input_versions(paths)
    if (
        not output.is_file()
        or manifest.get("schema_version") != WEBHISTORY_FULL_HISTORY_SCHEMA_VERSION
        or manifest.get("input_versions") != versions
        or any(row.get("stat") is None for row in versions)
    ):
        raise MaterializationError(
            "webhistory",
            reason="retained canonical history inputs are unverified or changed; run explicit merge-only repair before live maintenance",
        )
    base_versions = input_versions((output, manifest_path))
    count = sum(1 for _ in _existing_full_history_rows(output))
    if (
        count != manifest.get("row_count")
        or input_versions((output, manifest_path)) != base_versions
    ):
        raise MaterializationError(
            "webhistory", reason="canonical history differs from its retained manifest"
        )
    return paths, versions, base_versions


def run(
    *,
    raw_dir: Path | None = None,
    data_dir: Path | None = None,
    output: Path | None = None,
    tolerance_seconds: int = DEFAULT_DEDUP_TOLERANCE_S,
    dry_run: bool = False,
    start: date | None = None,
    end: date | None = None,
    report_dir: Path | None = None,
) -> dict[str, Any]:
    """Acquire browser visits, deduplicate, and merge canonical history.

    A bounded request acquires only the live profiles in that logical window.
    Historical databases, archives and manual exports require explicit unbounded
    acquisition; their already-canonical contributions remain in the merge.
    """
    if (start is None) != (end is None) or (
        start is not None and end is not None and end <= start
    ):
        raise MaterializationError(
            "webhistory",
            reason="webhistory materialization requires an increasing half-open date window",
        )
    cfg = get_config()
    raw_dir = raw_dir or cfg.webhistory_raw_dir
    data_dir = data_dir or cfg.webhistory_dir
    output = output or cfg.webhistory_ndjson or Path(str(raw_dir).replace("/raw", "/derived")) / "full_history.ndjson"
    bounded = start is not None and end is not None
    started_at = datetime.now(timezone.utc)
    try:
        baseline = _bounded_baseline(data_dir, output) if bounded else None
        # 1. Extract new browser data → raw NDJSON
        extract_reports = extract_browser_data(
            raw_dir=raw_dir,
            dry_run=dry_run,
            **({"start": start, "end": end} if bounded else {}),
        )
        total_extracted = sum(r["visits"] for r in extract_reports)

        # 2. Dedup → canonical segments
        dedup_reports = dedup_raw_files(
            raw_dir=raw_dir,
            data_dir=data_dir,
            tolerance_seconds=tolerance_seconds,
            dry_run=dry_run,
            **(
                {
                    "raw_paths": tuple(
                        Path(row["path"])
                        for row in extract_reports
                        if row.get("path") and row.get("written")
                    ),
                    "start": start,
                    "end": end,
                }
                if bounded
                else {}
            ),
        )
        if baseline is not None:
            paths, versions, base_versions = baseline
            allowed = set(paths) | {
                Path(row["kept_path"]) for row in dedup_reports if row.get("kept_path")
            }
            current = {
                path
                for path in _candidate_segment_files(data_dir, start=None, end=None)
                if path not in {output, full_history_manifest_path(output)}
            }
            if (
                input_versions(paths) != versions
                or current != allowed
                or input_versions((output, full_history_manifest_path(output)))
                != base_versions
            ):
                raise MaterializationError(
                    "webhistory",
                    reason="canonical history changed during live acquisition; previous merged history retained",
                )
        total_unique = sum(r["unique"] for r in dedup_reports)

        # 3. Regenerate merged full_history.ndjson
        merge_report = build_full_history(
            data_dir=data_dir,
            output=output,
            tolerance_seconds=tolerance_seconds,
            dry_run=dry_run,
            start=start,
            end=end,
        )

        report = {
            "status": "dry_run" if dry_run else "ok",
            "started_at": started_at.isoformat(),
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "chrome_retention_days": WEBHISTORY_CHROME_RETENTION_DAYS,
            "recoverable_window_start": (
                started_at - timedelta(days=WEBHISTORY_CHROME_RETENTION_DAYS)
            ).isoformat(),
            "recoverable_window_end": started_at.isoformat(),
            "extract": {
                "sources": len(extract_reports),
                "total_visits": total_extracted,
                "details": extract_reports,
            },
            "dedup": {
                "files_processed": len(dedup_reports),
                "total_unique": total_unique,
                "details": dedup_reports,
            },
            "merge": merge_report,
            "dry_run": dry_run,
            "archive_acquisition": {
                "status": "not_admitted" if bounded else "explicit_import",
                "reason": "bounded maintenance retains canonical contributions; raw historical inputs are not inspected or admitted"
                if bounded
                else "explicit unbounded source acquisition",
            },
        }
    except Exception as exc:
        _write_run_report(
            report_dir or get_config().webhistory_report_dir,
            {
                "status": "failed",
                "started_at": started_at.isoformat(),
                "finished_at": datetime.now(timezone.utc).isoformat(),
                "chrome_retention_days": WEBHISTORY_CHROME_RETENTION_DAYS,
                "recoverable_window_start": (
                    started_at - timedelta(days=WEBHISTORY_CHROME_RETENTION_DAYS)
                ).isoformat(),
                "recoverable_window_end": started_at.isoformat(),
                "error_type": type(exc).__name__,
                "error": str(exc),
            },
        )
        raise

    if not dry_run:
        _write_run_report(report_dir or get_config().webhistory_report_dir, report)
    return report


def webhistory_run_report_path(report_dir: Path | None = None) -> Path:
    """Return the receipt path used by the scheduled extraction."""
    return (report_dir or get_config().webhistory_report_dir) / WEBHISTORY_RUN_REPORT_NAME


def _write_run_report(report_dir: Path, report: dict[str, Any]) -> None:
    report_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_text(
        webhistory_run_report_path(report_dir),
        json.dumps(report, indent=2, sort_keys=True) + "\n",
    )


def webhistory_schedule_status(
    *,
    report_dir: Path | None = None,
    now: datetime | None = None,
    max_age_hours: float = WEBHISTORY_SCHEDULE_MAX_AGE_HOURS,
) -> dict[str, Any]:
    """Describe whether the scheduled extraction has run recently."""
    path = webhistory_run_report_path(report_dir)
    current = now or datetime.now(timezone.utc)
    status: dict[str, Any] = {
        "status": "missing",
        "report_path": str(path),
        "max_age_hours": max_age_hours,
        "chrome_retention_days": WEBHISTORY_CHROME_RETENTION_DAYS,
        "recoverable_window_start": (
            current - timedelta(days=WEBHISTORY_CHROME_RETENTION_DAYS)
        ).isoformat(),
        "recoverable_window_end": current.isoformat(),
    }
    if not path.exists():
        status["reason"] = "no extraction run receipt exists"
        return status
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        finished_at = datetime.fromisoformat(str(payload["finished_at"]))
    except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        status.update({"status": "invalid", "reason": f"invalid extraction run receipt: {exc}"})
        return status
    age_hours = (current - finished_at.astimezone(timezone.utc)).total_seconds() / 3600
    status.update(
        {
            "last_run_status": payload.get("status"),
            "last_finished_at": finished_at.isoformat(),
            "age_hours": age_hours,
            "recoverable_window_start": payload.get("recoverable_window_start", status["recoverable_window_start"]),
            "recoverable_window_end": payload.get("recoverable_window_end", status["recoverable_window_end"]),
        }
    )
    if payload.get("status") != "ok":
        status["status"] = "failed"
        status["reason"] = payload.get("error", "last extraction did not complete successfully")
    elif age_hours > max_age_hours:
        status["status"] = "missed"
        status["reason"] = f"last successful extraction is {age_hours:.1f} hours old"
    else:
        status["status"] = "ok"
    return status


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Materialize canonical webhistory products")
    parser.add_argument("--dry-run", action="store_true", help="report work without writing outputs")
    parser.add_argument("--raw-dir", type=Path, default=None)
    parser.add_argument("--data-dir", type=Path, default=None)
    parser.add_argument("--output", type=Path, default=None)
    parser.add_argument("--tolerance-seconds", type=int, default=DEFAULT_DEDUP_TOLERANCE_S)
    parser.add_argument("--merge-only", action="store_true", help="merge retained canonical segments without raw browser extraction; requires explicit output")
    parser.add_argument("--start", type=date.fromisoformat)
    parser.add_argument("--end", type=date.fromisoformat)
    parser.add_argument(
        "--recent-days",
        type=int,
        default=None,
        help="bounded acquisition of the trailing N logical days through tomorrow; replaces --start/--end",
    )
    parser.add_argument(
        "--check-freshness",
        action="store_true",
        help="report and validate the scheduled extraction receipt without extracting",
    )
    parser.add_argument("--max-age-hours", type=float, default=WEBHISTORY_SCHEDULE_MAX_AGE_HOURS)
    parser.add_argument("--report-dir", type=Path, default=None)
    args = parser.parse_args(argv)
    if args.recent_days is not None:
        if args.start is not None or args.end is not None or args.recent_days < 1:
            parser.error("--recent-days takes a positive count and replaces --start/--end")
        args.end = logical_date(datetime.now().astimezone()) + timedelta(days=1)
        args.start = args.end - timedelta(days=args.recent_days + 1)
    if args.check_freshness:
        status = webhistory_schedule_status(
            report_dir=args.report_dir,
            max_age_hours=args.max_age_hours,
        )
        sys.stdout.write(json.dumps(status, indent=2, sort_keys=True) + "\n")
        return 0 if status["status"] == "ok" else 1
    if args.merge_only:
        if args.output is None:
            parser.error("--merge-only requires --output")
        report = build_full_history(
            data_dir=args.data_dir, output=args.output,
            tolerance_seconds=args.tolerance_seconds, dry_run=args.dry_run,
            start=args.start, end=args.end,
        )
        sys.stdout.write(json.dumps(report, indent=2, sort_keys=True) + "\n")
        return 0
    report = run(
        raw_dir=args.raw_dir,
        data_dir=args.data_dir,
        output=args.output,
        tolerance_seconds=args.tolerance_seconds,
        dry_run=args.dry_run,
        start=args.start,
        end=args.end,
        report_dir=args.report_dir,
    )
    sys.stdout.write(json.dumps(report, indent=2, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
