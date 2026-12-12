"""Google Ads' modules as one namespace, for the tests written against the old `lib/datapull.py` facade (its
deterministic core). Setting a name here sets it in every module that has it, as the facade did."""

from __future__ import annotations

import sys
import types
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from packages.google_ads.tools.platform import core as _google_core
from packages.google_ads.tools.platform.core import *
from packages.google_ads.tools.platform import presentation as _google_presentation
from packages.google_ads.tools.platform.presentation import *
from packages.google_ads.tools.platform import data as _google_data
from packages.google_ads.tools.platform.data import *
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

_extracted_modules = [
    _google_core, _google_presentation, _google_data,
    _platform_google_ads,
    _performance_fetch, _performance_aggregate, _performance_compare,
    _performance_validation, _performance_creatives, _performance_manifest,
    _bid_budget, _static_banner_analyze, _static_banner_variants,
    _creative_copy_suggest, _creative_copy_apply,
]


class _ExtractingFacade(types.ModuleType):
    """Forward legacy overrides to extracted owners during API compatibility."""

    def __setattr__(self, name, value):
        super().__setattr__(name, value)
        for module in _extracted_modules:
            if hasattr(module, name):
                setattr(module, name, value)


sys.modules[__name__].__class__ = _ExtractingFacade

from packages.google_ads.tools.cli import build_parser
