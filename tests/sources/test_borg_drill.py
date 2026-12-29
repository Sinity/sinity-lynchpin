from __future__ import annotations

import json

from lynchpin.sources.borg_drill import BorgDrillRun, drill_runs


def test_drill_runs_parses_jsonl(tmp_path):
    p = tmp_path / "d.jsonl"
    with p.open("w", encoding="utf-8") as fh:
        for row in [
            {"repo": "file:///r1", "archive": "a-2026-05-22",
             "started_at": "2026-05-22T04:20:33+00:00",
             "ended_at": "2026-05-22T04:32:11+00:00",
             "duration_s": 698, "exit_code": 0, "status": "ok",
             "stderr_tail": "", "within_days": 30},
            {"repo": "file:///r2", "archive": "b-2026-05-22",
             "started_at": "2026-05-22T04:35:00+00:00",
             "ended_at": "2026-05-22T04:55:12+00:00",
             "duration_s": 1212, "exit_code": 0, "status": "ok",
             "stderr_tail": "", "within_days": 30},
        ]:
            fh.write(json.dumps(row) + "\n")
    runs = list(drill_runs(path=p))
    assert len(runs) == 2
    assert all(isinstance(r, BorgDrillRun) for r in runs)
    assert runs[0].repo == "file:///r1"
    assert runs[0].duration_s == 698
    assert runs[0].status == "ok"


def test_drill_runs_skips_unparseable(tmp_path):
    p = tmp_path / "d.jsonl"
    with p.open("w", encoding="utf-8") as fh:
        fh.write(json.dumps({"repo": "f1", "archive": "a",
                             "started_at": "2026-05-22T04:00:00+00:00",
                             "ended_at": "2026-05-22T04:01:00+00:00",
                             "duration_s": 60, "exit_code": 0,
                             "status": "ok", "stderr_tail": "",
                             "within_days": 30}) + "\n")
        fh.write("{ broken\n")
        fh.write(json.dumps({"repo": "f2", "archive": "b",
                             "started_at": "2026-05-22T05:00:00+00:00",
                             "ended_at": "2026-05-22T05:01:00+00:00",
                             "duration_s": 60, "exit_code": 1,
                             "status": "failed", "stderr_tail": "x",
                             "within_days": 30}) + "\n")
    runs = list(drill_runs(path=p))
    assert [r.repo for r in runs] == ["f1", "f2"]
    assert [r.status for r in runs] == ["ok", "failed"]
