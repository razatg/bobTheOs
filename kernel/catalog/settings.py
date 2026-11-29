"""Settings a plugin declares for each of its resources (package.yaml `resource_settings`).

They are values the plugin's code applies the same way every run, for one account or dataset: which attribution
window to judge results on, a target cost, the usual size of a change. Guidance people write for Bob belongs in
the resource's About.md instead. The Admin sets them on the client's PLUGINS tab; Bob stores them in the
resource's `settings` and hands each run its resource's values, defaults filled in (BOB_SETTINGS, JSON).

    resource_settings:
      attribution_window: {label: Window to judge results on, choices: [1d_click, 7d_click], default: 7d_click}
      target_cost: {label: Target cost per result, type: number}
      note_for_reports: {label: Line printed on every report, type: text, default: ""}
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass

SETTING_NAME = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
KINDS = ("choice", "number", "text")
LONGEST_TEXT = 500


class SettingsError(ValueError):
    """Values that don't fit what the plugin declares; `problems` are plain-language reasons."""

    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


@dataclass(frozen=True)
class SettingSpec:
    name: str
    label: str
    kind: str                           # choice | number | text
    choices: tuple[str, ...] = ()
    default: object = None              # None: no value until the Admin sets one

    def to_dict(self) -> dict[str, object]:
        data: dict[str, object] = {"label": self.label}
        if self.kind == "choice":
            data["choices"] = list(self.choices)
        else:
            data["type"] = self.kind
        if self.default is not None:
            data["default"] = self.default
        return data


def parse_settings(value: object, problems: list[str]) -> tuple[SettingSpec, ...]:
    if value in (None, ""):
        return ()
    if not isinstance(value, Mapping):
        problems.append("resource_settings must map each setting name to {label, choices or type, default}")
        return ()
    specs = []
    for name, raw in value.items():
        spec = _spec(name, raw, problems)
        if spec:
            specs.append(spec)
    return tuple(specs)


def _spec(name: object, raw: object, problems: list[str]) -> SettingSpec | None:
    if not isinstance(name, str) or not SETTING_NAME.match(name):
        problems.append(f"setting name '{name}' must be lowercase letters, digits and _, starting with a letter")
        return None
    if not isinstance(raw, Mapping) or not str(raw.get("label") or "").strip():
        problems.append(f"setting '{name}' needs a label: what the Admin is choosing")
        return None
    kind, choices = _kind(raw)
    if not kind:
        problems.append(f"setting '{name}' needs choices: [...] or type: number or text")
        return None
    spec = SettingSpec(name, " ".join(str(raw["label"]).split()), kind, choices, None)
    default = raw.get("default")
    if default is not None:
        try:
            default = _value(spec, default)
        except ValueError as exc:
            problems.append(f"setting '{name}' default: {exc}")
            return None
    return SettingSpec(spec.name, spec.label, spec.kind, spec.choices, default)


def _kind(raw: Mapping) -> tuple[str, tuple[str, ...]]:
    """(choice | number | text, its choices), or ("", ()) when the declaration says neither."""
    choices = raw.get("choices")
    if choices is not None:
        return ("choice", tuple(str(c) for c in choices)) if isinstance(choices, list) and choices else ("", ())
    kind = str(raw.get("type") or "text")
    return (kind, ()) if kind in KINDS and kind != "choice" else ("", ())


def _value(spec: SettingSpec, value: object) -> object:
    """One value as the declaration wants it; ValueError says why not."""
    if spec.kind == "choice":
        if str(value) not in spec.choices:
            raise ValueError(f"must be one of {', '.join(spec.choices)}")
        return str(value)
    if spec.kind == "number":
        if isinstance(value, bool):
            raise ValueError("must be a number")
        try:
            return float(value) if "." in str(value) else int(str(value).strip())
        except ValueError:
            raise ValueError("must be a number") from None
    text = " ".join(str(value).split())
    if len(text) > LONGEST_TEXT:
        raise ValueError(f"must be at most {LONGEST_TEXT} characters")
    return text


def check_values(specs: tuple[SettingSpec, ...], values: Mapping[str, object]) -> dict[str, object]:
    """The Admin's values, checked against the declaration. A blank value clears the setting (its default
    applies again). Raises SettingsError listing every problem."""
    declared = {spec.name: spec for spec in specs}
    problems = [f"{name} is not a setting of this plugin" for name in values if name not in declared]
    cleaned: dict[str, object] = {}
    for name, value in values.items():
        if name not in declared:
            continue
        if value is None or str(value).strip() == "":
            cleaned[name] = None
            continue
        try:
            cleaned[name] = _value(declared[name], value)
        except ValueError as exc:
            problems.append(f"{declared[name].label}: {exc}")
    if problems:
        raise SettingsError(problems)
    return cleaned


def merged(stored: Mapping[str, object], cleaned: Mapping[str, object]) -> dict[str, object]:
    """Stored settings with the Admin's changes applied; cleared ones removed. Other keys are kept (a built-in
    package may keep its own fields in the same place)."""
    result = {key: value for key, value in stored.items() if key not in cleaned}
    result.update({key: value for key, value in cleaned.items() if value is not None})
    return result


def effective(specs: tuple[SettingSpec, ...], stored: Mapping[str, object]) -> dict[str, object]:
    """What a run gets: every declared setting, the stored value when it still fits, else the default."""
    values: dict[str, object] = {}
    for spec in specs:
        try:
            values[spec.name] = _value(spec, stored[spec.name]) if stored.get(spec.name) is not None else spec.default
        except ValueError:
            values[spec.name] = spec.default
    return values
