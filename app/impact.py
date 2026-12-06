"""Turns kWh and litres into per-wash, monthly and yearly impact. Money is secondary and uses stated tariffs."""
from __future__ import annotations

WEEKS_PER_YEAR = 52


def money(kwh: float, litres: float, inr_per_kwh: float, inr_per_kl: float) -> dict:
    energy = kwh * inr_per_kwh
    water = litres / 1000 * inr_per_kl
    return {"energy_inr": round(energy, 2), "water_inr": round(water, 2), "total_inr": round(energy + water, 2)}


def project(plan: dict, washes_per_week: float, inr_per_kwh: float, inr_per_kl: float) -> dict:
    """Yearly projection if every wash this week looked like this plan's average load."""
    loads = [ld for ld in plan["loads"] if ld.get("savings")]
    per_wash = {"kwh": 0.0, "litres": 0.0}
    if loads:
        per_wash["kwh"] = sum(ld["savings"]["kwh"] for ld in loads) / len(loads)
        per_wash["litres"] = sum(ld["savings"]["litres"] for ld in loads) / len(loads)
    year = {k: v * washes_per_week * WEEKS_PER_YEAR for k, v in per_wash.items()}
    return {
        "washes_per_week": washes_per_week,
        "per_wash": {"kwh": round(per_wash["kwh"], 3), "litres": round(per_wash["litres"], 1),
                     **money(per_wash["kwh"], per_wash["litres"], inr_per_kwh, inr_per_kl)},
        "per_year": {"kwh": round(year["kwh"], 1), "litres": round(year["litres"]),
                     **money(year["kwh"], year["litres"], inr_per_kwh, inr_per_kl)},
        "basis": "Average of this plan's regular loads vs your usual programme, x washes per week x 52. "
                 "Consumption = Bosch manual rated-load values (IEC 60456); real use varies.",
    }


def history_totals(washes: list[dict], inr_per_kwh: float, inr_per_kl: float) -> dict:
    kwh = sum((w.get("savings") or {}).get("kwh", 0) for w in washes)
    litres = sum((w.get("savings") or {}).get("litres", 0) for w in washes)
    protected = sum(w.get("garments_protected", 0) for w in washes)
    return {"washes": len(washes), "kwh_saved": round(kwh, 3), "litres_saved": round(litres, 1),
            "garments_protected": protected, **money(kwh, litres, inr_per_kwh, inr_per_kl)}
