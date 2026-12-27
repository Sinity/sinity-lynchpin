"""Keylog source.

Key events, text-shape metadata, and optional snapshot text are exposed through
separate APIs so callers can choose the product they actually need.
"""

from __future__ import annotations

from functools import lru_cache
from bisect import bisect_left
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from collections import Counter
from collections.abc import Callable, Iterable
import hashlib
from itertools import groupby
import json
import logging
from pathlib import Path
from typing import Any, Iterator, Optional, TypeVar

from ..core.config import get_config
from ..core.coverage import CoverageBounds
from ..core.parse import as_local, iter_dates, parse_datetime
from ..core.primitives import _instant, date_to_dt_range
from ..core.primitives import logical_date
from ..core.input_snapshot import read_input_path
from ..core.source import read_jsonl_with

logger = logging.getLogger(__name__)
_Row = TypeVar("_Row")

__all__ = [
    "KeylogEvent",
    "KeylogAnalysisTail",
    "KeylogDayActivity",
    "KeylogTextSnapshot",
    "log_files",
    "events",
    "text_snapshots",
    "keypresses",
    "keypress_timestamps",
    "keypress_count",
    "has_coverage",
    "daily_activity",
    "drop_unrecorded_days",
    "coverage_bounds",
    "KeylogInputTrace",
    "KeylogFileRead",
    "read_input_trace",
]


@dataclass(frozen=True)
class KeylogEvent:
    ts: datetime
    event: str
    session: str | None
    window: str | None
    keycode: str | None
    changed: bool | None
    modifiers: tuple[str, ...] = ()
    code: str | None = None
    value: int | None = None
    modifier_state_known: bool = False
    has_clipboard: bool = False
    source_path: str | None = None
    source_line: int | None = None


@dataclass(frozen=True)
class _KeylogAnalysisRecord:
    ts: datetime
    event: str
    keycode: str | None
    changed: bool | None
    modifiers: tuple[str, ...]
    text: str | None


@dataclass(frozen=True)
class KeylogDayActivity:
    date: date
    event_count: int
    keypress_count: int
    changed_keypress_count: int
    session_count: int
    first_ts: datetime | None
    last_ts: datetime | None


@dataclass(frozen=True)
class KeylogTextSnapshot:
    ts: datetime
    event: str
    session: str | None
    window: str | None
    text: str


def _logs_root() -> Path:
    return get_config().keylog_root / "logs"


def pin_keylog_logs() -> None:
    """Cut the keylog day files for the current operation.

    The tap appends to the current UTC day's file (and may still flush the
    previous one around midnight); those are pinned at their length, every
    other day file must stay unchanged.
    """
    from ..core.input_snapshot import current_input_snapshot

    snapshot = current_input_snapshot()
    if snapshot is None:
        return
    keyboard = tuple(log_files(ensure=False))
    observed = snapshot.observed_at.astimezone(UTC).date()
    # The day may roll over between the cut and this pin.
    open_dates = {day.isoformat() for day in (observed - timedelta(days=1), observed, datetime.now(UTC).date())}
    open_keyboard = tuple(path for path in keyboard if path.stem in open_dates)
    snapshot.pin_collection(_logs_root(), keyboard, append_only=open_keyboard)


def _ensure_keylog_materialized(*, start: date | None = None, end: date | None = None) -> None:
    from ..materialization import ensure_materialized

    window = (start, end + timedelta(days=1)) if start is not None and end is not None else None
    ensure_materialized("keylog", cfg=get_config(), window=window)


def _date_from_name(path: Path) -> date | None:
    try:
        return date.fromisoformat(path.stem)
    except ValueError:
        return None


@lru_cache(maxsize=8)
def _indexed_log_files(root: str, signature: tuple[int, int] | None) -> tuple[tuple[date, Path], ...]:
    _ = signature
    path = Path(root)
    if not path.exists():
        return ()
    rows = []
    for item in path.glob("*.jsonl"):
        d = _date_from_name(item)
        if d is not None:
            rows.append((d, item))
    return tuple(sorted(rows, key=lambda row: row[0]))


def _log_dir_signature(root: Path) -> tuple[int, int] | None:
    try:
        stat = root.stat()
    except OSError:
        return None
    return stat.st_mtime_ns, sum(1 for _ in root.glob("*.jsonl"))


def log_files(
    *,
    start: Optional[date] = None,
    end: Optional[date] = None,
    ensure: bool = True,
    root: Path | None = None,
) -> list[Path]:
    if ensure:
        _ensure_keylog_materialized(start=start, end=end)
    root = root or _logs_root()
    files = []
    from ..core.input_snapshot import pinned_collection

    pinned = pinned_collection(root)
    indexed = (_indexed_log_files(str(root), _log_dir_signature(root)) if pinned is None
               else tuple((date.fromisoformat(path.stem), path) for path in pinned))
    for d, path in indexed:
        if start and d < start:
            continue
        if end and d > end:
            continue
        files.append(path)
    return sorted(files)


def _candidate_files(start: datetime, end: datetime, *, ensure: bool = True) -> list[Path]:
    # Files are named by the UTC log date, while callers usually pass local
    # datetimes. Pad by one day so midnight-adjacent local intervals still see
    # the corresponding UTC file.
    s = as_local(start).date() - timedelta(days=1)
    e = as_local(end).date() + timedelta(days=1)
    return log_files(start=s, end=e, ensure=ensure)


def events(
    *,
    start: datetime,
    end: datetime,
    kinds: Optional[set[str]] = None,
    ensure: bool = True,
) -> Iterator[KeylogEvent]:
    start_local = as_local(start)
    end_local = as_local(end)
    def _hydrate(rec: dict[str, Any]) -> KeylogEvent | None:
        kind = str(rec.get("event") or "")
        if kinds is not None and kind not in kinds:
            return None
        ts = parse_datetime(rec.get("ts"))
        if ts is None:
            return None
        ts_local = as_local(ts)
        if _instant(ts_local) < _instant(start_local) or _instant(ts_local) >= _instant(end_local):
            return None
        return KeylogEvent(
            ts=ts_local,
            event=kind,
            session=rec.get("session"),
            window=rec.get("window"),
            keycode=rec.get("keycode"),
            changed=rec.get("changed") if isinstance(rec.get("changed"), bool) else None,
            modifiers=_modifier_state(rec),
            code=rec.get("code"),
            value=rec.get("value") if type(rec.get("value")) is int else None,
            modifier_state_known=_modifier_state_known(rec),
            has_clipboard=isinstance(rec.get("clipboard"), str),
        )

    for path in _candidate_files(start_local, end_local, ensure=ensure):
        yield from read_jsonl_with(path, _hydrate, source_name="keylog")


def _analysis_records(
    *,
    start: datetime,
    end: datetime,
    ensure: bool = True,
) -> Iterator[_KeylogAnalysisRecord]:
    """Yield the analysis-only union of press metadata and snapshot text."""

    start_local = as_local(start)
    end_local = as_local(end)

    def _hydrate(rec: dict[str, Any]) -> _KeylogAnalysisRecord | None:
        record = _analysis_record(rec)
        if record is None:
            return None
        if _instant(record.ts) < _instant(start_local) or _instant(record.ts) >= _instant(end_local):
            return None
        return record

    for path in _candidate_files(start_local, end_local, ensure=ensure):
        yield from read_jsonl_with(path, _hydrate, source_name="keylog")


def _analysis_record(rec: dict[str, Any]) -> _KeylogAnalysisRecord | None:
    ts = parse_datetime(rec.get("ts"))
    if ts is None:
        return None
    return _KeylogAnalysisRecord(
        ts=as_local(ts),
        event=str(rec.get("event") or ""),
        keycode=rec.get("keycode"),
        changed=rec.get("changed") if isinstance(rec.get("changed"), bool) else None,
        modifiers=_modifier_state(rec),
        text=_text_payload(rec),
    )


class KeylogAnalysisTail:
    """Analysis records appended to one raw day file after a byte offset.

    Raw day files are append-only, so a refresh that remembers how far it read
    only needs the bytes written since. Iteration advances ``offset`` past every
    complete line, including unparseable ones, which a full read skips as well.
    A final line without its newline is consumed only when it is already a
    complete JSON object; otherwise the writer is mid-line and the next refresh
    reads it again from the same offset.
    """

    def __init__(self, path: Path, offset: int = 0) -> None:
        self.path = path
        self.offset = offset

    def __iter__(self) -> Iterator[_KeylogAnalysisRecord]:
        with read_input_path(self.path).open("rb") as stream:
            stream.seek(self.offset)
            for raw in stream:
                complete = raw.endswith(b"\n")
                payload: Any = None
                parsed = False
                if raw.strip():
                    try:
                        payload = json.loads(raw)
                        parsed = True
                    except ValueError as exc:
                        if complete:
                            logger.warning(
                                "keylog %s: unparseable JSON at byte %d: %s", self.path.name, self.offset, exc
                            )
                if not complete and not isinstance(payload, dict):
                    return
                line_offset = self.offset
                self.offset += len(raw)
                if not parsed:
                    continue
                if not isinstance(payload, dict):
                    logger.warning("keylog %s: JSON at byte %d is not an object", self.path.name, line_offset)
                    continue
                try:
                    record = _analysis_record(payload)
                except Exception as exc:  # noqa: BLE001 - a full read skips the same lines
                    logger.warning("keylog %s: record at byte %d failed: %s", self.path.name, line_offset, exc)
                    continue
                if record is not None:
                    yield record


def keypresses(*, start: datetime, end: datetime, ensure: bool = True) -> list[KeylogEvent]:
    return list(events(start=start, end=end, kinds={"press"}, ensure=ensure))


def _modifier_state(rec: dict[str, Any]) -> tuple[str, ...]:
    for key in ("modifiers", "active_modifiers", "pressed_modifiers", "modifier_state", "mods"):
        raw = rec.get(key)
        values = _modifier_values(raw)
        if values:
            return values
    return ()


def _modifier_state_known(rec: dict[str, Any]) -> bool:
    return any(
        isinstance(rec.get(key), (str, list, tuple, dict))
        for key in ("modifiers", "active_modifiers", "pressed_modifiers", "modifier_state", "mods")
    )


def _modifier_values(raw: Any) -> tuple[str, ...]:
    if raw in (None, "", False):
        return ()
    tokens: list[str] = []
    if isinstance(raw, str):
        tokens.extend(raw.replace("+", " ").replace(",", " ").split())
    elif isinstance(raw, dict):
        tokens.extend(str(key) for key, value in raw.items() if value)
    elif isinstance(raw, (list, tuple, set)):
        tokens.extend(str(value) for value in raw)
    else:
        return ()
    modifiers = [_normalize_modifier_token(token) for token in tokens]
    return tuple(sorted({modifier for modifier in modifiers if modifier is not None}))


def _normalize_modifier_token(token: str) -> str | None:
    value = token.strip().upper()
    if not value:
        return None
    value = value.removeprefix("KEY_")
    aliases = {
        "LEFTMETA": "SUPER",
        "RIGHTMETA": "SUPER",
        "META": "SUPER",
        "WIN": "SUPER",
        "LOGO": "SUPER",
        "SUPER": "SUPER",
        "LEFTSHIFT": "SHIFT",
        "RIGHTSHIFT": "SHIFT",
        "SHIFT": "SHIFT",
        "LEFTCTRL": "CTRL",
        "RIGHTCTRL": "CTRL",
        "CONTROL": "CTRL",
        "CTRL": "CTRL",
        "LEFTALT": "ALT",
        "RIGHTALT": "ALT",
        "ALT": "ALT",
    }
    return aliases.get(value)


def text_snapshots(
    *,
    start: datetime,
    end: datetime,
    ensure: bool = True,
) -> Iterator[KeylogTextSnapshot]:
    start_local = as_local(start)
    end_local = as_local(end)

    def _hydrate(rec: dict[str, Any]) -> KeylogTextSnapshot | None:
        text = _text_payload(rec)
        if text is None:
            return None
        ts = parse_datetime(rec.get("ts"))
        if ts is None:
            return None
        ts_local = as_local(ts)
        if _instant(ts_local) < _instant(start_local) or _instant(ts_local) >= _instant(end_local):
            return None
        return KeylogTextSnapshot(
            ts=ts_local,
            event=str(rec.get("event") or ""),
            session=rec.get("session"),
            window=rec.get("window"),
            text=text,
        )

    for path in _candidate_files(start_local, end_local, ensure=ensure):
        yield from read_jsonl_with(path, _hydrate, source_name="keylog")


def _text_payload(rec: dict[str, Any]) -> str | None:
    for key in ("buffer", "text", "content"):
        value = rec.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def keypress_count(*, start: datetime, end: datetime, ensure: bool = True) -> int:
    return len(keypress_timestamps(start=start, end=end, ensure=ensure))


def keypress_timestamps(
    *, start: datetime, end: datetime, ensure: bool = True
) -> tuple[datetime, ...]:
    """Read bounded press times through the revision-keyed per-file cache."""
    from ..core.input_snapshot import read_input_path

    start_local = as_local(start)
    end_local = as_local(end)
    timestamps: list[datetime] = []
    for path in _candidate_files(start_local, end_local, ensure=ensure):
        try:
            stat = read_input_path(path).stat()
        except OSError:
            continue
        points = _press_timestamps(str(path), stat.st_mtime_ns, stat.st_size)
        left = bisect_left(points, _instant(start_local), key=_instant)
        right = bisect_left(points, _instant(end_local), key=_instant)
        timestamps.extend(points[left:right])
    return tuple(sorted(timestamps, key=_instant))


@lru_cache(maxsize=512)
def _press_timestamps(path: str, mtime_ns: int, size: int) -> tuple[datetime, ...]:
    _ = (mtime_ns, size)

    def _press_ts(rec: dict[str, Any]) -> datetime | None:
        if rec.get("event") != "press":
            return None
        ts = parse_datetime(rec.get("ts"))
        return as_local(ts) if ts is not None else None

    return tuple(sorted(read_jsonl_with(Path(path), _press_ts, source_name="keylog"), key=_instant))


def has_coverage(*, start: datetime, end: datetime, ensure: bool = True) -> bool:
    return bool(_candidate_files(start, end, ensure=ensure))


def daily_activity(
    *,
    start: date,
    end: date,
    ensure: bool = True,
) -> list[KeylogDayActivity]:
    """Summarize each day that has events or a log of its own.

    A day with neither was not captured and is omitted, not reported as zero.
    """
    days = list(iter_dates(start, end))
    event_counts = {d: 0 for d in days}
    keypress_counts = {d: 0 for d in days}
    changed_keypress_counts = {d: 0 for d in days}
    sessions: dict[date, set[str]] = {d: set() for d in days}
    # Summaries need two endpoints, not every timestamp in the capture.
    first_ts: dict[date, datetime | None] = {d: None for d in days}
    last_ts: dict[date, datetime | None] = {d: None for d in days}
    start_dt, end_dt = date_to_dt_range(start, end)

    for ev in events(start=start_dt, end=end_dt, ensure=ensure):
        d = logical_date(ev.ts)
        if d not in event_counts:
            continue
        event_counts[d] += 1
        instant = _instant(ev.ts)
        first = first_ts[d]
        last = last_ts[d]
        if first is None or instant < _instant(first):
            first_ts[d] = ev.ts
        if last is None or instant > _instant(last):
            last_ts[d] = ev.ts
        if ev.session:
            sessions[d].add(ev.session)
        if ev.event == "press":
            keypress_counts[d] += 1
            if ev.changed is True:
                changed_keypress_counts[d] += 1

    logged = _logged_dates()
    result = []
    for d in days:
        if not event_counts[d] and d not in logged:
            continue
        result.append(KeylogDayActivity(
            date=d,
            event_count=event_counts[d],
            keypress_count=keypress_counts[d],
            changed_keypress_count=changed_keypress_counts[d],
            session_count=len(sessions[d]),
            first_ts=first_ts[d],
            last_ts=last_ts[d],
        ))
    return result


def _logged_dates() -> frozenset[date]:
    return frozenset(date.fromisoformat(path.stem) for path in log_files(ensure=False))


def drop_unrecorded_days(
    rows: Iterable[_Row], *, key: Callable[[_Row], tuple[str, date, float]],
) -> Iterator[_Row]:
    """Drop stored keylog zeros for days that have no log.

    Products built before ``daily_activity`` omitted uncaptured days hold
    all-zero rows for them. ``rows`` must be ordered by date; ``key`` returns
    a row's source, date and value. Rows of other sources pass through.
    """
    logged: frozenset[date] | None = None
    for day, group in groupby(rows, key=lambda row: key(row)[1]):
        members = list(group)
        values = [key(row)[2] for row in members if key(row)[0] == "keylog"]
        if values and not any(values):
            logged = _logged_dates() if logged is None else logged
            if day not in logged:
                members = [row for row in members if key(row)[0] != "keylog"]
        yield from members


def coverage_bounds() -> CoverageBounds | None:
    logs_dir = get_config().keylog_root / "logs"
    if not logs_dir.exists():
        return None
    stems = sorted(p.stem for p in logs_dir.glob("????-??-??.jsonl"))
    if not stems:
        return None
    try:
        first = date.fromisoformat(stems[0])
        last = date.fromisoformat(stems[-1])
    except ValueError:
        return None
    return CoverageBounds(source="keylog", first=first, last=last, kind="capture")


@dataclass(frozen=True)
class KeylogFileRead:
    path: str
    status: str
    size_bytes: int
    sha256: str | None
    lines: int
    invalid_lines: int
    first_ts: datetime | None
    last_ts: datetime | None
    changed_during_read: bool = False


@dataclass(frozen=True)
class KeylogInputTrace:
    start: datetime
    end: datetime
    events: tuple[KeylogEvent, ...]
    files: tuple[KeylogFileRead, ...]
    event_counts: dict[str, int]
    continuity: str = "unknown"


_WHEEL_CODES = {"REL_WHEEL", "REL_HWHEEL", "REL_WHEEL_HI_RES", "REL_HWHEEL_HI_RES"}
_DISCRETE_EVENTS = {"press", "pointer_button_press", "pointer_axis", "pointer_scroll", "pointer_wheel"}


def read_input_trace(
    *, start: datetime, end: datetime, logs_root: Path | None = None,
) -> KeylogInputTrace:
    """Read bounded input and audit metadata without retaining snapshot text.

    UTC-named day files are read once, hashing their initial byte extent. Missing
    files, malformed records, and growth remain visible; a file does not prove
    uninterrupted capture. Pointer motion is counted but not retained as input.
    This explicit raw-source route never triggers materialization.
    """
    if start.tzinfo is None or end.tzinfo is None:
        raise ValueError("input trace bounds require a timezone")
    start, end = start.astimezone(UTC), end.astimezone(UTC)
    if end <= start:
        raise ValueError("input trace end must follow start")
    root = logs_root if logs_root is not None else _logs_root()
    # Filename selection is UTC calendar storage, not analytical day bucketing.
    cursor = start.date()
    last_day = (end - timedelta(microseconds=1)).date()
    files: list[KeylogFileRead] = []
    retained: list[KeylogEvent] = []
    counts: Counter[str] = Counter()
    while cursor <= last_day:
        path = root / f"{cursor.isoformat()}.jsonl"
        cursor += timedelta(days=1)
        from ..core.input_snapshot import read_input_path

        read_path = read_input_path(path)
        if not read_path.exists():
            files.append(KeylogFileRead(str(path), "missing", 0, None, 0, 0, None, None))
            continue
        stat = read_path.stat()
        digest = hashlib.sha256()
        lines = invalid = 0
        first: datetime | None = None
        last: datetime | None = None
        with read_path.open("rb") as handle:
            remaining = stat.st_size
            while remaining:
                raw = handle.readline(remaining)
                if not raw:
                    break
                remaining -= len(raw)
                digest.update(raw)
                lines += 1
                if not raw.strip():
                    continue
                try:
                    rec = json.loads(raw)
                    if not isinstance(rec, dict):
                        raise ValueError("non-object record")
                    stamp = rec.get("ts")
                    if not isinstance(stamp, str):
                        raise ValueError("missing timestamp")
                    ts = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
                    if ts.tzinfo is None:
                        raise ValueError("naive source timestamp")
                    ts = ts.astimezone(UTC)
                    event = rec.get("event")
                    if not isinstance(event, str):
                        raise ValueError("missing event kind")
                except (ValueError, TypeError, UnicodeError):
                    invalid += 1
                    continue
                first = min(first, ts) if first else ts
                last = max(last, ts) if last else ts
                if not start <= ts < end:
                    continue
                code = rec.get("code") if isinstance(rec.get("code"), str) else None
                value = rec.get("value") if type(rec.get("value")) is int else None
                counts[f"{event}:{code}" if code else event] += 1
                if event not in _DISCRETE_EVENTS and not (
                    event == "pointer_rel" and code in _WHEEL_CODES and value != 0
                ):
                    continue
                retained.append(KeylogEvent(
                    ts=ts,
                    event=event,
                    session=rec.get("session") if isinstance(rec.get("session"), str) else None,
                    window=rec.get("window") if isinstance(rec.get("window"), str) else None,
                    keycode=rec.get("keycode") if isinstance(rec.get("keycode"), str) else None,
                    changed=rec.get("changed") if isinstance(rec.get("changed"), bool) else None,
                    modifiers=_modifier_state(rec),
                    code=code,
                    value=value,
                    modifier_state_known=_modifier_state_known(rec),
                    has_clipboard=isinstance(rec.get("clipboard"), str),
                    source_path=str(path),
                    source_line=lines,
                ))
        after = read_path.stat()
        changed = (stat.st_size, stat.st_mtime_ns, stat.st_ino) != (after.st_size, after.st_mtime_ns, after.st_ino)
        files.append(KeylogFileRead(
            str(path), "degraded" if invalid or changed or remaining else "read",
            stat.st_size - remaining, digest.hexdigest(), lines, invalid, first, last, changed,
        ))
    retained.sort(key=lambda event: event.ts)
    return KeylogInputTrace(start, end, tuple(retained), tuple(files), dict(counts))
