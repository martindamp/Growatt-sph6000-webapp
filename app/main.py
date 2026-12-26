"""FastAPI app: login, REST API and the static web page.

Run with:  uvicorn --factory app.main:create_app --host 0.0.0.0 --port 8080
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import secrets
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from datetime import time as dtime
from pathlib import Path

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError

from .config import ConfigStore, Settings, UserConfig
from .eloverblik import Eloverblik
from .inverter import STATE_LABELS, Inverter, State
from .modbus import (ModbusError, ModbusSerialTransport, ModbusTcpTransport, SimTransport,
                     Transport)
from .prices import PriceService
from .scheduler import HOUR, Controller
from .solar import SolarForecast
from .store import Store
from .price_mqtt import PricePublisher
from .tariffs import VAT, TariffService
from .telemetry import Telemetry

WEB_DIR = Path(__file__).resolve().parent.parent / "web"
COOKIE = "gc_session"
SESSION_DAYS = 30


class Login(BaseModel):
    password: str


class TokenIn(BaseModel):
    token: str = Field(min_length=20, max_length=8000)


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


def _app_logging() -> None:
    """Show the app's own INFO messages (e.g. "Forbundet til MQTT", "virker igen") in
    `docker compose logs`; uvicorn only sets up its own loggers."""
    logger = logging.getLogger("app")
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(levelname)s:     %(message)s"))
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)


def create_app(settings: Settings | None = None, transport: Transport | None = None) -> FastAPI:
    _app_logging()
    settings = settings or Settings.from_env()
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    secret = _secret(settings.data_dir)

    if transport is None:
        if settings.modbus_host == "sim":
            transport = SimTransport()
        elif settings.modbus_host:
            transport = ModbusTcpTransport(settings.modbus_host, settings.modbus_port,
                                           settings.modbus_device_id)
        else:
            transport = ModbusSerialTransport(settings.serial_device, settings.serial_baudrate,
                                              settings.modbus_device_id)
    store = Store(settings.data_dir / "growatt.db")
    config = ConfigStore(settings.data_dir / "config.json")
    inverter = Inverter(transport, store, settings.tz, lambda: config.config.write_budget,
                        dry_run=settings.dry_run, settle_seconds=settings.settle_seconds)
    prices = PriceService(settings.price_area, settings.tz, store=store)
    solar = SolarForecast()
    eloverblik = Eloverblik.from_env(settings.data_dir)
    tariffs = TariffService(settings.tz, eloverblik=eloverblik, store=store)
    controller = Controller(inverter, prices, store, config, settings.tick_seconds, solar, tariffs)
    # Always on: it reads the live figures for the page every LIVE_SECONDS; MQTT is optional.
    telemetry = Telemetry.from_settings(transport, settings.telemetry, settings.tz)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        mode = "DRY RUN – intet skrives til inverteren" if settings.dry_run else "LIVE"
        store.log("info", f"Startet ({mode}), Modbus via {settings.modbus_where}")
        tasks = [asyncio.create_task(controller.run())]
        if telemetry.mqtt:
            store.log("info", f"Telemetri til MQTT {settings.telemetry.mqtt_host} hvert "
                      f"{telemetry.interval:g}. sekund")
            tasks.append(asyncio.create_task(
                PricePublisher(telemetry.mqtt, prices, tariffs, config).run()))
        tasks.append(asyncio.create_task(telemetry.run()))
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
            await telemetry.close()
            await transport.close()

    app = FastAPI(title="Growatt SPH styring", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.controller = controller
    app.state.inverter = inverter
    app.state.prices = prices
    app.state.solar = solar
    app.state.tariffs = tariffs
    app.state.eloverblik = eloverblik
    app.state.store = store
    app.state.config = config
    app.state.telemetry = telemetry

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

    def _live() -> dict:
        """The fast poller's figures when fresh, else the controller's (read each tick)."""
        live = telemetry.fresh_live()
        if live is None:
            return {"live_updated": controller.status.get("updated")}
        return {"live": live, "live_updated": telemetry.live_at.isoformat()}

    @app.get("/api/status", dependencies=[Depends(auth)])
    async def status():
        if not controller.status.get("ready"):
            await controller.tick()
        return {**controller.status, "price_area": settings.price_area, "tz": settings.tz.key,
                "modbus": settings.modbus_where,
                **_live(),
                "telemetry": telemetry.status(),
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

    @app.get("/api/plan", dependencies=[Depends(auth)])
    async def get_plan():
        """Today from local midnight: measured hours so far, then the plan up to the
        last hour with a published price."""
        cfg = config.config
        now = datetime.now(settings.tz)
        await prices.refresh()
        await solar.refresh(cfg)
        await tariffs.refresh(cfg)
        live = controller.status.get("live") or {}
        result = controller.update_plan(now, live.get("soc"))
        price = prices.by_hour()
        tz = settings.tz

        def row(start, spot, **kw):
            b = tariffs.breakdown(start, cfg)
            return {"start": start.astimezone(tz).isoformat(), "price": spot,
                    "buy": None if spot is None else round(tariffs.buy_price(start, spot, cfg), 4),
                    "parts": None if b is None else {k: round(v, 4) for k, v in b.items()}, **kw}

        midnight = datetime.combine(now.date(), dtime(0), tzinfo=tz).astimezone(timezone.utc)
        this_hour = now.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
        measured = store.energy_hours(midnight, this_hour)
        hours = []
        t = midnight
        while t < this_hour:
            load, pv = measured.get(t, (None, None))
            hours.append(row(t, price.get(t), pv=pv, load=load, past=True, state=None,
                             soc=None, reason="", grid_in=None, grid_out=None, estimated=False))
            t += HOUR
        for p in result.planned:
            if p.hour.estimated:
                break
            hours.append(row(p.hour.start, p.hour.price, pv=p.hour.pv, load=p.hour.load,
                             past=False, state=p.state.value, soc=p.soc, reason=p.reason,
                             grid_in=p.grid_in, grid_out=p.grid_out, estimated=False))
        future = [h for h in hours if not h["past"]]
        h = result.horizon
        return {
            "area": settings.price_area, "tz": tz.key, "now": now.isoformat(),
            "hours": hours,
            "soc0": result.soc0,
            "auto": cfg.price_auto, "suggest_only": cfg.price_suggest_only,
            "buy_addon": cfg.buy_addon, "vat": VAT,
            "tariffs": tariffs.source_at(now) is not None,
            "tariff_source": tariffs.source_at(now),
            "tariff_error": (tariffs.elo_error or (None if tariffs.elo_series else tariffs.error)),
            "solar_source": h.solar_source, "load_source": h.load_source,
            "profile_days": h.profile_days, "has_location": cfg.has_location,
            "solar_factor": cfg.solar_factor,
            "summary": {
                "grid_charge_hours": sum(1 for x in future if x["state"] == "CHARGE"),
                "pv_kwh": round(sum(x["pv"] for x in future), 1),
                "load_kwh": round(sum(x["load"] for x in future), 1),
                "export_kwh": round(sum(x["grid_out"] for x in future), 1),
                "import_kwh": round(sum(x["grid_in"] for x in future), 1),
            },
            "price_error": prices.error, "solar_error": solar.error,
            "fetched_at": prices.fetched_at.isoformat() if prices.fetched_at else None,
        }

    @app.get("/api/tariffs/companies", dependencies=[Depends(auth)])
    async def tariff_companies():
        """Grid companies and their tariffs, plain household tariff first, for the settings."""
        try:
            return await tariffs.load_companies()
        except (httpx.HTTPError, ValueError) as exc:
            raise HTTPException(502, f"Kunne ikke hente netselskaber: {exc}") from None

    def eloverblik_status():
        return {
            "configured": eloverblik.configured,
            "from_env": eloverblik.from_env_only,
            "metering_points": eloverblik.metering_points,
            "fetched_at": tariffs.elo_fetched_at.isoformat() if tariffs.elo_fetched_at else None,
            "error": tariffs.elo_error,
            "meter_errors": tariffs.elo_meter_errors,
            "charges": sorted(({"owner": s.owner, "code": s.code, "name": s.name, "tax": s.tax,
                                "meters": sorted(s.meters)} for s in tariffs.elo_series),
                              key=lambda c: (c["owner"], c["code"])),
        }

    @app.get("/api/eloverblik", dependencies=[Depends(auth)])
    async def get_eloverblik():
        return eloverblik_status()

    @app.put("/api/eloverblik/token", dependencies=[Depends(auth)])
    async def put_eloverblik_token(body: TokenIn):
        """Write-only: the token is stored on this machine and never sent back."""
        try:
            eloverblik.set_token(body.token)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        store.log("info", "Eloverblik-token gemt")
        await tariffs.refresh(config.config, force=True)
        await controller.tick()
        return eloverblik_status()

    @app.delete("/api/eloverblik/token", dependencies=[Depends(auth)])
    async def delete_eloverblik_token():
        eloverblik.clear_token()
        store.log("info", "Eloverblik-token fjernet")
        await tariffs.refresh(config.config, force=True)
        await controller.tick()
        return eloverblik_status()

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

    @app.middleware("http")
    async def revalidate_page(request: Request, call_next):
        """The page must always match the server: without this, browsers keep an old app.js
        next to a new index.html after a deploy, and the settings form comes up empty.
        no-cache still allows a cheap 304 via the ETag StaticFiles sends."""
        response = await call_next(request)
        if not request.url.path.startswith("/api/"):
            response.headers.setdefault("Cache-Control", "no-cache")
        return response

    app.mount("/", StaticFiles(directory=WEB_DIR, html=True), name="web")
    return app
