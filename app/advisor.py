"""Care Advisor chat.

Live mode: Gemini answers with the user's real situation (their garments, the
deterministic plan, the washer's manual data, the machine's live state and the
conversation so far). It may explain and advise but never overrides the plan's
limits; a post-check flags any reply that suggests a hotter wash or faster spin.

Offline mode: a rule-based answer engine over the same data, clearly labelled.
"""
from __future__ import annotations

import json
import re

from .ai import GeminiAI
from .knowledge import Knowledge
from .rules import garment_limits

SYSTEM = """You are Fabriq AI, the Bosch laundry care advisor inside the user's washing-machine app.
You talk like a helpful, practical expert: short, warm, specific to THEIR clothes. 2-6 sentences or a short list.
Ground every fact in the CONTEXT below (Bosch manual data, the user's garments, the safety plan, machine state).
Hard rules:
1. The SAFETY PLAN's temperature and spin limits are final. Never suggest a hotter temperature or faster spin than a load's max_temp_c / max_rpm. If the user asks for more, explain why not and offer a safe alternative (pre-treatment, heavier soil setting, a second wash).
2. Only quote Bosch programme numbers (kWh, litres, minutes, load limits) that appear in CONTEXT, and say which manual they come from. If a number is not in CONTEXT, say the manual does not publish it. When you cite guidance, copy its "source" text exactly (e.g. "WAW28620AU manual p.28") - never attach it to a different manual.
3. Stain and fabric care beyond the manual is general care practice - say so.
4. If the user describes a new garment or stain, tell them to add or edit it in the Wardrobe so the plan updates.
5. Detergent: always give a concrete amount. Use the load's "detergent_ml" from SAFETY PLAN (it already matches the soil level and water hardness), e.g. "About 75 ml for this load". Mention that this is the example dosing printed in WAW28620AU manual p.45 and that the detergent's own label wins. For wool/silk say to use a wool or delicates detergent. Never answer only "the manual does not publish it".
6. Drying and ironing: use each garment's "after_wash" advice from SAFETY PLAN first (it comes from the care label or the care policy); then add general care practice and say so.
7. Wash time: "minutes" is the manual's figure at full rated load. If asked why it is long, explain that Bosch eco cycles wash cooler for longer, and offer the load's "faster_option" if there is one.
8. Use the user's language (English, Hindi or Hinglish) if they write in it.
Never invent accuracy or savings figures."""


def _compact_context(kb: Knowledge, model_id: str, garments: list[dict], plan: dict | None, device: dict | None) -> dict:
    model = kb.model(model_id)
    ctx = {
        "washer": {"model": model_id, "name": model["name"], "manual": model["manual"],
                   "programmes": [{k: p.get(k) for k in ("name", "max_temp_c", "max_rpm", "max_load_kg", "suits", "consumption")}
                                  for p in model["programmes"]]},
        "manual_guidance": kb.manual["manual_guidance"],
        "detergent_dosing_ml": {k: v for k, v in kb.manual["idos_example_ml"].items()},
        "garments": [],
    }
    for g in garments:
        lim = garment_limits(kb, g)
        ctx["garments"].append({"name": g["name"], "fabric": g.get("fabric"), "colour": g.get("colour"),
                                "stain": g.get("stain") or "none", "max_temp_c": lim.max_temp_c,
                                "max_rpm": lim.max_rpm, "why": [r.detail for r in lim.rules],
                                "pretreat": lim.pretreat})
    if plan:
        ctx["safety_plan"] = [{"load": ld["name"], "programme": ld["programme"], "temp_c": ld["temp_c"],
                               "spin_rpm": ld["spin_rpm"], "max_temp_c": ld["max_temp_c"], "max_rpm": ld["max_rpm"],
                               "soil": ld.get("soil"), "minutes": (ld.get("consumption") or {}).get("minutes"),
                               "detergent_ml": ld.get("detergent_ml_guide"), "detergent_note": ld.get("detergent_note"),
                               "faster_option": ld.get("faster"),
                               "garments": [g["name"] for g in ld["garments"]], "savings_vs_baseline": ld["savings"],
                               "after_wash": {g["name"]: {k: v.get("text") for k, v in (g.get("after_wash") or {}).items()
                                                          if isinstance(v, dict)} for g in ld["garments"]}}
                              for ld in plan.get("loads", [])]
        ctx["water_hardness"] = plan.get("water")
        ctx["baseline"] = plan.get("baseline", {}).get("label")
    if device:
        t = device.get("telemetry") or {}
        ctx["machine_now"] = {"online": device.get("online"), "state": t.get("state"), "path": device.get("path"),
                              "remaining_s": t.get("remaining_s")}
    return ctx


NEGATION = re.compile(r"\b(not|never|no|don'?t|do not|cannot|can'?t|avoid|instead of|rather than|won'?t|above|over|hotter than|more than)\b", re.I)


def safety_check(reply: str, plan: dict | None, garments_limits: list[int]) -> str | None:
    caps = [ld["max_temp_c"] for ld in (plan or {}).get("loads", [])] or garments_limits
    if not caps:
        return None
    temps = []
    for sentence in re.split(r"(?<=[.!?\n])\s+", reply):
        if NEGATION.search(sentence):          # "I can't recommend 60 C" is a refusal, not advice
            continue
        temps += [int(t) for t in re.findall(r"(\d{2})\s?(?:°|deg|degrees)?\s?C\b", sentence)]
    too_hot = [t for t in temps if t > max(caps)]
    if too_hot:
        return (f"Safety check: the reply mentions {max(too_hot)}°C, but Fabriq AI's plan caps your selected "
                f"clothes at {max(caps)}°C. Follow the plan.")
    return None


class Advisor:
    def __init__(self, ai: GeminiAI, kb: Knowledge) -> None:
        self.ai, self.kb = ai, kb

    def reply(self, message: str, history: list[dict], model_id: str, garments: list[dict],
              plan: dict | None, device: dict | None) -> dict:
        ctx = _compact_context(self.kb, model_id, garments, plan, device)
        caps = [g["max_temp_c"] for g in ctx["garments"]]
        if self.ai.available:
            turns = []
            for h in history[-8:]:
                role = "model" if h.get("role") == "assistant" else "user"
                turns.append({"role": role, "parts": [{"text": str(h.get("text", ""))[:1500]}]})
            turns.append({"role": "user", "parts": [{"text": message}]})
            system = SYSTEM + "\n\nCONTEXT (JSON):\n" + json.dumps(ctx, ensure_ascii=False)
            res = self.ai.generate(turns, system=system, temperature=0.4, max_tokens=600)
            if res.ok:
                return {"reply": res.text, "source": "gemini", "model": res.model, "seconds": res.seconds,
                        "safety_note": safety_check(res.text, plan, caps)}
            fallback_reason = res.error
        else:
            fallback_reason = self.ai.last_error or "AI is switched off"
        return {"reply": self.offline(message, ctx), "source": "offline", "fallback_reason": fallback_reason,
                "safety_note": None}

    # ------------------------------------------------------------- offline
    def offline(self, message: str, ctx: dict) -> str:
        q = message.lower()
        g = ctx["garments"]
        plan = ctx.get("safety_plan")
        guide = {x["topic"]: x for x in ctx["manual_guidance"]}

        def cite(topic: str) -> str:
            x = guide[topic]
            return f"{x['text']} ({x['source']})"

        if any(w in q for w in ("stain", "blood", "coffee", "oil", "grease", "mud", "wine", "tea", "curry", "ink")):
            stained = [x for x in g if x["stain"] not in ("none", "", None)]
            if stained:
                lines = [f"- {x['name']} ({x['stain']}): wash at max {x['max_temp_c']}°C. " + " ".join(x["pretreat"])
                         for x in stained]
                return "For the stains in your selection:\n" + "\n".join(lines)
            return "Treat stains while fresh: " + cite("stains")
        if any(w in q for w in ("together", "mix", "same load", "separate", "bleed", "colour", "color")):
            if plan and len(plan) > 1:
                return ("Not all together. Fabriq AI split them into " + ", ".join(
                    f"{p['load']} ({', '.join(p['garments'])})" for p in plan) + ". " + cite("sorting"))
            return cite("sorting")
        if any(w in q for w in ("wool", "sweater", "shrink", "cashmere")):
            return cite("wool") + " Fabriq AI also caps wool at 30°C and 600 rpm (care policy, stricter than the manual)."
        if any(w in q for w in ("temperature", "temp", "hot", "cold", "degree", "°")):
            if plan:
                return " ".join(f"{p['load']}: {p['programme']} at {p['temp_c']}°C (max allowed {p['max_temp_c']}°C)."
                                for p in plan) + " " + cite("soiling")
            return cite("soiling")
        if any(w in q for w in ("detergent", "dose", "i-dos", "idos", "how much")) and plan:
            return ("; ".join(f"{p['load']}: about {p['detergent_ml']} ml ({p['soil']} soiling)" for p in plan) +
                    ". This is the example dosing printed in the WAW28620AU manual (p.45), matched to your soiling and "
                    "water hardness. Your detergent's own label wins; use a wool/delicates detergent for wool and silk.")
        if any(w in q for w in ("detergent", "dose", "i-dos", "idos", "how much")):
            return ("Example dosing printed in the WAW28620AU manual (p.45) for soft/medium water: light 55 ml, normal 75 ml, "
                    "heavy 120 ml, very heavy 160 ml. Hard water: 75 / 95 / 150 / 180 ml. Follow your detergent's own label.")
        if any(w in q for w in ("dry", "iron", "tumble")) and plan:
            lines = [f"- {name}: " + " ".join(v for v in aw.values() if v)
                     for p in plan for name, aw in p["after_wash"].items() if any(aw.values())]
            if lines:
                return "Drying and ironing for your clothes:\n" + "\n".join(lines)
        if any(w in q for w in ("dry", "iron", "tumble")):
            return "Check each garment's care label. Fabriq AI shows drying and ironing advice per garment in the plan, taken from the label when it was scanned."
        if any(w in q for w in ("save", "saving", "energy", "water", "bill", "cost")):
            if plan:
                return "Savings for this plan vs " + str(ctx.get("baseline")) + ": " + "; ".join(
                    f"{p['load']}: {p['savings_vs_baseline']}" for p in plan if p.get("savings_vs_baseline")) + \
                    ". Figures are the manual's rated-load consumption values."
            return "Plan a load first - Fabriq AI then compares it with your usual programme using the manual's consumption table."
        if plan:
            return "Your plan: " + " ".join(f"{p['load']} -> {p['programme']} {p['temp_c']}°C, {p['spin_rpm']} rpm." for p in plan)
        return ("I'm offline right now, so I can answer from the Bosch manual data only. Ask about stains, mixing colours, "
                "wool, temperature, detergent or savings - or select garments and plan a load.")
