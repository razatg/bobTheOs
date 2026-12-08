"""Static-banner replacement preparation and application."""

from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import json
import os
import shutil
import uuid
from pathlib import Path
from typing import Any

from lib.bob.platform.core import *
from lib.bob.platform.data import *
from packages.google_ads.tools.google_ads import *
from lib.bob.platform.presentation import *
from .analyze import *

def _select_static_rows(rows: list[dict[str, Any]], args: argparse.Namespace, min_imp: float) -> list[dict[str, Any]]:
    selection = getattr(args, "selection", "low") or "low"
    if selection not in {"low", "campaign", "assets"}:
        die("static image selection must be low, campaign, or assets")
    campaign_id = str(getattr(args, "campaign_id", "") or "").strip()
    asset_ids = {value.strip() for value in str(getattr(args, "asset_ids", "") or "").split(",") if value.strip()}
    if selection == "campaign" and (not campaign_id or asset_ids):
        die("campaign selection requires --campaign-id and no --asset-ids")
    if selection == "assets" and (not asset_ids or campaign_id):
        die("assets selection requires --asset-ids and no --campaign-id")
    if selection == "low" and (campaign_id or asset_ids):
        die("use --selection campaign or assets with explicit selectors")

    static_rows = [row for row in rows if _is_static_image_asset(row)]
    if selection == "low":
        return [row for row in static_rows if str(row.get("performance_label", "")).upper() == "LOW"
                and number(row.get("impressions")) >= min_imp]
    if selection == "campaign":
        return [row for row in static_rows if str(row.get("campaign_id", "")).strip() == campaign_id]
    found = {str(row.get("asset_id", "")).strip() for row in static_rows if str(row.get("asset_id", "")).strip() in asset_ids}
    if found != asset_ids:
        die("static image asset IDs not found in the selected inventory: " + ", ".join(sorted(asset_ids - found)))
    return [row for row in static_rows if str(row.get("asset_id", "")).strip() in asset_ids]


def _generation_contract(selection: str) -> dict[str, str]:
    """Describe the creative route without prescribing account-specific concepts."""
    common = {
        "source_visual_step": "inspect each local_path with the runtime's visual-input capability before prompt construction",
        "upload_scope": "preview only; do not upload or replace Google Ads assets",
    }
    if selection == "low":
        return {
            **common,
            "route": "low_edit",
            "output_size_rule": "generate one slight replacement edit at each LOW source asset's native dimensions",
            "qa_scope": "source-preserving edit: requested change present, source recognisable, exact dimensions, no Google Ads mutation",
        }
    return {
        **common,
        "route": "concept",
        "grounding_rule": "require current DESIGN.md, current DESIGN_STRATEGY.md, and user intent before generation",
        "grouping_rule": "group inspected sources into genuinely coherent creative families; repeated assets and placements are evidence, not generation jobs",
        "output_size_rule": "generate one 1200x1200 master per agreed concept or creative family, not one replacement per source image",
        "approval_rule": "present masters for review before generating ratio adaptations or any publish plan",
        "shared_asset_rule": "record every placement, but do not expand publishing beyond the user-confirmed placement scope",
        "qa_scope": "concept review: brief and design grounding, visual inspection, exact master dimensions, no Google Ads mutation",
    }

def suggest_static_variants(args: argparse.Namespace) -> None:
    """Prepare selected static images for source-guided review-only variants."""
    explicit_customer = getattr(args, "customer", None)
    profile = load_profile(required=not bool(explicit_customer))
    if explicit_customer:
        customer_key = str(explicit_customer).replace("-", "")
        account_profile = ACCOUNTS_DIR / customer_key / "profile.json"
        if account_profile.exists():
            profile = json.loads(account_profile.read_text())
        else:
            profile = dict(profile)
            profile["google_ads_customer_id"] = explicit_customer
    customer_id = profile.get("google_ads_customer_id") or "unknown"
    wiki_base = account_wiki_dir(customer_id) if customer_id != "unknown" else STATE_ROOT / "wiki"
    design_dir = wiki_base / "design"

    selection = getattr(args, "selection", "low") or "low"
    min_imp = float(getattr(args, "min_impressions", None) if getattr(args, "min_impressions", None) is not None
                    else profile.get("creative_min_impressions", DEFAULT_CREATIVE_MIN_IMPRESSIONS))
    subdir = "creative" if selection == "low" else "creative-inventory"
    creative_path = Path(args.input).expanduser() if getattr(args, "input", None) else newest_processed(subdir, customer_id)
    if selection != "low":
        metadata_path = creative_path.with_suffix(".meta.json")
        try:
            source_metadata = json.loads(metadata_path.read_text())
        except (OSError, json.JSONDecodeError):
            die("campaign and named-asset selection require processed inventory with source metadata; aggregate the current image inventory first")
        if (source_metadata.get("grain") != "creative_period"
                or source_metadata.get("source_query") != "creative_image_inventory"):
            die("campaign and named-asset selection require processed creative_image_inventory data")
        if str(source_metadata.get("customer_id", "")).replace("-", "") != str(customer_id).replace("-", ""):
            die("creative inventory metadata does not match the selected account")
    rows = read_csv(creative_path)
    period_start, period_end = _creative_file_period(creative_path)
    foreign = {str(row.get("customer_id", "")).replace("-", "") for row in rows
               if str(row.get("customer_id", "")).replace("-", "") != str(customer_id).replace("-", "")}
    if foreign:
        die("creative source contains rows outside the selected account")
    selected_rows = _select_static_rows(rows, args, min_imp)
    if not selected_rows:
        print(f"no {selection} static image assets found in {creative_path}")
        return
    source_label = "low_static_variant_candidate" if selection == "low" else "requested_static_refresh"
    selected_assets, _duplicates = _dedupe_static_banner_assets([
        _static_banner_asset(row, _static_banner_ratio_bucket(row), source_label) for row in selected_rows
    ])
    selected_assets = sorted(
        selected_assets,
        key=lambda asset: (
            number(asset.get("impressions")),
            number(asset.get("clicks")),
            str(asset.get("asset_id", "")),
        ),
        reverse=True,
    )
    grouped = _group_static_banner_assets(selected_assets)
    run_dir = (design_dir / "low-static-variants" / today().isoformat() if selection == "low"
               else design_dir / "creative-sources" / uuid.uuid4().hex[:12])
    grouped_with_downloads, manifest_assets = _download_static_banner_assets(grouped, run_dir)

    manifest_payload = {
        "customer_id": customer_id,
        "source_file": str(creative_path),
        "period": {"start": period_start, "end": period_end},
        "min_impressions": min_imp if selection == "low" else None,
        "selection": selection,
        "selector": ({"campaign_id": str(args.campaign_id).strip()} if selection == "campaign" else
                     {"asset_ids": sorted(value.strip() for value in str(args.asset_ids).split(",") if value.strip())}
                     if selection == "assets" else {}),
        "workflow": "low_static_variant_preview" if selection == "low" else "static_creative_refresh",
        "generation_route": "low_edit" if selection == "low" else "concept",
        "status": "prepared_candidates_only",
        "candidate_count": len(manifest_assets),
        "image_specs": STATIC_BANNER_SPECS,
        "design_references": {
            "design": str(design_dir / "DESIGN.md"),
            "strategy": str(design_dir / "DESIGN_STRATEGY.md"),
        },
        "generation_contract": _generation_contract(selection),
        "assets_by_ratio": grouped_with_downloads,
        "assets": manifest_assets,
    }
    manifest_path = _write_static_banner_manifest(run_dir, manifest_payload)
    image_set = _write_image_set(run_dir, manifest_path, manifest_payload)

    downloaded = sum(1 for asset in manifest_assets if asset.get("download_status") == "downloaded")
    with_url = sum(1 for asset in manifest_assets if asset.get("source_url"))
    print(f"{selection} static image sources written: {manifest_path}")
    print(f"candidate images downloaded: {downloaded}/{len(manifest_assets)}")
    print(f"source URLs present: {with_url}/{len(manifest_assets)}")
    print(f"image set for a creative plugin: {image_set}")
    if selection == "low":
        print("next: an edit of each LOW image (one output per image, same size), from this image set")
    else:
        print("next: a new concept from this image set; agree creative families before generating masters")


def _write_image_set(run_dir: Path, manifest_path: Path, manifest: dict[str, Any]) -> Path:
    """The selected images in Bob's image-set format, for any plugin that makes creatives. Placements
    stay in this plugin's own manifest, named by `source.ref`; publishing reads them back from there."""
    try:
        sources = json.loads(os.environ.get("BOB_ENGINEERED_SOURCES") or "{}")
    except ValueError:
        sources = {}
    images = []
    for asset in manifest["assets"]:
        local = Path(str(asset.get("local_path") or ""))
        if asset.get("download_status") != "downloaded" or not local.is_file() or local.parent != run_dir:
            continue
        where = " / ".join(str(asset.get(key) or "") for key in ("campaign_name", "ad_group_name") if asset.get(key))
        images.append({"id": str(asset["asset_id"]), "file": local.name, "width": int(number(asset.get("width")) or 0),
                       "height": int(number(asset.get("height")) or 0),
                       "label": "LOW" if manifest["selection"] == "low" else "requested",
                       "notes": where})
    contract = manifest.get("generation_contract") or {}
    doc = {"type": "image-set", "version": 1,
           "title": f"{manifest['selection'].upper() if manifest['selection'] == 'low' else 'Selected'} static images, "
                    f"{manifest['period']['start']} to {manifest['period']['end']}",
           "notes": "; ".join(f"{key.replace('_', ' ')}: {value}" for key, value in contract.items()
                              if key not in {"upload_scope", "source_visual_step"}),
           "source": {"plugin": "google-ads", "resource": str(sources.get("google-ads") or ""), "ref": str(manifest_path)},
           "images": images}
    path = run_dir / "image-set.json"
    path.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n")
    return path


def _placements_publish_ready(placements: list[dict[str, str]]) -> bool:
    if not placements or any(not placement["ad_group_id"].isdigit() for placement in placements):
        return False
    if len(placements) > 1 and any(not placement["ad_id"].isdigit() for placement in placements):
        return False
    return all(not placement["ad_id"] or placement["ad_id"].isdigit() for placement in placements)


def _asset_placements(asset: dict[str, Any]) -> list[dict[str, str]]:
    return [{"ad_group_id": str(item.get("ad_group_id", "")), "ad_id": str(item.get("ad_id", ""))}
            for item in (asset.get("duplicate_placements") or [asset]) if isinstance(item, dict)]


def _static_variant_manifest_assets(manifest_path: Path) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    if not manifest_path.exists():
        die(f"manifest file not found: {manifest_path}")
    manifest = json.loads(manifest_path.read_text())
    assets = manifest.get("assets") or []
    if not isinstance(assets, list):
        die(f"manifest has no assets list: {manifest_path}")
    return manifest, {str(asset.get("asset_id", "")): asset for asset in assets if asset.get("asset_id")}


def creative_plan(creative_path: Path) -> Path:
    """An apply plan from a creative made from this account's image set: every ready image output replaces
    the images it was derived from, in each of their placements. Kept beside the source manifest, so a
    retry skips what was already replaced."""
    try:
        doc = json.loads(creative_path.read_text())
    except (OSError, ValueError) as exc:
        die(f"could not read the creative: {exc}")
    source = doc.get("source") if isinstance(doc, dict) else None
    if not isinstance(doc, dict) or doc.get("type") != "creative" or not isinstance(source, dict) \
            or source.get("plugin") != "google-ads" or not source.get("ref"):
        die("this creative was not made from a Google Ads image set, so there is nothing in an ad to replace")
    manifest_path = Path(str(source["ref"]))
    _manifest, assets = _static_variant_manifest_assets(manifest_path)
    changes, blocked = [], []
    for output in doc.get("outputs") or []:
        if output.get("status") != "ready" or output.get("media", "image") != "image":
            continue
        image = (creative_path.parent / str(output.get("file", ""))).resolve()
        for asset_id in output.get("derived_from") or []:
            asset = assets.get(str(asset_id))
            placements = _asset_placements(asset) if asset else []
            if not _placements_publish_ready(placements):
                blocked.append({"asset_id": str(asset_id), "reason": "Google Ads placement details are required"})
                continue
            digest = hashlib.sha256(image.read_bytes()).hexdigest() if image.is_file() else ""
            changes += [{"asset_id": str(asset_id), "ad_group_id": placement["ad_group_id"], "ad_id": placement["ad_id"],
                         "replacement_image": str(image), "image_sha256": digest, "action": "replace"}
                        for placement in placements]
    plan_path = manifest_path.parent / f"apply-{doc.get('run_id') or 'creative'}.yaml"
    import yaml as _yaml
    previous = (_yaml.safe_load(plan_path.read_text()) or {}) if plan_path.exists() else {}
    plan = {"customer_id": _manifest.get("customer_id", ""), "manifest": str(manifest_path), "creative": str(creative_path),
            "changes": changes, "blocked_candidates": blocked, "applied": False,
            # handed to the apply run, read-only (kernel.runtime.make_live)
            "files": sorted({str(manifest_path), *(change["replacement_image"] for change in changes)}),
            "apply_results": previous.get("apply_results") or []}
    for key in ("decision_id", "applied", "applied_at", "applied_by"):   # Bob's receipts survive a rebuild
        if previous.get(key):
            plan[key] = previous[key]
    plan_path.write_text(_yaml.dump(plan, default_flow_style=False, allow_unicode=True, sort_keys=False))
    return plan_path


def static_variants_propose(args: argparse.Namespace) -> None:
    """Build the proposal for a creative's ready images, check it offline and print the changes and their
    approval hash. Bob's bob_make_live tool makes it live once the user approves those exact changes."""
    from kernel.runtime.make_live import plan_hash
    from packages.google_ads.apply.main import ApplyError
    from packages.google_ads.apply.static_variants import prepare, read_local

    import yaml as _yaml
    plan_path = creative_plan(Path(args.creative).expanduser())
    plan = _yaml.safe_load(plan_path.read_text()) or {}
    if plan.get("applied"):
        die(f"this creative is already live (since {plan.get('applied_at')})")
    manifest_path = Path(str(plan.get("manifest", "")))
    manifest, _assets = _static_variant_manifest_assets(manifest_path)
    profile = load_profile(required=True)
    profile["google_ads_customer_id"] = str(profile.get("google_ads_customer_id", "")).replace("-", "")
    try:
        items = prepare(plan, manifest, read_local(manifest_path.parent), profile)
    except ApplyError as exc:
        die(str(exc))
    if not items:
        die("every image of this creative is already live")
    print(f"\n{'#':<3}  {'Campaign':<28}  {'Ad group':<28}  {'Asset':<16}  {'Size':>11}  Replacement")
    print("─" * 120)
    for index, item in enumerate(items, 1):
        size = f"{item['info']['width']}x{item['info']['height']}"
        print(f"{index:<3}  {item['campaign_name'][:28]:<28}  {item['ad_group_name'][:28]:<28}  "
              f"{item['asset_id']:<16}  {size:>11}  {item['replacement_path']}")
    print(json.dumps({"proposal": str(plan_path), "changes": len(items), "plan_hash": plan_hash(plan),
                      "status": "Not live. After the user approves these exact changes, make them live with "
                                "bob_make_live (google-ads, static-variants-apply)."}))


__all__ = [name for name in globals() if not name.startswith("__")]
