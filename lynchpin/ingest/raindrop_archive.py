"""Archival acquisition for Raindrop.io.

Two operations, both writing dated snapshot directories under the
archival lake (``exports/raindrop/raw/``):

- **metadata export**: collections, tags, all raindrops (active + trash,
  paginated), highlights — JSON/JSONL plus an ``EXPORT-MANIFEST.json``.
- **permanent copies**: bulk-download of Raindrop's cached page snapshots
  (``cache.status == "ready"``) as ``{id}.html.gz``. Resumable (existing
  retained non-empty files are skipped), failures append to ``errors.jsonl``, and
  ``--only-ids`` retries specific items.

New copies are staged and published only after a complete write. Existing
historical copies retain their bytes; ``verify_copies`` checks complete gzip
streams without assuming that a non-empty historical file is verified.

Folded from the 2026-08-02 one-off scripts (sinnix-0h2). This module is
acquisition-only; ``sources.raindrop_live`` stays the live-API read/analysis
surface and ``sources.exports_raindrop`` reads the CSV exports.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.request
import zlib
from collections.abc import Iterable, Iterator
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from ..core.config import get_config
from ..core.errors import SourceUnavailableError
from ._manifest import atomic_write_ndjson, atomic_write_text

RAINDROP_API_BASE = "https://api.raindrop.io/rest/v1"
_AGENIX_TOKEN_PATH = Path("/run/agenix/raindrop-token")


def raindrop_archive_token() -> str | None:
    for env_name in ("RAINDROP_API_TOKEN", "RAINDROP_TOKEN"):
        value = os.environ.get(env_name, "").strip()
        if value:
            return value
    candidates = [_AGENIX_TOKEN_PATH, get_config().local_root / "raindrop_token"]
    for path in candidates:
        try:
            if path.exists():
                return path.read_text(encoding="utf-8").strip()
        except OSError:
            continue
    return None


def _request_bytes(url: str, token: str, *, timeout: float = 60.0, attempts: int = 5) -> bytes:
    """GET with retry/backoff. Retries 429, transient errors, and short reads.

    The 2026-08-02 bulk run's only 7 failures were IncompleteRead on larger
    payloads; a fresh request with backoff recovers those, so truncation is
    retried like any transient failure instead of being terminal.
    """
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    last_error: Exception | None = None
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return bytes(response.read())
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                time.sleep(30 * (attempt + 1))
                last_error = exc
                continue
            raise
        except Exception as exc:  # noqa: BLE001 - transient network faults retried uniformly
            last_error = exc
            time.sleep(min(2**attempt * 2, 30))
    raise RuntimeError(f"giving up on {url} after {attempts} attempts: {last_error}")


def _get_json(path: str, token: str) -> dict[str, Any]:
    payload = json.loads(_request_bytes(RAINDROP_API_BASE + path, token))
    if not isinstance(payload, dict):
        raise RuntimeError(f"unexpected non-object response from {path}")
    if payload.get("result") is False:
        raise RuntimeError(f"Raindrop rejected request for {path}")
    return payload


def _dump_paginated(path_template: str, out_path: Path, token: str, *, delay_s: float = 0.15) -> int:
    count = 0

    def rows() -> Iterator[dict[str, Any]]:
        nonlocal count
        page = 0
        while True:
            data = _get_json(path_template.format(page=page), token)
            items = data.get("items")
            if not isinstance(items, list):
                raise RuntimeError("Raindrop pagination response has no items array")
            if not items:
                break
            for item in items:
                yield item
            count += len(items)
            page += 1
            time.sleep(delay_s)

    atomic_write_ndjson(out_path, rows(), dumps=lambda row: json.dumps(row, ensure_ascii=False))
    return count


def export_metadata(out_dir: Path, token: str) -> tuple[Path, dict[str, int]]:
    """Publish a complete immutable bundle; retain prior exports on failure."""
    target = out_dir
    if target.exists():
        base = target.name.removesuffix("-api-export")
        target = target.with_name(f"{base}-{time.time_ns()}-{uuid4().hex[:8]}-api-export")
    staged = target.with_name(f".{target.name}.{uuid4().hex}.staging")
    staged.mkdir(parents=True)
    out_dir = staged
    atomic_write_text(out_dir / "collections-root.json", json.dumps(_get_json("/collections", token)))
    atomic_write_text(
        out_dir / "collections-children.json",
        json.dumps(_get_json("/collections/childrens", token)),
    )
    atomic_write_text(out_dir / "tags.json", json.dumps(_get_json("/tags/0", token)))
    counts = {
        "active": _dump_paginated(
            "/raindrops/0?perpage=50&page={page}", out_dir / "raindrops-all.jsonl", token
        ),
        "trash": _dump_paginated(
            "/raindrops/-99?perpage=50&page={page}", out_dir / "raindrops-trash.jsonl", token
        ),
        "highlights": _dump_paginated(
            "/highlights?perpage=50&page={page}", out_dir / "highlights.jsonl", token
        ),
    }
    manifest = {
        "exported_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        **counts,
        "sha256": {name: _file_digest(out_dir / name) for name in _EXPORT_FILES},
    }
    atomic_write_text(out_dir / "EXPORT-MANIFEST.json", json.dumps(manifest, indent=1))
    if not _snapshot_complete(out_dir):
        raise RuntimeError("staged Raindrop bundle failed validation")
    out_dir.rename(target)
    directory_fd = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)
    return target, counts


_EXPORT_FILES = {
    "collections-root.json": None,
    "collections-children.json": None,
    "tags.json": None,
    "raindrops-all.jsonl": "active",
    "raindrops-trash.jsonl": "trash",
    "highlights.jsonl": "highlights",
}


def _file_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _snapshot_complete(path: Path) -> bool:
    try:
        marker = path / "EXPORT-MANIFEST.json"
        manifest = json.loads(marker.read_text(encoding="utf-8"))
        published_ns = marker.stat().st_mtime_ns
        digests = manifest.get("sha256")
        if digests is not None and set(digests) != set(_EXPORT_FILES):
            return False
        for name, counter in _EXPORT_FILES.items():
            source = path / name
            if source.stat().st_mtime_ns > published_ns:
                return False  # Old completion marker beside rewritten payload.
            if digests is not None and _file_digest(source) != digests[name]:
                return False
            with source.open(encoding="utf-8") as handle:
                if counter is None:
                    if not isinstance(json.load(handle), dict):
                        return False
                else:
                    count = 0
                    for line in handle:
                        if line.strip():
                            if not isinstance(json.loads(line), dict):
                                return False
                            count += 1
                    if type(manifest.get(counter)) is not int or manifest[counter] != count:
                        return False
        return True
    except (OSError, ValueError, TypeError, AttributeError):
        return False


def select_retained_snapshot(raw_root: Path | None = None) -> Path:
    """Select one completed bundle. Unmarked packages remain retained history."""
    root = raw_root or _default_raw_root()
    candidates = []
    for path in root.glob("*-api-export"):
        try:
            marker = path / "EXPORT-MANIFEST.json"
            manifest = json.loads(marker.read_text(encoding="utf-8"))
            stamp = manifest.get("exported_at") or f"{path.name[:10]}T00:00:00+00:00"
            exported = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
            if exported.tzinfo is None:
                exported = exported.replace(tzinfo=timezone.utc)
            candidates.append((exported.timestamp(), marker.stat().st_mtime_ns, path))
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    for _, _, path in sorted(candidates, key=lambda item: (item[0], item[1], item[2].name), reverse=True):
        if _snapshot_complete(path):
            return path
    raise SourceUnavailableError(
        "raindrop", path=str(root),
        reason="no validated completed API snapshot; incomplete or unmarked packages remain retained for inspection",
    )


def iter_retained_metadata(raw_root: Path | None = None, *, snapshot: Path | None = None) -> Iterator[dict[str, Any]]:
    """Read active and trash records from one selected complete snapshot."""
    latest = snapshot if snapshot is not None else select_retained_snapshot(raw_root)
    for filename, state in (("raindrops-all.jsonl", "active"), ("raindrops-trash.jsonl", "trash")):
        with (latest / filename).open(encoding="utf-8") as handle:
            for line in handle:
                if line.strip():
                    item = json.loads(line)
                    yield {**item, "_lynchpin_state": state, "_lynchpin_snapshot": str(latest)}


# Raindrop's system collections have fixed negative ids.
_SYSTEM_COLLECTIONS = {-1: "Unsorted", -99: "Trash"}


def retained_collection_paths(raw_root: Path | None = None, *, snapshot: Path | None = None) -> dict[int, str]:
    """Map collection ids in one complete snapshot to slash-joined title paths."""
    latest = snapshot if snapshot is not None else select_retained_snapshot(raw_root)
    nodes: dict[int, tuple[str, int | None]] = {}
    for filename in ("collections-root.json", "collections-children.json"):
        path = latest / filename
        if not path.exists():
            continue
        payload = json.loads(path.read_text(encoding="utf-8"))
        for item in payload.get("items") or ():
            parent = item.get("parent") or {}
            parent_id = parent.get("$id") if isinstance(parent, dict) else None
            nodes[int(item["_id"])] = (str(item.get("title") or ""), int(parent_id) if parent_id is not None else None)
    paths: dict[int, str] = dict(_SYSTEM_COLLECTIONS)
    for collection_id in nodes:
        parts: list[str] = []
        seen: set[int] = set()
        current: int | None = collection_id
        while current is not None and current in nodes and current not in seen:
            seen.add(current)
            title, current = nodes[current]
            parts.append(title)
        paths[collection_id] = "/".join(reversed(parts))
    return paths


def iter_retained_highlights(raw_root: Path | None = None, *, snapshot: Path | None = None) -> Iterator[dict[str, Any]]:
    latest = snapshot if snapshot is not None else select_retained_snapshot(raw_root)
    with (latest / "highlights.jsonl").open(encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                yield json.loads(line)


def iter_cache_ready_ids(jsonl_paths: Iterable[Path]) -> Iterator[int]:
    for path in jsonl_paths:
        if not path.exists():
            continue
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if (record.get("cache") or {}).get("status") == "ready":
                    yield int(record["_id"])


_MAGIC_EXTENSIONS: tuple[tuple[bytes, str], ...] = (
    (b"\x1f\x8b", ".html.gz"),
    (b"%PDF", ".pdf"),
    (b"\xff\xd8\xff", ".jpg"),
    (b"\x89PNG", ".png"),
    (b"RIFF", ".webp"),
)
_KNOWN_EXTENSIONS = tuple(dict.fromkeys(ext for _, ext in _MAGIC_EXTENSIONS)) + (".html", ".bin")


def sniff_extension(head: bytes) -> str:
    """Extension for cache payload bytes as served by the Raindrop API.

    The API returns the cached document verbatim: the 2026-08-02 corpus was
    6,228 gzip / 7,751 plain HTML / 225 PDF / 9 images, so a fixed
    ``.html.gz`` name (the original script's assumption) mislabels most of
    the archive.
    """
    for magic, ext in _MAGIC_EXTENSIONS:
        if head.startswith(magic):
            return ext
    if head.lstrip()[:1] == b"<":
        return ".html"
    return ".bin"


def existing_copy(out_dir: Path, rid: int) -> Path | None:
    for ext in _KNOWN_EXTENSIONS:
        candidate = out_dir / f"{rid}{ext}"
        if candidate.exists() and candidate.stat().st_size > 0:
            return candidate
    return None


def download_permanent_copies(
    source_jsonls: Iterable[Path],
    out_dir: Path,
    token: str,
    *,
    only_ids: set[int] | None = None,
    delay_s: float = 0.45,
    progress_every: int = 200,
    log: Any = sys.stdout,
) -> dict[str, int]:
    out_dir.mkdir(parents=True, exist_ok=True)
    ids = [rid for rid in iter_cache_ready_ids(source_jsonls) if only_ids is None or rid in only_ids]
    print(f"{len(ids)} copies to fetch", file=log, flush=True)
    done = skipped = errors = 0
    with (out_dir / "errors.jsonl").open("a", encoding="utf-8") as errlog:
        for rid in ids:
            if existing_copy(out_dir, rid) is not None:
                skipped += 1
                continue
            try:
                data = _request_bytes(f"{RAINDROP_API_BASE}/raindrop/{rid}/cache", token)
                if not data:
                    raise ValueError("cached copy response is empty")
                target = out_dir / f"{rid}{sniff_extension(data[:16])}"
                staged = out_dir / f".{target.name}.{uuid4().hex}.partial"
                staged.write_bytes(data)
                with staged.open("rb") as handle:
                    os.fsync(handle.fileno())
                staged.replace(target)
                directory_fd = os.open(out_dir, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
                done += 1
            except urllib.error.HTTPError as exc:
                errlog.write(json.dumps({"id": rid, "code": exc.code}) + "\n")
                errlog.flush()
                errors += 1
            except Exception as exc:  # noqa: BLE001 - recorded per item, run continues
                errlog.write(json.dumps({"id": rid, "err": str(exc)[:200]}) + "\n")
                errlog.flush()
                errors += 1
            if progress_every and (done + skipped + errors) % progress_every == 0:
                print(
                    f"{done + skipped + errors}/{len(ids)} "
                    f"(new {done}, skip {skipped}, err {errors})",
                    file=log,
                    flush=True,
                )
            time.sleep(delay_s)
    summary = {"eligible": len(ids), "downloaded": done, "skipped": skipped, "errors": errors}
    print(
        f"FINISHED: {done} downloaded, {skipped} skipped, {errors} errors of {len(ids)}",
        file=log,
        flush=True,
    )
    return summary


def verify_copies(out_dir: Path, ids: Iterable[int]) -> list[int]:
    """Return ids whose downloaded copy is missing, empty, or bad gzip."""
    bad: list[int] = []
    for rid in ids:
        path = existing_copy(out_dir, rid)
        if path is None:
            bad.append(rid)
            continue
        if path.suffix == ".gz":
            try:
                with gzip.open(path, "rb") as handle:
                    while handle.read(1024 * 1024):
                        pass
            except (OSError, EOFError, zlib.error):
                bad.append(rid)
    return bad


def rename_by_content(out_dir: Path) -> dict[str, int]:
    """One-time repair: re-extension mislabeled ``{id}.html.gz`` files by magic."""
    renamed: dict[str, int] = {}
    for path in sorted(out_dir.glob("*.html.gz")):
        with path.open("rb") as handle:
            ext = sniff_extension(handle.read(16))
        if ext == ".html.gz":
            continue
        target = path.with_name(path.name.removesuffix(".html.gz") + ext)
        if not target.exists():
            path.rename(target)
            renamed[ext] = renamed.get(ext, 0) + 1
    return renamed


def _default_raw_root() -> Path:
    return get_config().raindrop_dir


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Archive Raindrop.io metadata and permanent copies")
    parser.add_argument("--raw-root", type=Path, default=None, help="exports/raindrop/raw override")
    parser.add_argument("--snapshot-date", default=date.today().isoformat())
    parser.add_argument("--metadata", action="store_true", help="run the API metadata export")
    parser.add_argument("--copies", action="store_true", help="download permanent copies")
    parser.add_argument("--no-trash", action="store_true", help="copies: skip trash items")
    parser.add_argument(
        "--source-dir",
        type=Path,
        default=None,
        help="copies: existing api-export dir (default <raw>/<date>-api-export)",
    )
    parser.add_argument(
        "--copies-dir",
        type=Path,
        default=None,
        help="copies: output dir (default <raw>/<date>-permanent-copies)",
    )
    parser.add_argument("--only-ids", default=None, help="copies: comma-separated raindrop ids")
    args = parser.parse_args(argv)
    if not args.metadata and not args.copies:
        parser.error("nothing to do: pass --metadata and/or --copies")

    token = raindrop_archive_token()
    if not token:
        print("no Raindrop token (RAINDROP_API_TOKEN / agenix raindrop-token)", file=sys.stderr)
        return 2

    raw_root = args.raw_root or _default_raw_root()
    api_dir = args.source_dir or raw_root / f"{args.snapshot_date}-api-export"
    if args.metadata:
        api_dir, counts = export_metadata(api_dir, token)
        print(f"metadata export: {counts} -> {api_dir}")
    if args.copies:
        sources = [api_dir / "raindrops-all.jsonl"]
        if not args.no_trash:
            sources.append(api_dir / "raindrops-trash.jsonl")
        only = (
            {int(part) for part in args.only_ids.split(",") if part.strip()}
            if args.only_ids
            else None
        )
        copies_dir = args.copies_dir or raw_root / f"{args.snapshot_date}-permanent-copies"
        summary = download_permanent_copies(sources, copies_dir, token, only_ids=only)
        if summary["errors"]:
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
