"""Google Ads accounts: write-credential setup and the registered-account list."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from lib.bob.platform.core import *
from packages.google_ads.tools.google_ads import *
from lib.bob.platform.presentation import *
def setup_write_credentials(args: argparse.Namespace) -> None:
    _install_capability("write")
    try:
        from google_auth_oauthlib.flow import InstalledAppFlow  # type: ignore
    except ImportError:
        die("google_auth_oauthlib could not be installed — ask Bob to fix setup and try again.")
    import yaml as _yaml
    import json as _json

    profile = load_profile(required=False)
    _normalize_account_config_files(profile)

    creds_json = Path(getattr(args, "creds", None) or "~/google-ads-creds.json").expanduser()
    if not creds_json.exists():
        die(f"client secrets not found: {creds_json}\nDownload it from Google Cloud Console → OAuth 2.0 Client IDs → Download JSON")

    garf_yaml = _resolve_profile_config_path(profile, write=False)
    gads_cfg = _yaml.safe_load(garf_yaml.read_text()) if garf_yaml.exists() else {}
    dev_token = gads_cfg.get("developer_token", "")
    login_cid = str(gads_cfg.get("login_customer_id", "")).replace("-", "")
    if not dev_token:
        die(f"developer_token not found in {garf_yaml}")

    out_path = Path(getattr(args, "output", None) or _default_write_config_path(_profile_customer_id(profile))).expanduser()

    print("Waiting for browser authorization — local server starting on http://127.0.0.1:8080 …")
    flow = InstalledAppFlow.from_client_secrets_file(
        str(creds_json), scopes=["https://www.googleapis.com/auth/adwords"]
    )
    credentials = flow.run_local_server(
        port=8080,
        open_browser=False,
        authorization_prompt_message="OAUTH_URL: {url}",
    )

    secrets = _json.loads(creds_json.read_text()).get("installed", {})
    write_cfg = {
        "developer_token": dev_token,
        "client_id": secrets.get("client_id", ""),
        "client_secret": secrets.get("client_secret", ""),
        "refresh_token": credentials.refresh_token,
        "login_customer_id": login_cid,
        "use_proto_plus": True,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w") as f:
        _yaml.dump(write_cfg, f, default_flow_style=False, sort_keys=False)
    print(f"\nWrite credentials saved: {out_path}")
    print("Run 'python3 lib/datapull.py check-config' to verify.")


CAMPAIGN_TYPES: list[tuple[str, str]] = [
    ("app", "App Campaigns"),
    ("search", "Search  [analysis features not wired yet — data only]"),
    ("performance_max", "Performance Max  [analysis features not wired yet — data only]"),
]

CAMPAIGN_GOAL_TYPES: dict[str, dict[str, str]] = {
    "installs": {"campaign_goal_type": "app_installs"},
    "in_app_conversions": {"campaign_goal_type": "app_in_app_conversions"},
}

CURRENCY_OPTIONS: list[tuple[str, str]] = [
    ("INR", "INR — Indian Rupee"),
    ("USD", "USD — US Dollar"),
    ("EUR", "EUR — Euro"),
    ("GBP", "GBP — British Pound"),
    ("BRL", "BRL — Brazilian Real"),
    ("AUD", "AUD — Australian Dollar"),
]








































def list_accounts(args: argparse.Namespace) -> None:
    """The Google Ads accounts in this chat; the one commands use when they name none is marked."""
    from kernel.runtime.cli import RunError, packages_in_conversation, pick_resource

    package = (packages_in_conversation() or {}).get("google-ads") or {}
    names = list(package.get("resources") or {})
    if not names:
        print("No Google Ads accounts in this chat. Your Admin adds them on the client's PLUGINS → google-ads page.")
        return
    try:
        default = pick_resource("google-ads", package)
    except RunError:
        default = ""
    info = package.get("resource_info") or {}
    print(f"\n{'#':<3}  {'Default':<9}  {'Account':<28}  Customer ID")
    print("  " + "─" * 60)
    for i, name in enumerate(names, 1):
        marker = "[DEFAULT]" if name == default else ""
        print(f"  {i:<3}  {marker:<9}  {name[:28]:<28}  {(info.get(name) or {}).get('external_id', '')}")
    if not default:
        print("\nThis chat has no default account: add --resource NAME to each command.")
    print()

__all__ = [name for name in globals() if not name.startswith("__")]
