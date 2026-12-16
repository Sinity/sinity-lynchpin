"""Explicit Google Takeout carrier migration with preservation checks.

Routine maintenance leaves the Takeout products check-only while their
carrier schema is older than the reader contract: rebuilding them reads every
archive (the Gmail carrier alone decodes every mbox member). This route
performs that rebuild deliberately. ``preview`` reports the scope; ``apply``
stages a complete generation, verifies that it preserves
the published one, publishes the data files before their manifests and leaves
a receipt under the local repairs root.

Preservation means: every Gmail message identity the published carrier holds
is still present, and no typed product loses rows or date coverage. A
staged generation that fails either check is discarded and nothing changes.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterator

from ..core.config import get_config
from ..core.errors import MaterializationError
from ..sources.gmail_takeout import gmail_events_path, gmail_manifest_path
from ..sources.google_takeout import discover_takeout_archives
from ._manifest import write_manifest
from .gmail_takeout_materialize import GMAIL_EVENTS_SCHEMA_VERSION, materialize_gmail_events
from .google_takeout_materialize import (
    GOOGLE_TAKEOUT_INVENTORY_SCHEMA_VERSION,
    google_takeout_inventory_dir,
    materialize_google_takeout_inventory,
)
from .google_takeout_products import (
    GOOGLE_TAKEOUT_PRODUCTS_SCHEMA_VERSION,
    google_takeout_products_dir,
    materialize_google_takeout_products,
)

log = logging.getLogger(__name__)


def _load(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _product_summary(manifest: dict[str, Any]) -> dict[str, dict[str, Any]]:
    products = manifest.get("products")
    if not isinstance(products, dict):
        return {}
    return {
        name: {
            "row_count": int(row.get("row_count") or 0),
            "first_date": row.get("first_date"),
            "last_date": row.get("last_date"),
        }
        for name, row in sorted(products.items())
        if isinstance(row, dict)
    }


def preview() -> dict[str, Any]:
    """Describe what a migration would rebuild, without reading archive payloads."""
    archives = tuple(path for path in discover_takeout_archives() if path.exists())
    inventory = _load(google_takeout_inventory_dir() / "manifest.json")
    products = _load(google_takeout_products_dir() / "manifest.json")
    gmail = _load(gmail_manifest_path())
    return {
        "archives": len(archives),
        "archive_bytes": sum(path.stat().st_size for path in archives),
        "schemas": {
            "inventory": {"published": inventory.get("schema_version"), "current": GOOGLE_TAKEOUT_INVENTORY_SCHEMA_VERSION},
            "products": {"published": products.get("schema_version"), "current": GOOGLE_TAKEOUT_PRODUCTS_SCHEMA_VERSION},
            "gmail": {"published": gmail.get("schema_version"), "current": GMAIL_EVENTS_SCHEMA_VERSION},
        },
        "published": {
            "products": _product_summary(products),
            "gmail_rows": gmail.get("row_count"),
            "gmail_first_date": gmail.get("first_date"),
            "gmail_last_date": gmail.get("last_date"),
        },
    }


def _message_ids(path: Path) -> Iterator[str]:
    if not path.exists():
        return
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                row = json.loads(line)
                yield str(row.get("message_id") or "")


def _date_bounds_preserved(old: dict[str, Any], new: dict[str, Any]) -> bool:
    if old.get("first_date") and (not new.get("first_date") or new["first_date"] > old["first_date"]):
        return False
    if old.get("last_date") and (not new.get("last_date") or new["last_date"] < old["last_date"]):
        return False
    return True


def verify_preservation(
    *,
    previous_products: dict[str, Any],
    staged_products: dict[str, Any],
    previous_gmail: Path,
    staged_gmail: Path,
    staged_gmail_manifest: dict[str, Any],
) -> dict[str, Any]:
    """Compare a staged generation against the published one."""
    old_products = _product_summary(previous_products)
    new_products = _product_summary(staged_products)
    product_failures = [
        name
        for name, old in old_products.items()
        if (new := new_products.get(name)) is None
        or new["row_count"] < old["row_count"]
        or not _date_bounds_preserved(old, new)
    ]
    staged_ids = set(_message_ids(staged_gmail))
    previous_ids = 0
    missing_ids = 0
    for message_id in _message_ids(previous_gmail):
        previous_ids += 1
        if message_id not in staged_ids:
            missing_ids += 1
    gmail_bounds = _date_bounds_preserved(_load(gmail_manifest_path()), staged_gmail_manifest)
    return {
        "products": {name: {"previous": old_products.get(name), "staged": new_products.get(name)}
                     for name in sorted(set(old_products) | set(new_products))},
        "product_failures": product_failures,
        "gmail": {
            "previous_rows": previous_ids,
            "staged_rows": len(staged_ids),
            "previous_ids_missing": missing_ids,
            "date_bounds_preserved": gmail_bounds,
        },
        "preserved": not product_failures and missing_ids == 0 and gmail_bounds,
    }


def apply(*, receipt_root: Path | None = None) -> dict[str, Any]:
    """Stage, verify and publish one complete Takeout generation."""
    started = datetime.now(UTC)
    receipt_dir = (receipt_root or get_config().local_root / "repairs") / f"google-takeout-{started:%Y%m%dT%H%M%SZ}"
    receipt_dir.mkdir(parents=True)
    scope = preview()
    products_dir = google_takeout_products_dir()
    gmail_path = gmail_events_path()
    previous_products = _load(products_dir / "manifest.json")
    # The inventory is a member listing that later stages read; it is
    # rebuilt in place by its own guarded materializer.
    inventory = materialize_google_takeout_inventory()
    # A killed earlier attempt cannot run its cleanup; its staging is
    # regenerable and never published.
    for abandoned in products_dir.parent.glob(".takeout-migration-*"):
        _remove_staging(abandoned)
    staging = products_dir.parent / f".takeout-migration-{started:%Y%m%dT%H%M%SZ}"
    staging.mkdir()
    try:
        staged_products_dir = staging / "takeout-products"
        staged_products = materialize_google_takeout_products(output_dir=staged_products_dir)
        staged_gmail = staging / gmail_path.name
        staged_gmail_manifest = materialize_gmail_events(output=staged_gmail)
        verification = verify_preservation(
            previous_products=previous_products,
            staged_products=staged_products,
            previous_gmail=gmail_path,
            staged_gmail=staged_gmail,
            staged_gmail_manifest=staged_gmail_manifest,
        )
        receipt: dict[str, Any] = {
            "started_at": started.isoformat(),
            "scope": scope,
            "inventory": {key: inventory.get(key) for key in (
                "schema_version", "member_count", "archive_count", "unreadable_archives",
                "reused_archive_count", "scanned_archive_count", "archive_bytes_scanned",
            )},
            "verification": verification,
        }
        if not verification["preserved"]:
            receipt["published"] = False
            (receipt_dir / "receipt.json").write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n")
            raise MaterializationError("google_takeout", reason=f"staged generation does not preserve the published one; receipt {receipt_dir}")
        # Data files first, manifests last: a reader that sees a new manifest
        # sees the data it describes.
        for path in sorted(staged_products_dir.iterdir()):
            if path.name != "manifest.json":
                os.replace(path, products_dir / path.name)
        os.replace(staged_products_dir / "manifest.json", products_dir / "manifest.json")
        os.replace(staged_gmail, gmail_path)
        write_manifest(gmail_manifest_path(), {**staged_gmail_manifest, "materialized_path": str(gmail_path)})
        receipt["published"] = True
        receipt["published_at"] = datetime.now(UTC).isoformat()
        (receipt_dir / "receipt.json").write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n")
        return receipt
    finally:
        _remove_staging(staging)


def _remove_staging(path: Path) -> None:
    # Staging is never published. A removal failure must not replace the
    # outcome of the migration itself, so it is reported, not raised.
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        return
    except OSError as exc:
        log.warning("could not remove Takeout migration staging %s: %s", path, exc)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("mode", choices=("preview", "apply"), help="report the scope, or stage, verify and publish")
    args = parser.parse_args(argv)
    result = apply() if args.mode == "apply" else preview()
    sys.stdout.write(json.dumps(result, indent=2, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
