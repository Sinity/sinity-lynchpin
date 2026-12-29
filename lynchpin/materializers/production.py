"""Production catalog planning and execution.

The audit module still owns source-specific coverage probes.  This module owns
the decision to run them, the typed production plan, handler resolution, and
execution ordering.
"""

from __future__ import annotations

import json
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextvars import copy_context
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from threading import Lock
from typing import Any, Callable, Iterable, Literal, TYPE_CHECKING

from ..core.primitives import logical_date
from .catalog import PRODUCT_CATALOG, handler_registry
from .executor import StepContext, validate_step_contract
from .specs import PlanStep, ProductSpec, StepResult

if TYPE_CHECKING:
    from ..materialization import MaterializationResult

_INCREMENTAL_MAX_CATCHUP_DAYS = 31
_MAINTENANCE_DEBOUNCE_SECONDS = 15 * 60
_INCREMENTAL_OVERLAP_DAYS: dict[str, int] = {
    "activitywatch": 2,
    "activitywatch_event_index": 2,
    "activity_content": 2,
    "activitywatch_derived": 2,
    "atuin": 2,
    "machine": 2,
    "keylog_analysis": 2,
    "personal_daily_signals": 2,
    "spotify_daily": 2,
    "temporal_signals": 7,
    "sleep_productivity": 7,
    "github_context": 2,
    "webhistory": 7,
    "irc": 7,
}


def _audit():
    from .. import materialization

    return materialization


def _incremental_window(
    row: Any, *, end: date, completed_end: date | None = None
) -> tuple[date, date] | None:
    if row.first_date is None or row.last_date is None or end <= row.first_date:
        return None
    cursor = max(row.last_date, completed_end - timedelta(days=1)) if completed_end else row.last_date
    if end - cursor > timedelta(days=_INCREMENTAL_MAX_CATCHUP_DAYS):
        start = max(row.first_date, cursor)
        return start, min(end, start + timedelta(days=_INCREMENTAL_MAX_CATCHUP_DAYS))
    overlap = _INCREMENTAL_OVERLAP_DAYS.get(row.name, 7)
    return max(row.first_date, min(cursor, end - timedelta(days=overlap))), end


def _unfinished_bounded_window(
    row: Any, *, end: date, available_end: date | None = None
) -> date | None:
    """A bounded manifest can be input-current while its later dates are unscanned."""
    for path in row.materialized_paths:
        if not (path.name == "manifest.json" or path.name.endswith(".manifest.json")) or not path.is_file():
            continue
        try:
            manifest = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(manifest, dict) or not manifest.get("window_start"):
                continue
            completed_end = date.fromisoformat(str(manifest["window_end"]))
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
            continue
        if available_end is not None and completed_end >= available_end:
            # The complete upstream export has been scanned. Later empty
            # dates are not new input and must not drive repeated catch-up.
            continue
        if completed_end < end and (
            row.last_date is None or row.last_date < end - timedelta(days=1)
        ):
            return completed_end
    return None


def _step(
    spec: ProductSpec,
    *,
    row: Any,
    action: str,
    reason: str,
    window: tuple[date, date] | None,
) -> PlanStep:
    generation = _audit()._dataset_fingerprint(row)
    spec = replace(
        spec,
        input_generation=generation,
        output=replace(spec.output, generation=generation),
    )
    return PlanStep(
        product=spec.product,
        spec=spec,
        dependencies=tuple(sorted(dependency.product for dependency in spec.dependencies if dependency.required)),
        requested_window=window,
        effective_window=window,
        input_generation=generation,
        raw_read_permission=spec.raw_read_permission,
        output=spec.output,
        phase=spec.phase,
        resources=spec.resources,
        window_policy=spec.window_policy,
        action=action,
        reason=reason,
        materialization_hint=_audit().source_contract(spec.product).materialization_hint,
        status=row.status,
    )


def ensure_materialized(
    name: str,
    *,
    window: tuple[date, date] | None = None,
    budget: Literal["inline", "manual", "observed"] = "inline",
    force: bool = False,
    cfg: Any | None = None,
) -> "MaterializationResult":
    """Ensure one source/product is materialized enough for a read path.

    Coverage probes remain in the audit module, while this typed production
    boundary owns the decision and closed-registry execution route.
    """

    if budget not in {"inline", "manual", "observed"}:
        raise ValueError(f"unsupported materialization budget: {budget}")

    audit = _audit()
    started = datetime.now(timezone.utc)
    cfg = cfg or audit.get_config()
    contract = audit.source_contract(name)
    before = audit._audit_one(name, cfg=cfg)

    if name == "activitywatch_derived" and not force and budget == "inline":
        # Canonical input identity belongs to this derivative, but freshness
        # against new native events belongs to the index producer. Check that
        # boundary before accepting an otherwise unchanged derivative.
        upstream = audit.ensure_materialized(
            "activitywatch_event_index", window=window, budget=budget, cfg=cfg
        )
        if upstream.status not in {"ready", "updated", "coverage_bound"}:
            return audit._materialization_result(
                before, status="failed", changed=False,
                reason=f"dependency activitywatch_event_index: {upstream.reason}",
                started=started, window=window,
            )
        before = audit._audit_one(name, cfg=cfg)

    if (
        name == "activity_content"
        and budget != "observed"
        and audit._product_recently_refreshed(name)
        and not force
    ):
        sufficient = before.status == "ready" and audit._materialized_enough_for_window(
            before, window, recently_refreshed=True
        )
        status = "ready" if sufficient else "failed"
        return audit._materialization_result(
            before,
            status=status,
            changed=False,
            reason=(
                "activity-content materialization is within the freshness interval; "
                f"retaining current {before.status} product: {before.reason}"
                if sufficient else
                "activity-content materialization is within the freshness interval, "
                "but the product is not ready for the requested coverage"
            ),
            started=started,
            window=window,
        )

    if (
        not force
        and (before.status == "ready" or before.tail_stale)
        and audit._materialized_enough_for_window(
            before,
            window,
            recently_refreshed=budget != "observed" and audit._product_recently_refreshed(name),
        )
    ):
        return audit._materialization_result(
            before,
            status="ready",
            changed=False,
            reason=before.reason,
            started=started,
            window=window,
        )

    if contract.materialization_mode == "coverage_bound":
        return audit._materialization_result(
            before,
            status="coverage_bound",
            changed=False,
            reason="source coverage is bounded by external exports; Lynchpin cannot extend it locally",
            started=started,
            window=window,
        )

    if contract.materialization_mode == "external":
        return audit._materialization_result(
            before,
            status="manual",
            changed=False,
            reason=contract.materialization_hint,
            started=started,
            window=window,
        )

    if contract.materialization_mode == "live" and not force:
        status = "ready" if before.status == "ready" else "blocked"
        return audit._materialization_result(
            before,
            status=status,
            changed=False,
            reason=before.reason,
            started=started,
            window=window,
        )

    if name not in PRODUCT_CATALOG:
        return audit._materialization_result(
            before,
            status="blocked",
            changed=False,
            reason="no transparent materializer is defined for this contract",
            started=started,
            window=window,
        )

    if budget == "observed":
        # Decide from the same observation that failed the readiness check.
        # A second audit could describe a different generation.
        readable = (
            before.status != "missing"
            and bool(before.materialized_paths)
            and all(path.exists() for path in before.materialized_paths)
            and bool(audit._first_manifest(before.materialized_paths))
        )
        known_gap = before.status == "ready" and audit._gaps_are_known(before, window)
        reason = before.reason
        if before.incremental_blocked_reason:
            reason = before.incremental_blocked_reason
        elif known_gap:
            reason = "the scanned interval includes days without a capture"
        elif before.status == "ready":
            reason = "product does not cover the requested window"
        return audit._materialization_result(
            replace(before, status="ready") if readable else before,
            status="coverage_bound" if readable else "blocked",
            changed=False, reason=reason, started=started, window=window,
            convergeable=not known_gap and not before.incremental_blocked_reason and (
                PRODUCT_CATALOG[name].window_policy == "unbounded"
                or (before.first_date is not None and before.last_date is not None)
            ),
        )

    if budget == "manual":
        return audit._materialization_result(
            before,
            status="blocked",
            changed=False,
            reason="materialization requires local work but budget is manual",
            started=started,
            window=window,
        )

    try:
        for dependency in PRODUCT_CATALOG[name].dependencies:
            if not dependency.required:
                # Read as retained; a plan orders it first when both change.
                continue
            dependency_result = audit.ensure_materialized(
                dependency.product, window=window, budget=budget, cfg=cfg
            )
            if dependency_result.status not in {"ready", "updated", "coverage_bound"}:
                return audit._materialization_result(
                    before,
                    status="failed",
                    changed=False,
                    reason=f"dependency {dependency.product}: {dependency_result.reason}",
                    started=started,
                    window=window,
                )
        definition = handler_registry().resolve(PRODUCT_CATALOG[name].handler)
        definition.handler(
            StepContext(
                _step(PRODUCT_CATALOG[name], row=before, action="materialize", reason="ensure materialized", window=window),
                {},
                {"window": window},
            )
        )
    except Exception as exc:
        if audit._can_read_stale_github_context(before, window):
            return audit._materialization_result(
                before,
                status="blocked",
                changed=False,
                reason=f"GitHub network refresh failed; existing canonical context product is stale: {exc}",
                started=started,
                window=window,
                diagnostics=(type(exc).__name__, "stale_github_context"),
            )
        return audit._materialization_result(
            before,
            status="failed",
            changed=False,
            reason=str(exc),
            started=started,
            window=window,
            diagnostics=(type(exc).__name__,),
        )

    after = audit._audit_one(name, cfg=cfg)
    audit._PRODUCT_REFRESHED_AT[name] = audit.monotonic()
    enough_for_window = audit._materialized_enough_for_window(after, window, just_refreshed=True)
    after_usable = after.status == "ready" or after.tail_stale
    status = "updated" if after_usable and enough_for_window else "failed"
    if not after_usable:
        reason = f"materializer ran but product is still {after.status}: {after.reason}"
    elif not enough_for_window:
        reason = "materializer ran but continuous product still does not cover the requested window"
    else:
        reason = after.reason
    return audit._materialization_result(
        after,
        status=status,
        changed=status == "updated",
        reason=reason,
        started=started,
        window=window,
    )


def plan_materializations(
    *,
    cfg: Any | None = None,
    force: bool = False,
    window: tuple[date, date] | None = None,
    maintenance: bool = False,
    maintenance_end: date | None = None,
) -> list[PlanStep]:
    """Build the deterministic typed production plan."""

    from ..materialization import OBSERVED_DAY_PRODUCTS

    if maintenance and window is not None:
        raise ValueError("maintenance planning and an explicit window are mutually exclusive")
    audit = _audit()
    cfg = cfg or audit.get_config()
    end = maintenance_end or (logical_date(datetime.now(timezone.utc)) + timedelta(days=1))
    steps: list[PlanStep] = []
    rows = tuple(audit.audit_materialization(cfg=cfg))
    spotify = next((row for row in rows if row.name == "spotify"), None)
    spotify_end = (
        spotify.last_date + timedelta(days=1)
        if spotify is not None and spotify.status == "ready" and spotify.last_date is not None
        else None
    )
    for row in rows:
        spec = PRODUCT_CATALOG.get(row.name)
        if spec is None:
            continue
        unfinished_window = _unfinished_bounded_window(
            row, end=end, available_end=spotify_end if row.name == "spotify_daily" else None
        ) if maintenance else None
        step_window: tuple[date, date] | None = None
        if force:
            action, reason = "materialize", row.reason
        elif maintenance:
            if getattr(row, "incremental_blocked_reason", None):
                action, reason = "check-only", row.incremental_blocked_reason
            elif row.name == "machine":
                action, reason = "check-only", "machine reads use live SQLite or the canonical fallback; refresh the offline NDJSON copy with the materialize_machine_fallback operation"
            elif row.repair_required:
                step_window = _incremental_window(row, end=end)
                if step_window is None:
                    action, reason = "check-only", "incremental maintenance requires a proven historical product; run explicit repair/backfill"
                else:
                    action = "materialize"
                    reason = f"incremental tail {step_window[0].isoformat()}..{step_window[1].isoformat()}: {row.reason}; historical repair remains explicitly bounded"
            elif row.status == "ready" and not row.tail_stale and not unfinished_window:
                action, reason = "skip", "canonical product is ready"
            elif not unfinished_window and _recently_materialized(row) and (
                row.last_date is None
                or end - row.last_date <= timedelta(days=_INCREMENTAL_MAX_CATCHUP_DAYS)
            ):
                action, reason = (
                    "skip",
                    "canonical product was refreshed within the maintenance debounce window",
                )
            elif spec.window_policy == "unbounded":
                action, reason = "materialize", f"refresh unbounded product: {row.reason}"
            else:
                completed_end = unfinished_window if row.status == "ready" and not row.tail_stale else None
                step_window = _incremental_window(row, end=end, completed_end=completed_end)
                if step_window is None:
                    action = "check-only"
                    reason = "incremental maintenance requires a proven historical product; run explicit repair/backfill"
                else:
                    action = "materialize"
                    reason = f"incremental tail {step_window[0].isoformat()}..{step_window[1].isoformat()}: {row.reason}"
        elif window is not None:
            if audit._materialized_enough_for_window(row, window):
                action, reason = "skip", "canonical product covers requested window"
            else:
                action, reason, step_window = "materialize", row.reason, window
        elif row.status != "ready":
            action, reason = "materialize", row.reason
        elif row.name in OBSERVED_DAY_PRODUCTS and (scanned_end := _unfinished_bounded_window(row, end=end)):
            # Its inputs are unchanged, but the last bounded scan stopped
            # short of the present, so later days are not yet known gaps.
            step_window = max(row.first_date, scanned_end - timedelta(days=7)), end
            action, reason = "materialize", f"bounded scan ended {scanned_end.isoformat()}"
        else:
            action, reason = "skip", "canonical product is ready"
        if action != "skip":
            steps.append(_step(spec, row=row, action=action, reason=reason, window=step_window))
    # A ready consumer is invalidated by a producer rebuilt in this pass or
    # by a prerequisite that the plan cannot bring to readiness.
    by_product = {step.product: step for step in steps}
    while True:
        added = False
        for row in rows:
            spec = PRODUCT_CATALOG.get(row.name)
            if spec is None or row.name in by_product:
                continue
            producers = [
                by_product[dependency.product]
                for dependency in spec.dependencies
                if dependency.product in by_product
                and (
                    by_product[dependency.product].action == "materialize"
                    or dependency.required and by_product[dependency.product].status != "ready"
                )
            ]
            if producers:
                required = {dependency.product for dependency in spec.dependencies if dependency.required}
                # An optional input's own rebuild extent says nothing about how
                # much of this consumer changed.
                blocking = [step for step in producers if step.product in required]
                producer_windows = [step.effective_window for step in blocking]
                if not blocking:
                    step_window = _incremental_window(row, end=end) if maintenance else window
                elif spec.window_policy == "bounded" and all(item is not None for item in producer_windows):
                    step_window = (
                        min(item[0] for item in producer_windows if item is not None),
                        max(item[1] for item in producer_windows if item is not None),
                    )
                else:
                    step_window = None
                step = _step(spec, row=row, action="materialize", reason="dependency is materialized in this plan", window=step_window)
                steps.append(step)
                by_product[row.name] = step
                added = True
        if not added:
            break
    return steps


def _recently_materialized(row: Any) -> bool:
    """Prevent a live tail from invalidating the run that just produced it."""
    mtimes = [
        path.stat().st_mtime
        for path in row.materialized_paths
        if path.exists() and path.is_file()
    ]
    if not mtimes:
        return False
    age_seconds = datetime.now(timezone.utc).timestamp() - max(mtimes)
    return 0 <= age_seconds <= _MAINTENANCE_DEBOUNCE_SECONDS


def materializer_dependency_model(plan: Iterable[PlanStep]) -> tuple[PlanStep, ...]:
    """Return the typed materialization steps in deterministic plan order."""

    return tuple(step for step in sorted(plan, key=lambda item: item.product) if step.action == "materialize")


def materializer_execution_waves(plan: Iterable[PlanStep]) -> tuple[tuple[PlanStep, ...], ...]:
    """Build deterministic dependency and exclusivity waves."""

    pending = {step.product: step for step in plan if step.action == "materialize"}
    completed: set[str] = set()
    waves: list[tuple[PlanStep, ...]] = []
    while pending:
        ready = [step for step in pending.values() if all(dependency.product not in pending for dependency in step.spec.dependencies)]
        if not ready:
            raise ValueError(f"materialization dependency cycle or unresolved producer: {', '.join(sorted(pending))}")
        wave: list[PlanStep] = []
        for step in sorted(ready, key=lambda item: item.product):
            occupied = set().union(*(item.resources.exclusive for item in wave))
            if occupied.isdisjoint(step.resources.exclusive):
                wave.append(step)
        if not wave:
            raise ValueError("ready materializers are mutually exclusive")
        waves.append(tuple(wave))
        completed.update(step.product for step in wave)
        for step in wave:
            pending.pop(step.product)
    return tuple(waves)


def run_materialization_plan(
    steps: Iterable[PlanStep],
    *,
    refresh_id: str | None = None,
    window: tuple[date, date] | None = None,
    full: bool = False,
    continue_on_error: bool = False,
    progress: Callable[[dict[str, Any]], None] | None = None,
) -> list[PlanStep]:
    """Execute typed source steps while preserving receipts and failure policy."""

    from ..materialization import require_product_writes

    require_product_writes("materialization plan")
    audit = _audit()
    registry = handler_registry()
    steps = tuple(steps)
    selected = tuple(step for step in steps if step.action == "materialize")
    refresh_id = refresh_id or f"materialize:{datetime.now(timezone.utc).isoformat()}"
    ran: list[PlanStep] = []
    ran_lock = Lock()
    progress_lock = Lock()

    def emit(step: PlanStep, event: str, **details: Any) -> None:
        if progress is None:
            return
        payload = {
            "schema": "lynchpin.materialization-progress.v1",
            "refresh_id": refresh_id,
            "project": "lynchpin",
            "stage": "source-materialize",
            "product": step.product,
            "event": event,
            "observed_at": datetime.now(timezone.utc).isoformat(),
            **details,
        }
        # Progress output must never change a source result. Serialize callback
        # writes because independent materializers run in worker threads.
        with progress_lock:
            try:
                progress(payload)
            except Exception:
                pass
    outcomes: dict[str, StepResult] = {
        step.product: StepResult(
            step.product,
            "reused" if step.status == "ready" else "unavailable",
            step.reason,
            step.output if step.status == "ready" else None,
        )
        for step in steps
        if step.action != "materialize"
    }

    def run_one(step: PlanStep, dependencies: dict[str, StepResult], queued_at: datetime) -> StepResult:
        effective_window = step.effective_window if step.effective_window is not None else window
        started = datetime.now(timezone.utc)
        emit(step, "started", queue_wait_seconds=round((started - queued_at).total_seconds(), 3), effective_window=audit._window_payload(effective_window))
        audit._record_materialization_step(refresh_id, step.product, "started", step.reason, started_at=started)
        try:
            definition = registry.resolve(step.spec.handler)
            validate_step_contract(step, definition)
            value = definition.handler(
                StepContext(
                    step,
                    dependencies,
                    {"refresh_id": refresh_id, "window": effective_window, "full": full},
                )
            )
        except Exception as exc:
            emit(step, "failed", elapsed_seconds=round((datetime.now(timezone.utc) - started).total_seconds(), 3), error_type=type(exc).__name__)
            audit._record_materialization_step(
                refresh_id,
                step.product,
                "error",
                json.dumps({"error": str(exc), "effective_window": audit._window_payload(effective_window)}, sort_keys=True),
                started_at=started,
                finished_at=datetime.now(timezone.utc),
            )
            if not continue_on_error:
                raise
            return StepResult(step.product, "failed", "handler raised", error=f"{type(exc).__name__}: {exc}")
        row_count = audit._int_or_none(value.get("row_count")) if isinstance(value, dict) else None
        if step.product == "activitywatch_derived" and isinstance(value, dict):
            first, last = value.get("window_start"), value.get("window_end")
            if isinstance(first, str) and isinstance(last, str):
                effective_window = date.fromisoformat(first), date.fromisoformat(last)
        audit._record_materialization_step(
            refresh_id,
            step.product,
            "ok",
            json.dumps({"status": "materialized", "effective_window": audit._window_payload(effective_window)}, sort_keys=True),
            row_count=row_count,
            started_at=started,
            finished_at=datetime.now(timezone.utc),
        )
        audit._PRODUCT_REFRESHED_AT[step.product] = audit.monotonic()
        emit(step, "succeeded", effective_window=audit._window_payload(effective_window), elapsed_seconds=round((datetime.now(timezone.utc) - started).total_seconds(), 3), row_count=row_count)
        with ran_lock:
            ran.append(replace(step, effective_window=effective_window))
        return StepResult(step.product, "succeeded", "materialized", step.output)

    pending = {step.product: step for step in selected}
    running: dict[Future[StepResult], PlanStep] = {}
    with ThreadPoolExecutor(max_workers=max(1, len(selected)), thread_name_prefix="lynchpin-materialize") as executor:
        while pending or running:
            progressed = False
            occupied = set().union(*(step.resources.exclusive for step in running.values()))
            active_products = {step.product for step in running.values()}
            for product, step in sorted(tuple(pending.items())):
                if any(
                    dependency.product in pending or dependency.product in active_products
                    for dependency in step.spec.dependencies
                ):
                    continue
                blocked = next(
                    (dependency for dependency in step.dependencies if dependency in outcomes and outcomes[dependency].status in {"failed", "skipped", "unavailable"}),
                    None,
                )
                if blocked is not None:
                    reason = f"dependency {blocked} {outcomes[blocked].status}"
                    outcomes[product] = StepResult(product, "skipped", reason)
                    audit._record_materialization_step(
                        refresh_id, product, "skipped", reason, finished_at=datetime.now(timezone.utc),
                    )
                    emit(step, "skipped", reason=reason)
                elif occupied.isdisjoint(step.resources.exclusive):
                    dependencies = {name: outcomes[name] for name in step.dependencies if name in outcomes}
                    future = executor.submit(copy_context().run, run_one, step, dependencies, datetime.now(timezone.utc))
                    running[future] = step
                    active_products.add(product)
                    occupied.update(step.resources.exclusive)
                else:
                    continue
                pending.pop(product)
                progressed = True
            if progressed:
                continue
            if not running:
                raise ValueError(f"materialization dependency cycle or unresolved producer: {', '.join(sorted(pending))}")
            done, _ = wait(running, return_when=FIRST_COMPLETED)
            for future in done:
                step = running.pop(future)
                outcomes[step.product] = future.result()
    failed = sorted(product for product, outcome in outcomes.items() if outcome.status in {"failed", "skipped"})
    if failed:
        from ..core.errors import MaterializationError

        causes = "; ".join(
            f"{product}: {outcomes[product].error or outcomes[product].reason}"
            for product in failed
        )
        raise MaterializationError(
            "convergence",
            reason=f"materialization failed or skipped for {', '.join(failed)}; candidate promotion requires compatible products; {causes}",
        )
    return sorted(ran, key=lambda step: step.product)


def run_materializer_by_name(name: str) -> dict[str, Any]:
    specs = PRODUCT_CATALOG
    if name not in specs:
        from ..core.errors import MaterializationError

        raise MaterializationError(name, reason="no transparent materializer is defined for this contract")
    step = _step(specs[name], row=type("Status", (), {"status": "pending"})(), action="materialize", reason="direct materializer invocation", window=None)
    ran = run_materialization_plan((step,))
    return {"status": "materialized", "product": name} if ran else {"status": "failed", "product": name}


__all__ = [
    "ensure_materialized",
    "materializer_dependency_model",
    "materializer_execution_waves",
    "plan_materializations",
    "run_materialization_plan",
    "run_materializer_by_name",
]
