"""Translation files: complete, consistent, and loaded by Home Assistant."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.translation import async_get_translations
import pytest
import yaml

from custom_components.mipermit.const import DOMAIN

COMPONENT = Path(__file__).parent.parent / "custom_components" / DOMAIN
TRANSLATIONS = sorted((COMPONENT / "translations").glob("*.json"))


def keys(tree: dict[str, Any], prefix: str = "") -> set[str]:
    """Return the dotted path of every string in a translation file."""
    found: set[str] = set()
    for key, value in tree.items():
        path = f"{prefix}{key}"
        if isinstance(value, dict):
            found |= keys(value, f"{path}.")
        else:
            assert isinstance(value, str) and value.strip(), path
            found.add(path)
    return found


def load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


EN = load(COMPONENT / "translations" / "en.json")


@pytest.mark.parametrize("path", TRANSLATIONS, ids=lambda p: p.stem)
def test_same_keys_as_english(path: Path) -> None:
    assert keys(load(path)) == keys(EN)


def test_english_covers_every_action_and_field() -> None:
    services = yaml.safe_load((COMPONENT / "services.yaml").read_text())
    expected = set()
    for service, schema in services.items():
        expected |= {f"services.{service}.name", f"services.{service}.description"}
        for field in schema.get("fields", {}):
            expected |= {
                f"services.{service}.fields.{field}.name",
                f"services.{service}.fields.{field}.description",
            }
    assert {k for k in keys(EN) if k.startswith("services.")} == expected


@pytest.mark.parametrize(
    ("language", "name"),
    [("en", "Activate Visitor Permit"), ("cy", "Actifadu trwydded ymwelydd")],
)
async def test_home_assistant_loads_action_names(
    hass: HomeAssistant, language: str, name: str
) -> None:
    strings = await async_get_translations(hass, language, "services", [DOMAIN])
    assert strings[f"component.{DOMAIN}.services.activate_permit.name"] == name
