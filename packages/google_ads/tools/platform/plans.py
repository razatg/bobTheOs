"""The hash a person approves: the same formula as Bob's kernel (kernel.runtime.make_live.plan_hash), carried here
so the plugin imports nothing of Bob. A test keeps the two identical."""

from __future__ import annotations

import hashlib
import json

RECEIPT_KEYS = frozenset({"approved_hash", "applied", "applied_at", "applied_by", "apply_results"})


def plan_hash(plan: dict) -> str:
    """Only proposal content is approved; mutable execution receipts aren't."""
    payload = {key: value for key, value in plan.items() if key not in RECEIPT_KEYS}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, allow_nan=False,
                                     separators=(",", ":")).encode()).hexdigest()
