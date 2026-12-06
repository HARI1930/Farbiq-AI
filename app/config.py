"""Runtime settings. Environment variables win; a local .env file fills the gaps.

Nothing secret is ever logged or sent to the browser.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _dotenv() -> dict[str, str]:
    values: dict[str, str] = {}
    env_file = ROOT / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8-sig").splitlines():
            m = re.match(r"\s*([A-Z0-9_]+)\s*=\s*(.*?)\s*$", line)
            if m and not line.lstrip().startswith("#"):
                value = re.sub(r"(^|\s+)#.*$", "", m.group(2))   # allow "KEY=value   # comment" and "KEY=   # comment"
                values[m.group(1)] = value.strip().strip("\"'")
    return values


def _get(name: str, default: str = "") -> str:
    if name in os.environ:                      # an explicitly set variable wins, even if empty
        return os.environ[name] or default
    return _dotenv().get(name) or default


def _float(name: str, default: float) -> float:
    try:
        return float(_get(name, str(default)))
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    web_dir: Path
    db_path: Path
    database_url: str              # Neon Postgres in the cloud ("" = local SQLite file)
    gemini_api_key: str
    gemini_models: tuple[str, ...]
    gemini_timeout_s: float
    offline_ai: bool               # true = never call Gemini (stage fallback)
    control_pin: str               # required to start/stop the machine
    device_token: str              # shared secret for the board / USB bridge
    nodemcu_ip: str                # local Wi-Fi address of the board ("" = skip)
    serial_port: str               # e.g. COM7 ("" = no USB on this server)
    baud_rate: int
    public_url: str                # shown as QR code for judges
    default_model: str
    tariff_inr_per_kwh: float
    tariff_inr_per_kl: float
    tariff_source: str
    extra: dict = field(default_factory=dict)


@lru_cache
def get_settings() -> Settings:
    models = [m.strip() for m in _get("GEMINI_MODEL", "gemini-3.5-flash-lite").split(",") if m.strip()]
    models += [m.strip() for m in _get("GEMINI_FALLBACK_MODELS", "gemini-3.5-flash,gemini-3.8-flash").split(",") if m.strip()]
    return Settings(
        data_dir=ROOT / "data",
        web_dir=ROOT / "web",
        db_path=Path(_get("DB_PATH", str(ROOT / "fabriq.db"))),
        database_url=_get("DATABASE_URL"),
        gemini_api_key=_get("GEMINI_API_KEY"),
        gemini_models=tuple(dict.fromkeys(models)),
        gemini_timeout_s=_float("GEMINI_TIMEOUT_S", 20.0),
        offline_ai=_get("OFFLINE_AI").lower() in {"1", "true", "yes"},
        control_pin=_get("CONTROL_PIN", "2468"),
        device_token=_get("DEVICE_TOKEN", "change-me-device-token"),
        nodemcu_ip=_get("NODEMCU_IP", ""),
        serial_port=_get("SERIAL_PORT", ""),
        baud_rate=int(_get("BAUD_RATE", "115200")),
        public_url=_get("PUBLIC_URL", ""),
        default_model=_get("DEFAULT_MODEL", "WGA254AXIN"),
        # Defaults researched 6 Dec 2026 (see docs/BUSINESS_CASE.md for sources); editable in the app.
        tariff_inr_per_kwh=_float("TARIFF_INR_PER_KWH", 6.86),
        tariff_inr_per_kl=_float("TARIFF_INR_PER_KL", 32.0),
        tariff_source=_get("TARIFF_SOURCE", "Electricity: India residential average Mar 2026 (GlobalPetrolPrices). "
                                            "Water: Chennai CMWSSB domestic slab 16-25 kL, Apr 2026. Edit to match your bill."),
    )
