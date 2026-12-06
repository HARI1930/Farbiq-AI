"""Garment and care-label reading with Gemini.

The model only *describes* what it sees (fabric words, colour words, stain words,
care-label symbols). app/rules.py turns those words into hard limits. If Gemini is
unreachable, sample photos fall back to answers Gemini gave earlier (recorded in
data/demo_scans.json with model name and date); a user's own photo never gets a
made-up answer - the user is asked to fill the form instead.
"""
from __future__ import annotations

from pathlib import Path

from .ai import GeminiAI
from .knowledge import Knowledge, load_json
from .rules import classify_colour, classify_fabric, classify_stain

CATEGORIES = ["t-shirt", "shirt", "top", "kurta", "saree", "dress", "jeans", "trousers", "shorts", "sweater",
              "jacket", "towel", "bedsheet", "scarf", "socks", "underwear", "baby", "other"]

SCAN_SCHEMA = {
    "type": "object",
    "properties": {
        "photo_type": {"type": "string", "enum": ["garment", "care_label", "both", "not_clothing"]},
        "name": {"type": "string"},
        "category": {"type": "string", "enum": CATEGORIES},
        "fabric": {"type": "string"},
        "colour": {"type": "string"},
        "stain": {"type": "string"},
        "stain_location": {"type": "string"},
        "label_max_temp_c": {"type": "integer"},
        "label_hand_wash": {"type": "boolean"},
        "label_tumble_dry": {"type": "string", "enum": ["unknown", "no", "low", "normal"]},
        "label_iron": {"type": "string", "enum": ["unknown", "no", "low", "medium", "high"]},
        "label_bleach": {"type": "string", "enum": ["unknown", "no", "oxygen_only", "any"]},
        "label_dry_clean": {"type": "string", "enum": ["unknown", "no", "yes"]},
        "confidence": {"type": "number"},
        "unsure_about": {"type": "array", "items": {"type": "string"}},
        "observation": {"type": "string"},
    },
    "required": ["photo_type", "name", "category", "fabric", "colour", "stain", "confidence", "unsure_about", "observation"],
}

SCAN_PROMPT = """Look at this photo of a clothing item or its care label and describe ONLY what you can see.
- name: short everyday name, e.g. "Navy cotton kurta".
- fabric: fabric words as a person would say them (e.g. "100% cotton", "merino wool", "polyester blend"). If the care label shows composition, copy it. If you cannot tell, write "unknown".
- colour: main colour words (e.g. "white", "light blue", "navy with white print").
- stain: describe a visible stain in plain words (e.g. "blood", "coffee", "oil", "mud") or "none". Do not guess a stain you cannot see.
- care label fields: fill only if the care label is visible; otherwise label_max_temp_c = 0 and the others "unknown".
- confidence: your honest 0-1 confidence in the fabric reading.
- unsure_about: list the fields you are not sure about.
- observation: one sentence on what you saw that supports the fabric/stain reading.
Do NOT recommend temperatures, programmes or spin speeds - another system decides those."""


def _clean_label(scan: dict) -> dict:
    out = dict(scan)
    for key in ("label_tumble_dry", "label_iron", "label_bleach", "label_dry_clean"):
        if out.get(key) in (None, "", "unknown"):
            out.pop(key, None)
    if not out.get("label_max_temp_c"):
        out.pop("label_max_temp_c", None)
    if not out.get("label_hand_wash"):
        out.pop("label_hand_wash", None)
    return out


class VisionService:
    def __init__(self, ai: GeminiAI, kb: Knowledge, data_dir: Path, samples_dir: Path) -> None:
        self.ai, self.kb = ai, kb
        self.demo_path = data_dir / "demo_scans.json"
        self.samples_dir = samples_dir

    def samples(self) -> list[str]:
        return sorted(p.name for p in self.samples_dir.glob("*") if p.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp"))

    def sample_bytes(self, name: str) -> tuple[bytes, str]:
        root = self.samples_dir.resolve()
        path = (root / Path(name).name).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            raise FileNotFoundError(name)
        mime = {"png": "image/png", "webp": "image/webp"}.get(path.suffix.lower().lstrip("."), "image/jpeg")
        return path.read_bytes(), mime

    def interpret(self, scan: dict) -> dict:
        """What the rules engine understood from the AI's words - shown to the user for review."""
        fam, fk = classify_fabric(self.kb, scan.get("fabric"))
        col, ck = classify_colour(self.kb, scan.get("colour"))
        stn, sk = classify_stain(self.kb, scan.get("stain"))
        conf = float(scan.get("confidence") or 0)
        unsure = [u for u in scan.get("unsure_about") or [] if u]
        review = sorted(set(unsure + [f for f, ok in (("fabric", fk), ("colour", ck), ("stain", sk)) if not ok]))
        return {"fabric_family": fam, "colour_group": col, "stain_family": stn,
                "review_fields": review, "needs_review": bool(review) or conf < 0.8}

    def scan(self, image: bytes, mime: str, sample_name: str | None = None) -> dict:
        result = None
        if self.ai.available:
            part = self.ai.types.Part.from_bytes(data=image, mime_type=mime)
            result = self.ai.generate(["Photo to inspect:", part, SCAN_PROMPT],
                                      schema=SCAN_SCHEMA, temperature=0.1, max_tokens=700)
        if result and result.ok:
            scan = _clean_label(result.data)
            scan["confidence"] = max(0.0, min(1.0, float(scan.get("confidence") or 0)))
            if scan.get("photo_type") == "not_clothing":
                return {"status": "not_clothing", "message": "That photo does not look like clothing or a care label.",
                        "source": "gemini", "model": result.model, "seconds": result.seconds}
            return {"status": "ok", "source": "gemini", "model": result.model, "seconds": result.seconds,
                    "garment": scan, "understood": self.interpret(scan)}
        reason = result.error if result else (self.ai.last_error or "AI is switched off")
        if sample_name:
            demo = load_json(self.demo_path).get("scans", {}).get(Path(sample_name).name)
            if demo:
                scan = _clean_label(demo["garment"])
                return {"status": "ok", "source": "saved-demo", "model": demo.get("model", ""),
                        "recorded": demo.get("recorded", ""), "fallback_reason": reason,
                        "garment": scan, "understood": self.interpret(scan)}
        return {"status": "ai_unavailable", "source": "none", "fallback_reason": reason,
                "message": "The AI could not be reached, so nothing was guessed. Please type the fabric, colour and stain."}
