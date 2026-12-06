"""Thin Gemini wrapper: one client, ordered model fallback, timing, honest status."""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass

from .config import Settings

log = logging.getLogger("threadsafe.ai")


@dataclass
class AIResult:
    ok: bool
    text: str = ""
    data: dict | None = None
    model: str = ""
    seconds: float = 0.0
    error: str = ""


class GeminiAI:
    def __init__(self, cfg: Settings) -> None:
        self.cfg = cfg
        self.client = None
        self.types = None
        self.last_error = ""
        if cfg.gemini_api_key and not cfg.offline_ai:
            try:
                from google import genai
                from google.genai import types
                self.types = types
                self.client = genai.Client(api_key=cfg.gemini_api_key,
                                           http_options=types.HttpOptions(timeout=int(cfg.gemini_timeout_s * 1000)))
            except Exception as exc:  # library missing or bad key format
                self.last_error = f"Gemini client unavailable: {exc}"
                log.warning(self.last_error)

    @property
    def available(self) -> bool:
        return self.client is not None

    def generate(self, contents, *, system: str = "", schema: dict | None = None,
                 temperature: float = 0.2, max_tokens: int = 1024) -> AIResult:
        if not self.client:
            return AIResult(False, error=self.last_error or "AI is switched off or no API key is set")
        t = self.types
        cfg = t.GenerateContentConfig(system_instruction=system or None, temperature=temperature,
                                      max_output_tokens=max_tokens)
        if schema:
            cfg.response_mime_type = "application/json"
            cfg.response_schema = schema
        errors = []
        for model in self.cfg.gemini_models:
            start = time.perf_counter()
            try:
                resp = self.client.models.generate_content(model=model, contents=contents, config=cfg)
                text = (resp.text or "").strip()
                if not text:
                    raise ValueError("empty response")
                data = json.loads(text) if schema else None
                self.last_error = ""
                return AIResult(True, text, data, model, round(time.perf_counter() - start, 2))
            except Exception as exc:  # overload, quota, network, bad JSON: try the next model
                msg = f"{model}: {type(exc).__name__}: {str(exc)[:160]}"
                errors.append(msg)
                log.warning("Gemini call failed - %s", msg)
        self.last_error = " | ".join(errors)
        return AIResult(False, error=self.last_error)
