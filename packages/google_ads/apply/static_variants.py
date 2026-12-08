"""Apply an approved static-image proposal: upload each new image and swap it into the app ads that used the
image it was made from.

`prepare` checks a proposal offline (placements, sizes, image bytes); the propose step in Bob's shell and the
apply step here both use it. Each replacement is reported pending before its upload, so a run that stops
part-way never leaves a change looking unsent. A retry skips replacements already live.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .main import ApplyError, Report, done, plan_file, summary_table

MAX_BYTES = 5_000_000
JPEG_FRAMES = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}


def change_key(change: dict[str, Any]) -> str:
    return json.dumps({
        "asset_id": str(change.get("asset_id", "")),
        "ad_group_id": str(change.get("ad_group_id", "")),
        "ad_id": str(change.get("ad_id", "")),
        "replacement_image": str(change.get("replacement_image") or change.get("replacement_path")
                                 or change.get("image") or ""),
    }, sort_keys=True)


def image_info(data: bytes, name: str) -> dict[str, Any]:
    """Size and type of a PNG or JPEG, for Google's image asset."""
    if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 24:
        return {"width": int.from_bytes(data[16:20], "big"), "height": int.from_bytes(data[20:24], "big"),
                "mime": "IMAGE_PNG", "bytes": len(data)}
    if data.startswith(b"\xff\xd8"):
        return _jpeg_info(data, name)
    raise ApplyError(f"unsupported image for Google Ads upload: {name} (use PNG or JPEG)")


def _jpeg_info(data: bytes, name: str) -> dict[str, Any]:
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xFF:
            i += 1
            continue
        marker, i = data[i + 1], i + 2
        if marker in {0xD8, 0xD9, 0x01} or 0xD0 <= marker <= 0xD7:
            continue
        length = int.from_bytes(data[i:i + 2], "big")
        if length < 2 or i + length > len(data):
            break
        if marker in JPEG_FRAMES:
            return {"width": int.from_bytes(data[i + 5:i + 7], "big"), "height": int.from_bytes(data[i + 3:i + 5], "big"),
                    "mime": "IMAGE_JPEG", "bytes": len(data)}
        i += length
    raise ApplyError(f"could not read JPEG dimensions: {name}")


def manifest_assets(manifest: dict) -> dict[str, dict[str, Any]]:
    assets = manifest.get("assets")
    if not isinstance(assets, list):
        raise ApplyError("the image set has no assets list")
    return {str(asset.get("asset_id", "")): asset for asset in assets if asset.get("asset_id")}


def pending_changes(plan: dict) -> list[dict]:
    """The proposal's replacements not live yet."""
    previous = plan.get("apply_results") or []
    if any(item.get("status") == "replaced" and not item.get("plan_key") for item in previous):
        raise ApplyError("this partly applied proposal predates safe retry tracking; review it before another try")
    live = done(previous, "plan_key")
    return [change for change in plan.get("changes") or []
            if str(change.get("action", "replace")) == "replace" and change_key(change) not in live]


def prepare(plan: dict, manifest: dict, read: Callable[[str], bytes], profile: dict) -> list[dict[str, Any]]:
    """Every pending replacement checked offline: its placement, its image's bytes, size and dimensions."""
    account = profile["google_ads_customer_id"]
    if str(manifest.get("customer_id", "")).replace("-", "") != account:
        raise ApplyError("the image set belongs to a different account")
    if plan.get("blocked_candidates"):
        blocked = "; ".join(f"asset {item.get('asset_id', 'unknown')}: {item.get('reason', 'placement missing')}"
                            for item in plan["blocked_candidates"])
        raise ApplyError(f"resolve these Google Ads placements first: {blocked}")
    assets = manifest_assets(manifest)
    excluded = [str(item) for item in profile.get("goals", {}).get("excluded_entities", [])]
    return [_prepared(change, assets, read, account, excluded) for change in pending_changes(plan)]


def _placement(change: dict, source: dict) -> tuple[str, str]:
    placements = [p for p in (source.get("duplicate_placements") or [source]) if isinstance(p, dict)]
    group, ad = str(change.get("ad_group_id", "") or ""), str(change.get("ad_id", "") or "")
    if group or ad:
        if not any(str(p.get("ad_group_id", "")) == group and (not ad or str(p.get("ad_id", "")) == ad)
                   for p in placements):
            raise ApplyError(f"asset {change.get('asset_id')} is not linked to the requested ad placement")
    elif len(placements) > 1:
        raise ApplyError(f"asset {change.get('asset_id')} has several placements; name the ad group and ad")
    group, ad = group or str(source.get("ad_group_id", "")), ad or str(source.get("ad_id", ""))
    if not group.isdigit() or (ad and not ad.isdigit()):
        raise ApplyError(f"asset {change.get('asset_id')} needs numeric ad group and ad IDs")
    return group, ad


def _prepared(change: dict, assets: dict, read: Callable[[str], bytes], account: str, excluded: list[str]) -> dict:
    asset_id = str(change.get("asset_id", "")).strip()
    image = change.get("replacement_image") or change.get("replacement_path") or change.get("image")
    source = assets.get(asset_id)
    if not asset_id or not image or not source:
        raise ApplyError(f"change for asset {asset_id or '?'} needs an asset of the image set and a replacement image")
    if excluded and (not source.get("campaign_id") or str(source["campaign_id"]) in excluded):
        raise ApplyError("a placement is excluded, or its campaign is unknown")
    data = read(str(image))
    if change.get("image_sha256") and hashlib.sha256(data).hexdigest() != change["image_sha256"]:
        raise ApplyError(f"the image for asset {asset_id} changed after approval")
    info = image_info(data, str(image))
    _check_size(asset_id, info, source)
    group, ad = _placement(change, source)
    return {"plan_key": change_key(change), "asset_id": asset_id,
            "old_asset_resource": f"customers/{account}/assets/{asset_id}", "replacement_path": str(image),
            "data": data, "info": info, "campaign_name": source.get("campaign_name", ""), "ad_group_id": group,
            "ad_id": ad, "ad_group_name": source.get("ad_group_name", ""), "asset_name": source.get("asset_name", "")}


def _check_size(asset_id: str, info: dict, source: dict) -> None:
    for side in ("width", "height"):
        expected = int(float(source.get(side) or 0))
        if expected and info[side] != expected:
            raise ApplyError(f"{side} mismatch for asset {asset_id}: source {expected}, replacement {info[side]}")
    if info["bytes"] > MAX_BYTES:
        raise ApplyError(f"the replacement for asset {asset_id} is over Google's 5MB image limit")


def matching_app_ad(rows: list[Any], old_asset: str, requested_ad_id: str) -> tuple[Any, list[str]]:
    matches = []
    for row in rows:
        ad = row.ad_group_ad
        if requested_ad_id and str(ad.ad.id) != requested_ad_id:
            continue
        images = [image.asset for image in ad.ad.app_ad.images]
        if old_asset in images:
            matches.append((ad, images))
    if len(matches) != 1:
        raise ValueError("source image is missing from the requested ad" if not matches
                         else "source image matches several ads; name an exact ad ID")
    return matches[0]


def apply(client, plan: dict, profile: dict, report: Report) -> tuple[list[dict], bool, str]:
    account = profile["google_ads_customer_id"]
    manifest = json.loads(plan_file(plan, str(plan.get("manifest", ""))).read_text())
    items = prepare(plan, manifest, lambda written: plan_file(plan, written).read_bytes(), profile)
    if not items:
        raise ApplyError("no image in the proposal is waiting to go live")
    service = client.get_service("GoogleAdsService")
    for item in items:   # every target ad still has its old image, before anything is uploaded
        try:
            matching_app_ad(_app_ads(service, account, item), item["old_asset_resource"], item["ad_id"])
        except Exception as exc:
            raise ApplyError(f"asset {item['asset_id']}: could not verify the current app ad: {exc}") from None
    earlier = [r for r in plan.get("apply_results") or [] if r.get("status") == "replaced"]
    results: list[dict] = []
    for position, item in enumerate(items):
        waiting = [_receipt(other, "not_sent") for other in items[position + 1:]]
        report.write(earlier + results + [_receipt(item, "pending")] + waiting)
        results.append(_replace(client, service, account, item))
    receipts = earlier + results
    complete = all(r["status"] == "replaced" for r in receipts) and len(done(receipts, "plan_key")) >= \
        len({change_key(c) for c in plan.get("changes") or [] if str(c.get("action", "replace")) == "replace"})
    return receipts, complete, summary_table(receipts, ("campaign_name", "asset_id", "ad_id", "new_asset_resource"))


def _receipt(item: dict, status: str, **extra) -> dict:
    return {**{key: value for key, value in item.items() if key not in {"data", "info"}}, "status": status, **extra}


def _app_ads(service, account: str, item: dict) -> list:
    query = ("SELECT ad_group_ad.resource_name, ad_group_ad.ad.id, ad_group_ad.ad.app_ad.images FROM ad_group_ad"
             f" WHERE ad_group.id = {item['ad_group_id']} AND ad_group_ad.status = 'ENABLED'")
    return list(service.search(customer_id=account, query=query))


def _replace(client, service, account: str, item: dict) -> dict:
    """Upload the image, read the ad again (an earlier change may have touched it) and swap the image in."""
    try:
        new_asset = _upload(client, account, item)
    except Exception as exc:
        return _receipt(item, "error", error=f"upload image asset: {_message(exc)}")
    try:
        ad, images = matching_app_ad(_app_ads(service, account, item), item["old_asset_resource"], item["ad_id"])
    except Exception as exc:
        return _receipt(item, "error", new_asset_resource=new_asset, error=f"verify current app ad after upload: {exc}")
    ad_service = client.get_service("AdService")
    resource = ad_service.ad_path(account, str(ad.ad.id))
    try:
        ad_service.mutate_ads(customer_id=account, operations=[_ad_operation(client, resource, images, item, new_asset)])
    except Exception as exc:
        return _receipt(item, "error", new_asset_resource=new_asset, error=f"update app ad: {_message(exc)}")
    return _receipt(item, "replaced", ad_id=ad.ad.id, ad_resource=resource, new_asset_resource=new_asset,
                    executed_at=dt.datetime.now(dt.timezone.utc).isoformat())


def _upload(client, account: str, item: dict) -> str:
    operation = client.get_type("AssetOperation")
    operation.create.name = f"Bob static variant {item.get('asset_name') or item['asset_id']} {dt.date.today().isoformat()}"
    operation.create.image_asset.data = item["data"]
    operation.create.image_asset.mime_type = getattr(client.enums.MimeTypeEnum, item["info"]["mime"])
    response = client.get_service("AssetService").mutate_assets(customer_id=account, operations=[operation])
    return response.results[0].resource_name


def _ad_operation(client, resource: str, images: list[str], item: dict, new_asset: str):
    from google.protobuf.field_mask_pb2 import FieldMask  # type: ignore

    operation = client.get_type("AdOperation")
    operation.update.resource_name = resource
    for asset in images:
        image = client.get_type("AdImageAsset")
        image.asset = new_asset if asset == item["old_asset_resource"] else asset
        operation.update.app_ad.images.append(image)
    mask = FieldMask()
    mask.paths.append("app_ad.images")
    operation.update_mask.CopyFrom(mask)
    return operation


def _message(exc: Exception) -> str:
    failure = getattr(exc, "failure", None)
    return "; ".join(str(e.message) for e in failure.errors) if failure is not None else str(exc)


def read_local(base: Path) -> Callable[[str], bytes]:
    """For the propose step in Bob's shell: read an image by its path, relative ones from the image set's folder."""
    def read(written: str) -> bytes:
        path = Path(written).expanduser()
        path = path if path.is_absolute() else (base / path).resolve()
        if not path.is_file():
            raise ApplyError(f"replacement image not found: {path}")
        return path.read_bytes()
    return read
