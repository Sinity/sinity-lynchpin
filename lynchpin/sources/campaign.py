"""Owner-observation digests shared by project products."""

from __future__ import annotations

import hashlib
import json
from typing import Any


def revision(value: Any) -> str:
    return (
        "sha256:"
        + hashlib.sha256(
            json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
    )
