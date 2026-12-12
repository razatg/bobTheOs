"""Google Ads' commands as Bob runs them in the plugin's sandbox: `python run.py <command> ...` (package.yaml).

The plugin's code is one Python package (this folder), imported by its folder's name so `tools` and `apply` share
it. Relative paths in a command's options are read in the account's data folder Bob hands the run (BOB_DATA_DIR).
"""

import importlib
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def main() -> int:
    sys.path.insert(0, str(HERE.parent))
    cli = importlib.import_module(f"{HERE.name}.tools.cli")
    if os.environ.get("BOB_DATA_DIR"):
        os.chdir(os.environ["BOB_DATA_DIR"])
    return cli.main(sys.argv[1:])


if __name__ == "__main__":
    raise SystemExit(main())
