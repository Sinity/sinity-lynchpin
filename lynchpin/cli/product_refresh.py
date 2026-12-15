"""Refresh and verify one low-latency canonical product.

Substrate convergence has a single route, the AgentCTL ``converge`` operation
(``python -m lynchpin.cli.materialize --all --promote --history incremental``).
"""

from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta
from typing import Any

from lynchpin.core.config import get_config
from lynchpin.materializers import canonical_json
from lynchpin.materializers.catalog import PRODUCT_CATALOG
from lynchpin.materializers.production import _step, run_materialization_plan


def run_product_refresh(product: str) -> dict[str, Any]:
    """Refresh one low-latency product and verify its resulting artifact."""
    from lynchpin import materialization

    if product not in PRODUCT_CATALOG:
        raise ValueError(f"unknown canonical product: {product}")
    today = date.today()
    window = (today - timedelta(days=13), today + timedelta(days=1)) if product == "keylog_analysis" else None
    before = materialization._audit_one(product, cfg=get_config())
    step = _step(
        PRODUCT_CATALOG[product],
        row=before,
        action="materialize",
        reason="low-latency product refresh",
        window=window,
    )
    completed = run_materialization_plan(
        (step,), refresh_id=f"refresh:{product}:{datetime.now().astimezone().isoformat()}"
    )
    if not completed:
        raise RuntimeError(f"product refresh did not complete: {product}")
    after = materialization._audit_one(product, cfg=get_config())
    if after.status != "ready" or not materialization._materialized_enough_for_window(
        after, window, just_refreshed=True
    ):
        raise RuntimeError(
            f"product refresh verification failed for {product}: "
            f"status={after.status}, reason={after.reason}"
        )
    return {
        "schema": "lynchpin.product-refresh-result.v1",
        "status": "succeeded",
        "product": product,
        "window": {
            "start": window[0].isoformat(),
            "end": window[1].isoformat(),
        } if window else None,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--product", required=True)
    args = parser.parse_args(argv)
    print(canonical_json(run_product_refresh(args.product)), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
