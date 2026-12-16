"""Bounded reads of AgentCTL job details."""

from __future__ import annotations

from typing import Any

from lynchpin.sources.agentctl import AgentctlObservationError, read_job_detail


def agentctl_job(*, job_id: str) -> dict[str, Any]:
    try:
        return read_job_detail(job_id)
    except (AgentctlObservationError, LookupError) as error:
        return {"error": type(error).__name__, "message": str(error), "source": "agentctl"}
