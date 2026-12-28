"""Materialize canonical Lynchpin products."""

from __future__ import annotations

import argparse
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import replace
import inspect
import json
import logging
import signal
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from ..core.config import get_config
from ..core.errors import MaterializationError
from ..core.primitives import logical_date
from ..materialization import (
    audit_materialization,
    materializer_dependency_model,
    materializer_execution_waves,
    plan_materializations,
    run_materialization_plan,
)
from ..substrate.connection import (
    CandidateGeneration,
    CandidateGenerationInterrupted,
    CandidateGenerationRejected,
    bind_candidate_publication,
)
from ..substrate.run_steps import (
    PhaseMetric,
    PhaseMeasurement,
    log_phase_evidence,
    measure_phase,
    record_phase_evidence,
)

_PROGRESS_FORMAT = "plain"
log = logging.getLogger(__name__)


# Longest graph backlog one incremental promotion recomputes.
CATCH_UP_MAX_DAYS = 31


class _CandidateRejected(RuntimeError):
    """Abort candidate publication while preserving the serving generation."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Materialize canonical Lynchpin products")
    parser.add_argument("--all", action="store_true", help="materialize every locally rebuildable product")
    parser.add_argument("--only", nargs="+", help="limit the plan to named products and their dependencies")
    parser.add_argument("--promote", action="store_true", help="also build/promote a coherent substrate snapshot")
    parser.add_argument(
        "--bootstrap",
        action="store_true",
        help="initialize an empty substrate through one verified candidate publication",
    )
    parser.add_argument("--start", help="snapshot start date when --promote is used")
    parser.add_argument("--end", help="snapshot end date when --promote is used")
    parser.add_argument(
        "--history",
        choices=("window", "incremental", "all"),
        default="window",
        help="promote an explicit window, a bounded maintenance tail, or the full ready contract range",
    )
    parser.add_argument("--weak-tags", action="store_true", help="include weak keyword/proximity evidence tags in promoted snapshot")
    parser.add_argument("--snapshot-output", type=Path, default=None, help="write promoted snapshot Markdown to this path")
    parser.add_argument("--strict", action="store_true", help="exit non-zero if any known product is not ready")
    parser.add_argument("--json", action="store_true", help="write JSON audit rows after materialization")
    parser.add_argument("--plan-json", action="store_true", help="write the materialization plan as JSON and exit without changing products")
    parser.add_argument("--force", action="store_true", help="rebuild all locally materializable products")
    parser.add_argument(
        "--full",
        action="store_true",
        help="explicitly rebuild the ActivityWatch index and permit historical ActivityContent accumulator repair",
    )
    parser.add_argument(
        "--rebuild-candidate-indexes",
        action="store_true",
        help="explicit audited recovery: copy verified logical rows into fresh DuckDB indexes",
    )
    parser.add_argument("--progress", choices=("plain", "json", "quiet"), default="plain")
    args = parser.parse_args(argv)
    global _PROGRESS_FORMAT
    _PROGRESS_FORMAT = args.progress

    if not args.all and not args.promote:
        parser.error("--all --promote is required unless --promote builds a snapshot from existing products")
    if args.all and not args.promote and not args.plan_json:
        parser.error("--all requires --promote so substrate writes use candidate publication")
    if args.bootstrap and not (args.all and args.promote):
        parser.error("--bootstrap requires --all --promote")
    if args.only and not args.all:
        parser.error("--only requires --all")
    if args.only and args.bootstrap:
        parser.error("--only cannot bootstrap an incomplete substrate")
    if args.force and not args.all:
        parser.error("--force requires --all")
    if args.full and not (args.all and args.promote and args.history == "all"):
        parser.error("--full requires --all --promote --history all")
    if args.rebuild_candidate_indexes and not (args.all and args.promote):
        parser.error("--rebuild-candidate-indexes requires --all --promote")

    # An explicit --start/--end bounds every window-aware materializer to that
    # request. Incremental maintenance instead asks the planner for a separate
    # bounded tail for each product. Only --history=all permits unscoped
    # materializers, and it is retained exclusively for explicit repair/backfill.
    window: tuple[date, date] | None = None
    if args.promote and args.history == "window":
        if not args.start or not args.end:
            parser.error("--promote requires --start and --end unless --history all or incremental is used")
        window = (date.fromisoformat(args.start), date.fromisoformat(args.end))
    if args.history == "incremental" and not (args.all and args.promote):
        parser.error("--history incremental requires --all --promote")

    # One preparation cut bounds every live source for planning, the writers,
    # verification and publication alike.
    from ..core.input_snapshot import input_snapshot
    from ..materialization import prepare_live_source_cut

    with input_snapshot():
        _progress("cutting live sources at preparation")
        prepare_live_source_cut()
        return _materialize(args, parser, window)


def _materialize(args: argparse.Namespace, parser: argparse.ArgumentParser, window: tuple[date, date] | None) -> int:
    publication_refresh_id: str | None = None
    if args.promote:
        if args.history in {"all", "incremental"}:
            start_d, end_d = _all_history_window()
            if args.history == "incremental":
                start_d = _incremental_history_start(start_d, _published_graph_start())
                end_d = _catch_up_end(start_d, end_d)
            args.start = start_d.isoformat()
            args.end = end_d.isoformat()
        elif not args.start or not args.end:
            parser.error("--promote requires --start and --end unless --history all or incremental is used")
        from .substrate_snapshot import _snapshot_refresh_id

        publication_refresh_id = _snapshot_refresh_id(
            start=date.fromisoformat(args.start),
            end=date.fromisoformat(args.end),
            projects=(),
        )

    if args.all:
        _progress("planning canonical materialization")
        if args.history == "incremental":
            plan = plan_materializations(
                force=args.force,
                window=window,
                maintenance=True,
                maintenance_end=min(date.fromisoformat(args.end), logical_date(datetime.now().astimezone()) + timedelta(days=1)),
            )
        else:
            plan = plan_materializations(force=args.force, window=window)
    else:
        _progress("promoting from existing canonical products")
        plan = []
    if args.only:
        by_product = {step.product: step for step in plan}
        selected = set(args.only)
        unknown = selected - by_product.keys()
        if unknown:
            parser.error("unknown products: " + ", ".join(sorted(unknown)))
        pending = list(selected)
        while pending:
            for dependency in by_product[pending.pop()].dependencies:
                if dependency in by_product and dependency not in selected:
                    selected.add(dependency)
                    pending.append(dependency)
        plan = [step for step in plan if step.product in selected]
    if args.promote and args.history == "incremental":
        # Each product advances at most one catch-up chunk from its own cursor;
        # the published generation cannot claim days a chunk has not reached.
        # A step whose chunk ends before the published graph end (a product
        # still filling its own history) is not on the publication frontier.
        frontier = _published_graph_end() or date.min
        chunk_end = min(
            (
                step.window[1] for step in plan
                if step.action == "materialize" and step.window is not None and step.window[1] > frontier
            ),
            default=None,
        )
        if chunk_end is not None and chunk_end < date.fromisoformat(args.end):
            from .substrate_snapshot import _snapshot_refresh_id

            args.end = chunk_end.isoformat()
            publication_refresh_id = _snapshot_refresh_id(
                start=date.fromisoformat(args.start), end=chunk_end, projects=(),
            )
            plan = [
                replace(step, effective_window=(step.window[0], chunk_end))
                if step.window is not None and step.window[0] < chunk_end < step.window[1] else step
                for step in plan
            ]
    _progress(f"plan ready: {len(plan)} step(s)")
    dependency_model = materializer_dependency_model(plan)
    planned_writer_waves = materializer_execution_waves(dependency_model)
    if args.plan_json:
        if args.promote and args.history == "incremental":
            import duckdb
            from lynchpin.substrate.connection import serving_generation

            try:
                with serving_generation() as serving:
                    full_start, end = date.fromisoformat(args.start), date.fromisoformat(args.end)
                    tail = _bounded_incremental_graph_tail(
                        # Preview has no current candidate to exclude; an
                        # existing same-period generation is a valid baseline.
                        serving.connection, refresh_id=None, full_start=full_start, end=end,
                        requested_tail_start=_incremental_source_tail(plan, full_start=full_start, end=end),
                    )
                    plan = _align_incremental_product_windows(plan, (tail, end), add_missing=not bool(args.only))
            except (_CandidateRejected, MaterializationError, OSError, duckdb.Error) as exc:
                sys.stderr.write(f"incremental plan unavailable: {exc}\n")
                return 1
        sys.stdout.write(json.dumps([step.to_json() for step in plan], indent=2, sort_keys=True) + "\n")
        return 0
    for step in plan:
        _progress(f"{step.action}: {step.name} ({step.reason})")
    # Promotion has a stronger contract than ordinary product refreshes: every
    # writer sees a candidate database, then publication occurs only after the
    # snapshot has recorded a usable promoted generation. This leaves the last
    # serving generation queryable if a materializer or DuckDB fails.
    if args.promote:
        from lynchpin.substrate.connection import bootstrap_candidate_generation, candidate_generation

        if args.bootstrap:
            _progress("bootstrapping an empty substrate through candidate publication")
            generation_context = _candidate_context(
                bootstrap_candidate_generation,
                receipt_refresh_id=publication_refresh_id,
            )
        elif args.rebuild_candidate_indexes:
            _progress("rebuilding candidate indexes from verified logical rows")
            generation_context = _candidate_context(
                candidate_generation,
                rebuild_indexes=True,
                receipt_refresh_id=publication_refresh_id,
            )
        else:
            _progress("cloning verified candidate generation with copy-on-write extents")
            generation_context = _candidate_context(
                candidate_generation,
                receipt_refresh_id=publication_refresh_id,
            )
    else:
        generation_context = nullcontext()

    replaced: list[str] = []
    try:
        with _name_replaced_products(replaced), generation_context as generation:
            if isinstance(generation, CandidateGeneration) and args.history == "incremental":
                from .substrate_snapshot import _snapshot_refresh_id

                publication_refresh_id = _snapshot_refresh_id(
                    start=date.fromisoformat(args.start),
                    end=date.fromisoformat(args.end),
                    projects=(),
                    generation=generation.refresh_id,
                )
                generation.receipt_refresh_id = publication_refresh_id
            prepared_tail_start: date | None = None
            if args.promote and args.history == "incremental":
                end = date.fromisoformat(args.end)
                full_start = date.fromisoformat(args.start)
                requested_tail = _incremental_source_tail(plan, full_start=full_start, end=end)
                prepared_tail_start = requested_tail
                if isinstance(generation, CandidateGeneration):
                    from lynchpin.substrate.connection import connect

                    with connect(generation.candidate, read_only=True) as conn:
                        prepared_tail_start = _bounded_incremental_graph_tail(
                            conn, refresh_id=publication_refresh_id, full_start=full_start, end=end,
                            requested_tail_start=requested_tail,
                        )
                plan = _align_incremental_product_windows(plan, (prepared_tail_start, end), add_missing=not bool(args.only))
                dependency_model = materializer_dependency_model(plan)
                planned_writer_waves = materializer_execution_waves(dependency_model)
            # Independent source reads/computations share waves; canonical
            # product writes and receipt writes are serialized by their own
            # paths/locks. Graph construction remains a barrier after them.
            with _measure_incremental_phase("source_reads") as source_measurement:
                completed_steps = _run_materialization_plan(
                    plan,
                    refresh_id=publication_refresh_id,
                    window=window,
                    full=args.full,
                    continue_on_error=args.promote,
                    progress=lambda event: replaced.append(event["product"]) if event["event"] == "succeeded" else None,
                )
            _record_incremental_phase(
                generation,
                source_measurement,
                metrics=(
                    {"name": "completed_materializer_steps", "unit": "steps", "value": len(completed_steps)},
                    {"name": "planned_materializer_writer_waves", "unit": "waves", "value": len(planned_writer_waves)},
                ),
            )
            _progress("canonical materialization complete")
            if args.promote:
                incremental_tail_start: date | None = None
                if args.history == "incremental":
                    # The replacement domain was resolved from the plan before
                    # any writer ran; a materializer's reported read lookback
                    # (ActivityWatch derived spans crossing midnight) is not a
                    # wider graph replacement.
                    planned_windows = {step.product: step.window for step in plan}
                    refreshed_windows = [
                        window
                        for step in completed_steps
                        if step.action == "materialize"
                        and (window := planned_windows.get(getattr(step, "product", None)) or step.window) is not None
                    ]
                    incremental_tail_start = min(
                        (item[0] for item in refreshed_windows),
                        default=max(date.fromisoformat(args.start), date.fromisoformat(args.end) - timedelta(days=7)),
                    )
                    if isinstance(generation, CandidateGeneration):
                        from lynchpin.substrate.connection import connect

                        with connect(generation.candidate, read_only=True) as conn:
                            incremental_tail_start = _incremental_graph_tail_start(
                                conn,
                                refresh_id=publication_refresh_id,
                                full_start=date.fromisoformat(args.start),
                                requested_tail_start=incremental_tail_start,
                            )
                    if (prepared_tail_start is not None and incremental_tail_start < prepared_tail_start
                            and any(getattr(step, "product", None) in {"activity_content", "personal_daily_signals"} for step in plan)):
                        raise _CandidateRejected(
                            1, "graph replacement window widened after source preparation; explicit bounded catch-up required",
                        )
                    _progress(
                        "derived incremental graph tail: "
                        f"{incremental_tail_start.isoformat()}..{args.end}"
                    )
                elif args.history == "all":
                    _progress(f"derived all-history promotion window: {args.start}..{args.end}")
                date.fromisoformat(args.start)
                date.fromisoformat(args.end)
                from .substrate_snapshot import main as snapshot_main

                snapshot_output = args.snapshot_output or (
                    get_config().local_root / "generated" / "substrate_snapshot.md"
                )
                forwarded = [
                    "--start",
                    args.start,
                    "--end",
                    args.end,
                    "--output",
                    str(snapshot_output),
                    "--progress",
                    args.progress,
                ]
                if isinstance(generation, CandidateGeneration) and args.history == "incremental":
                    forwarded.extend(("--graph-generation", generation.refresh_id))
                if incremental_tail_start is not None:
                    forwarded.extend(("--incremental-tail-start", incremental_tail_start.isoformat()))
                if args.weak_tags:
                    forwarded.append("--weak-tags")
                if not args.all or args.only or args.history == "incremental":
                    forwarded.extend(("--existing-products", "--graph-only"))
                _progress(f"promoting substrate snapshot: {args.start}..{args.end}")
                from ..materialization import prepared_product_reads
                with prepared_product_reads(), _measure_incremental_phase("graph_compute") as graph_measurement:
                    code = snapshot_main(forwarded)
                _record_incremental_phase(
                    generation,
                    graph_measurement,
                    metrics=({"name": "graph_promotions", "unit": "refreshes", "value": 1},),
                )
                if code:
                    raise _CandidateRejected(
                        code,
                        f"substrate snapshot failed with exit code {code}",
                    )
                if isinstance(generation, CandidateGeneration):
                    from .substrate_snapshot import _snapshot_refresh_id
                    from ..analysis.active.substrate_promote import run_substrate_promote
                    from ..core.io import resolve_analysis_path

                    # A graph refresh alone does not restore its typed inputs.
                    # Promote both in this candidate under the same identity.
                    with prepared_product_reads():
                        typed = run_substrate_promote(
                            commit_facts_file=resolve_analysis_path("active_commit_facts.json"),
                            file_changes_file=resolve_analysis_path("active_file_change_facts.json"),
                            symbol_changes_file=resolve_analysis_path("active_symbol_changes.json"),
                            refresh_id=publication_refresh_id,
                            window_start=date.fromisoformat(args.start),
                            # Only partitioned personal products inherit facts
                            # outside the graph's replacement window.
                            partition_window_start=incremental_tail_start,
                            window_end=date.fromisoformat(args.end),
                            write_evidence_graph=False,
                        )
                    if typed.status == "error":
                        raise _CandidateRejected(1, f"typed source promotion failed: {typed.reason}")

                    bind_candidate_publication(
                        generation,
                        publication_refresh_id or _snapshot_refresh_id(
                            start=date.fromisoformat(args.start),
                            end=date.fromisoformat(args.end),
                            projects=(),
                        ),
                    )
                _progress("substrate snapshot promotion complete")
            _progress("auditing materialization readiness")
            with _measure_incremental_phase("verification") as verification_measurement:
                rows = audit_materialization()
                if generation is not None:
                    from lynchpin.substrate.connection import generation_refresh_id

                    if generation_refresh_id(generation.candidate) is None:
                        raise _CandidateRejected(1, "candidate verification found no promoted generation")
            _record_incremental_phase(
                generation,
                verification_measurement,
                metrics=({"name": "audited_datasets", "unit": "datasets", "value": len(rows)},),
                evidence={
                    "audit_snapshot": [
                        {
                            "name": row.name,
                            "status": row.status,
                            "row_count": row.row_count,
                            "first_date": row.first_date.isoformat() if row.first_date else None,
                            "last_date": row.last_date.isoformat() if row.last_date else None,
                            "reason": row.reason,
                        }
                        for row in rows
                    ],
                    "candidate_refresh_id": getattr(generation, "refresh_id", None),
                    "candidate_seed_mode": getattr(generation, "seed_mode", None),
                    "publication_refresh_id": getattr(generation, "expected_refresh_id", None),
                },
            )
            if args.json:
                sys.stdout.write(
                    json.dumps([row.to_json() for row in rows], indent=2, sort_keys=True)
                    + "\n"
                )
            if args.strict and any(row.status != "ready" for row in rows):
                raise _CandidateRejected(1, "strict materialization readiness check failed")
    except CandidateGenerationInterrupted as exc:
        signal_name = signal.Signals(exc.signal_number).name
        _progress(f"promoted materialization interrupted by {signal_name}; candidate was archived")
        return 128 + exc.signal_number
    except CandidateGenerationRejected as exc:
        _progress(f"candidate materialization rejected: {exc}")
        return 1
    except _CandidateRejected as exc:
        _progress(str(exc))
        return exc.code
    return 0


def _progress(message: str) -> None:
    if _PROGRESS_FORMAT == "quiet":
        return
    stamp = datetime.now().astimezone().strftime("%H:%M:%S")
    if _PROGRESS_FORMAT == "json":
        sys.stderr.write(json.dumps({"ts": stamp, "component": "materialize", "message": message}, sort_keys=True) + "\n")
    else:
        sys.stderr.write(f"[{stamp}] materialize: {message}\n")
    sys.stderr.flush()


def _candidate_context(factory: Any, **kwargs: Any) -> Any:
    """Call candidate factories while keeping narrow test/dry-run shims compatible."""
    parameters = inspect.signature(factory).parameters
    if any(parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()):
        return factory(**kwargs)
    return factory(**{key: value for key, value in kwargs.items() if key in parameters})


@contextmanager
def _name_replaced_products(replaced: list[str]) -> Iterator[None]:
    """Name what a run that did not complete had already written.

    Canonical products are kept so the next run can reuse them. They may then
    be newer than the products and the generation that this run left alone.
    """
    try:
        yield
    except BaseException:
        _progress(
            "run did not complete; canonical products already replaced: "
            + (", ".join(sorted(replaced)) or "none")
        )
        raise


def _run_materialization_plan(plan: Any, **kwargs: Any) -> Any:
    parameters = inspect.signature(run_materialization_plan).parameters
    if any(parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()):
        return run_materialization_plan(plan, **kwargs)
    return run_materialization_plan(
        plan,
        **{key: value for key, value in kwargs.items() if key in parameters},
    )


def _measure_incremental_phase(phase: str) -> PhaseMeasurement:
    return measure_phase(phase)


def _record_incremental_phase(
    generation: CandidateGeneration | None,
    measurement: PhaseMeasurement,
    *,
    metrics: tuple[PhaseMetric, ...],
    evidence: dict[str, object] | None = None,
) -> None:
    """Append phase evidence only when this invocation owns a candidate."""
    if generation is None:
        return
    from lynchpin.substrate.connection import connect
    expected_refresh_id = getattr(generation, "expected_refresh_id", None)
    receipt_refresh_id_value = (
        expected_refresh_id
        or getattr(generation, "receipt_refresh_id", None)
        or getattr(generation, "refresh_id", None)
        or "unknown"
    )
    receipt_refresh_id: str = str(receipt_refresh_id_value)
    try:
        with connect(generation.candidate) as conn:
            payload = record_phase_evidence(
                conn,
                refresh_id=receipt_refresh_id,
                measurement=measurement,
                metrics=metrics,
                evidence=evidence,
            )
            conn.execute("CHECKPOINT")
        payload["refresh_id"] = receipt_refresh_id
    except Exception as exc:  # noqa: BLE001 - receipt loss must not hide completed work.
        payload = measurement.payload(metrics=metrics, evidence=evidence)
        payload["refresh_id"] = receipt_refresh_id
        payload["receipt_status"] = "degraded"
        payload["receipt_error"] = f"{type(exc).__name__}: {exc}"
        log.warning(
            "incremental phase receipt write failed: phase=%s status=degraded error=%s",
            measurement.phase,
            exc,
        )
    generation.phase_evidence.append(payload)
    log_phase_evidence(measurement, metrics=metrics, evidence=evidence)


def _incremental_source_tail(plan: Any, *, full_start: date, end: date) -> date:
    return min(
        (step.window[0] for step in plan if step.action == "materialize" and step.window is not None),
        default=max(full_start, end - timedelta(days=7)),
    )


def _bounded_incremental_graph_tail(
    conn: Any, *, refresh_id: str | None, full_start: date, end: date, requested_tail_start: date,
) -> date:
    tail = _incremental_graph_tail_start(
        conn, refresh_id=refresh_id, full_start=full_start, requested_tail_start=requested_tail_start,
    )
    # A missed publication can leave a gap before the normal source tail.
    # Recompute derived consumers across it without changing native tails.
    # ``_catch_up_end`` bounds each pass, so a routine run never becomes an
    # unbounded historical bootstrap.
    maintenance_span = max(timedelta(days=CATCH_UP_MAX_DAYS), end - requested_tail_start)
    if requested_tail_start - tail > maintenance_span:
        raise _CandidateRejected(
            1, f"published graph backlog {tail.isoformat()}..{requested_tail_start.isoformat()} "
            f"exceeds one maintenance span ({maintenance_span.days} days); "
            "explicit bounded catch-up is required",
        )
    return tail

def _incremental_history_start(evidence_start: date, published_start: date | None) -> date:
    """Maintenance extends the published history forward, never backwards.

    Evidence that now begins before the published graph is a backfill; until
    one publishes, this generation claims only the published start onwards.
    """
    if published_start is None or published_start <= evidence_start:
        return evidence_start
    _progress(
        f"evidence before the published graph start ({evidence_start.isoformat()}.."
        f"{(published_start - timedelta(days=1)).isoformat()}) awaits a full-history backfill; "
        f"publishing from {published_start.isoformat()}"
    )
    return published_start


def _published_graph_start() -> date | None:
    """First day of the earliest published all-project graph."""
    from lynchpin.substrate.connection import serving_generation

    try:
        with serving_generation() as serving:
            row = serving.connection.execute(
                "SELECT min(graph.start_date) FROM evidence_graph_build AS graph "
                "JOIN substrate_promotion_run AS promotion ON promotion.refresh_id = graph.refresh_id "
                "AND promotion.status IN ('ok', 'degraded') WHERE len(graph.projects) = 0"
            ).fetchone()
    except Exception:  # noqa: BLE001 - without a readable generation there is no published start
        return None
    return row[0] if row else None


def _published_graph_end() -> date | None:
    from lynchpin.substrate.connection import serving_generation

    try:
        with serving_generation() as serving:
            row = serving.connection.execute(
                "SELECT max(end_date) FROM evidence_graph_build WHERE len(projects) = 0"
            ).fetchone()
    except Exception:  # noqa: BLE001 - without a readable generation there is no frontier
        return None
    return row[0] if row else None


def _catch_up_end(full_start: date, end: date) -> date:
    """Bound one incremental pass to ``CATCH_UP_MAX_DAYS`` past the published graph.

    After a long publication gap each converge pass advances the published
    generation by at most this span; repeated passes reach the present.
    """
    published_end = _published_graph_end()
    if published_end is None or published_end < full_start:
        return end
    return min(end, published_end + timedelta(days=CATCH_UP_MAX_DAYS))


def _align_incremental_product_windows(plan: Any, window: tuple[date, date], *, add_missing: bool = True) -> list[Any]:
    """Recheck graph consumers and include their required window dependencies."""
    roots = {"activity_content", "personal_daily_signals"}
    canonical = roots | {"activitywatch_derived", "temporal_signals", "sleep_productivity"}
    existing = {step.product: step for step in plan}
    requested = {step.product: step for step in plan_materializations(window=window)}
    candidates = {**existing, **requested}
    selected = {
        product for product in roots
        if (product in existing and existing[product].action == "materialize")
        or (product in requested and requested[product].action == "materialize"
            and (add_missing or product in existing))
    }
    while True:
        expanded = set(selected)
        for product in selected:
            expanded.update(
                dependency for dependency in candidates[product].dependencies
                if dependency in requested and requested[dependency].action == "materialize"
                and (requested[dependency].raw_read_permission == "none"
                     or dependency in existing and existing[dependency].action == "materialize")
            )
        # A producer selected by either plan also invalidates its prepared
        # canonical consumers; do not leave an earlier reused sibling stale.
        actual_writers = selected | {product for product, step in existing.items() if step.action == "materialize"}
        expanded.update(product for product, step in candidates.items()
                        if product in canonical and step.action in {"materialize", "skip"}
                        and (add_missing or product in existing)
                        and any(dependency in actual_writers for dependency in step.dependencies))
        if expanded == selected:
            break
        selected = expanded
    aligned = dict(existing)
    # Keep required reuse/refusal outcomes visible. An explicit graph window
    # cannot authorize a native import omitted or withheld by maintenance.
    for product in selected:
        for dependency in candidates[product].dependencies:
            needed = requested.get(dependency)
            if needed is None:
                continue
            original = existing.get(dependency)
            if (needed.action == "materialize" and needed.raw_read_permission != "none"
                    and (original is None or original.action != "materialize")):
                refusal = replace(
                    original or needed,
                    action=original.action if original is not None else "check-only",
                    status="partial",
                    reason="native dependency requires source-local preparation; graph-window planning cannot authorize its import",
                )
                aligned[dependency] = refusal
                _progress(f"{refusal.action}: {dependency} ({refusal.reason})")
            elif needed.action != "materialize":
                aligned.setdefault(dependency, needed)
    for product in sorted(selected):
        original = existing.get(product)
        # Native/source-local writers keep their own maintenance tail. Newly
        # required dependencies use the explicit bounded planner's contract.
        if product not in canonical and original is not None:
            continue
        step = candidates[product]
        adjusted = replace(
            step, action="materialize",
            effective_window=window if product in canonical else step.effective_window,
            reason=f"graph replacement window {window[0].isoformat()}..{window[1].isoformat()}: {step.reason}",
        )
        aligned[product] = adjusted
        _progress(f"materialize: {product} ({adjusted.reason})")
    return list(aligned.values())

def _incremental_graph_tail_start(
    conn: Any,
    *,
    refresh_id: str | None,
    full_start: date,
    requested_tail_start: date,
) -> date:
    from lynchpin.substrate.graph import compatible_graph_predecessor

    predecessor = compatible_graph_predecessor(
        conn,
        current_refresh_id=refresh_id or "",
        full_start=full_start,
        tail_start=full_start,
        projects=(),
    )
    if predecessor is None:
        raise MaterializationError("incremental_graph", reason="no compatible published graph predecessor")
    predecessor_end = conn.execute(
        "SELECT end_date FROM evidence_graph_build WHERE refresh_id = ?",
        [predecessor],
    ).fetchone()[0]
    return max(full_start, min(requested_tail_start, predecessor_end))


def _all_history_window() -> tuple[date, date]:
    from datetime import timedelta

    audited = [
        row for row in audit_materialization()
        if row.first_date is not None and row.last_date is not None
    ]
    rows = [row for row in audited if row.status == "ready"]
    if not rows:
        raise MaterializationError(
            "materialized-datasets",
            reason="no ready materialized dataset has date bounds",
        )
    # A product that is out of date still holds its first day, and a full run
    # rebuilds it: leaving it out would publish a history without that day.
    start = min(row.first_date for row in audited if row.first_date is not None)
    last = max(row.last_date for row in rows if row.last_date is not None)
    # A source may carry a future-dated record; no run can cover that day yet.
    return start, min(last + timedelta(days=1), logical_date(datetime.now().astimezone()) + timedelta(days=1))


if __name__ == "__main__":
    raise SystemExit(main())
