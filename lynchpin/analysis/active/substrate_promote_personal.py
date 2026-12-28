"""Personal-source promotion for the materialization DAG substrate step."""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import date, timedelta
from typing import Any

from lynchpin.core.errors import SourceUnavailableError
from lynchpin.substrate.source_status import (
    SOURCE_BORG_DRILL,
    SOURCE_ACTIVITY_CONTENT,
    SOURCE_PERSONAL_DAILY_SIGNAL,
    SOURCE_SINNIX_GENERATION,
    SOURCE_SPOTIFY_DAILY,
    SOURCE_TITLE_CLASSIFICATION,
    SourceSelection,
    record_source_status,
)

log = logging.getLogger(__name__)


def _latest_product_refresh(conn: Any, product: str, refresh_id: str) -> str | None:
    row = conn.execute(
        "SELECT refresh_id FROM substrate_product_lineage "
        "WHERE product = ? AND refresh_id != ? "
        "ORDER BY materialized_at DESC LIMIT 1",
        [product, refresh_id],
    ).fetchone()
    return str(row[0]) if row is not None else None


def promote_personal_sources(
    conn: Any,
    *,
    refresh_id: str,
    window_start: date,
    window_end: date,
    counts: dict[str, int],
    selection: SourceSelection,
    partition_window_start: date | None = None,
) -> None:
    if not selection.includes(
        SOURCE_SINNIX_GENERATION,
        SOURCE_BORG_DRILL,
        SOURCE_SPOTIFY_DAILY,
        SOURCE_TITLE_CLASSIFICATION,
        SOURCE_ACTIVITY_CONTENT,
        SOURCE_PERSONAL_DAILY_SIGNAL,
    ):
        return

    from lynchpin.substrate.personal import (
        promote_borg_drill_runs,
        promote_activity_content_buckets,
        promote_activity_content_days,
        promote_activity_title_usage,
        promote_personal_daily_signals,
        promote_sinnix_generations,
        promote_spotify_daily_rows,
        promote_title_classifications_from_path,
    )

    def ensure_input_product(name: str, *, window: tuple[date, date] | None = None) -> str | None:
        """Require a prepared product; return a note when days hold no capture."""
        from lynchpin.materialization import ensure_materialized

        product_start = window_start
        if name in {"activity_content", "personal_daily_signals"}:
            product_start = partition_window_start or window_start
        result = ensure_materialized(name, window=window or (product_start, window_end))
        if result.status not in {"ready", "updated", "coverage_bound"}:
            raise RuntimeError(
                f"{name} materialization unavailable for promotion: "
                f"{result.status}: {result.reason}"
            )
        if result.status != "coverage_bound":
            return None
        return (
            f"{result.coverage.get('covered_days')} of {result.coverage.get('requested_days')} "
            "days hold a capture; the others are absent, not zero"
        )

    # ── sinnix_generation: best-effort promotion from activation JSONL ───
    if selection.includes(SOURCE_SINNIX_GENERATION):
        try:
            from lynchpin.core.config import get_config
            from lynchpin.sources.sinnix_generations import generation_records

            gen_path = get_config().sinnix_generations_jsonl
            generations = list(generation_records())
            if generations:
                counts["sinnix_generation"] = promote_sinnix_generations(
                    conn,
                    refresh_id=refresh_id,
                    records=generations,
                )
                record_source_status(
                    conn,
                    refresh_id=refresh_id,
                    source=SOURCE_SINNIX_GENERATION,
                    status="ok",
                    reason=None,
                    row_count=counts["sinnix_generation"],
                    window_start=window_start,
                    window_end=window_end,
                )
            else:
                gen_exists = gen_path.exists()
                status = "unavailable" if not gen_exists else "empty"
                reason = (
                    f"sinnix generations JSONL not found at {gen_path}"
                    if not gen_exists
                    else "JSONL exists but contains no activation records"
                )
                record_source_status(
                    conn,
                    refresh_id=refresh_id,
                    source=SOURCE_SINNIX_GENERATION,
                    status=status,
                    reason=reason,
                    row_count=0,
                    window_start=window_start,
                    window_end=window_end,
                )
        except Exception as exc:
            log.warning("substrate_promote: sinnix_generation promotion skipped: %s", exc)
            record_source_status(
                conn,
                refresh_id=refresh_id,
                source=SOURCE_SINNIX_GENERATION,
                status="error",
                reason=str(exc),
                row_count=0,
                window_start=window_start,
                window_end=window_end,
            )

    # ── borg_drill_run: deep-verify drill outcomes from sinnix-borg-drill ─
    if selection.includes(SOURCE_BORG_DRILL):
        try:
            from lynchpin.core.config import get_config
            from lynchpin.sources.borg_drill import drill_runs

            drill_path = get_config().borg_drill_jsonl
            runs = list(drill_runs())
            if runs:
                counts["borg_drill_run"] = promote_borg_drill_runs(
                    conn,
                    refresh_id=refresh_id,
                    runs=runs,
                )
                record_source_status(
                    conn,
                    refresh_id=refresh_id,
                    source=SOURCE_BORG_DRILL,
                    status="ok",
                    reason=None,
                    row_count=counts["borg_drill_run"],
                    window_start=window_start,
                    window_end=window_end,
                )
            else:
                drill_exists = drill_path.exists()
                status = "unavailable" if not drill_exists else "empty"
                reason = (
                    f"borg drill JSONL not found at {drill_path}"
                    if not drill_exists
                    else "JSONL exists but contains no drill runs"
                )
                record_source_status(
                    conn,
                    refresh_id=refresh_id,
                    source=SOURCE_BORG_DRILL,
                    status=status,
                    reason=reason,
                    row_count=0,
                    window_start=window_start,
                    window_end=window_end,
                )
        except Exception as exc:
            log.warning("substrate_promote: borg_drill_run promotion skipped: %s", exc)
            record_source_status(
                conn,
                refresh_id=refresh_id,
                source=SOURCE_BORG_DRILL,
                status="error",
                reason=str(exc),
                row_count=0,
                window_start=window_start,
                window_end=window_end,
            )

    # ── operator_day: materialize the wide cross-source daily matrix ─────
    # Source-wide promotion computes only its replacement tail when supplied.
    # Targeted source selections do not build this cross-source product.
    if selection.sources is None:
        try:
            from lynchpin.analysis.operator_daily import (
                build_operator_daily,
                carry_failed_sources,
                operator_day_failure_reason,
                operator_day_status,
            )
            from lynchpin.substrate.personal import _lineage, load_operator_day_rows, promote_operator_day_rows

            operator_start = partition_window_start or window_start
            if not window_start <= operator_start < window_end:
                raise ValueError("operator_day replacement must be inside its promotion window")
            bounded = operator_start > window_start
            predecessor = _latest_product_refresh(conn, "operator_day", refresh_id) if bounded else None
            if bounded and predecessor is None:
                raise ValueError("bounded operator_day requires a verified predecessor; run explicit full bootstrap first")
            if predecessor is not None:
                _lineage(conn, product="operator_day", refresh_id=predecessor)
            build = build_operator_daily(operator_start, window_end - timedelta(days=1), connection=conn)
            operator_rows = [r for r in build.rows if operator_start <= r.date < window_end]
            if build.failed_sources:
                # Keep the last published values for sources this build could not read.
                carry_from = predecessor or _latest_product_refresh(conn, "operator_day", refresh_id)
                if carry_from is not None:
                    carry_failed_sources(
                        operator_rows, build.failed_sources,
                        load_operator_day_rows(
                            conn, refresh_id=carry_from, start=operator_start,
                            end=window_end - timedelta(days=1),
                        ),
                    )
            counts["operator_day"] = promote_operator_day_rows(
                conn,
                refresh_id=refresh_id,
                rows=operator_rows,
                previous_refresh_id=predecessor,
                replacement_start=operator_start if bounded else None,
                replacement_end=window_end if bounded else None,
            )

            from lynchpin.substrate.readers_signals import load_operator_day_window

            logical_count = load_operator_day_window(conn, refresh_id=refresh_id)[2]
            record_source_status(
                conn, refresh_id=refresh_id, source="operator_day",
                status=operator_day_status(logical_count, build.failed_sources),
                reason=operator_day_failure_reason(build.failed_sources),
                row_count=logical_count, window_start=operator_start,
                window_end=window_end,
            )
        except Exception as exc:
            log.warning("substrate_promote: operator_day promotion skipped: %s", exc)
            record_source_status(
                conn, refresh_id=refresh_id, source="operator_day",
                status="error", reason=str(exc), row_count=0,
                window_start=partition_window_start or window_start, window_end=window_end,
            )

    # ── spotify_daily: best-effort promotion from streaming history ──────
    if selection.includes(SOURCE_SPOTIFY_DAILY):
        try:
            from lynchpin.sources.personal_signals import iter_spotify_daily_signals, spotify_daily_window

            spotify_window = spotify_daily_window(start=window_start, end=window_end)
            if spotify_window is None:
                record_source_status(
                    conn, refresh_id=refresh_id, source=SOURCE_SPOTIFY_DAILY,
                    status="unavailable", reason="requested window is outside Spotify export coverage",
                    row_count=None, window_start=window_start, window_end=window_end,
                )
            else:
                ensure_input_product("spotify_daily", window=spotify_window)
                spotify_rows = list(iter_spotify_daily_signals(
                    start=spotify_window[0], end=spotify_window[1], ensure=False,
                ))
                if spotify_rows:
                    counts["spotify_daily"] = promote_spotify_daily_rows(
                        conn, refresh_id=refresh_id, rows=spotify_rows,
                    )
                # Spotify is an export: its coverage ends where the export
                # does. That bound is the source's coverage, recorded as the
                # status window, not a degraded promotion.
                clipped = spotify_window != (window_start, window_end)
                record_source_status(
                    conn, refresh_id=refresh_id, source=SOURCE_SPOTIFY_DAILY,
                    status="ok" if spotify_rows else "empty",
                    reason=(
                        f"Spotify export covers [{spotify_window[0]}, {spotify_window[1]}) "
                        f"of requested [{window_start}, {window_end}); dates outside the export are not observed"
                        if clipped else (None if spotify_rows else "no Spotify streams in window")
                    ),
                    row_count=counts["spotify_daily"] if spotify_rows else 0,
                    window_start=spotify_window[0], window_end=spotify_window[1],
                )
        except Exception as exc:
            log.warning(
                "substrate_promote: spotify_daily promotion skipped: %s", exc
            )
            record_source_status(
                conn,
                refresh_id=refresh_id,
                source=SOURCE_SPOTIFY_DAILY,
                status=(
                    "unavailable" if isinstance(exc, SourceUnavailableError) and exc.source == "spotify"
                    else "error"
                ),
                reason=str(exc),
                row_count=None,
                window_start=window_start,
                window_end=window_end,
            )

    # ── personal_daily_signal: normalized daily metrics for canonical products
    if selection.includes(SOURCE_TITLE_CLASSIFICATION):
        try:
            ensure_input_product("title_metadata")
            from lynchpin.sources.title_metadata import (
                title_metadata_manifest_path,
                title_metadata_path,
            )

            manifest_path = title_metadata_manifest_path()
            manifest_fingerprint = (
                hashlib.sha256(
                    json.dumps(
                        json.loads(manifest_path.read_text(encoding="utf-8")),
                        sort_keys=True,
                    ).encode()
                ).hexdigest()
                if manifest_path.exists()
                else None
            )

            titles = promote_title_classifications_from_path(
                conn,
                refresh_id=refresh_id,
                path=str(title_metadata_path()),
                previous_refresh_id=_latest_product_refresh(
                    conn, "title_metadata", refresh_id
                ),
                input_fingerprint=manifest_fingerprint,
            )
            counts["title_classification"] = titles.written
            # Readiness describes the titles this refresh serves, including
            # those inherited unchanged, not the rows this run had to write.
            record_source_status(
                conn,
                refresh_id=refresh_id,
                source=SOURCE_TITLE_CLASSIFICATION,
                status="ok" if titles.logical else "empty",
                reason=None if titles.logical else "no title classifications available",
                row_count=titles.logical,
                window_start=window_start,
                window_end=window_end,
            )
        except Exception as exc:
            log.warning("substrate_promote: title_classification promotion skipped: %s", exc)
            record_source_status(
                conn,
                refresh_id=refresh_id,
                source=SOURCE_TITLE_CLASSIFICATION,
                status="error",
                reason=str(exc),
                row_count=0,
                window_start=window_start,
                window_end=window_end,
            )

    partition_start = partition_window_start or window_start

    if selection.includes(SOURCE_ACTIVITY_CONTENT):
        try:
            coverage_note = ensure_input_product("activity_content")
            from lynchpin.sources.activity_content import activity_content_bundle_paths, iter_activity_content_days, iter_activity_title_usage

            content_daily, content_usage = activity_content_bundle_paths()
            content_rows = list(iter_activity_content_days(path=content_daily, start=partition_start, end=window_end, ensure=False))
            usage_rows = [
                row
                for row in iter_activity_title_usage(path=content_usage, ensure=False)
                if row.last_date is not None
                and row.first_date is not None
            ]
            day_predecessor = _latest_product_refresh(
                conn, "activity_content_day", refresh_id
            )
            bucket_predecessor = _latest_product_refresh(
                conn, "activity_content_bucket", refresh_id
            )
            usage_predecessor = _latest_product_refresh(
                conn, "activity_title_usage", refresh_id
            )
            counts["activity_content_day"] = promote_activity_content_days(
                conn,
                refresh_id=refresh_id,
                rows=content_rows,
                previous_refresh_id=day_predecessor,
                replacement_start=partition_start if day_predecessor else None,
                replacement_end=window_end if day_predecessor else None,
            )
            counts["activity_content_bucket"] = promote_activity_content_buckets(
                conn,
                refresh_id=refresh_id,
                rows=content_rows,
                previous_refresh_id=bucket_predecessor,
                replacement_start=partition_start if bucket_predecessor else None,
                replacement_end=window_end if bucket_predecessor else None,
            )
            counts["activity_title_usage"] = promote_activity_title_usage(
                conn,
                refresh_id=refresh_id,
                rows=usage_rows,
                previous_refresh_id=usage_predecessor,
            )
            row_count = counts["activity_content_day"] + counts["activity_content_bucket"] + counts["activity_title_usage"]
            record_source_status(
                conn,
                refresh_id=refresh_id,
                source=SOURCE_ACTIVITY_CONTENT,
                status="ok" if row_count else "empty",
                reason=coverage_note if row_count else "no activity-content rows in window",
                row_count=row_count,
                window_start=partition_start,
                window_end=window_end,
            )
        except Exception as exc:
            log.warning("substrate_promote: activity_content promotion skipped: %s", exc)
            record_source_status(
                conn,
                refresh_id=refresh_id,
                source=SOURCE_ACTIVITY_CONTENT,
                status="error",
                reason=str(exc),
                row_count=0,
                window_start=partition_start,
                window_end=window_end,
            )

    # ── personal_daily_signal: normalized daily metrics for canonical products
    if selection.includes(SOURCE_PERSONAL_DAILY_SIGNAL):
        try:
            coverage_note = ensure_input_product("personal_daily_signals")
            from lynchpin.sources.personal_signals import iter_personal_daily_signals

            signal_rows = [
                (row.source, row.date, row.metric, row.value, row.dimensions)
                for row in iter_personal_daily_signals(start=partition_start, end=window_end, ensure=False)
            ]
            signal_predecessor = _latest_product_refresh(
                conn, "personal_daily_signals", refresh_id
            )
            counts["personal_daily_signal"] = promote_personal_daily_signals(
                conn,
                refresh_id=refresh_id,
                rows=signal_rows,
                previous_refresh_id=signal_predecessor,
                replacement_start=partition_start if signal_predecessor else None,
                replacement_end=window_end if signal_predecessor else None,
            )
            record_source_status(
                conn,
                refresh_id=refresh_id,
                source=SOURCE_PERSONAL_DAILY_SIGNAL,
                status="ok" if signal_rows else "empty",
                reason=coverage_note if signal_rows else "no daily personal-source signals in window",
                row_count=counts["personal_daily_signal"],
                window_start=partition_start,
                window_end=window_end,
            )
        except Exception as exc:
            log.warning(
                "substrate_promote: personal_daily_signal promotion skipped: %s",
                exc,
            )
            record_source_status(
                conn,
                refresh_id=refresh_id,
                source=SOURCE_PERSONAL_DAILY_SIGNAL,
                status="error",
                reason=str(exc),
                row_count=0,
                window_start=partition_start,
                window_end=window_end,
            )
