"""Deterministic care rules. No AI is involved anywhere in this module.

Each garment is turned into hard limits (max temperature, max spin, care class,
colour group) plus the list of rules that produced them, so the app can always
explain *why* a setting was chosen.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .knowledge import Knowledge

NO_STAIN = {"", "none", "no", "no stain", "clean", "n/a", "na", "-"}
LIGHT_MODIFIERS = ("light", "pastel", "baby", "pale", "sky", "powder")
UNKNOWN_STAIN_MAX_C = 30


def _norm(text: str | None) -> str:
    return re.sub(r"[_\s]+", " ", (text or "").lower()).strip()


def _has(text: str, keyword: str) -> bool:
    # word-start match so "red" does not hit "shredded" but "jean" hits "jeans"
    return re.search(rf"(?<![a-z]){re.escape(keyword)}", text) is not None


@dataclass
class Rule:
    rule_id: str
    title: str
    detail: str
    source: str
    kind: str  # "safety" | "manual" | "advice"

    def as_dict(self) -> dict:
        return self.__dict__.copy()


@dataclass
class GarmentLimits:
    fabric_family: str
    fabric_known: bool
    care_class: str
    colour_group: str
    colour_known: bool
    wash_group: str
    stain_family: str | None
    stain_known: bool
    max_temp_c: int
    max_rpm: int
    soil_bump: str | None = None
    rules: list[Rule] = field(default_factory=list)
    pretreat: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        d = self.__dict__.copy()
        d["rules"] = [r.as_dict() for r in self.rules]
        return d


# --------------------------------------------------------------- classifiers
def classify_fabric(kb: Knowledge, text: str | None) -> tuple[str, bool]:
    """Most delicate fabric family mentioned wins ('merino wool blend' -> wool)."""
    t = _norm(text)
    families = kb.policy["fabric_families"]
    for family in kb.policy["fabric_priority"]:
        if any(_has(t, kw) for kw in families[family]["keywords"]):
            return family, True
    return "unknown", False


def classify_colour(kb: Knowledge, text: str | None) -> tuple[str, bool]:
    """Returns (colour_group, known). White + any colour (prints, stripes) counts as dark."""
    t = _norm(text)
    groups = kb.policy["colour_groups"]
    hits = {g: any(_has(t, kw) for kw in spec["keywords"]) for g, spec in groups.items()}
    coloured = hits["bright"] or hits["dark"]
    if hits["white"] and coloured:
        return "dark", True                       # white with navy stripes etc.
    if hits["white"]:
        return "white", True
    if hits["light"] or (coloured and any(_has(t, m) for m in LIGHT_MODIFIERS)):
        return "light", True
    if hits["bright"] and not hits["dark"]:
        return "bright", True
    if coloured:
        return "dark", True
    if any(w in t for w in ("print", "multi", "check", "stripe", "pattern")):
        return "dark", True
    return "dark", False                           # unknown colour: wash with darks


def classify_stain(kb: Knowledge, text: str | None) -> tuple[str | None, bool]:
    t = _norm(text)
    if t in NO_STAIN:
        return None, True
    for family, spec in kb.policy["stain_families"].items():
        if any(_has(t, kw) for kw in spec["keywords"]):
            return family, True
    return "unknown", False


# ------------------------------------------------------------------- limits
def garment_limits(kb: Knowledge, garment: dict) -> GarmentLimits:
    pol = kb.policy
    family, fabric_known = classify_fabric(kb, garment.get("fabric"))
    colour, colour_known = classify_colour(kb, garment.get("colour"))
    stain, stain_known = classify_stain(kb, garment.get("stain"))
    fam = pol["fabric_families"][family]
    wash_group = pol["colour_groups"][colour]["wash_group"]
    rules: list[Rule] = []
    max_temp, max_rpm = fam["max_temp_c"], fam["max_rpm"]

    if family in ("wool", "silk", "viscose"):
        rules.append(Rule(f"{family.upper()}_LOCK", f"{family.title()} protection",
                          f"Capped at {max_temp}°C / {max_rpm} rpm. {fam['why']}",
                          "ThreadSafe care policy (stricter than Bosch programme limits)", "safety"))
    elif family == "unknown":
        rules.append(Rule("UNKNOWN_FABRIC", "Fabric not recognised",
                          f"Using gentle limits ({max_temp}°C / {max_rpm} rpm) until you confirm the fabric.",
                          "ThreadSafe care policy", "safety"))
    elif max_rpm < 1400:
        rules.append(Rule(f"{family.upper()}_SPIN", f"{family.title()} spin limit",
                          f"Spin capped at {max_rpm} rpm. {fam['why']}", "ThreadSafe care policy", "safety"))

    if family == "cotton" and colour != "white" and max_temp > pol["coloured_cotton_max_temp_c"]:
        max_temp = pol["coloured_cotton_max_temp_c"]
        rules.append(Rule("COLOUR_FADE_GUARD", "Colour protection",
                          f"Coloured cotton capped at {max_temp}°C. {pol['coloured_cotton_why']}",
                          "ThreadSafe care policy", "safety"))

    if not colour_known:
        rules.append(Rule("UNKNOWN_COLOUR", "Colour not recognised",
                          "Treated as a dark item so it never goes in with whites.", "ThreadSafe care policy", "safety"))

    pretreat: list[str] = []
    soil_bump = None
    if stain == "unknown":
        max_temp = min(max_temp, UNKNOWN_STAIN_MAX_C)
        pretreat = ["Stain type not recognised: rinse with cold water and dab with soapy water, do not rub (WAW28620AU manual p.28)."]
        rules.append(Rule("UNKNOWN_STAIN_LOCK", "Unknown stain - cold wash",
                          f"'{garment.get('stain')}' is not a stain type ThreadSafe knows, so the wash is capped at {UNKNOWN_STAIN_MAX_C}°C to avoid setting it.",
                          "ThreadSafe care policy", "safety"))
    elif stain:
        spec = pol["stain_families"][stain]
        max_temp = min(max_temp, spec["max_temp_c"])
        pretreat = list(spec["pretreat"])
        soil_bump = spec.get("soil_bump")
        rules.append(Rule(f"{stain.upper()}_STAIN_LOCK", f"{stain.title()} stain",
                          f"Capped at {spec['max_temp_c']}°C. {spec['why']}",
                          "Textile-care practice; pre-treatment per WAW28620AU manual p.28", "safety"))

    label_temp = garment.get("label_max_temp_c")
    if isinstance(label_temp, (int, float)) and label_temp > 0 and label_temp < max_temp:
        max_temp = int(label_temp)
        rules.append(Rule("CARE_LABEL_TEMP", "Care label limit",
                          f"The garment's care label allows max {max_temp}°C.", "Garment care label (ISO 3758)", "safety"))
    if garment.get("label_hand_wash"):
        max_temp, max_rpm = min(max_temp, 30), min(max_rpm, 600)
        fam = {**fam, "care_class": "wool" if family == "wool" else "delicate"}
        rules.append(Rule("HAND_WASH_LABEL", "Hand-wash label",
                          "Label shows hand wash: gentlest machine programme, 30°C, 600 rpm.",
                          "Garment care label (ISO 3758); WAW28620AU manual p.28 maps hand-wash to the Wool programme", "safety"))

    return GarmentLimits(family, fabric_known, fam["care_class"], colour, colour_known, wash_group,
                         stain, stain_known, int(max_temp), int(max_rpm), soil_bump, rules, pretreat)


def care_after_wash(kb: Knowledge, garment: dict, limits: GarmentLimits) -> dict:
    """Drying / ironing advice: from the garment's own care label when known, else marked 'check label'."""
    sym = kb.policy["care_label_symbols_iso3758"]
    out = {}
    for key in ("tumble_dry", "iron", "bleach", "dry_clean"):
        val = garment.get(f"label_{key}")
        if val and val in sym[key]:
            out[key] = {"text": sym[key][val], "source": "care label"}
    if "tumble_dry" not in out:
        out["drying_tip"] = {"text": kb.policy["drying_defaults"].get(limits.fabric_family, kb.policy["drying_defaults"]["unknown"]),
                             "source": "general care practice - check the care label"}
    return out
