"""Shared Google Ads helpers for Bob's commands. Credentials come only from the per-job config Bob hands each
job (BOB_GOOGLE_ADS_RUNTIME_CONFIG); none are kept in the conversation."""

from __future__ import annotations

from .platform.core import *  # noqa: F403

__all__ = [name for name in globals() if not name.startswith("__")]
