"""Google Ads' tests. They import the plugin as `google_ads`, whatever its folder is called (google-ads in its
repository, another name once Bob installs it): a link of that name to this plugin, in a temporary folder. Like
every run Bob makes, they get a data folder of their own (BOB_DATA_DIR), so nothing is written into the plugin."""

import atexit
import os
import shutil
import sys
import tempfile
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1]

if "google_ads" not in sys.modules:
    _home = Path(tempfile.mkdtemp(prefix="google-ads-tests-"))
    (_home / "google_ads").symlink_to(PLUGIN, target_is_directory=True)
    sys.path.insert(0, str(_home))
    os.environ.setdefault("BOB_DATA_DIR", str(_home / "data"))
    atexit.register(shutil.rmtree, _home, True)
