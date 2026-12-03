"""FastAPI app: login, REST API and the static web page.

Run with:  uvicorn --factory app.main:create_app --host 0.0.0.0 --port 8080
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import secrets
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError

from .config import ConfigStore, Settings, UserConfig
from .inverter import STATE_LABELS, Inverter, State
from .modbus import ModbusError, ModbusTcpTransport, SimTransport, Transport
from .prices import PriceService
from .scheduler import Controller
from .store import Store

WEB_DIR = Path(__file__).resolve().parent.parent / "web"
COOKIE = "gc_session"
SESSION_DAYS = 30


class Login(BaseModel):
    password: str


class OverrideIn(BaseModel):
    state: State
    minutes: int | None = Field(None, ge=1, le=7 * 24 * 60)


def _secret(data_dir: Path) -> bytes:
    path = data_dir / "session.key"
    if not path.exists():
        path.write_text(secrets.token_hex(32))
        path.chmod(0o600)
    return bytes.fromhex(path.read_text().strip())


def _sign(secret: bytes, expires: int) -> str:
    mac = hmac.new(secret, str(expires).encode(), hashlib.sha256).hexdigest()
    return f"{expires}.{mac}"


def _valid(secret: bytes, token: str | None) -> bool:
    if not token or "." not in token:
        return False
    expires, _, _ = token.partition(".")
    if not expires.isdigit() or int(expires) < time.time():
        return False
    return hmac.compare_digest(token, _sign(secret, int(expires)))


def create_app(settings: Settings | None = None, transport: Transport | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    secret = _secret(settings.data_dir)

    if transport is None:
        transport = (SimTransport() if settings.modbus_host == "sim"
                     else ModbusTcpTransport(settings.modbus_host, settings.modbus_port,
                                             settings.modbus_device_id))
    store = Store(settings.data_dir / "growatt.db")
    config = ConfigStore(settings.data_dir / "config.json")
    inverter = Inverter(transport, store, settings.tz, lambda: config.config.write_budget,
                        dry_run=settings.dry_run, settle_seconds=settings.settle_seconds)
    prices = PriceService(settings.price_area, settings.tz)
    controller = Controller(inverter, prices, store, config, settings.tick_seconds)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        mode = "DRY RUN – intet skrives til inverteren" if settings.dry_run else "LIVE"
        store.log("info", f"Startet ({mode}), Modbus {settings.modbus_host}:{settings.modbus_port}")
        task = asyncio.create_task(controller.run())
        try:
            yield
        finally:
            task.cancel()
            await transport.close()

    app = FastAPI(title="Growatt SPH styring", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.controller = controller
    app.state.inverter = inverter
    app.state.prices = prices
    app.state.store = store
    app.state.config = config

    def auth(request: Request) -> None:
        if not _valid(secret, request.cookies.get(COOKIE)):
            raise HTTPException(401, "Log ind først")

    @app.get("/healthz")
    async def healthz():
        return {"ok": True}

    @app.get("/api/session")
    async def session(request: Request):
        return {"auth": _valid(secret, request.cookies.get(COOKIE))}

    @app.post("/api/login")
    async def login(body: Login, response: Response):
        if not hmac.compare_digest(body.password.encode(), settings.app_password.encode()):
            await asyncio.sleep(1.0)  # slow down guessing
            raise HTTPException(401, "Forkert adgangskode")
        expires = int(time.time()) + SESSION_DAYS * 86400
        response.set_cookie(COOKIE, _sign(secret, expires), max_age=SESSION_DAYS * 86400,
                            httponly=True, samesite="strict")
        return {"ok": True}

    @app.post("/api/logout")
    async def logout(response: Response):
        response.delete_cookie(COOKIE)
        return {"ok": True}

    @app.get("/api/status", dependencies=[Depends(auth)])
    async def status():
        if not controller.status.get("ready"):
            await controller.tick()
        return {**controller.status, "price_area": settings.price_area, "tz": settings.tz.key,
                "labels": {s.value: STATE_LABELS[s] for s in State}}

    @app.post("/api/override", dependencies=[Depends(auth)])
    async def set_override(body: OverrideIn):
        controller.set_override(body.state, body.minutes)
        await controller.tick()
        return controller.status

    @app.delete("/api/override", dependencies=[Depends(auth)])
    async def clear_override():
        controller.clear_override()
        await controller.tick()
        return controller.status

    @app.get("/api/config", dependencies=[Depends(auth)])
    async def get_config():
        return config.config.model_dump()

    @app.put("/api/config", dependencies=[Depends(auth)])
    async def put_config(request: Request):
        try:
            new = UserConfig.model_validate(await request.json())
        except ValidationError as exc:
            raise HTTPException(422, "; ".join(
                f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors())) from None
        config.save(new)
        store.log("info", "Indstillinger gemt")
        await controller.tick()
        return new.model_dump()

    @app.get("/api/prices", dependencies=[Depends(auth)])
    async def get_prices():
        await prices.refresh()
        cfg = config.config
        today = datetime.now(settings.tz).date()
        days = []
        for day in (today, today + timedelta(days=1)):
            plan = prices.plan_for(day, cfg)
            if plan is None:
                continue
            days.append({
                "date": day.isoformat(),
                "charge_avg": plan.charge_avg,
                "note": plan.note,
                "hours": [{"start": hp.start.astimezone(settings.tz).isoformat(),
                           "kr_kwh": hp.kr_kwh, "state": st.value} for hp, st in plan.slots],
            })
        return {"area": settings.price_area, "days": days, "error": prices.error,
                "fetched_at": prices.fetched_at.isoformat() if prices.fetched_at else None,
                "auto": cfg.price_auto, "suggest_only": cfg.price_suggest_only}

    @app.get("/api/log", dependencies=[Depends(auth)])
    async def get_log(limit: int = 50):
        return store.recent(max(1, min(limit, 500)))

    @app.post("/api/window/full-day", dependencies=[Depends(auth)])
    async def full_day_window():
        try:
            result = await inverter.set_full_day_window()
        except ModbusError as exc:
            raise HTTPException(502, str(exc)) from None
        await controller.tick()
        return {"ok": result.ok, "message": result.message}

    app.mount("/", StaticFiles(directory=WEB_DIR, html=True), name="web")
    return app
