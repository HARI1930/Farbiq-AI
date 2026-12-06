"""Deterministic wash planner: garments -> loads -> Bosch programme, temperature, spin.

All programme limits and consumption figures come from data/bosch_manual_data.json.
Safety limits come from app/rules.py. Nothing here calls an AI model.
"""
from __future__ import annotations

import math

from .knowledge import Knowledge
from .rules import Rule, care_after_wash, garment_limits

SOIL_LEVELS = ("light", "normal", "heavy")
HEAVY_TARGET_C = 60
LOAD_NAMES = {
    ("regular", "light"): "Whites & lights",
    ("regular", "dark"): "Darks & colours",
    ("wool", "light"): "Wool (light colours)",
    ("wool", "dark"): "Wool (dark colours)",
    ("delicate", "light"): "Delicates (light colours)",
    ("delicate", "dark"): "Delicates (dark colours)",
}
CARE_ORDER = {"regular": 0, "delicate": 1, "wool": 2}


def garment_weight(kb: Knowledge, garment: dict) -> float:
    weights = kb.policy["garment_weights_kg"]
    cat = (garment.get("category") or "other").lower()
    return float(weights.get(cat, weights["other"]))


def _published_temps(prog: dict) -> list[int]:
    return sorted(int(t) for t, row in prog.get("consumption", {}).items() if not row.get("flag"))


def _run_temp(prog: dict, cap: int, soil: str) -> int | None:
    """Temperature to run this programme at, or None if it cannot run safely.

    Bosch manual (WAW28620AU p.29): light and normal soiling -> reduced temperature;
    heavy soiling -> the temperature on the care label (here: the safety cap, max 60 C).
    Prefer a temperature with published consumption so savings are real, not estimated.
    """
    limit = min(cap, prog["max_temp_c"])
    if prog.get("fixed_temp"):
        return prog["max_temp_c"] if cap >= prog["max_temp_c"] and soil != "light" else None
    target = limit if soil == "heavy" else 20
    target = min(target, HEAVY_TARGET_C, limit)
    temps = [t for t in _published_temps(prog) if t <= limit]
    if not temps:
        return target
    at_or_below = [t for t in temps if t <= target]
    return max(at_or_below) if at_or_below else min(temps)


def choose_programme(kb: Knowledge, model_id: str, care_class: str, families: set[str],
                     cap: int, soil: str, weight_kg: float, baseline: dict) -> dict:
    model = kb.model(model_id)
    synthetic_only = families <= {"synthetic"}
    candidates = []
    for prog in model["programmes"]:
        if care_class not in prog["care_classes"]:
            continue
        if prog.get("light_soil_only") and soil != "light":
            continue
        if prog["id"] in ("synthetics", "easy_care") and not synthetic_only:
            continue
        temp = _run_temp(prog, cap, soil)
        if temp is None:
            continue
        cons = kb.consumption(model_id, prog["id"], temp)
        if cons:
            score = cons["kwh"] / baseline["kwh"] + cons["litres"] / baseline["litres"]
        else:
            score = 99.0  # never prefer a programme whose consumption is unpublished
        # heavy soiling: the manual says wash at the care-label temperature, so a cooler programme is a shortfall
        shortfall = max(0, min(cap, HEAVY_TARGET_C) - temp) if soil == "heavy" else 0
        candidates.append((prog["max_load_kg"] < weight_kg, shortfall, score, cons["minutes"] if cons else 999, prog, temp, cons))
    if not candidates:
        raise ValueError(f"no {care_class} programme on {model_id} can run at {cap} C or below")
    # prefer: fits in one run, reaches the heavy-soil temperature, lowest energy+water, shortest
    candidates.sort(key=lambda c: c[:4])
    prog, temp, cons = candidates[0][4:]
    rpm = min(prog["max_rpm"], model["max_spin_rpm"])
    return {"programme": prog, "temp_c": temp, "rpm": rpm, "consumption": cons}


def faster_option(kb: Knowledge, model_id: str, care_class: str, families: set[str], cap: int,
                  soil: str, weight_kg: float, chosen: dict) -> dict | None:
    """Shortest safe programme with published consumption, if it is clearly quicker than the plan.

    Bosch durations are the manual's rated-load figures, and eco Cottons cycles are long by design
    (low temperature, long soak). This offers the quicker alternative from the same manual instead
    of inventing shorter times. Never offered for heavy soiling (that needs the hotter wash).
    """
    cons = chosen.get("consumption")
    if soil == "heavy" or not cons:
        return None
    best = None
    for level in dict.fromkeys((soil, "light")):
        for prog in kb.model(model_id)["programmes"]:
            if care_class not in prog["care_classes"] or prog["max_load_kg"] < weight_kg:
                continue
            if prog.get("light_soil_only") and level != "light":
                continue
            if prog["id"] in ("synthetics", "easy_care") and not families <= {"synthetic"}:
                continue
            temp = _run_temp(prog, cap, level)
            c = kb.consumption(model_id, prog["id"], temp) if temp is not None else None
            if c and (best is None or c["minutes"] < best["consumption"]["minutes"]):
                best = {"programme_id": prog["id"], "programme": prog["name"], "temp_c": temp,
                        "consumption": c, "needs_light_soil": level == "light" and soil != "light"}
    if best and best["consumption"]["minutes"] <= cons["minutes"] - 30:
        return best
    return None


def _split_runs(items: list[dict], capacity: float, kb: Knowledge) -> list[list[dict]]:
    runs, current, weight = [], [], 0.0
    for g in sorted(items, key=lambda g: -garment_weight(kb, g)):
        w = garment_weight(kb, g)
        if current and weight + w > capacity:
            runs.append(current)
            current, weight = [], 0.0
        current.append(g)
        weight += w
    if current:
        runs.append(current)
    return runs


def plan(kb: Knowledge, garments: list[dict], model_id: str, water: str = "soft_medium",
         soil: dict | str = "normal", baseline_key: str = "cottons@40") -> dict:
    """Plan every load for the selected garments. `soil` may be one level or {load_key: level}."""
    model = kb.model(model_id)
    base_id, base_temp = baseline_key.split("@")
    baseline = kb.consumption(model_id, base_id, int(base_temp))
    if baseline is None:
        raise ValueError(f"baseline {baseline_key} has no published consumption for {model_id}")
    baseline = {**baseline, "programme_id": base_id, "temp_c": int(base_temp),
                "label": f"{kb.programme(model_id, base_id)['name']} {base_temp}°C"}

    base_rpm = min(kb.programme(model_id, base_id)["max_rpm"], model["max_spin_rpm"])

    def protected(lim) -> bool:
        """True only if the plan blocks something the user's usual programme would have done."""
        return lim.max_temp_c < baseline["temp_c"] or lim.max_rpm < base_rpm

    def protected_from(lim) -> str:
        parts = []
        if lim.max_temp_c < baseline["temp_c"]:
            parts.append(f"{baseline['temp_c']}°C -> max {lim.max_temp_c}°C")
        if lim.max_rpm < base_rpm:
            parts.append(f"{base_rpm} rpm -> max {lim.max_rpm} rpm")
        return ", ".join(parts)

    groups: dict[tuple[str, str], list[tuple[dict, object]]] = {}
    for g in garments:
        lim = garment_limits(kb, g)
        groups.setdefault((lim.care_class, lim.wash_group), []).append((g, lim))

    loads = []
    for key in sorted(groups, key=lambda k: (CARE_ORDER[k[0]], k[1] != "light")):
        members = groups[key]
        care_class, wash_group = key
        load_key = f"{care_class}-{wash_group}"
        level = soil.get(load_key, "normal") if isinstance(soil, dict) else soil
        level = level if level in SOIL_LEVELS else "normal"
        bumped = [lim.soil_bump for _, lim in members if lim.soil_bump]
        if bumped and level != "heavy":
            level = "heavy"
        cap = min(lim.max_temp_c for _, lim in members)
        rpm_cap = min(lim.max_rpm for _, lim in members)
        families = {lim.fabric_family for _, lim in members}
        weight = round(sum(garment_weight(kb, g) for g, _ in members), 2)

        choice = choose_programme(kb, model_id, care_class, families, cap, level, weight, baseline)
        prog = choice["programme"]
        spin = min(choice["rpm"], rpm_cap)

        # explain: merge identical rules across garments
        fired: dict[str, dict] = {}
        for g, lim in members:
            for r in lim.rules:
                entry = fired.setdefault(r.rule_id, {**r.as_dict(), "garments": []})
                entry["garments"].append(g["name"])
        notes: list[Rule] = []
        if len(groups) > 1:
            notes.append(Rule("SEPARATE_LOADS", "Loads separated",
                              "Whites and colours, and wool/delicates, are washed in separate loads.",
                              "WAW28620AU manual p.28 (sorting); Fabriq AI care policy", "manual"))
        if choice["temp_c"] <= 40 and care_class == "regular":
            notes.append(Rule("DRUM_CARE", "Drum care tip",
                              "Washing at 40°C or lower regularly? Run the drum clean programme now and then.",
                              "WGA254AXIN manual p.27", "advice"))
        if level == "heavy" and bumped:
            notes.append(Rule("SOIL_RAISED", "Soiling set to heavy",
                              "A grease or mud stain is in this load, so detergent is dosed for heavy soiling.",
                              "Fabriq AI care policy; dosing guide WAW28620AU manual p.45", "advice"))

        runs = _split_runs([g for g, _ in members], prog["max_load_kg"], kb)
        cons = choice["consumption"]
        n_runs = len(runs)
        if n_runs > 1:
            notes.append(Rule("SPLIT_RUNS", "Load too big for one wash",
                              f"About {weight} kg is over this programme's {prog['max_load_kg']} kg limit, so it is split into {n_runs} washes.",
                              f"{model['manual']} programme table", "manual"))

        savings = None
        if cons and care_class == "regular":
            base_cap = kb.programme(model_id, baseline["programme_id"])["max_load_kg"]
            base_runs = max(1, math.ceil(weight / base_cap))
            savings = {
                "kwh": round(baseline["kwh"] * base_runs - cons["kwh"] * n_runs, 3),
                "litres": round(baseline["litres"] * base_runs - cons["litres"] * n_runs, 1),
                "minutes": baseline["minutes"] * base_runs - cons["minutes"] * n_runs,
                "baseline_runs": base_runs,
            }
        idos = kb.manual["idos_example_ml"]["hard_very_hard" if water.startswith("hard") else "soft_medium"]
        loads.append({
            "load_key": load_key,
            "name": LOAD_NAMES[key],
            "care_class": care_class,
            "soil": level,
            "weight_kg": weight,
            "runs": n_runs,
            "programme_id": prog["id"],
            "programme": prog["name"],
            "programme_suits": prog["suits"],
            "temp_c": choice["temp_c"],
            "spin_rpm": spin,
            "max_temp_c": cap,
            "max_rpm": rpm_cap,
            "consumption": cons,
            "consumption_source": f"{model['manual']} {model['pages']['consumption']}" if cons else
                                  "Not published in the manual for this programme - no savings claimed",
            "savings": savings,
            "time_note": (f"Manual figure at the full rated load ({prog['max_load_kg']:g} kg). "
                          "Bosch eco cycles run long on purpose: a lower temperature needs a longer wash to clean."
                          if cons else ""),
            "capacity_kg": prog["max_load_kg"] * n_runs,
            "load_fill_pct":min(100, round(weight / (prog["max_load_kg"] * n_runs) * 100)),
            "load_sensing": {
                "text": "Depending on the type of fabric and the load, the machine's automatic load sensing adjusts "
                        "water and programme duration, so a part load finishes sooner. The exact time shows on the "
                        "machine's display once it has sensed the load.",
                "source": f"{model_id} manual {model['pages'].get('load_sensing', '')}".strip()},
            "faster": faster_option(kb, model_id, care_class, families, cap, level, weight, choice),
            "detergent_ml_guide": idos[{"light": "light", "normal": "normal", "heavy": "heavy"}[level]],
            "detergent_note": "Guide only: example dosage printed in WAW28620AU manual p.45. Follow your detergent's label.",
            "damage_prevented": any(protected(lim) for _, lim in members),
            "rules": list(fired.values()) + [n.as_dict() for n in notes],
            "garments": [{
                "id": g.get("id"), "name": g["name"], "fabric_family": lim.fabric_family,
                "colour_group": lim.colour_group, "stain_family": lim.stain_family,
                "max_temp_c": lim.max_temp_c, "max_rpm": lim.max_rpm,
                "pretreat": lim.pretreat, "after_wash": care_after_wash(kb, g, lim),
                "needs_check": not (lim.fabric_known and lim.colour_known and lim.stain_known),
                "protected": protected(lim),
                "protected_from": protected_from(lim),
                "value_inr": g.get("value_inr"),
            } for g, lim in members],
        })

    totals = {"kwh": 0.0, "litres": 0.0}
    for ld in loads:
        if ld["savings"]:
            totals["kwh"] += ld["savings"]["kwh"]
            totals["litres"] += ld["savings"]["litres"]
    return {
        "model_id": model_id, "model": model["name"], "manual": model["manual"],
        "water": water, "baseline": baseline, "loads": loads,
        "totals": {"kwh_saved": round(totals["kwh"], 3), "litres_saved": round(totals["litres"], 1),
                   "garments_protected": sum(1 for ld in loads for g in ld["garments"] if g["protected"]),
                   "value_protected_inr": round(sum(g["value_inr"] or 0 for ld in loads for g in ld["garments"]
                                                    if g["protected"]), 0),
                   "loads": len(loads)},
    }
