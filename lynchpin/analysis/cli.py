"""CLI entrypoint for running modularized analyses.

Individual subcommands remain useful for debugging and one-off runs. Generated
markdown summaries from the map commands default to the configured
knowledgebase-backed analysis artefact root, not tracked docs.
"""

from __future__ import annotations

import os
import sys
import json
from datetime import date, datetime
from pathlib import Path

import typer

from .core import canonical as canonical_module
from .core import commit_facts as core_commit_facts
from .core.materialization_report import write_materialization_report
from .core.materialization_intelligence import (
    analysis_materialization_policies,
    executable_steps,
    materialization_plan_for_dag,
    render_materialization_plan,
)
from lynchpin.ingest.materialization_status import (
    compact_materialization_status,
    diagnostic_ledger_status_payload,
)
from lynchpin.core.freshness import (
    freshness_dependencies,
    freshness_explain_target,
    latest_receipts,
)
from lynchpin.core.config import get_config
from lynchpin.core.io import resolve_analysis_path
from .claim_calibration import write_claim_calibration
from .ecosystem import cli as ecosystem_cli
from .google_takeout_mining import write_google_takeout_retrospective
from .keylog import DEFAULT_HYPRLAND_BINDINGS, write_keylog_analysis
from .machine.below import DEFAULT_STABILITY_ROOT, export_live_below_window, write_below_analysis
from .machine.telemetry import write_machine_telemetry_analysis
from .personal_interest_fusion import write_personal_interest_trace
from .projects import cli as projects_cli
from .materialize import _rolling_window, current_state_dag, machine_analysis_dag, personal_reports_dag

ANALYSIS_SPEC = os.path.join(os.path.dirname(__file__), 'analysis_spec.json')


def _parse_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise typer.BadParameter(f"invalid date: {value!r}") from exc


def _opt_date(value: str | None) -> date | None:
    return _parse_date(value) if value else None


def build_app() -> typer.Typer:
    app = typer.Typer(
        help="Codebase analysis suite CLI",
        no_args_is_help=True,
        pretty_exceptions_show_locals=False,
        context_settings={"help_option_names": ["-h", "--help"]},
    )

    ecosystem_cli.register_commands(app, analysis_spec=ANALYSIS_SPEC)
    projects_cli.register_commands(app)
    from .input_activity_cli import register_commands as register_input_activity

    register_input_activity(app)

    _register_canonical(app)
    _register_status(app)
    _register_commit(app)
    _register_machine(app)
    _register_misc(app)

    return app


def _register_canonical(app: typer.Typer) -> None:
    @app.command("analysis-validate", help="Validate canonical artifacts + invariants")
    def _analysis_validate(
        spec: str = typer.Option(ANALYSIS_SPEC, "--spec"),
    ) -> None:
        issues = canonical_module.validate_analysis_artifacts(spec)
        if issues:
            print('Validation FAILED:')
            for issue in issues:
                print(f'  - {issue}')
            raise typer.Exit(code=1)
        print('Validation OK')


def _register_status(app: typer.Typer) -> None:
    @app.command("status", help="Print compact materialization-first Lynchpin status")
    def _status(
        json_output: bool = typer.Option(False, "--json", help="emit the full compact status payload as JSON"),
    ) -> None:
        payload = compact_materialization_status()
        if json_output:
            print(json.dumps(payload, sort_keys=True))
            return
        materialization = payload.get("materialization") or {}
        print(
            "lynchpin-status: "
            f"{payload.get('health')} "
            f"materialization={materialization.get('status')}"
        )

    @app.command("analysis-status", help="Build machine-readable analysis status dashboard")
    def _analysis_status(
        out: str | None = typer.Option(None, "--out"),
        spec: str = typer.Option(ANALYSIS_SPEC, "--spec"),
    ) -> None:
        from .core import status as analysis_status

        target = out or resolve_analysis_path('analysis_status.json')
        analysis_status.run_analysis_status(target, spec_path=spec)


def _register_commit(app: typer.Typer) -> None:
    @app.command("commit-facts", help="Build canonical commit fact table (raw transport only)")
    def _commit_facts(
        spec: str = typer.Option(ANALYSIS_SPEC, "--spec"),
        out: str | None = typer.Option(None, "--out"),
    ) -> None:
        target = out or resolve_analysis_path('commit_facts.json')
        core_commit_facts.run_commit_facts(spec, target)

    @app.command("commit-shards", help="Build deterministic shard manifests from commit facts")
    def _commit_shards(
        commit_facts: str | None = typer.Option(None, "--commit-facts"),
        out: str | None = typer.Option(None, "--out"),
    ) -> None:
        facts = commit_facts or resolve_analysis_path('commit_facts.json')
        target = out or resolve_analysis_path('commit_shards.json')
        core_commit_facts.run_commit_shards(facts, target)


def _register_machine(app: typer.Typer) -> None:
    @app.command("machine-telemetry", help="Build general statistical analysis over machine telemetry substrate rows")
    def _machine_telemetry(
        start: str = typer.Option(None, "--start"),
        end: str = typer.Option(None, "--end"),
        out: str | None = typer.Option(None, "--out"),
    ) -> None:
        target = Path(out or resolve_analysis_path('machine_telemetry_analysis.json'))
        analysis = write_machine_telemetry_analysis(target, start=_opt_date(start), end=_opt_date(end))
        print(f"machine-telemetry: {analysis.coverage.sample_count} metric samples -> {target}")

    @app.command("machine-below", help="Build bounded below process/cgroup analysis from exported windows")
    def _machine_below(
        root: str = typer.Option(str(DEFAULT_STABILITY_ROOT), "--root"),
        top_n: int = typer.Option(20, "--top-n"),
        out: str | None = typer.Option(None, "--out"),
    ) -> None:
        target = Path(out or resolve_analysis_path('machine_below_analysis.json'))
        analysis = write_below_analysis(target, root=Path(root), top_n=top_n)
        print(f"machine-below: {len(analysis.system)} bounded windows -> {target}")

    @app.command("machine-below-export-window", help="Export one live below window into bounded CSV files")
    def _machine_below_export_window(
        begin: str = typer.Option(..., "--begin", help="Begin time accepted by below replay/dump"),
        end: str | None = typer.Option(None, "--end", help="End time accepted by below replay/dump"),
        duration: str | None = typer.Option("5 min", "--duration", help="Duration when --end is omitted"),
        root: str = typer.Option(str(DEFAULT_STABILITY_ROOT), "--root"),
        capture_id: str | None = typer.Option(None, "--capture-id"),
        top_n: int = typer.Option(20, "--top-n"),
        timeout_s: int = typer.Option(60, "--timeout-s"),
    ) -> None:
        export = export_live_below_window(
            root=Path(root),
            begin=begin,
            end=end,
            duration=duration,
            capture_id=capture_id,
            top_n=top_n,
            timeout_s=timeout_s,
        )
        print(
            "machine-below-export-window: "
            f"{export.capture_id} system={export.system_rows} "
            f"process={export.process_rows} cgroup={export.cgroup_rows} -> {export.report_path}"
        )
        if export.errors:
            for error in export.errors:
                print(f"error: {error}", file=sys.stderr)
            raise typer.Exit(1)



def _register_misc(app: typer.Typer) -> None:
    @app.command("lynchpin-self", help="Run Lynchpin self-analysis (module breakdown, import graph, coverage)")
    def _lynchpin_self(
        out: str | None = typer.Option(None, "--out"),
    ) -> None:
        from .core.self_analysis import run_self_analysis

        target = out or resolve_analysis_path('lynchpin_self_metrics.json')
        metrics = run_self_analysis(out_file=target)
        print(f"lynchpin-self: {metrics.total_files} files, {metrics.total_code_lines} code lines")
        print(f"  subpackages: {', '.join(s.subpackage + f' ({s.code_lines})' for s in metrics.subpackages)}")
        if metrics.isolation_warnings:
            print(f"  isolation: {'; '.join(metrics.isolation_warnings)}")

    @app.command("google-takeout-retrospective", help="Mine Google Takeout products into retrospective structures")
    def _google_takeout_retrospective(
        start: str = typer.Option(None, "--start"),
        end: str = typer.Option(None, "--end"),
        session_gap_min: int = typer.Option(45, "--session-gap-min"),
        top_n: int = typer.Option(50, "--top-n"),
        out: str | None = typer.Option(None, "--out"),
    ) -> None:
        target = Path(out or resolve_analysis_path("google_takeout_retrospective.json"))
        report = write_google_takeout_retrospective(
            target,
            start=_opt_date(start),
            end=_opt_date(end),
            session_gap_min=session_gap_min,
            top_n=top_n,
        )
        print(
            "google-takeout-retrospective: "
            f"{report.event_count} events, {report.active_days} active days -> {target}"
        )

    @app.command("personal-interest-trace", help="Fuse weak personal-interest traces across local sources")
    def _personal_interest_trace(
        start: str = typer.Option(None, "--start"),
        end: str = typer.Option(None, "--end"),
        top_n: int = typer.Option(50, "--top-n"),
        out: str | None = typer.Option(None, "--out"),
    ) -> None:
        target = Path(out or resolve_analysis_path("personal_interest_trace.json"))
        report = write_personal_interest_trace(
            target,
            start=_opt_date(start),
            end=_opt_date(end),
            top_n=top_n,
        )
        print(
            "personal-interest-trace: "
            f"{report.topic_count} weak topics -> {target}"
        )

    @app.command("claim-calibration", help="Check evidence-shaped claim artifacts for calibration issues")
    def _claim_calibration(
        artifact: list[str] = typer.Option(..., "--artifact"),
        out: str | None = typer.Option(None, "--out"),
    ) -> None:
        target = Path(out or resolve_analysis_path("claim_calibration.json"))
        report = write_claim_calibration(target, claim_artifacts=artifact)
        print(
            "claim-calibration: "
            f"{report.claim_count} claims, {report.issue_count} issues -> {target}"
        )

    @app.command("keylog-analysis", help="Analyze keylog keybind and text-shape metadata")
    def _keylog_analysis(
        start: str = typer.Option(..., "--start"),
        end: str = typer.Option(..., "--end"),
        bindings: str = typer.Option(
            str(DEFAULT_HYPRLAND_BINDINGS),
            "--bindings",
        ),
        out: str | None = typer.Option(None, "--out"),
    ) -> None:
        target = Path(out or resolve_analysis_path("keylog_analysis.json"))
        analysis = write_keylog_analysis(
            target,
            start=_parse_date(start),
            end=_parse_date(end),
            bindings_path=Path(bindings),
        )
        print(
            "keylog-analysis: "
            f"{analysis.keypress_count} keypresses, "
            f"{analysis.matched_keybind_count} inferred keybind uses -> {target}"
        )

    @app.command("diagnostic-ledger-status", help="Debug diagnostic ledger and exceptional queue state", hidden=True)
    def _diagnostic_ledger_status(
        receipts: int = typer.Option(5, "--receipts", min=0),
    ) -> None:
        status = diagnostic_ledger_status_payload()
        print("diagnostic-ledger-status:")
        print(f"  canonical: {status['canonical_path']} present={status['canonical_present']}")
        print(f"  snapshot: {status['snapshot_path']} present={status['snapshot_present']}")
        if receipts:
            for row in latest_receipts(limit=receipts):
                print(
                    "  receipt: "
                    f"{row['decision']} {row['target']} "
                    f"caller={row['caller']} reason={row['reason']}"
                )

    @app.command("observability-status", help="Print compact Lynchpin observability status JSON")
    def _observability_status() -> None:
        import json

        payload = compact_materialization_status()
        print(json.dumps({**payload, "kind": "lynchpin_observability_status"}, sort_keys=True))

    @app.command("diagnostic-ledger-explain", help="Explain diagnostic ledger decisions and exceptional work for a target", hidden=True)
    def _diagnostic_ledger_explain(
        target: str = typer.Argument(...),
        limit: int = typer.Option(20, "--limit", min=1),
    ) -> None:
        import json

        print(json.dumps(freshness_explain_target(target, limit=limit), sort_keys=True))

    @app.command("diagnostic-ledger-receipts", help="List diagnostic ledger decisions", hidden=True)
    def _diagnostic_ledger_receipts(
        limit: int = typer.Option(20, "--limit", min=1),
        target: str | None = typer.Option(None, "--target"),
        decision: str | None = typer.Option(None, "--decision"),
        payload: bool = typer.Option(False, "--payload/--no-payload"),
    ) -> None:
        rows = latest_receipts(limit=limit, target=target, decision=decision, include_payload=payload)
        print(f"diagnostic-ledger-receipts: {len(rows)} rows")
        for row in rows:
            print(
                "  - "
                f"{row['created_at_utc']} {row['decision']} {row['target']} "
                f"caller={row['caller']} reason={row['reason']}"
            )
            if payload and isinstance(row.get("payload"), dict):
                artifact_statuses = row["payload"].get("artifact_statuses") or []
                for status_row in artifact_statuses:
                    if isinstance(status_row, dict):
                        print(
                            "      artifact "
                            f"{status_row.get('state')} {status_row.get('path')} "
                            f"age={status_row.get('age_seconds')}"
                        )

    @app.command("diagnostic-source-materialization-decision", help="Debug a source-contract materialization decision", hidden=True)
    def _diagnostic_source_materialization_decision(
        source: str = typer.Argument(...),
        start: str | None = typer.Option(None, "--start"),
        end: str | None = typer.Option(None, "--end"),
    ) -> None:
        from datetime import timedelta

        from lynchpin.materialization import ensure_materialized

        start_d = _parse_date(start) if start else None
        end_d = _parse_date(end) + timedelta(days=1) if end else None
        result = ensure_materialized(
            source,
            window=(start_d, end_d) if start_d is not None and end_d is not None else None,
        )
        print(
            "diagnostic-source-materialization-decision: "
            f"{result.status} {result.name} changed={result.changed} reason={result.reason}"
        )

    @app.command("diagnostic-ledger-dependencies", help="List diagnostic ledger dependency/provenance edges", hidden=True)
    def _diagnostic_ledger_dependencies(
        target: str | None = typer.Option(None, "--target"),
        receipt_id: str | None = typer.Option(None, "--receipt-id"),
        limit: int = typer.Option(50, "--limit", min=1),
    ) -> None:
        rows = freshness_dependencies(target=target, receipt_id=receipt_id, limit=limit)
        print(f"diagnostic-ledger-dependencies: {len(rows)} rows")
        for row in rows:
            print(
                "  - "
                f"{row['receipt_id']} {row['target']} <- {row['depends_on']} "
                f"reason={row['reason']}"
            )

    @app.command("materialize-current-state", help="DAG-orchestrated active-project current-state materialization")
    def _materialize_current_state(
        start: str = typer.Option(..., "--start"),
        end: str = typer.Option(..., "--end"),
        dry_run: bool = typer.Option(False, "--dry-run/", help="Show execution plan without running"),
        explain_materialization: bool = typer.Option(
            False,
            "--explain-materialization/",
            help="Explain materialization decisions during dry-run",
        ),
        up_to: str | None = typer.Option(None, "--up-to", help="Stop after this step completes"),
        project: list[str] = typer.Option(None, "--project"),
        github_frontier: bool = typer.Option(False, "--github-frontier/"),
        weak_tags: bool = typer.Option(False, "--weak-tags/"),
        persist_weak_tags: bool = typer.Option(False, "--persist-weak-tags/"),
    ) -> None:
        dag = current_state_dag(
            start=_parse_date(start),
            end=_parse_date(end),
            projects=list(project or []),
            include_github_frontier=github_frontier,
            weak_tags=weak_tags,
            persist_weak_tags=persist_weak_tags,
        )
        code = _run_dag(
            dag,
            dry_run=dry_run,
            up_to=up_to,
            explain_materialization=explain_materialization,
            requested_window=(_parse_date(start), _parse_date(end)),
        )
        raise typer.Exit(code=code)

    @app.command("materialize-personal-reports", help="Regenerate the personal cross-source reports served by lynchpin_personal")
    def _materialize_personal_reports(
        start: str | None = typer.Option(None, "--start", help="Window start; default 90 days before the end"),
        end: str | None = typer.Option(None, "--end", help="Window end; default today"),
        dry_run: bool = typer.Option(False, "--dry-run/", help="Show execution plan without running"),
        up_to: str | None = typer.Option(None, "--up-to", help="Stop after this step completes"),
    ) -> None:
        from ..core.input_snapshot import input_snapshot
        from ..materialization import prepare_live_source_cut

        start_d, end_d = _opt_date(start), _opt_date(end)
        dag = personal_reports_dag(start=start_d, end=end_d)
        # One cut for the whole run: every report and any input refresh it
        # needs read the same pinned inputs, copied at most once.
        with input_snapshot():
            if not dry_run:
                prepare_live_source_cut()
            code = _run_dag(
                dag,
                dry_run=dry_run,
                up_to=up_to,
                requested_window=_rolling_window(start=start_d, end=end_d, days=90),
            )
        raise typer.Exit(code=code)

    def _run_machine_materialization(
        *,
        dry_run: bool,
        explain: bool,
        incremental: bool,
        up_to: str | None,
        start: str | None,
        end: str | None,
        machine_recovery_paths: tuple[str, ...] = (),
    ) -> None:
        import logging

        logging.basicConfig(level=logging.INFO, format="%(message)s")
        logging.getLogger().setLevel(logging.INFO)
        start_d = _opt_date(start)
        end_d = _opt_date(end)
        # --full bypasses ordinary watermarks. Explicit candidate recovery may
        # reuse matching completed partitions and refresh their tails.
        dag = machine_analysis_dag(start=start_d, end=end_d, full_repromote=not incremental, machine_recovery_paths=machine_recovery_paths)
        requested_window = _rolling_window(start=start_d, end=end_d, days=90)
        code = _run_dag(
            dag,
            dry_run=dry_run,
            up_to=up_to,
            explain_materialization=explain,
            incremental=incremental,
            requested_window=requested_window,
            force=not incremental,
        )
        raise typer.Exit(code=code)

    @app.command("materialize-machine", help="Repair machine telemetry facts")
    def _materialize_machine(
        dry_run: bool = typer.Option(False, "--dry-run/", help="Show execution plan without running"),
        explain_materialization: bool = typer.Option(
            False,
            "--explain-materialization/",
            help="Explain incremental materialization decisions during dry-run",
        ),
        incremental: bool = typer.Option(True, "--incremental/--full", help="Reuse verified telemetry partitions or reload the requested window"),
        up_to: str | None = typer.Option(None, "--up-to", help="Stop after this step completes"),
        start: str = typer.Option(None, "--start", help="Window start (ISO date)"),
        end: str = typer.Option(None, "--end", help="Window end (ISO date)"),
        reuse_machine_candidate: list[str] | None = typer.Option(None, "--reuse-machine-candidate", help="Reuse matching completed partitions from owner-retained failed candidates; may be repeated"),
    ) -> None:
        _run_machine_materialization(
            dry_run=dry_run,
            explain=explain_materialization,
            incremental=incremental,
            up_to=up_to,
            start=start,
            end=end,
            machine_recovery_paths=tuple(reuse_machine_candidate or ()),
        )


def _materialization_log_path() -> Path:
    """Resolve the materialization log path under the configured local root.

    Repo-rooted (honours ``LYNCHPIN_LOCAL_ROOT`` / ``LYNCHPIN_REPO_ROOT``)
    rather than CWD-relative, so ``materialize`` works regardless of the
    launching directory. A systemd unit without ``WorkingDirectory`` would
    otherwise fail with ``PermissionError`` trying to create ``.lynchpin`` in
    ``/``.
    """
    return get_config().local_root / "log" / "materialization.log"


def _run_dag(
    dag,
    *,
    dry_run: bool,
    up_to: str | None,
    explain_materialization: bool = False,
    incremental: bool = False,
    memoize: bool = True,
    requested_window: tuple[date, date] | None = None,
    force: bool = False,
) -> int:
    from .core.dag import StepStatus
    from .core import memo as _memo

    if dry_run:
        try:
            if up_to:
                results = dag.run(dry_run=True, up_to=up_to)
                print(f"DAG: {dag.name}")
                print(f"Steps: {len(results)} (stops after: {up_to})")
                for result in results:
                    print(f"  - {result.name}")
            else:
                print(dag.describe())
            if explain_materialization or incremental:
                selected = tuple(result.name for result in dag.run(dry_run=True, up_to=up_to))
                policies = _materialization_policies_for_dag(dag, selected)
                plan = materialization_plan_for_dag(
                    dag,
                    policies=policies,
                    up_to=up_to,
                    requested_window=requested_window,
                    force=force,
                )
                if incremental:
                    print(render_materialization_plan(plan))
                else:
                    print(render_materialization_plan(plan))
        except ValueError as exc:
            print(f"Materialization failed: {exc}")
            return 1
        return 0

    log_path = _materialization_log_path()
    log_path.parent.mkdir(parents=True, exist_ok=True)

    def _emit(line: str) -> None:
        """Write a line to both stderr (immediate) and the permanent log."""
        now = datetime.now().strftime("%H:%M:%S")
        stamped = f"[{now}] {line}"
        print(stamped, file=sys.stderr, flush=True)
        with log_path.open("a", encoding="utf-8") as lf:
            lf.write(stamped + "\n")

    def _on_step(result):
        icon = '✓' if result.status == StepStatus.SUCCESS else '✗' if result.status == StepStatus.FAILED else '⊘'
        elapsed = f" ({result.elapsed_seconds:.1f}s)" if result.elapsed_seconds else ""
        _emit(f"  {icon} {result.name}{elapsed}")
        if result.error and result.status == StepStatus.FAILED:
            for line in result.error.split('\n')[:3]:
                _emit(f"    {line}")

    try:
        materialization_plan = None
        selected = tuple(result.name for result in dag.run(dry_run=True, up_to=up_to))
        selected_count = len(selected) if up_to else len(dag._steps)
        target = f"; stops after: {up_to}" if up_to else ""
        _emit(f"Starting {dag.name} DAG ({selected_count} steps{target})")

        # Content-keyed memoization: skip fingerprinted steps whose inputs are
        # unchanged since their last successful run (output is byte-identical).
        # Steps without a fingerprint always run.
        memo_current: dict[str, str] = {}
        memo_skip: set[str] = set()
        if memoize and not dry_run:
            memo_current = _memo.compute_fingerprints(
                {name: dag._steps[name] for name in selected}
            )
            if not force:
                memo_skip = _memo.memoized_skips(memo_current, _memo.load_fingerprints())
            if memo_skip:
                _emit(
                    "Memoized (unchanged inputs, skipping): "
                    + ", ".join(sorted(memo_skip))
                )

        if incremental or explain_materialization:
            policies = _materialization_policies_for_dag(dag, selected)
            plan = materialization_plan_for_dag(
                dag,
                policies=policies,
                up_to=up_to,
                requested_window=requested_window,
                force=force,
            )
            materialization_plan = plan
            runnable = executable_steps(plan) - memo_skip
            _emit(render_materialization_plan(plan))
            results = dag.run_selected(runnable, on_step=_on_step, up_to=up_to)
        else:
            runnable = set(selected) - memo_skip
            results = dag.run_selected(runnable, on_step=_on_step, up_to=up_to)
    except ValueError as exc:
        _emit(f"Materialization failed: {exc}")
        return 1

    failed = [result for result in results if result.status == StepStatus.FAILED]
    skipped = [result for result in results if result.status == StepStatus.SKIPPED]
    succeeded = [result for result in results if result.status == StepStatus.SUCCESS]
    total_time = sum(result.elapsed_seconds for result in results)

    # Record fingerprints for steps that ran successfully this pass, so an
    # unchanged input next time can be memoized away.
    if memoize and not dry_run and memo_current:
        succeeded_names = {result.name for result in succeeded}
        _memo.record_fingerprints(
            {name: fp for name, fp in memo_current.items() if name in succeeded_names}
        )
    report_stem = dag.name.replace("-", "_")
    if report_stem.endswith("_refresh"):
        report_stem = report_stem[: -len("_refresh")]
    if report_stem.endswith("_materialization"):
        report_stem = report_stem[: -len("_materialization")]
    report_name = f"{report_stem}_materialization_report.json"
    write_materialization_report(
        Path(resolve_analysis_path(report_name)),
        dag_name=dag.name,
        results=results,
        up_to=up_to,
        materialization_plan=materialization_plan,
    )
    _emit(f"Materialization report: {resolve_analysis_path(report_name)}")
    _emit(
        f"Materialization complete: {len(succeeded)} succeeded, {len(failed)} failed, "
        f"{len(skipped)} skipped ({total_time:.1f}s)"
    )
    return 1 if failed else 0


def _materialization_policies_for_dag(dag, selected: tuple[str, ...]):
    if dag.name in {"analysis-materialization", "current-state-materialization", "machine-analysis-materialization"}:
        return analysis_materialization_policies(selected)
    return {}


app = build_app()


def main(argv: list[str] | None = None) -> int:
    try:
        result = app(args=argv, standalone_mode=False)
    except (typer.Exit, SystemExit) as exc:
        code = exc.exit_code if isinstance(exc, typer.Exit) else (exc.code or 0)
        return int(code or 0)
    return result if isinstance(result, int) else 0


if __name__ == '__main__':
    raise SystemExit(main())
