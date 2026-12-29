from __future__ import annotations

import threading
import time
import pytest
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

from lynchpin import materialization


def test_unbounded_stale_read_requires_a_recent_refresh():
    from dataclasses import replace
    row = replace(_row("activitywatch_event_index", last=date(2026, 8, 1), status="partial"), tail_stale=True)
    assert not materialization._materialized_enough_for_window(row, None)
    assert materialization._materialized_enough_for_window(row, None, just_refreshed=True)


def test_prepared_activitywatch_keeps_closed_history_when_only_tail_is_stale(monkeypatch):
    from dataclasses import replace
    from datetime import datetime
    from lynchpin.core.primitives import logical_date
    today = logical_date(datetime.now().astimezone())
    yesterday = today - timedelta(days=1)
    row = replace(_row("activitywatch_derived", last=today, status="partial"),
                  first_date=yesterday, covered_dates=(yesterday, today), tail_stale=True)
    monkeypatch.setattr(materialization, "_audit_one", lambda *_args, **_kwargs: row)
    with materialization.prepared_product_reads():
        assert materialization.ensure_materialized("activitywatch_derived", window=(yesterday, today)).status == "ready"
        assert materialization.ensure_materialized("activitywatch_derived", window=(yesterday, today + timedelta(days=1))).status == "failed"


@pytest.mark.parametrize("status, expected", [("ready", "ready"), ("partial", "failed"), ("missing", "failed")])
def test_prepared_product_reads_never_start_a_writer(monkeypatch, status, expected):
    row = _row("activitywatch_derived", last=date(2026, 8, 1), status=status)
    monkeypatch.setattr(materialization, "_audit_one", lambda *_args, **_kwargs: row)
    monkeypatch.setattr(materialization, "_ensure_materialized_once", lambda *_args, **_kwargs: pytest.fail("prepared reads must not rebuild"))
    with materialization.prepared_product_reads():
        result = materialization.ensure_materialized("activitywatch_derived")
        assert result.status == expected
        assert result.changed is False
        assert materialization.ensure_materialized("activitywatch_derived", force=True).status == "failed"
    assert materialization._PRODUCT_READ_MODE.get() == "converge"


def test_operator_daily_refuses_failed_product_before_reading(monkeypatch):
    from types import SimpleNamespace
    from lynchpin.analysis import operator_daily
    monkeypatch.setattr(materialization, "ensure_materialized", lambda *_args, **_kwargs: SimpleNamespace(status="failed", reason="injected failure"))
    with pytest.raises(RuntimeError, match="injected failure"):
        operator_daily._require_product("personal_daily_signals", window=(date(2026, 8, 1), date(2026, 8, 2)))


@pytest.mark.parametrize("upstream_status, expected", [("ready", "ready"), ("failed", "failed")])
def test_activitywatch_derived_reuse_checks_native_index_freshness(monkeypatch, upstream_status, expected):
    from types import SimpleNamespace
    from lynchpin.materializers import production

    row = _row("activitywatch_derived", last=date(2026, 8, 1))
    audits = []
    dependencies = []

    def audit(name, **_kwargs):
        audits.append(name)
        return row

    def ensure(name, **_kwargs):
        dependencies.append(name)
        return SimpleNamespace(status=upstream_status, reason="index freshness")

    monkeypatch.setattr(materialization, "_audit_one", audit)
    monkeypatch.setattr(materialization, "ensure_materialized", ensure)
    result = production.ensure_materialized("activitywatch_derived")
    assert result.status == expected
    assert result.changed is False
    assert dependencies == ["activitywatch_event_index"]
    assert len(audits) == (2 if upstream_status == "ready" else 1)


@pytest.mark.parametrize("end, expected", [(date(2026, 8, 2), "ready"), (date(2026, 8, 3), "failed")])
def test_activity_content_cooldown_requires_requested_coverage(monkeypatch, tmp_path, end, expected):
    from dataclasses import replace
    from lynchpin.materializers import production

    row = replace(
        _row("activity_content", last=date(2026, 8, 1)),
        materialized_paths=(tmp_path / "daily.ndjson",),
        covered_dates=(date(2026, 8, 1),),
    )
    monkeypatch.setattr(materialization, "_audit_one", lambda *_args, **_kwargs: row)
    row.materialized_paths[0].touch()
    monkeypatch.setattr(production, "handler_registry", lambda: pytest.fail("cooldown must not start a rebuild"))
    result = production.ensure_materialized("activity_content", window=(date(2026, 8, 1), end))
    assert result.status == expected
    assert result.changed is False


def _graph_fixture_connection(
    *,
    start: date,
    end: date,
    input_fingerprint: str | None,
    with_input_fingerprint: bool = True,
):
    import duckdb

    conn = duckdb.connect()
    input_fingerprint_column = ", input_fingerprint VARCHAR" if with_input_fingerprint else ""
    conn.execute(
        f"""
        CREATE TABLE evidence_graph_build (
            refresh_id VARCHAR,
            start_date DATE,
            end_date DATE,
            projects VARCHAR[],
            materialized_at TIMESTAMP,
            generated_at TIMESTAMP
            {input_fingerprint_column}
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE substrate_promotion_run (
            refresh_id VARCHAR,
            status VARCHAR,
            finished_at TIMESTAMP DEFAULT TIMESTAMP '2026-09-01 00:00:00'
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE substrate_source_status (
            refresh_id VARCHAR,
            source VARCHAR,
            status VARCHAR,
            recorded_at TIMESTAMP
        )
        """
    )
    if with_input_fingerprint:
        conn.execute(
            """
            INSERT INTO evidence_graph_build
                (refresh_id, start_date, end_date, projects, materialized_at,
                 generated_at, input_fingerprint)
            VALUES ('base', ?, ?, [], TIMESTAMP '2026-09-01 00:00:00',
                    TIMESTAMP '2026-09-01 00:00:00', ?)
            """,
            [start, end, input_fingerprint],
        )
    else:
        conn.execute(
            """
            INSERT INTO evidence_graph_build
                (refresh_id, start_date, end_date, projects, materialized_at,
                 generated_at)
            VALUES ('base', ?, ?, [], TIMESTAMP '2026-09-01 00:00:00',
                    TIMESTAMP '2026-09-01 00:00:00')
            """,
            [start, end],
        )
    conn.execute("INSERT INTO substrate_promotion_run (refresh_id, status) VALUES ('base', 'ok')")
    conn.execute(
        """
        INSERT INTO substrate_source_status VALUES
            ('base', 'evidence_graph', 'ok', TIMESTAMP '2026-09-01 00:00:00')
        """
    )
    return conn


def _patch_serving_generation(monkeypatch, conn):
    class Generation:
        connection = conn
        database_path = "fixture"

    @contextmanager
    def serving():
        yield Generation()

    monkeypatch.setattr("lynchpin.substrate.connection.serving_generation", serving)


def _incremental_graph_fixture():
    import duckdb

    conn = duckdb.connect()
    conn.execute(
        """
        CREATE TABLE evidence_graph_build (
            refresh_id VARCHAR, start_date DATE, end_date DATE,
            projects VARCHAR[], materialized_at TIMESTAMP,
            generated_at TIMESTAMP, input_fingerprint VARCHAR,
            predecessor_refresh_id VARCHAR, predecessor_tail_start DATE
        )
        """
    )
    conn.execute(
        "CREATE TABLE substrate_promotion_run (refresh_id VARCHAR, status VARCHAR, "
        "finished_at TIMESTAMP DEFAULT TIMESTAMP '2026-09-08')"
    )
    conn.execute(
        """
        CREATE TABLE substrate_source_status (
            refresh_id VARCHAR, source VARCHAR, status VARCHAR, recorded_at TIMESTAMP
        )
        """
    )
    conn.execute(
        """
        INSERT INTO evidence_graph_build VALUES
        ('base', DATE '2011-01-30', DATE '2026-09-08', [],
         TIMESTAMP '2026-09-07', TIMESTAMP '2026-09-07', 'old', NULL, NULL),
        ('tail', DATE '2011-01-30', DATE '2026-09-08', [],
         TIMESTAMP '2026-09-08', TIMESTAMP '2026-09-08', 'new', 'base', DATE '2026-09-01')
        """
    )
    conn.execute("INSERT INTO substrate_promotion_run (refresh_id, status) VALUES ('base', 'ok'), ('tail', 'degraded')")
    conn.execute(
        "INSERT INTO substrate_source_status VALUES "
        "('base', 'evidence_graph', 'ok', TIMESTAMP '2026-09-07'), "
        "('tail', 'evidence_graph', 'ok', TIMESTAMP '2026-09-08')"
    )
    return conn


def test_incremental_graph_fingerprint_checks_visible_historical_predecessor(monkeypatch) -> None:
    conn = _incremental_graph_fixture()
    _patch_serving_generation(monkeypatch, conn)
    monkeypatch.setattr(materialization, "_substrate_fingerprint", lambda *_args: "new")
    try:
        plan = materialization.substrate_read_freshness(
            window=(date(2026, 8, 24), date(2026, 8, 25))
        )
    finally:
        conn.close()
    assert not plan.current


def test_incremental_graph_fingerprint_checks_both_sides_of_tail_boundary(monkeypatch) -> None:
    conn = _incremental_graph_fixture()
    _patch_serving_generation(monkeypatch, conn)
    monkeypatch.setattr(materialization, "_substrate_fingerprint", lambda *_args: "new")
    try:
        plan = materialization.substrate_read_freshness(
            window=(date(2026, 8, 31), date(2026, 9, 2))
        )
    finally:
        conn.close()
    assert not plan.current


def test_incremental_graph_fingerprint_skips_current_tail(monkeypatch) -> None:
    conn = _incremental_graph_fixture()
    _patch_serving_generation(monkeypatch, conn)
    monkeypatch.setattr(materialization, "_substrate_fingerprint", lambda *_args: "new")
    try:
        plan = materialization.substrate_read_freshness(
            window=(date(2026, 9, 2), date(2026, 9, 3))
        )
    finally:
        conn.close()
    assert plan.current


def test_incremental_graph_fingerprint_rejects_missing_visible_predecessor(monkeypatch) -> None:
    conn = _incremental_graph_fixture()
    conn.execute(
        "UPDATE evidence_graph_build SET predecessor_refresh_id = 'missing' WHERE refresh_id = 'tail'"
    )
    _patch_serving_generation(monkeypatch, conn)
    monkeypatch.setattr(materialization, "_substrate_fingerprint", lambda *_args: "new")
    try:
        plan = materialization.substrate_read_freshness(
            window=(date(2026, 8, 24), date(2026, 8, 25))
        )
    finally:
        conn.close()
    assert not plan.current


def test_incremental_graph_fingerprint_rejects_visible_predecessor_cycle(monkeypatch) -> None:
    conn = _incremental_graph_fixture()
    conn.execute(
        "UPDATE evidence_graph_build "
        "SET predecessor_refresh_id = 'tail', predecessor_tail_start = DATE '2026-09-01' "
        "WHERE refresh_id = 'base'"
    )
    _patch_serving_generation(monkeypatch, conn)
    monkeypatch.setattr(materialization, "_substrate_fingerprint", lambda *_args: "new")
    try:
        plan = materialization.substrate_read_freshness(
            window=(date(2026, 8, 24), date(2026, 8, 25))
        )
    finally:
        conn.close()
    assert not plan.current


def test_incremental_graph_fingerprint_rejects_tail_without_predecessor(monkeypatch) -> None:
    conn = _incremental_graph_fixture()
    conn.execute(
        "UPDATE evidence_graph_build "
        "SET predecessor_refresh_id = NULL, predecessor_tail_start = DATE '2026-09-01' "
        "WHERE refresh_id = 'tail'"
    )
    _patch_serving_generation(monkeypatch, conn)
    monkeypatch.setattr(materialization, "_substrate_fingerprint", lambda *_args: "new")
    try:
        plan = materialization.substrate_read_freshness(
            window=(date(2026, 8, 24), date(2026, 8, 25))
        )
    finally:
        conn.close()
    assert not plan.current


def test_incremental_graph_fingerprint_rejects_malformed_ancestor_tail(monkeypatch) -> None:
    conn = _incremental_graph_fixture()
    conn.execute(
        "UPDATE evidence_graph_build "
        "SET predecessor_refresh_id = NULL, predecessor_tail_start = DATE '2026-08-20', "
        "input_fingerprint = 'new' "
        "WHERE refresh_id = 'base'"
    )
    _patch_serving_generation(monkeypatch, conn)
    monkeypatch.setattr(materialization, "_substrate_fingerprint", lambda *_args: "new")
    try:
        plan = materialization.substrate_read_freshness(
            window=(date(2026, 8, 24), date(2026, 8, 25))
        )
    finally:
        conn.close()
    assert not plan.current


def _result(name: str, *, changed: bool = False) -> materialization.MaterializationResult:
    return materialization.MaterializationResult(
        name=name,
        status="updated" if changed else "ready",
        changed=changed,
        reason="fixture",
        elapsed_ms=1,
        product_paths=(),
        source_high_water={},
        coverage={},
    )


def _row(name: str, *, last: date | None, status: str = "ready") -> materialization.MaterializedDataset:
    return materialization.MaterializedDataset(
        name=name,
        status=status,  # type: ignore[arg-type]
        authority="synthetic fixture",
        query_surface="synthetic fixture",
        materialized_paths=(Path(f"/tmp/{name}.json"),),
        raw_roots=(),
        row_count=1,
        first_date=date(2026, 8, 1) if last else None,
        last_date=last,
        materialization_hint="fixture",
        reason="fixture",
    )


def test_warm_read_is_a_noop_after_the_first_durable_check(monkeypatch) -> None:
    calls = 0

    def ensure(_name: str, **_kwargs):
        nonlocal calls
        calls += 1
        return _result("activitywatch")

    materialization._READ_CONVERGENCE_CACHE.clear()
    monkeypatch.setattr(materialization, "_ensure_materialized_typed", ensure)
    window = (date(2026, 8, 1), date(2026, 8, 3))

    first = materialization.ensure_materialized("activitywatch", window=window)
    second = materialization.ensure_materialized("activitywatch", window=window)

    assert first.status == second.status == "ready"
    assert first.changed is second.changed is False
    assert calls == 1


def test_graph_fingerprint_tracks_direct_source_file_revisions(monkeypatch, tmp_path: Path) -> None:

    accounts = materialization.get_config().accounts_root
    sms_root = accounts / "samsung/extracted/2026-01-01/samsungcloud_synthetic_access/SMS"
    sms_root.mkdir(parents=True)
    source_file = sms_root / "SMS_export.csv"
    source_file.write_text("initial", encoding="utf-8")

    outlook_root = accounts / "outlook/historical/jbr/raw"
    outlook_root.mkdir(parents=True)
    outlook_csv = outlook_root / "inbox.CSV"
    outlook_pst = outlook_root / "inbox_backup.pst"
    outlook_csv.write_text("initial", encoding="utf-8")
    outlook_pst.write_text("ignored", encoding="utf-8")

    cfg = materialization.get_config()
    first = {
        row["name"]: row
        for row in materialization._graph_source_revisions(cfg)
    }
    source_file.write_text("changed", encoding="utf-8")
    second = {
        row["name"]: row
        for row in materialization._graph_source_revisions(cfg)
    }

    assert {"git_live", "sms", "outlook", "svn", "gmail", "google_takeout_files", "analysis_artifacts_files"} <= first.keys()
    assert first["sms"] != second["sms"]

    outlook_pst.write_text("changed PST", encoding="utf-8")
    after_pst_change = {
        row["name"]: row
        for row in materialization._graph_source_revisions(cfg)
    }
    assert second["outlook"] == after_pst_change["outlook"]

    outlook_csv.write_text("changed CSV", encoding="utf-8")
    after_csv_change = {
        row["name"]: row
        for row in materialization._graph_source_revisions(cfg)
    }
    assert after_pst_change["outlook"] != after_csv_change["outlook"]


def test_windowless_freshness_reports_serving_generation(monkeypatch) -> None:
    conn = _graph_fixture_connection(
        start=date(2026, 8, 1), end=date(2026, 9, 1), input_fingerprint="old"
    )
    _patch_serving_generation(monkeypatch, conn)
    monkeypatch.setattr("lynchpin.substrate.connection.generation_refresh_id", lambda _path: "base")
    monkeypatch.setattr(materialization, "_substrate_fingerprint", lambda *_args: "new")
    try:
        stale = materialization.substrate_read_freshness(window=None)
        monkeypatch.setattr(materialization, "_substrate_fingerprint", lambda *_args: "old")
        current = materialization.substrate_read_freshness(window=None)
    finally:
        conn.close()
    assert not stale.current and stale.convergeable
    assert stale.serving_refresh_id == "base"
    assert stale.serving_window == (date(2026, 8, 1), date(2026, 9, 1))
    assert stale.published_at is not None
    assert current.current


@pytest.mark.parametrize("fingerprint_column", [True, False])
def test_build_without_matching_fingerprint_is_stale(monkeypatch, fingerprint_column) -> None:
    requested = (date(2026, 9, 6), date(2026, 9, 8))
    conn = _graph_fixture_connection(
        start=date(2011, 1, 30), end=date(2026, 9, 8), input_fingerprint=None,
        with_input_fingerprint=fingerprint_column,
    )
    _patch_serving_generation(monkeypatch, conn)
    monkeypatch.setattr(materialization, "_substrate_fingerprint", lambda *_args: "current")
    try:
        freshness = materialization.substrate_read_freshness(window=requested)
    finally:
        conn.close()
    assert not freshness.current
    assert freshness.convergeable


def test_freshness_is_judged_per_requested_window(monkeypatch) -> None:
    conn = _graph_fixture_connection(
        start=date(2011, 1, 30), end=date(2026, 10, 28), input_fingerprint="old"
    )
    _patch_serving_generation(monkeypatch, conn)
    monkeypatch.setattr(materialization, "_substrate_fingerprint", lambda *_args: "new")
    try:
        history = materialization.substrate_read_freshness(window=(date(2026, 3, 1), date(2026, 3, 8)))
        tail = materialization.substrate_read_freshness(window=(date(2026, 10, 25), date(2026, 10, 28)))
        gap = materialization.substrate_read_freshness(window=(date(2026, 12, 1), date(2026, 12, 15)))
    finally:
        conn.close()
    assert not history.current and not history.convergeable
    assert not tail.current and tail.convergeable
    assert not gap.current and gap.convergeable
    assert gap.serving_window == (date(2011, 1, 30), date(2026, 10, 28))


@pytest.mark.convergence_request
def test_stale_read_requests_agentctl_converge_and_serves_published_generation(monkeypatch, tmp_path: Path) -> None:
    published = materialization.SubstrateReadFreshness(
        (date(2026, 12, 1), date(2026, 12, 15)), False, "no published graph build covers the requested window",
        "fp", True, "base", (date(2011, 1, 30), date(2026, 10, 28)),
        published_at=__import__("datetime").datetime(2026, 10, 27, 23, 0),
    )
    calls: list[tuple[str, ...]] = []

    class Completed:
        returncode = 0
        stdout = '{"job_id": 7}'
        stderr = ""

    def run(command, **_kwargs):
        calls.append(tuple(command))
        return Completed()

    monkeypatch.setattr(materialization, "substrate_read_freshness", lambda **_kwargs: published)
    monkeypatch.setattr(materialization.subprocess, "run", run)
    monkeypatch.setattr("lynchpin.substrate.connection.substrate_path", lambda: tmp_path / "substrate.duckdb")

    result = materialization._ensure_substrate_materialized_for_read(window=published.requested_window)

    assert calls == [materialization.CONVERGE_COMMAND]
    assert "--if-idle" in calls[0]
    assert result.status == "coverage_bound"
    assert result.changed is False
    assert result.source_high_water["serving_refresh_id"] == "base"
    assert result.source_high_water["published_at"] == "2026-10-27T23:00:00"
    assert result.coverage["convergence"] == {"requested": True, "job": {"job_id": 7}}


def test_unconvergeable_stale_history_does_not_start_converge(monkeypatch, tmp_path: Path) -> None:
    stale = materialization.SubstrateReadFreshness(
        (date(2026, 3, 1), date(2026, 3, 8)), False, "history changed", "fp", False, "base",
    )

    def fail(*_args, **_kwargs):
        raise AssertionError("historical repair is explicit")

    monkeypatch.setattr(materialization, "substrate_read_freshness", lambda **_kwargs: stale)
    monkeypatch.setattr(materialization, "request_convergence", fail)
    monkeypatch.setattr("lynchpin.substrate.connection.substrate_path", lambda: tmp_path / "substrate.duckdb")

    result = materialization._ensure_substrate_materialized_for_read(window=stale.requested_window)

    assert result.status == "coverage_bound"
    assert "convergence" not in result.coverage


def test_identical_concurrent_reads_single_flight_the_materializer(monkeypatch) -> None:
    calls = 0
    lock = threading.Lock()
    def ensure(name: str, **_kwargs):
        nonlocal calls
        with lock:
            calls += 1
        time.sleep(0.05)
        return _result(name, changed=True)

    materialization._READ_CONVERGENCE_CACHE.clear()
    monkeypatch.setattr(materialization, "_ensure_materialized_typed", ensure)
    window = (date(2026, 8, 1), date(2026, 8, 6))
    results = []

    def read() -> None:
        results.append(materialization.ensure_materialized("activitywatch_event_index", window=window))

    threads = [threading.Thread(target=read) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert calls == 1
    assert len(results) == 4
    assert all(result.status == "updated" for result in results)


def test_pinned_read_metadata_never_enters_convergence(monkeypatch) -> None:
    def fail(*_args, **_kwargs):
        raise AssertionError("pinned reads must not converge")

    monkeypatch.setattr(materialization, "ensure_materialized", fail)
    from lynchpin.mcp.tools._utils import pinned_materialization_for_read

    payload = pinned_materialization_for_read(caller="test.pinned", refresh_id="historical-1")

    assert payload == {
        "name": "evidence_graph_substrate",
        "status": "pinned",
        "changed": False,
        "caller": "test.pinned",
        "refresh_id": "historical-1",
    }


def test_prepared_health_coverage_uses_captured_phone_input_boundary(tmp_path, monkeypatch):
    import json
    import os
    from datetime import datetime
    from types import SimpleNamespace
    from lynchpin.core.input_snapshot import input_snapshot
    from lynchpin.ingest import health_coverage_materialize as health
    from lynchpin.sources.phone_events import phone_events

    root = tmp_path / "events"
    root.mkdir()
    day = root / "events-20300101.jsonl"
    event = {"kind": "health_steps", "ts": "2030-01-01T10:00:00Z", "time": "2030-01-01T09:00:00Z", "record_id": "fixture-1", "source": "com.example.sensor"}
    day.write_text(json.dumps(event) + "\n")
    cfg = SimpleNamespace(phone_events_dir=root, derived_root=tmp_path / "products")
    monkeypatch.setattr("lynchpin.sources.phone_events.LynchpinConfig.from_env", lambda: cfg)
    monkeypatch.setattr(health, "get_config", lambda: cfg)
    monkeypatch.setattr("lynchpin.sources.xiaomi_cloud.latest_envelopes", lambda **_kwargs: {})
    with input_snapshot():
        health.materialize_health_coverage()
        assert materialization._health_coverage_dataset(cfg).status == "ready"
        report = health.health_coverage_path(cfg.derived_root)
        meta = json.loads(report.with_suffix(".manifest.json").read_text())
        assert meta["input_files"] == [str(day)]
        assert meta["input_versions"][0]["stat"][1] == day.stat().st_size
        with day.open("a") as stream:
            stream.write(json.dumps({**event, "record_id": "fixture-2"}) + "\n")
        later = root / "events-20300102.jsonl"
        later.write_text(json.dumps({**event, "record_id": "fixture-3", "ts": "2030-01-02T10:00:00Z"}) + "\n")
        # Force an unambiguous post-build timestamp without timing sleeps.
        after = datetime.fromisoformat(meta["materialized_at"]).timestamp() + 60
        os.utime(day, (after, after))
        os.utime(later, (after, after))
        assert [row.payload["record_id"] for row in phone_events()] == ["fixture-1"]
        with materialization.prepared_product_reads():
            assert materialization.ensure_materialized("health_coverage", cfg=cfg).status == "ready"
            # Frozen raw inputs must not hide loss of the canonical product.
            report.unlink()
            assert materialization.ensure_materialized("health_coverage", cfg=cfg).status == "failed"
        report.write_text('{}\n')
    assert materialization._health_coverage_dataset(cfg).status == "partial"
    assert len(list(phone_events())) == 3


def test_prepared_health_coverage_rejects_corrupt_captured_input(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from lynchpin.core.input_snapshot import input_snapshot, read_input_path
    from lynchpin.ingest.health_coverage_materialize import health_coverage_path
    from lynchpin.sources.phone_events import phone_events

    root = tmp_path / "events"
    root.mkdir()
    day = root / "events-20300101.jsonl"
    day.write_text('{}\n')
    cfg = SimpleNamespace(phone_events_dir=root, derived_root=tmp_path / "products")
    monkeypatch.setattr("lynchpin.sources.phone_events.LynchpinConfig.from_env", lambda: cfg)
    report = health_coverage_path(cfg.derived_root)
    report.parent.mkdir(parents=True)
    report.write_text('{}\n')
    report.with_suffix(".manifest.json").write_text('{"materialized_at":"2031-01-01T00:00:00Z","row_count":1}')
    with input_snapshot():
        list(phone_events())
        read_input_path(day).write_text('tampered\n')
        with materialization.prepared_product_reads(), pytest.raises(RuntimeError, match="snapshot changed"):
            materialization.ensure_materialized("health_coverage", cfg=cfg)


def test_prepared_health_audit_does_not_recheck_live_day_mtime(tmp_path):
    import json
    import os
    from types import SimpleNamespace
    from lynchpin.core.input_snapshot import input_snapshot
    from lynchpin.ingest.health_coverage_materialize import health_coverage_path

    root = tmp_path / "events"
    root.mkdir()
    day = root / "events-20300101.jsonl"
    day.write_text('{}\n')
    os.utime(day, (1, 1))
    cfg = SimpleNamespace(phone_events_dir=root, derived_root=tmp_path / "products")
    report = health_coverage_path(cfg.derived_root)
    report.parent.mkdir(parents=True)
    report.write_text('{}\n')
    report.with_suffix(".manifest.json").write_text(json.dumps({"dataset": "health_coverage", "materialized_at": "2030-01-01T00:00:00Z", "row_count": 1}))
    with input_snapshot() as snapshot:
        snapshot.pin_collection(root, (day,), append_only=(day,))
        os.utime(day, (2200000000, 2200000000))
        with materialization.prepared_product_reads():
            assert materialization.ensure_materialized("health_coverage", cfg=cfg).status == "ready"
    with materialization.prepared_product_reads():
        assert materialization.ensure_materialized("health_coverage", cfg=cfg).status == "failed"


def _retained_product(tmp_path: Path, name: str, **fields):
    """A complete product on disk whose manifest says when it was built."""
    import json
    from dataclasses import replace

    data, manifest = tmp_path / f"{name}.ndjson", tmp_path / f"{name}.manifest.json"
    data.write_text("{}\n")
    manifest.write_text(json.dumps({"materialized_at": "2026-08-02T04:00:00+02:00", **fields.pop("manifest", {})}))
    return replace(_row(name, last=date(2026, 8, 3)), materialized_paths=(data, manifest), **fields)


@pytest.fixture
def forbid_writers(monkeypatch):
    from lynchpin.materializers import production

    def refuse(*_args, **_kwargs):
        pytest.fail("a read-only request started a refresh")

    monkeypatch.setattr(production, "handler_registry", refuse)
    monkeypatch.setattr(materialization, "request_convergence", refuse)
    materialization._READ_CONVERGENCE_CACHE.clear()


@pytest.mark.parametrize("case, expected", [
    ("unchanged old source", "ready"),
    ("fresh but partial", "coverage_bound"),
    ("failed refresh", "coverage_bound"),
    ("never built", "blocked"),
])
def test_observed_read_labels_what_exists(monkeypatch, tmp_path, forbid_writers, case, expected):
    days = (date(2026, 8, 1), date(2026, 8, 3))
    row = {
        "unchanged old source": lambda: _retained_product(
            tmp_path, "webhistory", covered_dates=(days[0], date(2026, 8, 2), days[1])),
        "fresh but partial": lambda: _retained_product(tmp_path, "webhistory", covered_dates=days),
        # The refresh raised, so the previous product is still selected but
        # its recorded inputs no longer match.
        "failed refresh": lambda: _retained_product(
            tmp_path, "webhistory", covered_dates=days, status="partial", reason="built from older inputs"),
        "never built": lambda: _row("webhistory", last=None, status="missing"),
    }[case]()
    monkeypatch.setattr(materialization, "_audit_one", lambda *_args, **_kwargs: row)
    window = (date(2026, 8, 1), date(2026, 8, 4))

    with materialization.observed_product_reads() as limited:
        result = materialization.ensure_materialized("webhistory", window=window)

    assert result.status == expected
    assert result.changed is False
    assert [item.status for item in limited] == ([] if expected == "ready" else [expected])
    if expected == "coverage_bound":
        assert result.source_high_water["materialized_at"] == "2026-08-02T04:00:00+02:00"
        assert result.coverage["covered_days"] == 2
        assert result.coverage["requested_days"] == 3
        assert result.coverage["fully_covers_requested_window"] is False


@pytest.mark.convergence_request
@pytest.mark.parametrize("outcome", ["active", "refused", "known_gap"])
def test_personal_web_reads_once_before_requesting_refresh(monkeypatch, tmp_path, outcome):
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from lynchpin.mcp.tools.public import lynchpin_personal

    events = []
    row = _retained_product(
        tmp_path, "webhistory", covered_dates=(date(2026, 8, 1), date(2026, 8, 3)),
        status="ready" if outcome == "known_gap" else "partial", reason="new input",
    )

    def audit(name, **kwargs):
        events.append(name)
        return row

    def visits(**kwargs):
        assert not kwargs["ensure"]
        events.append("read")
        yield SimpleNamespace(timestamp=datetime(2026, 8, 1, 12, tzinfo=timezone.utc), url="https://example.test/")

    def submit(command, **kwargs):
        assert command == materialization.CONVERGE_COMMAND and "--if-idle" in command
        events.append("request")
        if outcome == "refused":
            raise OSError("queue unavailable")
        return SimpleNamespace(returncode=0, stdout='{"skipped":true,"active":[42],"path":"private"}')

    monkeypatch.setattr(materialization, "_audit_one", audit)
    monkeypatch.setattr("lynchpin.sources.web._iter_all_visits", visits)
    monkeypatch.setattr(materialization.subprocess, "run", submit)
    result = lynchpin_personal(action="web", start="2026-08-01", end="2026-08-03")
    assert result["ok"] and result["data"][0]["total_visits"] == 1
    meta = result["meta"]
    caveat, = meta["materialization_caveats"]
    assert caveat["as_of"] == "2026-08-02T04:00:00+02:00"
    if outcome == "known_gap":
        assert events == ["webhistory", "read"]
        assert "convergence" not in meta
    else:
        assert events == ["webhistory", "read", "request"]
        assert caveat["reason"] == "new input"
        if outcome == "active":
            assert meta["convergence"]["job"] == {"skipped": True, "active": [42]}
        else:
            assert not meta["convergence"]["requested"]
            assert "queue unavailable" in meta["convergence"]["error"]


def test_observed_read_reports_an_index_behind_its_native_events(monkeypatch, tmp_path, forbid_writers):
    rows = {
        "activitywatch_derived": _retained_product(tmp_path, "activitywatch_derived"),
        "activitywatch_event_index": _retained_product(
            tmp_path, "activitywatch_event_index", status="partial", reason="native events are newer"),
    }
    monkeypatch.setattr(materialization, "_audit_one", lambda name, **_kwargs: rows[name])
    with materialization.observed_product_reads():
        result = materialization.ensure_materialized("activitywatch_derived")
    assert result.status == "coverage_bound"
    assert "native events are newer" in result.reason


def test_observed_reads_refuse_direct_writers_and_stay_strict_when_prepared(monkeypatch, tmp_path):
    from lynchpin.core.errors import MaterializationError
    from lynchpin.materializers import production

    stale = _retained_product(tmp_path, "webhistory", status="partial")
    monkeypatch.setattr(materialization, "_audit_one", lambda *_args, **_kwargs: stale)
    with materialization.observed_product_reads():
        for write in (
            lambda: production.run_materialization_plan(()),
            lambda: materialization.require_product_writes("converge"),
            lambda: materialization.ensure_materialized("webhistory", force=True),
        ):
            with pytest.raises(MaterializationError, match="read-only request"):
                write()
    with materialization.prepared_product_reads(), materialization.observed_product_reads():
        assert materialization.ensure_materialized("webhistory").status == "failed"


@pytest.mark.parametrize("name, manifest, end, expected", [
    ("irc", {}, date(2026, 8, 6), "coverage_bound"),
    ("personal_daily_signals", {}, date(2026, 8, 6), "coverage_bound"),
    ("irc", {"window_end": "2026-08-06"}, date(2026, 8, 6), "coverage_bound"),
    # A bounded scan says nothing about the days after it.
    ("irc", {"window_end": "2026-08-04"}, date(2026, 8, 6), "failed"),
    # A missing derived day means it was never computed.
    ("activitywatch_derived", {}, date(2026, 8, 3), "failed"),
])
def test_prepared_read_separates_capture_gaps_from_unprepared_days(monkeypatch, tmp_path, name, manifest, end, expected):
    row = _retained_product(
        tmp_path, name, manifest=manifest, covered_dates=(date(2026, 8, 1), date(2026, 8, 3)))
    monkeypatch.setattr(materialization, "_audit_one", lambda *_args, **_kwargs: row)
    with materialization.prepared_product_reads():
        # The request also starts before the first capture.
        result = materialization.ensure_materialized(name, window=(date(2026, 7, 1), end))
    assert result.status == expected


@pytest.mark.parametrize("computed, expected", [
    # A full rebuild starts at the first ActivityWatch event.
    (((date(2026, 7, 20), date(2026, 8, 6)),), "coverage_bound"),
    # Days after that event were not computed.
    (((date(2026, 7, 24), date(2026, 8, 6)),), "failed"),
    (((date(2026, 7, 20), date(2026, 7, 25)), (date(2026, 7, 27), date(2026, 8, 6))), "failed"),
    # The end of the window was not computed.
    (((date(2026, 7, 20), date(2026, 8, 5)),), "failed"),
])
def test_content_days_before_the_first_activitywatch_event_are_a_known_bound(monkeypatch, tmp_path, computed, expected):
    events = tmp_path / "events.ndjson"
    events.with_suffix(".manifest.json").write_text('{"first_date": "2026-07-20", "last_date": "2026-08-05"}')
    monkeypatch.setattr("lynchpin.sources.activitywatch_raw.canonical_activitywatch_events_path", lambda: events)
    row = replace(_retained_product(tmp_path, "activity_content"), computed_windows=computed)
    monkeypatch.setattr(materialization, "_audit_one", lambda *_args, **_kwargs: row)
    with materialization.prepared_product_reads():
        result = materialization.ensure_materialized("activity_content", window=(date(2026, 7, 1), date(2026, 8, 6)))
    assert result.status == expected


def _read_stale_web_after_restart(root):
    from unittest.mock import patch
    from lynchpin.mcp.tools.public import lynchpin_personal

    row = _retained_product(root, "webhistory", status="partial", reason="live inputs advanced")
    with (
        patch.object(materialization, "_audit_one", return_value=row),
        patch.object(materialization, "_submit_convergence", side_effect=AssertionError("unexpected job")),
        patch("lynchpin.sources.web._iter_all_visits", return_value=iter(())),
    ):
        result = lynchpin_personal(action="web", start="2026-08-01", end="2026-08-03")
        assert result["ok"], result
        return result["meta"]["convergence"]


@pytest.mark.parametrize("outcome", ["published", "failed"])
def test_restart_respects_the_latest_refresh_attempt(tmp_path, outcome, monkeypatch):
    from datetime import datetime, timezone
    import json
    import multiprocessing
    import os
    from lynchpin.substrate.connection import _write_candidate_receipt, substrate_path
    from lynchpin.substrate.status_manifest import substrate_status_manifest_path

    canonical = substrate_path()
    canonical.write_bytes(b"fixture")
    now = datetime.now(timezone.utc)
    older = now - timedelta(days=2)
    recent = now - timedelta(minutes=5)
    receipt = _write_candidate_receipt(
        canonical, attempt_id="f" * 32, logical_refresh_id="next", status="failed",
        error=RuntimeError("abandoned"),
    )

    def record(published, failed):
        os.utime(receipt, (failed.timestamp(), failed.timestamp()))
        substrate_status_manifest_path(canonical).write_text(json.dumps({
            "dataset": "evidence_graph_substrate", "publication_at": published.isoformat(),
            "substrate_size_bytes": canonical.stat().st_size,
            "substrate_mtime_ns": canonical.stat().st_mtime_ns,
        }))

    if outcome == "published":
        record(recent, older)
    else:
        record(older, recent)
    first = _read_stale_web_after_restart(tmp_path)
    with multiprocessing.get_context("spawn").Pool(1) as restarted:
        second = restarted.apply(_read_stale_web_after_restart, (tmp_path,))
    assert first == second
    assert not first["requested"] and "24 hours" in first["reason"]
    assert first["last_run"]["status"] == outcome
    stamp = datetime.fromisoformat(first["last_run"]["recorded_at"])
    assert abs(stamp - recent) < timedelta(seconds=1)
    assert datetime.fromisoformat(first["retry_after"]) == stamp + timedelta(days=1)
    substrate_status_manifest_path(canonical).unlink()
    assert "cannot verify" in materialization.request_convergence()["reason"]
    record(older, older - timedelta(hours=1))
    monkeypatch.setattr(materialization, "_submit_convergence", lambda: {"requested": True})
    assert materialization.request_convergence()["requested"]
