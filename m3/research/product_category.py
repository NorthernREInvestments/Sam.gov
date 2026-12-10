"""Product category classification for Active/Category column."""

from __future__ import annotations

import re
from typing import Any

from m3.research.free_municipal_adapters import _guess_category

CATEGORY_CHOICES = (
    "furniture",
    "janitorial",
    "it_hardware",
    "test_measurement",
    "electrical",
    "automotive",
    "medical",
    "safety",
    "apparel",
    "appliances",
    "fuel",
    "building_materials",
    "plumbing",
    "fleet_equipment",
    "industrial_equipment",
    "chemicals",
    "office_supplies",
    "general_products",
)

_CATEGORY_SET = set(CATEGORY_CHOICES)

_EXTRA_GUESS = [
    (
        "test_measurement",
        r"fieldfox|keysight|tektronix|spectrum\s+analyzer|vector\s+network|"
        r"network\s+analyzer|oscilloscope|signal\s+generator|microwave\s+analyzer|"
        r"\bvna\b|test\s+(?:and\s+)?measurement|electronic\s+test",
    ),
    ("plumbing", r"plumb|pipe|valve|fitting|faucet"),
    ("fleet_equipment", r"\b(?:truck|trailer|excavator|dozer|forklift|bus|van|boat|tractor)\b"),
    ("industrial_equipment", r"pump|generator|compressor|motor|chiller|boiler|filtration"),
    # Word boundaries required — "cement" must not match inside "replacement".
    ("chemicals", r"\bchemicals?\b|\bherbicides?\b|\bsalt\b|\bcement\b|\basphalt\b|\baggregates?\b|\brip\s*rap\b"),
    ("office_supplies", r"office\s+suppl|paper|toner|ink"),
    ("building_materials", r"\blumber\b|\baggregates?\b|\bstone\b|\bconcrete\b|\basphalt\b|\bcement\b|\broofing\b"),
]


def normalize_product_category(raw: Any) -> str | None:
    if raw is None:
        return None
    s = str(raw).strip().lower().replace(" ", "_").replace("-", "_")
    if not s or s in {"unknown", "null", "none", "n/a"}:
        return None
    if s in _CATEGORY_SET:
        return s
    # soft aliases
    aliases = {
        "vehicles": "automotive",
        "vehicle": "automotive",
        "construction_materials": "building_materials",
        "aggregates": "building_materials",
        "equipment": "industrial_equipment",
        "heavy_equipment": "fleet_equipment",
        "tools": "industrial_equipment",
        "test_equipment": "test_measurement",
        "test_and_measurement": "test_measurement",
        "electronic_test": "test_measurement",
    }
    return aliases.get(s)


_FUEL_PART_NOUN = (
    r"(?:nozz(?:le|el)s?|pumps?|lines?|feedlines?|hoses?|filters?|tanks?|caps?|valves?|injectors?|"
    r"gauges?|cells?|controls?|assembl(?:y|ies)|kits?|parts?|dispensers?|meters?|probes?|sensors?)"
)
_FUEL_PART_RE = re.compile(
    rf"(?i)\b{_FUEL_PART_NOUN}\s*,\s*(?:aircraft\s+)?(?:fuel|gasoline|diesel)\b"
    rf"|\b(?:fuel|gasoline|diesel)\s+{_FUEL_PART_NOUN}\b"
)


def guess_product_category(*texts: Any) -> str | None:
    blob = " ".join(str(t or "") for t in texts)
    hit = _guess_category(blob)
    # Any fuel-part phrase means hardware, even if another mention says "fuel".
    if hit == "fuel" and _FUEL_PART_RE.search(blob):
        hit = None
    if hit:
        return normalize_product_category(hit)
    low = blob.lower()
    for name, pat in _EXTRA_GUESS:
        if re.search(pat, low, re.I):
            return name
    return None


