"""Static-banner analysis and design-guide generation."""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import json
import math
import re
import shutil
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from lib.bob.platform.core import *
from lib.bob.platform.data import *
from packages.google_ads.tools.google_ads import *
from lib.bob.platform.presentation import *
def _lang_canonical(ag_name: str) -> str:
    """Extract canonical language from ad group name (e.g. 'Tenglish' → 'Telugu')."""
    m = _LANG_RE.search(ag_name)
    return _LANG_CANONICAL.get(m.group(1).lower(), 'Other') if m else 'Other'


def _asset_dimension(row: dict[str, Any], axis: str) -> int | None:
    keys = (
        f"image_{axis}",
        f"asset_image_{axis}",
        f"full_size_{axis}",
        f"{axis}_pixels",
        f"image_{axis}_pixels",
        f"asset_image_{axis}_pixels",
        axis,
    )
    for key in keys:
        value = row.get(key)
        if value not in (None, "", "NA"):
            numeric = int(number(value))
            if numeric > 0:
                return numeric
    return None


def _asset_url(row: dict[str, Any]) -> str:
    for key in (
        "image_url",
        "asset_image_url",
        "full_size_url",
        "asset_image_full_size_url",
        "asset.image_asset.full_size.url",
        "url",
    ):
        value = str(row.get(key, "")).strip()
        if value:
            return value
    return ""


def _ratio_bucket_from_dimensions(width: int | None, height: int | None) -> str:
    if not width or not height:
        return "unknown"
    ratio_value = width / height
    if abs(ratio_value - (1200 / 628)) <= 0.08:
        return "horizontal"
    if abs(ratio_value - (4 / 5)) <= 0.05:
        return "vertical"
    if abs(ratio_value - 1.0) <= 0.05:
        return "square"
    return "unknown"


def _static_banner_ratio_bucket(row: dict[str, Any]) -> str:
    field_type = str(row.get("field_type", "")).upper()
    mapped = STATIC_IMAGE_FIELD_RATIOS.get(field_type)
    if mapped and mapped != "unknown":
        return mapped
    return _ratio_bucket_from_dimensions(
        _asset_dimension(row, "width"),
        _asset_dimension(row, "height"),
    )


def _is_static_image_asset(row: dict[str, Any]) -> bool:
    asset_type = str(row.get("asset_type", "")).upper()
    field_type = str(row.get("field_type", "")).upper()
    return asset_type == "IMAGE" or field_type in STATIC_IMAGE_FIELD_RATIOS


def _creative_file_period(path: Path) -> tuple[str, str]:
    parts = path.stem.split("_")
    if len(parts) >= 3:
        return parts[1], parts[2]
    return "unknown", "unknown"


def _fresh_static_banner_guide_date(path: Path, max_age_days: int) -> dt.date | None:
    if not path.exists():
        return None
    text = path.read_text(errors="ignore")
    if "Static Banner Diagnostic" in text or "data-only diagnostic" in text:
        return None
    match = re.search(r"^date:\s*'?([0-9]{4}-[0-9]{2}-[0-9]{2})'?\s*$", text, re.MULTILINE)
    if match:
        try:
            written = dt.date.fromisoformat(match.group(1))
        except ValueError:
            written = dt.date.fromtimestamp(path.stat().st_mtime)
    else:
        written = dt.date.fromtimestamp(path.stat().st_mtime)
    return written if (today() - written).days < max_age_days else None


def _static_banner_asset(row: dict[str, Any], ratio_bucket: str, source_label: str) -> dict[str, Any]:
    return {
        "source_label": source_label,
        "ratio_bucket": ratio_bucket,
        "campaign_id": row.get("campaign_id", ""),
        "campaign_name": row.get("campaign_name", ""),
        "ad_group_id": row.get("ad_group_id", ""),
        "ad_group_name": row.get("ad_group_name", ""),
        "ad_id": row.get("ad_id", ""),
        "asset_id": row.get("asset_id", ""),
        "asset_name": row.get("asset_name", ""),
        "asset_type": row.get("asset_type", ""),
        "field_type": row.get("field_type", ""),
        "performance_label": row.get("performance_label", ""),
        "width": _asset_dimension(row, "width"),
        "height": _asset_dimension(row, "height"),
        "mime_type": row.get("mime_type", "") or row.get("image_mime_type", ""),
        "file_size_bytes": row.get("file_size_bytes", "") or row.get("image_file_size_bytes", ""),
        "source_url": _asset_url(row),
        "impressions": row.get("impressions", ""),
        "clicks": row.get("clicks", ""),
        "ctr_percent": row.get("ctr_percent", ""),
        "installs": row.get("installs", ""),
        "in_app_conversions": row.get("in_app_conversions", ""),
        "cti_percent": row.get("cti_percent", ""),
        "cpc": row.get("cpc", ""),
    }


def _static_banner_identity_key(asset: dict[str, Any]) -> tuple[str, str]:
    asset_id = str(asset.get("asset_id", "")).strip()
    if asset_id:
        return ("asset_id", asset_id)
    source_url = str(asset.get("source_url", "")).strip()
    if source_url:
        return ("source_url", source_url)
    fallback = "|".join(
        str(asset.get(key, "") or "")
        for key in ("asset_name", "width", "height", "file_size_bytes")
    )
    return ("fallback", fallback)


def _static_banner_placement(asset: dict[str, Any]) -> dict[str, Any]:
    return {
        "campaign_id": asset.get("campaign_id", ""),
        "campaign_name": asset.get("campaign_name", ""),
        "ad_group_id": asset.get("ad_group_id", ""),
        "ad_group_name": asset.get("ad_group_name", ""),
        "ad_id": asset.get("ad_id", ""),
        "field_type": asset.get("field_type", ""),
        "impressions": asset.get("impressions", ""),
        "clicks": asset.get("clicks", ""),
        "installs": asset.get("installs", ""),
        "in_app_conversions": asset.get("in_app_conversions", ""),
        "ctr_percent": asset.get("ctr_percent", ""),
        "cti_percent": asset.get("cti_percent", ""),
        "cpc": asset.get("cpc", ""),
        "source_url": asset.get("source_url", ""),
    }


def _merge_static_banner_asset_group(assets: list[dict[str, Any]]) -> dict[str, Any]:
    ranked_assets = sorted(
        assets,
        key=lambda asset: (
            number(asset.get("in_app_conversions")),
            number(asset.get("installs")),
            number(asset.get("impressions")),
        ),
        reverse=True,
    )
    merged = dict(ranked_assets[0])
    placements = [_static_banner_placement(asset) for asset in ranked_assets]
    merged["duplicate_placements"] = placements
    merged["duplicate_placement_count"] = len(placements)
    merged["top_placement_campaign_name"] = placements[0].get("campaign_name", "")
    merged["top_placement_ad_group_name"] = placements[0].get("ad_group_name", "")
    for metric in ("impressions", "clicks", "installs", "in_app_conversions"):
        merged[metric] = sum(number(asset.get(metric)) for asset in assets)
    impressions = number(merged.get("impressions"))
    clicks = number(merged.get("clicks"))
    installs = number(merged.get("installs"))
    conversions = number(merged.get("in_app_conversions"))
    merged["ctr_percent"] = (clicks / impressions * 100) if impressions else ""
    merged["cti_percent"] = (installs / clicks * 100) if clicks else ""
    cpc_values = [number(asset.get("cpc")) for asset in assets if number(asset.get("cpc")) > 0]
    merged["cpc"] = (sum(cpc_values) / len(cpc_values)) if cpc_values else ""
    return merged


def _dedupe_static_banner_assets(assets: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    ordered_keys: list[tuple[str, str]] = []
    for asset in assets:
        key = _static_banner_identity_key(asset)
        if key not in grouped:
            grouped[key] = []
            ordered_keys.append(key)
        grouped[key].append(asset)
    unique_assets = [_merge_static_banner_asset_group(grouped[key]) for key in ordered_keys]
    duplicate_groups = [
        {
            "asset_id": asset.get("asset_id", ""),
            "asset_name": asset.get("asset_name", ""),
            "source_url": asset.get("source_url", ""),
            "duplicate_placement_count": asset.get("duplicate_placement_count", 1),
            "placements": asset.get("duplicate_placements", []),
        }
        for asset in unique_assets
        if number(asset.get("duplicate_placement_count")) > 1
    ]
    return unique_assets, duplicate_groups


def _group_static_banner_assets(assets: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    grouped = {key: [] for key in STATIC_BANNER_SPECS}
    grouped["unknown"] = []
    for asset in assets:
        grouped.setdefault(asset["ratio_bucket"], []).append(asset)
    for ratio, rows in grouped.items():
        grouped[ratio] = sorted(
            rows,
            key=lambda r: (
                number(r.get("in_app_conversions")),
                number(r.get("installs")),
                number(r.get("impressions")),
            ),
            reverse=True,
        )
    return grouped


def _write_static_banner_index_entry(index_path: Path, entry: str, section: str = "Design") -> None:
    index_path.parent.mkdir(parents=True, exist_ok=True)
    if index_path.exists():
        text = index_path.read_text()
    else:
        text = "# Bob — Wiki Index\n\n## Analyses\n\n## Action Items\n\n## Design\n\n## Backlog\n"
    if f"## {section}" not in text:
        if "## Backlog" in text:
            text = text.replace("## Backlog", f"## {section}\n\n## Backlog", 1)
        else:
            text = text.rstrip() + f"\n\n## {section}\n"
    lines = text.splitlines()
    out: list[str] = []
    inserted = False
    in_target_section = False
    for line in lines:
        if line.startswith("## "):
            if in_target_section and not inserted:
                out.append(entry)
                inserted = True
            in_target_section = line.strip() == f"## {section}"
            out.append(line)
            continue
        if (
            "Static Banner Design" in line
            or "Account Design Guidance" in line
            or ("[DESIGN.md]" in line and "[DESIGN_STRATEGY.md]" in line)
        ):
            if not inserted:
                if in_target_section:
                    out.append(entry)
                    inserted = True
            continue
        out.append(line)
    if in_target_section and not inserted:
        out.append(entry)
    index_path.write_text("\n".join(out).rstrip() + "\n")


def _format_asset_metric_row(asset: dict[str, Any], currency: str) -> str:
    def _cell(value: Any) -> str:
        return str(value or "").replace("|", "\\|").replace("\n", " ").strip()

    label = asset.get("asset_name") or asset.get("asset_id") or "unknown"
    size = "unknown"
    if asset.get("width") and asset.get("height"):
        size = f"{asset['width']}x{asset['height']}"
    url = asset.get("source_url") or "unavailable"
    return (
        f"| {_cell(label)} | {_cell(asset.get('campaign_name', ''))} | {_cell(asset.get('ad_group_name', ''))} | "
        f"{_cell(asset.get('field_type', ''))} | {_cell(size)} | {_cell(asset.get('performance_label', ''))} | "
        f"{_fmt_display(asset.get('impressions'), 'count')} | "
        f"{_fmt_display(asset.get('clicks'), 'count')} | "
        f"{_fmt_display(asset.get('ctr_percent'), 'percent')} | "
        f"{_fmt_display(asset.get('installs'), 'count')} | "
        f"{_fmt_display(asset.get('in_app_conversions'), 'count')} | "
        f"{_fmt_display(asset.get('cti_percent'), 'percent')} | "
        f"{_fmt_display(asset.get('cpc'), 'cost', currency)} | {_cell(url)} |"
    )


def _format_repeated_placement_row(asset: dict[str, Any], placement: dict[str, Any], currency: str) -> str:
    asset_label = str(asset.get("asset_name") or asset.get("asset_id") or "unknown").replace("|", "\\|")
    campaign = str(placement.get("campaign_name", "") or "").replace("|", "\\|")
    ad_group = str(placement.get("ad_group_name", "") or "").replace("|", "\\|")
    return (
        f"| {asset_label} | {campaign} | {ad_group} | "
        f"{_fmt_display(placement.get('impressions'), 'count')} | "
        f"{_fmt_display(placement.get('clicks'), 'count')} | "
        f"{_fmt_display(placement.get('installs'), 'count')} | "
        f"{_fmt_display(placement.get('in_app_conversions'), 'count')} | "
        f"{_fmt_display(placement.get('cpc'), 'cost', currency)} |"
    )


def _static_banner_asset_filename(asset: dict[str, Any], index: int) -> str:
    source_url = asset.get("source_url") or ""
    suffix = Path(urllib.parse.urlparse(source_url).path).suffix.lower()
    if suffix not in {".jpg", ".jpeg", ".png"}:
        mime = str(asset.get("mime_type") or "").lower()
        suffix = ".png" if "png" in mime else ".jpg"
    asset_id = re.sub(r"[^A-Za-z0-9_-]+", "-", str(asset.get("asset_id") or f"asset-{index}")).strip("-")
    return f"{index:03d}-{asset_id}{suffix}"


def _download_static_banner_assets(
    grouped_assets: dict[str, list[dict[str, Any]]],
    output_dir: Path,
) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, Any]]]:
    output_dir.mkdir(parents=True, exist_ok=True)
    downloaded_grouped: dict[str, list[dict[str, Any]]] = {key: [] for key in grouped_assets}
    manifest: list[dict[str, Any]] = []
    index = 1
    for ratio, assets in grouped_assets.items():
        for asset in assets:
            enriched = dict(asset)
            source_url = enriched.get("source_url") or ""
            local_path = ""
            status = "no_url"
            error = ""
            if source_url:
                filename = _static_banner_asset_filename(enriched, index)
                destination = output_dir / filename
                try:
                    urllib.request.urlretrieve(source_url, destination)
                    local_path = str(destination)
                    status = "downloaded"
                except Exception as exc:
                    status = "download_failed"
                    error = str(exc)
            enriched["local_path"] = local_path
            enriched["download_status"] = status
            enriched["download_error"] = error
            downloaded_grouped.setdefault(ratio, []).append(enriched)
            manifest.append(enriched)
            index += 1
    return downloaded_grouped, manifest


def _write_static_banner_manifest(run_dir: Path, payload: dict[str, Any]) -> Path:
    manifest_path = run_dir / "manifest.json"
    manifest_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
    return manifest_path


_STRATEGY_LIST_FIELDS = (
    "winning_patterns",
    "visual_language",
    "component_patterns",
    "brand_signals",
    "token_confidence_notes",
    "composition_rules",
    "imagery_rules",
    "message_hierarchy",
    "copy_density_rules",
    "safe_area_guidance",
    "cta_rules",
    "brand_and_product_rules",
    "visual_style",
    "avoid",
    "future_generation_contract_notes",
)
_STRATEGY_DICT_FIELDS = ("brand_colors", "typography_signals", "ratio_rules")
_OBSERVATION_FIELDS = (
    "asset_id",
    "visual_description",
    "composition",
    "hierarchy",
    "typography",
    "palette",
    "product_treatment",
    "logo_treatment",
    "copy_density",
    "safe_area",
    "ratio_adaptation",
    "message_cta",
    "evidence_note",
)


def _observation_validation_errors(
    observations: Any, expected_asset_ids: set[str]
) -> list[str]:
    errors: list[str] = []
    if not isinstance(observations, list) or not observations:
        return ["creative_observations must be a non-empty list"]

    observed_ids: list[str] = []
    for index, observation in enumerate(observations):
        if not isinstance(observation, dict):
            errors.append(f"creative_observations[{index}] must be an object")
            continue
        missing = [
            field for field in _OBSERVATION_FIELDS
            if not str(observation.get(field, "")).strip()
        ]
        if missing:
            errors.append(
                f"creative_observations[{index}] is missing: {', '.join(missing)}"
            )
        asset_id = str(observation.get("asset_id", "")).strip()
        if asset_id:
            observed_ids.append(asset_id)

    if len(observed_ids) != len(set(observed_ids)):
        errors.append("creative_observations must contain each asset_id once")
    if set(observed_ids) != expected_asset_ids:
        missing_ids = sorted(expected_asset_ids - set(observed_ids))
        unexpected_ids = sorted(set(observed_ids) - expected_asset_ids)
        if missing_ids:
            errors.append(f"missing observations for asset IDs: {', '.join(missing_ids)}")
        if unexpected_ids:
            errors.append(f"unexpected observation asset IDs: {', '.join(unexpected_ids)}")
    return errors


def _strategy_field_errors(strategy: dict[str, Any]) -> list[str]:
    errors: list[str] = []

    for field in _STRATEGY_LIST_FIELDS:
        value = strategy.get(field)
        if not isinstance(value, list) or not value or any(
            not str(item).strip() for item in value
        ):
            errors.append(f"{field} must be a non-empty list of text")
    for field in _STRATEGY_DICT_FIELDS:
        value = strategy.get(field)
        if not isinstance(value, dict) or not value:
            errors.append(f"{field} must be a non-empty object")
    if not isinstance(strategy.get("duplicate_groups"), list):
        errors.append("duplicate_groups must be a list")
    for field in ("raw_asset_count", "unique_image_count"):
        if int(number(strategy.get(field))) <= 0:
            errors.append(f"{field} must be a positive integer")
    return errors


def _strategy_validation_errors(
    strategy: dict[str, Any], expected_asset_ids: set[str]
) -> list[str]:
    errors = []
    if strategy.get("status") != "complete":
        errors.append("status must be complete")
    if not expected_asset_ids:
        errors.append("no downloaded evidence images are available for inspection")
    if int(number(strategy.get("image_inspected_count"))) != len(expected_asset_ids):
        errors.append(
            "image_inspected_count must equal the downloaded evidence image count"
        )
    errors.extend(
        _observation_validation_errors(
            strategy.get("creative_observations"), expected_asset_ids
        )
    )
    errors.extend(_strategy_field_errors(strategy))
    return errors


def _append_markdown_section(lines: list[str], title: str, values: Any, fallback: str = "- Not provided.") -> None:
    lines.extend(["", f"## {title}"])
    if isinstance(values, dict):
        if not values:
            lines.append(fallback)
            return
        for key, value in values.items():
            lines.append(f"- **{str(key).title()}:** {value}")
        return
    if isinstance(values, list):
        if not values:
            lines.append(fallback)
            return
        for value in values:
            lines.append(f"- {value}")
        return
    if values:
        lines.append(str(values))
        return
    lines.append(fallback)


def _strategy_visual_language_lines(strategy: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    for value in strategy.get("visual_language") or []:
        if str(value).strip():
            lines.append(str(value).strip())
    return lines


def _strategy_list(strategy: dict[str, Any], key: str) -> list[str]:
    values = strategy.get(key) or []
    if not isinstance(values, list):
        return []
    out: list[str] = []
    for value in values:
        text = str(value or "").replace("\n", " ").strip()
        if text:
            out.append(text)
    return out


def _strategy_dict(strategy: dict[str, Any], key: str) -> dict[str, Any]:
    values = strategy.get(key) or {}
    return values if isinstance(values, dict) else {}


def _design_token_value(token: Any) -> str:
    if isinstance(token, dict):
        value = token.get("value") or token.get("hex") or token.get("token")
        return str(value or "").strip()
    return str(token or "").strip()


def _design_token_note(token: Any) -> str:
    if not isinstance(token, dict):
        return ""
    note = token.get("note") or token.get("role") or token.get("confidence")
    return str(note or "").strip()


def _infer_design_name(customer_id: str) -> str:
    safe_id = str(customer_id or "advertiser").replace(" ", "-")
    return f"{safe_id} Static Banner Design System"


def _write_static_banner_strategy_markdown(
    path: Path,
    customer_id: str,
    period_start: str,
    period_end: str,
    grouped_assets: dict[str, list[dict[str, Any]]],
    secondary_assets: list[dict[str, Any]],
    strategy: dict[str, Any],
    design_path: Path,
    currency: str,
    diagnostic: bool = False,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    date_str = today().isoformat()
    refresh_after = today() + dt.timedelta(days=STATIC_BANNER_REFRESH_DAYS)
    unique_count = int(number(strategy.get("unique_image_count")) or sum(len(grouped_assets.get(r, [])) for r in ("horizontal", "vertical", "square")))
    lines: list[str] = [
        "---",
        f"date: {date_str}",
        "intent: static_banner_design",
        f"customer_id: {customer_id}",
        f"period: {period_start}–{period_end}",
        f"refresh_after: {refresh_after.isoformat()}",
        "---",
        "",
        "← [Wiki Index](../Index.md)",
        "",
        f"# {'Static Banner Diagnostic' if diagnostic else 'Static Banner Strategy'}: {date_str}",
        "",
        "## Summary",
        (
            "This is a data-only diagnostic, not a final strategy artifact. It is missing strategist visual analysis."
            if diagnostic
            else "This document captures the winning static-banner evidence for the current account. It keeps account-specific observations, duplicate-placement evidence, and strategist rationale separate from the reusable design spec."
        ),
        "",
        f"Unique visual families in scope: {unique_count}. Repeated placements are kept as evidence only.",
        "",
        (
            "This diagnostic contains selection evidence only; it is not a design specification."
            if diagnostic
            else f"Use [DESIGN.md]({design_path.name}) as the generation-oriented design spec. This strategy file is the audit trail and evidence base."
        ),
        "",
        "## Image Specs",
        "| Format | Ratio | Recommended size | Minimum size | Max images | File rules |",
        "|---|---:|---:|---:|---:|---|",
    ]
    for ratio, spec in STATIC_BANNER_SPECS.items():
        lines.append(
            f"| {ratio.title()} | {spec['ratio']} | {spec['recommended_size']} | "
            f"{spec['minimum_size']} | {spec['max_images']} | .jpg or .png, max 5MB |"
        )

    lines += [
        "",
        "## Winner References",
        "| Asset | Campaign | Ad group | Field | Size | Label | Impr. | Clicks | CTR | Installs | Conv. | CTI | CPC | Source |",
        "|---|---|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for ratio in ("horizontal", "vertical", "square"):
        for asset in grouped_assets.get(ratio, [])[:STATIC_BANNER_SPECS[ratio]["max_images"]]:
            lines.append(_format_asset_metric_row(asset, currency))
    if not any(grouped_assets.get(ratio) for ratio in ("horizontal", "vertical", "square")):
        lines.append("| No BEST static image assets found |  |  |  |  |  |  |  |  |  |  |  |  |  |")

    if secondary_assets:
        lines += [
            "",
            "## Secondary GOOD References",
            "No BEST static image assets were available for every slot, so these GOOD assets are reference-only.",
            "",
            "| Asset | Campaign | Ad group | Field | Size | Label | Impr. | Clicks | CTR | Installs | Conv. | CTI | CPC | Source |",
            "|---|---|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|---|",
        ]
        for asset in secondary_assets[:20]:
            lines.append(_format_asset_metric_row(asset, currency))

    repeated_assets = [
        asset
        for ratio in ("horizontal", "vertical", "square", "unknown")
        for asset in grouped_assets.get(ratio, [])
        if number(asset.get("duplicate_placement_count")) > 1
    ]
    if repeated_assets:
        lines += [
            "",
            "## Repeated Placement Evidence",
            "| Asset | Campaign | Ad group | Impr. | Clicks | Installs | Conv. | CPC |",
            "|---|---|---|---:|---:|---:|---:|---:|",
        ]
        for asset in repeated_assets:
            for placement in asset.get("duplicate_placements", []):
                lines.append(_format_repeated_placement_row(asset, placement, currency))

    observations = strategy.get("creative_observations")
    if observations:
        lines += [
            "",
            "## Per-Creative Visual Observations",
            "| Asset | What it looks like | Layout | Message / CTA | Why it matters |",
            "|---|---|---|---|---|",
        ]
        for obs in observations:
            if not isinstance(obs, dict):
                continue
            asset = obs.get("asset") or obs.get("asset_id") or obs.get("asset_name") or "unknown"
            looks = obs.get("visual_description") or obs.get("what_it_looks_like") or ""
            layout = obs.get("composition") or ""
            message = obs.get("message_cta") or ""
            rationale = obs.get("evidence_note") or ""
            safe = [str(v).replace("|", "\\|").replace("\n", " ") for v in (asset, looks, layout, message, rationale)]
            lines.append(f"| {safe[0]} | {safe[1]} | {safe[2]} | {safe[3]} | {safe[4]} |")

    _append_markdown_section(lines, "Winning Patterns", strategy.get("winning_patterns"), "- Not provided by strategist.")
    _append_markdown_section(lines, "Visual Language", strategy.get("visual_language"), "- Not provided by strategist.")
    _append_markdown_section(lines, "Composition Rules", strategy.get("composition_rules"), "- Not provided by strategist.")
    _append_markdown_section(lines, "Imagery Rules", strategy.get("imagery_rules"), "- Not provided by strategist.")
    _append_markdown_section(lines, "Ratio-Specific Layout Rules", strategy.get("ratio_rules"), "- Not provided by strategist.")
    _append_markdown_section(lines, "Message Hierarchy", strategy.get("message_hierarchy"), "- Not provided by strategist.")
    _append_markdown_section(lines, "Copy Density Rules", strategy.get("copy_density_rules"), "- Not provided by strategist.")
    _append_markdown_section(lines, "Safe-Area Guidance", strategy.get("safe_area_guidance"), "- Not provided by strategist.")
    _append_markdown_section(lines, "CTA Rules", strategy.get("cta_rules"), "- Not provided by strategist.")
    _append_markdown_section(lines, "Brand And Product Rules", strategy.get("brand_and_product_rules"), "- Not provided by strategist.")
    _append_markdown_section(lines, "Visual Style", strategy.get("visual_style"), "- Not provided by strategist.")
    _append_markdown_section(lines, "Avoid", strategy.get("avoid"), "- Not provided by strategist.")

    _append_markdown_section(
        lines,
        "Future Generation Notes",
        strategy.get("future_generation_contract_notes"),
        "- Not provided by strategist.",
    )

    if diagnostic or strategy.get("status") == "data_only_pending_visual_review":
        lines += [
            "",
            "## Strategist Status",
            "Visual strategist JSON was not supplied, so this file is diagnostic only. Refetch creative_period if image URLs are missing, then follow the `bob-static-images` design guide with the strategist packet.",
        ]

    path.write_text("\n".join(lines) + "\n")


def _write_static_banner_design_md(
    path: Path,
    strategy: dict[str, Any],
    strategy_path: Path,
    customer_id: str,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    visual_language = _strategy_visual_language_lines(strategy)
    ratio_rules = _strategy_dict(strategy, "ratio_rules")
    brand_colors = _strategy_dict(strategy, "brand_colors")
    typography_signals = _strategy_dict(strategy, "typography_signals")
    brand_signals = _strategy_list(strategy, "brand_signals")
    component_patterns = _strategy_list(strategy, "component_patterns")
    token_confidence_notes = _strategy_list(strategy, "token_confidence_notes")
    design_name = str(strategy.get("design_system_name") or _infer_design_name(customer_id))

    frontmatter: list[str] = [
        "---",
        f"name: {design_name}",
    ]
    if brand_colors:
        frontmatter.append("colors:")
        for key, token in brand_colors.items():
            value = _design_token_value(token)
            if value:
                frontmatter.append(f"  {key}: \"{value}\"")
    if typography_signals:
        frontmatter.append("typography:")
        for key, token in typography_signals.items():
            if isinstance(token, dict):
                frontmatter.append(f"  {key}:")
                for subkey in ("fontFamily", "fontWeight", "fontStyle", "fontSize"):
                    subvalue = token.get(subkey)
                    if subvalue:
                        frontmatter.append(f"    {subkey}: {subvalue}")
            else:
                frontmatter.append(f"  {key}: \"{str(token)}\"")
    frontmatter += ["---", ""]

    lines: list[str] = [
        *frontmatter,
        "# Design System",
        "",
        "## Overview",
        "An advertiser-specific static-banner design spec distilled from reviewed winning creatives. Use this file as the primary generation context; keep the strategy document for evidence and placement history.",
        "",
        f"Source strategy: [{strategy_path.name}]({strategy_path.name})",
        "",
        "## Brand Signals",
    ]
    if brand_signals:
        for item in brand_signals:
            lines.append(f"- {item}")

    lines += [
        "",
        "## Visual Language",
    ]
    if visual_language:
        for item in visual_language:
            lines.append(f"- {item}")

    lines += [
        "",
        "## Colors",
    ]
    if brand_colors:
        for key, token in brand_colors.items():
            value = _design_token_value(token)
            note = _design_token_note(token)
            label = str(key).replace("_", " ").title()
            line = f"- **{label}**"
            if value:
                line += f" ({value})"
            if note:
                line += f": {note}"
            lines.append(line)

    lines += [
        "",
        "## Token Confidence",
    ]
    if token_confidence_notes:
        for item in token_confidence_notes:
            lines.append(f"- {item}")

    lines += [
        "",
        "## Typography",
    ]
    if typography_signals:
        for key, token in typography_signals.items():
            label = str(key).replace("_", " ").title()
            if isinstance(token, dict):
                details = []
                for subkey in ("fontFamily", "fontWeight", "fontStyle", "fontSize", "note"):
                    subvalue = token.get(subkey)
                    if subvalue:
                        details.append(f"{subkey}: {subvalue}")
                lines.append(f"- **{label}:** " + ", ".join(details))
            else:
                lines.append(f"- **{label}:** {token}")

    _append_markdown_section(lines, "Composition", strategy["composition_rules"])
    lines += ["", "## Components"]
    if component_patterns:
        for item in component_patterns:
            lines.append(f"- {item}")

    _append_markdown_section(lines, "Imagery", strategy["imagery_rules"])
    lines += ["", "## Ratio Rules"]
    if ratio_rules:
        for key in ("horizontal", "square", "vertical"):
            value = ratio_rules.get(key)
            if value:
                lines.append(f"- **{key.title()}:** {value}")

    _append_markdown_section(lines, "Message Hierarchy", strategy["message_hierarchy"])
    _append_markdown_section(lines, "Copy Density", strategy["copy_density_rules"])
    _append_markdown_section(lines, "Safe Areas", strategy["safe_area_guidance"])

    _append_markdown_section(lines, "CTA Rules", strategy["cta_rules"])
    _append_markdown_section(
        lines, "Brand And Product Rules", strategy["brand_and_product_rules"]
    )
    _append_markdown_section(lines, "Visual Style", strategy["visual_style"])
    _append_markdown_section(lines, "Avoid", strategy["avoid"])
    _append_markdown_section(
        lines,
        "Account-Specific Generation Notes",
        strategy["future_generation_contract_notes"],
    )

    path.write_text("\n".join(lines) + "\n")


def suggest_static_banners(args: argparse.Namespace) -> None:
    """Prepare static banner image evidence or finalize the visual design guide."""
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
    currency = _currency_symbol(profile.get("currency", ""))
    wiki_base = account_wiki_dir(customer_id) if customer_id != "unknown" else STATE_ROOT / "wiki"
    design_dir = wiki_base / "design"
    strategy_guide_path = design_dir / "DESIGN_STRATEGY.md"
    design_md_path = design_dir / "DESIGN.md"
    strategy_input_path = design_dir / "banner-design-strategist-input.json"
    strategy_output_path = design_dir / "banner-design-strategy.json"
    strategy_json = getattr(args, "strategy_json", None)
    data_only_diagnostic = bool(getattr(args, "data_only_diagnostic", False))

    if not getattr(args, "force", False) and not strategy_json and not data_only_diagnostic:
        fresh_date = _fresh_static_banner_guide_date(strategy_guide_path, STATIC_BANNER_REFRESH_DAYS)
        if fresh_date:
            print(f"banner design guide is fresh from {fresh_date}: {strategy_guide_path}")
            print("use --force to regenerate before the 90-day refresh window")
            return

    min_imp = float(getattr(args, "min_impressions", None) or profile.get("creative_min_impressions", DEFAULT_CREATIVE_MIN_IMPRESSIONS))
    creative_path = Path(args.input).expanduser() if getattr(args, "input", None) else newest_processed("creative", customer_id)
    rows = read_csv(creative_path)
    period_start, period_end = _creative_file_period(creative_path)
    eligible = [
        r for r in rows
        if _is_static_image_asset(r) and number(r.get("impressions")) >= min_imp
    ]
    best_assets_raw = [
        _static_banner_asset(r, _static_banner_ratio_bucket(r), "primary")
        for r in eligible
        if str(r.get("performance_label", "")).upper() == "BEST"
    ]
    good_assets_raw = [
        _static_banner_asset(r, _static_banner_ratio_bucket(r), "secondary")
        for r in eligible
        if str(r.get("performance_label", "")).upper() == "GOOD"
    ]
    if not best_assets_raw and not good_assets_raw:
        die(f"no BEST or GOOD static image assets found above {min_imp:.0f} impressions in {creative_path}")

    best_assets, best_duplicate_groups = _dedupe_static_banner_assets(best_assets_raw)
    good_assets, good_duplicate_groups = _dedupe_static_banner_assets(good_assets_raw)
    primary_assets = sorted(
        best_assets or good_assets,
        key=lambda asset: (
            number(asset.get("in_app_conversions")), number(asset.get("installs")),
            number(asset.get("impressions")),
        ), reverse=True,
    )[:20]
    secondary_assets = [] if best_assets else good_assets
    duplicate_groups = best_duplicate_groups if best_assets else good_duplicate_groups
    grouped = _group_static_banner_assets(primary_assets)
    design_dir.mkdir(parents=True, exist_ok=True)

    run_dir = design_dir / "static-banner-assets" / today().isoformat()
    grouped_with_downloads, manifest_assets = _download_static_banner_assets(grouped, run_dir)
    manifest_payload = {
        "customer_id": customer_id,
        "source_file": str(creative_path),
        "period": {"start": period_start, "end": period_end},
        "min_impressions": min_imp,
        "raw_asset_count": len(best_assets_raw) if best_assets_raw else len(good_assets_raw),
        "unique_image_count": len(primary_assets),
        "image_specs": STATIC_BANNER_SPECS,
        "assets": manifest_assets,
        "duplicate_groups": duplicate_groups,
    }
    manifest_path = _write_static_banner_manifest(run_dir, manifest_payload)

    strategy_payload = {
        "customer_id": customer_id,
        "source_file": str(creative_path),
        "period": {"start": period_start, "end": period_end},
        "min_impressions": min_imp,
        "raw_asset_count": len(best_assets_raw) if best_assets_raw else len(good_assets_raw),
        "unique_image_count": len(primary_assets),
        "image_specs": STATIC_BANNER_SPECS,
        "asset_manifest": str(manifest_path),
        "assets_by_ratio": grouped_with_downloads,
        "duplicate_groups": duplicate_groups,
        "secondary_good_assets": secondary_assets,
        "required_output_schema": {
            "status": "str",
            "image_inspected_count": "int",
            "raw_asset_count": "int",
            "unique_image_count": "int",
            "creative_observations": {
                "type": "list[dict]",
                "required_fields": list(_OBSERVATION_FIELDS),
            },
            "duplicate_groups": "list[dict]",
            "winning_patterns": "list[str]",
            "visual_language": "list[str]",
            "brand_colors": "dict[str, dict | str]",
            "typography_signals": "dict[str, dict | str]",
            "component_patterns": "list[str]",
            "brand_signals": "list[str]",
            "token_confidence_notes": "list[str]",
            "composition_rules": "list[str]",
            "imagery_rules": "list[str]",
            "ratio_rules": "dict[str, str]",
            "message_hierarchy": "list[str]",
            "copy_density_rules": "list[str]",
            "safe_area_guidance": "list[str]",
            "cta_rules": "list[str]",
            "brand_and_product_rules": "list[str]",
            "visual_style": "list[str]",
            "avoid": "list[str]",
            "future_generation_contract_notes": "list[str]",
        },
    }
    strategy_input_path.write_text(json.dumps(strategy_payload, indent=2, ensure_ascii=False) + "\n")

    strategy: dict[str, Any]
    if strategy_json:
        strategy_path = Path(strategy_json).expanduser()
        strategy = json.loads(strategy_path.read_text())
        expected_asset_ids = {
            str(asset.get("asset_id", "")).strip()
            for asset in manifest_assets
            if asset.get("download_status") == "downloaded" and asset.get("asset_id")
        }
        errors = _strategy_validation_errors(strategy, expected_asset_ids)
        if errors:
            die(
                f"strategy JSON is incomplete: {strategy_path}: "
                + "; ".join(errors)
            )
        if strategy_path != strategy_output_path:
            strategy_output_path.write_text(json.dumps(strategy, indent=2, ensure_ascii=False) + "\n")
    elif data_only_diagnostic:
        strategy = {
            "status": "data_only_pending_visual_review",
            "raw_asset_count": manifest_payload["raw_asset_count"],
            "unique_image_count": manifest_payload["unique_image_count"],
        }
    else:
        downloaded = sum(1 for asset in manifest_assets if asset.get("download_status") == "downloaded")
        with_url = sum(1 for asset in manifest_assets if asset.get("source_url"))
        print(f"static banner strategist packet written: {strategy_input_path}")
        print(f"asset manifest written:                  {manifest_path}")
        print(f"unique images downloaded: {downloaded}/{len(manifest_assets)}")
        print(f"unique visuals: {len(primary_assets)} | raw placements: {len(best_assets_raw) if best_assets_raw else len(good_assets_raw)}")
        if with_url == 0:
            print(
                "\nNo image URLs are present in the selected creative data, so I did not write the final strategy or design docs. "
                "Refetch creative_period with the updated query, aggregate it, "
                "then rerun this command."
            )
        else:
            print(
                "\nFollow the bob-static-images design guide with the strategist packet, save its JSON as "
                f"{design_dir / 'banner-design-strategy.json'}, then finalize with:\n"
                f"  ./bob suggest-static-banners --customer {customer_id} --force "
                f"--strategy-json {design_dir / 'banner-design-strategy.json'}"
            )
        return

    _write_static_banner_strategy_markdown(
        strategy_guide_path,
        customer_id,
        period_start,
        period_end,
        grouped_with_downloads,
        secondary_assets,
        strategy,
        design_md_path,
        currency,
        diagnostic=data_only_diagnostic,
    )
    if data_only_diagnostic:
        print(f"banner diagnostic written:   {strategy_guide_path}")
        print(f"strategist input written:    {strategy_input_path}")
        return
    _write_static_banner_design_md(
        design_md_path,
        strategy,
        strategy_guide_path,
        customer_id,
    )
    evidence_label = "BEST" if best_assets else "GOOD"
    entry = (
        "- [DESIGN.md](design/DESIGN.md) · "
        "[DESIGN_STRATEGY.md](design/DESIGN_STRATEGY.md) — "
        f"account design guidance from {today().isoformat()}; "
        f"built from {len(primary_assets)} unique {evidence_label} visual families"
        + ("; GOOD fallback used" if not best_assets else "")
    )
    _write_static_banner_index_entry(wiki_base / "Index.md", entry, section="Design")

    print(f"banner strategy written:     {strategy_guide_path}")
    print(f"design spec written:         {design_md_path}")
    print(f"strategist input written:    {strategy_input_path}")

__all__ = [name for name in globals() if not name.startswith("__")]
