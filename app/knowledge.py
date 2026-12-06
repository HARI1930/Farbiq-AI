"""Loads the manual data and the care policy once, and answers lookups on them."""
from __future__ import annotations

import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path


def load_json(path: Path) -> dict:
    with open(path, encoding="utf-8-sig") as fh:
        return json.load(fh)


@dataclass(frozen=True)
class Knowledge:
    manual: dict
    policy: dict

    @property
    def models(self) -> dict:
        return self.manual["models"]

    def model(self, model_id: str) -> dict:
        if model_id not in self.models:
            raise KeyError(f"unknown washer model {model_id!r}")
        return self.models[model_id]

    def programme(self, model_id: str, programme_id: str) -> dict:
        for prog in self.model(model_id)["programmes"]:
            if prog["id"] == programme_id:
                return prog
        raise KeyError(f"{model_id} has no programme {programme_id!r}")

    def consumption(self, model_id: str, programme_id: str, temp_c: int) -> dict | None:
        """Published consumption at exactly this temperature, or None. Flagged values are excluded."""
        row = self.programme(model_id, programme_id).get("consumption", {}).get(str(temp_c))
        if not row or row.get("flag"):
            return None
        return row

    def baseline_options(self, model_id: str) -> list[dict]:
        """Every programme/temperature with usable published consumption - the 'what I'd normally pick' list."""
        out = []
        for prog in self.model(model_id)["programmes"]:
            for temp, row in prog.get("consumption", {}).items():
                if not row.get("flag"):
                    out.append({"programme_id": prog["id"], "temp_c": int(temp),
                                "label": f"{prog['name']} {temp}°C", **row})
        return out


@lru_cache
def get_knowledge(data_dir: str) -> Knowledge:
    d = Path(data_dir)
    return Knowledge(manual=load_json(d / "bosch_manual_data.json"), policy=load_json(d / "care_policy.json"))
