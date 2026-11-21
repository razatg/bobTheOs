#!/usr/bin/env python3
"""Compatibility facade for Bob Frm Mktg's stable CLI."""

from __future__ import annotations

import sys
import types
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from lib.bob.platform import core as _platform_core
from lib.bob.platform.core import *
from lib.bob.platform import presentation as _platform_presentation
from lib.bob.platform.presentation import *
from lib.bob.platform import data as _platform_data
from lib.bob.platform.data import *
from packages.google_ads.tools import google_ads as _platform_google_ads
from packages.google_ads.tools.google_ads import *
from packages.google_ads.tools.performance import fetch as _performance_fetch
from packages.google_ads.tools.performance.fetch import *
from packages.google_ads.tools.performance import aggregate as _performance_aggregate
from packages.google_ads.tools.performance.aggregate import *
from packages.google_ads.tools.performance import compare as _performance_compare
from packages.google_ads.tools.performance.compare import *
from packages.google_ads.tools.performance import validation as _performance_validation
from packages.google_ads.tools.performance.validation import *
from packages.google_ads.tools.performance import creatives as _performance_creatives
from packages.google_ads.tools.performance.creatives import *
from packages.google_ads.tools.performance import manifest as _performance_manifest
from packages.google_ads.tools.performance.manifest import *
from packages.google_ads.tools import bid_budget as _bid_budget
from packages.google_ads.tools.bid_budget import *
from packages.google_ads.tools.static_banners import analyze as _static_banner_analyze
from packages.google_ads.tools.static_banners.analyze import *
from packages.google_ads.tools.static_banners import variants as _static_banner_variants
from packages.google_ads.tools.static_banners.variants import *
from packages.google_ads.tools.creative_copy import suggest as _creative_copy_suggest
from packages.google_ads.tools.creative_copy.suggest import *
from packages.google_ads.tools.creative_copy import apply as _creative_copy_apply
from packages.google_ads.tools.creative_copy.apply import *
from packages.google_ads.tools import accounts as _accounts
from packages.google_ads.tools.accounts import *
from lib.bob import self_improve as _self_improve
from lib.bob.self_improve import *
from lib.bob import sync as _sync
from lib.bob.sync import *
from lib.bob import snapshot as _snapshot
from lib.bob.snapshot import *

_extracted_modules = [
    _platform_core, _platform_presentation, _platform_data, _platform_google_ads,
    _performance_fetch, _performance_aggregate, _performance_compare,
    _performance_validation, _performance_creatives, _performance_manifest,
    _bid_budget, _static_banner_analyze, _static_banner_variants,
    _creative_copy_suggest, _creative_copy_apply, _accounts, _self_improve,
    _sync, _snapshot,
]


class _ExtractingFacade(types.ModuleType):
    """Forward legacy overrides to extracted owners during API compatibility."""

    def __setattr__(self, name, value):
        super().__setattr__(name, value)
        for module in _extracted_modules:
            if hasattr(module, name):
                setattr(module, name, value)


sys.modules[__name__].__class__ = _ExtractingFacade

from lib.bob.cli import _COMMAND_MAP, build_parser, main

__all__ = ["main", "build_parser", "_write_bob_launcher"]

if __name__ == "__main__":
    raise SystemExit(main())
