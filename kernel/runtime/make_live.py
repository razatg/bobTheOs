"""Making an approved proposal live: one path for every plugin that changes things.

A proposal is a plan file (YAML or JSON) in the conversation with a `changes` list. The user approves its
exact content, fixed by `plan_hash`; the receipts Bob writes back after applying are left out of that hash.
"""

from __future__ import annotations

import hashlib
import json

RECEIPT_KEYS = frozenset({"approved_hash", "applied", "applied_at", "applied_by", "apply_results"})


def plan_hash(plan: dict) -> str:
    """Only proposal content is approved; mutable execution receipts aren't."""
    payload = {key: value for key, value in plan.items() if key not in RECEIPT_KEYS}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, allow_nan=False,
                                     separators=(",", ":")).encode()).hexdigest()
