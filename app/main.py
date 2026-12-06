"""Fabriq AI API + web app.  Run:  python -m uvicorn app.main:app --host 0.0.0.0 --port 8000"""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import __version__
from .advisor import Advisor
from .ai import GeminiAI
from .config import get_settings
from .device import DeviceHub
from .impact import history_totals, money, project
from .knowledge import get_knowledge, load_json
from .planner import plan as make_plan
from .rules import garment_limits
from .store import CloudError, NeonWardrobe, Wardrobe
from .vision import CATEGORIES, VisionService

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
log = logging.getLogger("fabriq")

MAX_UPLOAD = 8 * 1024 * 1024
AI_CALLS_PER_10_MIN = 30           # per visitor; keeps a public demo link affordable
DEMO_SECONDS_PER_MINUTE = 0.1      # twin compresses a real programme: 195 min -> 19.5 s
DEMO_MIN_S, DEMO_MAX_S = 10, 40


# ------------------------------------------------------------------ schemas
class GarmentIn(BaseModel):
    id: str | None = None
    name: str = Field(min_length=1, max_length=80)
    category: str = "other"
    fabric: str = Field("", max_length=120)
    colour: str = Field("", max_length=80)
    stain: str = Field("none", max_length=80)
    label_max_temp_c: int | None = Field(None, ge=0, le=95)
    label_hand_wash: bool | None = None
    label_tumble_dry: str | None = None
    label_iron: str | None = None
    label_bleach: str | None = None
    label_dry_clean: str | None = None
    value_inr: float | None = Field(None, ge=0, le=1_000_000)
    image: str | None = Field(None, max_length=400_000)
    confidence: float | None = Field(None, ge=0, le=1)
    source: str = "manual"
    notes: str | None = Field(None, max_length=300)


class PlanIn(BaseModel):
    garment_ids: list[str] = Field(min_length=1, max_length=60)
    model_id: str | None = None
    water: str = "soft_medium"
    soil: dict[str, str] | str = "normal"
    baseline: str = "cottons@40"
    washes_per_week: float = Field(4, ge=0, le=30)
    inr_per_kwh: float | None = Field(None, ge=0, le=100)
    inr_per_kl: float | None = Field(None, ge=0, le=1000)


class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=1500)
    history: list[dict] = Field(default_factory=list, max_length=30)
    garment_ids: list[str] = Field(default_factory=list, max_length=60)
    model_id: str | None = None
    plan: dict | None = None


class StartIn(BaseModel):
    load: dict
    pin: str = ""


class SimpleCmdIn(BaseModel):
    type: str
    pin: str = ""


class SyncIn(BaseModel):
    source: str = "board"
    fw: str = ""
    telemetry: dict = Field(default_factory=dict)
    acks: list[int] = Field(default_factory=list)
    wait_ms: int = 0


# ------------------------------------------------------------------ app
def create_app() -> FastAPI:
    cfg = get_settings()
    kb = get_knowledge(str(cfg.data_dir))
    ai = GeminiAI(cfg)
    samples_dir = cfg.web_dir / "samples"
    vision = VisionService(ai, kb, cfg.data_dir, samples_dir)
    advisor = Advisor(ai, kb)
    storage = "local file"
    if cfg.database_url:
        try:
            wardrobe = NeonWardrobe(cfg.database_url)
            storage = "cloud database"
        except CloudError as e:                 # never let a database hiccup stop the demo
            log.warning("Cloud database not used (%s) - falling back to the local file", e)
            wardrobe = Wardrobe(cfg.db_path)
    else:
        wardrobe = Wardrobe(cfg.db_path)
    hub = DeviceHub(cfg.nodemcu_ip, cfg.serial_port, cfg.baud_rate)

    def seed_demo() -> int:
        wardrobe.clear()
        for g in load_json(cfg.data_dir / "demo_wardrobe.json")["garments"]:
            wardrobe.save(g)
        return wardrobe.count()

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        if wardrobe.count() == 0:
            seed_demo()
        log.info("Fabriq AI %s | AI=%s (%s) | USB=%s | Wi-Fi=%s | garments=%d", __version__, ai.available,
                 ",".join(cfg.gemini_models), cfg.serial_port or "-", cfg.nodemcu_ip or "-", wardrobe.count())
        yield
        hub.close()

    app = FastAPI(title="Fabriq AI - Bosch laundry care advisor", version=__version__, lifespan=lifespan)

    hits: dict[str, list[float]] = {}

    def client_ip(request: Request) -> str:
        fwd = request.headers.get("x-forwarded-for", "")
        return fwd.split(",")[0].strip() or (request.client.host if request.client else "?")

    def rate_limit(request: Request, bucket: str, limit: int = AI_CALLS_PER_10_MIN) -> None:
        """Public cloud copy: cap AI calls per visitor so a shared link can't run up the Gemini bill."""
        key, now = f"{bucket}:{client_ip(request)}", time.time()
        recent = [t for t in hits.get(key, []) if now - t < 600]
        if len(recent) >= limit:
            raise HTTPException(429, "Too many AI requests from this device - please wait a few minutes.")
        recent.append(now)
        hits[key] = recent

    def public_url(request: Request) -> str:
        if cfg.public_url:
            return cfg.public_url.rstrip("/")
        proto = request.headers.get("x-forwarded-proto", request.url.scheme).split(",")[0].strip()
        host = request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc
        return f"{proto}://{host}"

    def check_pin(pin: str) -> None:
        if not hmac.compare_digest(str(pin or ""), cfg.control_pin):
            raise HTTPException(403, "Wrong control PIN. Ask the presenter for the 4-digit demo PIN.")

    def garments_for(ids: list[str]) -> list[dict]:
        found = [wardrobe.get(i) for i in ids]
        missing = [i for i, g in zip(ids, found) if g is None]
        if missing:
            raise HTTPException(404, f"unknown garment id(s): {', '.join(missing)}")
        return found

    # ------------------------------------------------------------- pages
    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(cfg.web_dir / "index.html", headers={"Cache-Control": "no-cache"})

    @app.get("/sw.js", include_in_schema=False)
    def service_worker():
        return FileResponse(cfg.web_dir / "sw.js", media_type="text/javascript", headers={"Cache-Control": "no-cache"})

    @app.get("/manifest.webmanifest", include_in_schema=False)
    def manifest():
        return FileResponse(cfg.web_dir / "manifest.webmanifest", media_type="application/manifest+json")

    # --------------------------------------------------------- reference
    @app.get("/api/health")
    def health():
        return {"status": "ok", "version": __version__, "ai": ai.available, "ai_error": ai.last_error[:200],
                "garments": wardrobe.count(), "storage": storage, "device": {"online": hub.snapshot()["online"], "path": hub.active_path()}}

    @app.get("/api/config")
    def config(request: Request):
        return {
            "version": __version__,
            "storage": storage,
            "models": [{"id": k, "name": v["name"], "manual": v["manual"], "max_spin_rpm": v["max_spin_rpm"],
                        "programmes": v["programmes"], "baselines": kb.baseline_options(k)} for k, v in kb.models.items()],
            "default_model": cfg.default_model,
            "categories": CATEGORIES,
            "tariffs": {"inr_per_kwh": cfg.tariff_inr_per_kwh, "inr_per_kl": cfg.tariff_inr_per_kl, "source": cfg.tariff_source},
            "standby_power_w": kb.manual["standby_power_w"],
            "ai_available": ai.available,
            "ai_models": list(cfg.gemini_models),
            "public_url": public_url(request),
            "samples": vision.samples(),
        }

    # ---------------------------------------------------------- wardrobe
    @app.get("/api/garments")
    def list_garments():
        out = []
        for g in wardrobe.all():
            lim = garment_limits(kb, g)
            out.append({**g, "limits": {"max_temp_c": lim.max_temp_c, "max_rpm": lim.max_rpm,
                                        "fabric_family": lim.fabric_family, "colour_group": lim.colour_group,
                                        "stain_family": lim.stain_family, "care_class": lim.care_class,
                                        "needs_check": not (lim.fabric_known and lim.colour_known and lim.stain_known)}})
        return {"garments": out}

    @app.post("/api/garments")
    def save_garment(body: GarmentIn):
        return {"garment": wardrobe.save(body.model_dump())}

    @app.put("/api/garments/{gid}")
    def update_garment(gid: str, body: GarmentIn):
        if not wardrobe.get(gid):
            raise HTTPException(404, "garment not found")
        data = body.model_dump()
        data["id"] = gid
        return {"garment": wardrobe.save(data)}

    @app.delete("/api/garments/{gid}")
    def delete_garment(gid: str):
        if not wardrobe.delete(gid):
            raise HTTPException(404, "garment not found")
        return {"deleted": gid}

    @app.post("/api/garments/reset-demo")
    def reset_demo():
        return {"garments": seed_demo()}

    # -------------------------------------------------------------- scan
    @app.post("/api/scan")
    async def scan(request: Request, file: UploadFile | None = File(None), sample: str | None = Form(None)):
        rate_limit(request, "scan")
        if file and file.filename:
            image = await file.read(MAX_UPLOAD + 1)
            if len(image) > MAX_UPLOAD:
                raise HTTPException(413, "photo is larger than 8 MB")
            mime = file.content_type or "image/jpeg"
            if not mime.startswith("image/"):
                raise HTTPException(415, "please upload an image")
            return await run_in_threadpool(vision.scan, image, mime, None)
        if sample:
            try:
                image, mime = vision.sample_bytes(sample)
            except FileNotFoundError:
                raise HTTPException(404, "unknown sample photo")
            return await run_in_threadpool(vision.scan, image, mime, sample)
        raise HTTPException(400, "send a photo or a sample name")

    # -------------------------------------------------------------- plan
    @app.post("/api/plan")
    def plan(body: PlanIn):
        model_id = body.model_id or cfg.default_model
        try:
            result = make_plan(kb, garments_for(body.garment_ids), model_id, body.water, body.soil, body.baseline)
        except (KeyError, ValueError) as exc:
            raise HTTPException(400, str(exc))
        kwh_rate = cfg.tariff_inr_per_kwh if body.inr_per_kwh is None else body.inr_per_kwh
        kl_rate = cfg.tariff_inr_per_kl if body.inr_per_kl is None else body.inr_per_kl
        result["totals"]["money"] = money(result["totals"]["kwh_saved"], result["totals"]["litres_saved"], kwh_rate, kl_rate)
        result["projection"] = project(result, body.washes_per_week, kwh_rate, kl_rate)
        result["tariffs"] = {"inr_per_kwh": kwh_rate, "inr_per_kl": kl_rate, "source": cfg.tariff_source}
        return result

    # ----------------------------------------------------------- advisor
    @app.post("/api/advisor")
    async def advise(body: ChatIn, request: Request):
        rate_limit(request, "chat")
        model_id = body.model_id or cfg.default_model
        garments = garments_for(body.garment_ids) if body.garment_ids else []
        return await run_in_threadpool(advisor.reply, body.message, body.history, model_id, garments,
                                       body.plan, hub.snapshot())

    # ------------------------------------------------------------ impact
    @app.get("/api/impact")
    def impact(inr_per_kwh: float | None = None, inr_per_kl: float | None = None):
        washes = wardrobe.wash_history()
        k = cfg.tariff_inr_per_kwh if inr_per_kwh is None else inr_per_kwh
        w = cfg.tariff_inr_per_kl if inr_per_kl is None else inr_per_kl
        return {"totals": history_totals(washes, k, w), "washes": washes[:30],
                "note": "Logged from cycles this app actually started and the board confirmed."}

    @app.post("/api/impact/reset")
    def impact_reset(body: SimpleCmdIn):
        check_pin(body.pin)
        wardrobe.clear_washes()
        return {"ok": True}

    # ------------------------------------------------------------ device
    @app.get("/api/device")
    def device_state():
        return hub.snapshot()

    @app.post("/api/pin")
    def pin_check(body: SimpleCmdIn):
        check_pin(body.pin)
        return {"ok": True}

    @app.post("/api/device/start")
    async def device_start(body: StartIn):
        check_pin(body.pin)
        ld = body.load
        try:
            rpm, temp = int(ld["spin_rpm"]), int(ld["temp_c"])
            minutes = int((ld.get("consumption") or {}).get("minutes") or 60)
        except (KeyError, TypeError, ValueError):
            raise HTTPException(400, "load must come from /api/plan")
        if rpm > int(ld.get("max_rpm", rpm)) or temp > int(ld.get("max_temp_c", temp)):
            raise HTTPException(400, "settings exceed the load's safety limits")
        # twin only: mimic Bosch load sensing (part loads finish sooner). The real time is set by the machine.
        fill = max(0, min(100, int(ld.get("load_fill_pct") or 100))) / 100
        seconds = max(DEMO_MIN_S, min(DEMO_MAX_S, round(minutes * DEMO_SECONDS_PER_MINUTE * (0.5 + 0.5 * fill))))
        args = {"programme": ld.get("programme", ""), "temp_c": temp, "rpm": rpm, "seconds": seconds,
                "damage_prevented": bool(ld.get("damage_prevented")),
                "led": "red" if ld.get("damage_prevented") else "green", "load": ld.get("name", "")}
        cmd = hub.command("start", args)
        if cmd["status"] == "failed":
            raise HTTPException(503, "No path to the machine. Connect USB, check Wi-Fi, or wait for the board to reach the cloud.")
        confirmed = await run_in_threadpool(hub.wait_confirm, cmd["id"], 4.0)
        if confirmed and confirmed["status"] == "confirmed":
            wardrobe.log_wash({"load": ld.get("name"), "programme": ld.get("programme"), "temp_c": temp, "rpm": rpm,
                               "savings": ld.get("savings"), "path": confirmed["acked_via"],
                               "garments_protected": sum(1 for g in ld.get("garments", []) if g.get("protected"))})
        return {"command": confirmed or cmd, "twin_seconds": seconds}

    @app.post("/api/device/command")
    async def device_command(body: SimpleCmdIn):
        if body.type not in ("stop", "power_off", "power_on"):
            raise HTTPException(400, "type must be stop, power_off or power_on")
        if body.type != "stop":          # emergency stop never needs a PIN
            check_pin(body.pin)
        cmd = hub.command(body.type)
        confirmed = await run_in_threadpool(hub.wait_confirm, cmd["id"], 3.0)
        return {"command": confirmed or cmd}

    @app.post("/api/device/usb")
    def device_usb(body: SimpleCmdIn):
        check_pin(body.pin)
        port = body.type.strip() or cfg.serial_port
        if not port:
            raise HTTPException(400, "no COM port given")
        hub.attach_usb(port, cfg.baud_rate)
        return {"ok": True, "port": port}

    @app.post("/api/device/sync")
    async def device_sync(body: SyncIn, x_device_token: str = Header("")):
        """Board/bridge check-in. With wait_ms > 0 this is a long-poll: the request is held open until
        a command arrives (or wait_ms passes), so an emergency stop reaches the board immediately."""
        if not hmac.compare_digest(x_device_token, cfg.device_token):
            raise HTTPException(401, "bad device token")
        tel = dict(body.telemetry)
        if body.fw:
            tel.setdefault("fw", body.fw)
        res = hub.cloud_sync(body.source if body.source in ("board", "bridge") else "board", tel, body.acks)
        end = time.time() + min(max(body.wait_ms, 0), 8000) / 1000
        while res["cmd"] is None and time.time() < end:
            await asyncio.sleep(0.03)
            res["cmd"] = hub.cloud_take()
        if res["cmd"]:
            res["poll_ms"] = 50          # check in again right away to report the new state
        elif body.wait_ms > 0:
            res["poll_ms"] = 0           # long-poll clients reconnect immediately
        return res

    @app.get("/api/stream")
    async def stream(request: Request):
        async def events():
            last = -1
            beat = 0.0
            while not await request.is_disconnected():
                snap = hub.snapshot()
                if snap["version"] != last or time.time() - beat > 2:
                    last, beat = snap["version"], time.time()
                    yield f"data: {json.dumps(snap)}\n\n"
                await asyncio.sleep(0.25)
        return StreamingResponse(events(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.exception_handler(CloudError)
    async def cloud_down(_: Request, exc: CloudError):
        log.warning("cloud database: %s", exc)
        return JSONResponse({"detail": "Could not save to the cloud database right now - please try again."}, status_code=503)

    @app.exception_handler(Exception)
    async def unhandled(_: Request, exc: Exception):
        log.exception("unhandled error")
        return JSONResponse({"detail": "Something went wrong on the server. Please try again."}, status_code=500)

    app.mount("/static", StaticFiles(directory=cfg.web_dir), name="static")
    return app


app = create_app()
