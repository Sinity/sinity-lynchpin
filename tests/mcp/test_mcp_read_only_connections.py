from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path

import duckdb
import pytest

from tests.mcp.conftest import setup_substrate


def test_nominal_mcp_read_routes_open_read_only_connections(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Views and public metadata must work once the serving file is immutable."""
    db_path = setup_substrate(tmp_path, monkeypatch)
    calls: list[bool] = []

    @contextmanager
    def recording_connect(path=None, *, read_only=False, **_kwargs):
        calls.append(read_only)
        target = Path(path) if path is not None else db_path
        with duckdb.connect(str(target), read_only=read_only) as conn:
            yield conn

    monkeypatch.setattr("lynchpin.substrate.connection.connect", recording_connect)

    from lynchpin.mcp.tools.public import lynchpin_evidence
    from lynchpin.mcp.tools.views import (
        closure_chain_walks,
        project_day_correlations,
    )

    assert project_day_correlations(refresh_id="missing") == []
    assert closure_chain_walks(refresh_id="missing") == []
    assert lynchpin_evidence(action="timeline", refresh_id="missing")["ok"] is True

    assert calls and all(calls)
