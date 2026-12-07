"""Every translation key used in the code exists in every language we ship, with the same placeholders."""

import json
import re
import string
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent / "custom_components/nuki_ng"
FILES = ["strings.json", "translations/en.json", "translations/de.json"]


def _load(name):
    return json.loads((ROOT / name).read_text(encoding="utf-8"))


def _placeholders(text):
    return {field for _, field, _, _ in string.Formatter().parse(text) if field}


def _used_exception_keys():
    keys = set()
    for path in ROOT.glob("*.py"):
        source = path.read_text(encoding="utf-8")
        keys |= set(re.findall(r'translation_key="([a-z_]+)"', source))
        keys |= set(re.findall(r'\bkey="([a-z_]+)"', source))
        keys |= set(re.findall(r'key: str = "([a-z_]+)"', source))
    return keys


def test_strings_json_and_english_are_the_same():
    assert _load("strings.json") == _load("translations/en.json")


@pytest.mark.parametrize("name", FILES)
def test_every_exception_is_translated(name):
    used = _used_exception_keys() - set(_load("strings.json")["issues"])
    assert used, "no translation keys found"
    assert used <= set(_load(name)["exceptions"])


def test_german_has_the_same_keys_and_placeholders():
    english, german = _load("strings.json"), _load("translations/de.json")

    def walk(en, de, path):
        assert set(de) == set(en), path
        for key, value in en.items():
            if isinstance(value, dict):
                walk(value, de[key], f"{path}.{key}")
            elif isinstance(value, str):
                assert _placeholders(de[key]) == _placeholders(value), f"{path}.{key}"

    for section in ("exceptions", "issues"):
        walk(english[section], german[section], section)
