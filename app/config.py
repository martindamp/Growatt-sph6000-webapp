"""Settings: process environment (deployment) + config.json (user-editable from the UI).

Environment variables are for things that belong to the installation (where the
inverter is, the password, dry-run). Everything the user tunes from the web page
lives in config.json in DATA_DIR, validated by `UserConfig`.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field, field_validator, model_validator

_TRUE = {"1", "true", "yes", "on", "ja"}


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    return default if raw is None or raw.strip() == "" else raw.strip().lower() in _TRUE


@dataclass(frozen=True)
class Settings:
    # Empty modbus_host = talk RTU straight to the USB-RS485 adapter at serial_device.
    # "sim" = built-in simulator. Anything else = Modbus-TCP host (e.g. mbusd).
    modbus_host: str
    modbus_port: int
    modbus_device_id: int
    app_password: str
    price_area: str
    dry_run: bool
    data_dir: Path
    tz: ZoneInfo
    settle_seconds: float
    tick_seconds: float
    serial_device: str = "/dev/ttyUSB0"
    serial_baudrate: int = 9600
    telemetry: "TelemetrySettings" = field(default_factory=lambda: TelemetrySettings())

    @classmethod
    def from_env(cls) -> "Settings":
        password = os.environ.get("APP_PASSWORD", "")
        if len(password) < 8:
            raise SystemExit(
                "APP_PASSWORD skal være sat og mindst 8 tegn langt (se .env.example). "
                "Appen styrer rigtig hardware og starter ikke uden adgangskode."
            )
        area = os.environ.get("PRICE_AREA", "DK1").upper()
        if area not in ("DK1", "DK2"):
            raise SystemExit("PRICE_AREA skal være DK1 (Vestdanmark) eller DK2 (Østdanmark).")
        return cls(
            # "sim" runs against a built-in simulated inverter (development / demo).
            modbus_host=os.environ.get("MODBUS_HOST", "").strip(),
            modbus_port=int(os.environ.get("MODBUS_PORT", "5020")),
            modbus_device_id=int(os.environ.get("MODBUS_DEVICE_ID", "1")),
            serial_device=os.environ.get("SERIAL_DEVICE", "/dev/ttyUSB0"),
            serial_baudrate=int(os.environ.get("SERIAL_BAUDRATE", "9600")),
            app_password=password,
            price_area=area,
            dry_run=_env_bool("DRY_RUN", True),
            data_dir=Path(os.environ.get("DATA_DIR", "/data")),
            tz=ZoneInfo(os.environ.get("LOCAL_TZ", "Europe/Copenhagen")),
            settle_seconds=float(os.environ.get("SETTLE_SECONDS", "2")),
            tick_seconds=float(os.environ.get("TICK_SECONDS", "60")),
            telemetry=TelemetrySettings.from_env(),
        )

    @property
    def modbus_where(self) -> str:
        if self.modbus_host == "sim":
            return "simulator"
        if self.modbus_host:
            return f"Modbus-TCP {self.modbus_host}:{self.modbus_port}"
        return f"USB {self.serial_device} ({self.serial_baudrate} baud)"


@dataclass(frozen=True)
class TelemetrySettings:
    """The fast live poller for the page, and the raw readings to MQTT with Home Assistant
    discovery, as the old growatt-sph-rs485-to-mqtt reader did. Empty mqtt_host = no MQTT."""

    interval: float = 5.0        # MQTT publish interval
    live_interval: float = 2.0   # bus read interval, for "Lige nu" on the page
    mqtt_host: str = ""
    mqtt_port: int = 1883
    mqtt_username: str = ""
    mqtt_password: str = ""

    @property
    def enabled(self) -> bool:
        return bool(self.mqtt_host)

    @classmethod
    def from_env(cls) -> "TelemetrySettings":
        return cls(
            interval=max(1.0, float(os.environ.get("TELEMETRY_SECONDS", "5"))),
            live_interval=max(1.0, float(os.environ.get("LIVE_SECONDS", "2"))),
            mqtt_host=os.environ.get("MQTT_HOST", "").strip(),
            mqtt_port=int(os.environ.get("MQTT_PORT", "1883")),
            mqtt_username=os.environ.get("MQTT_USERNAME", ""),
            mqtt_password=os.environ.get("MQTT_PASSWORD", ""),
        )


_HHMM = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def parse_hhmm(value: str) -> int:
    """'HH:MM' -> minutes after midnight."""
    m = _HHMM.match(value)
    if not m:
        raise ValueError(f"Ugyldigt klokkeslæt {value!r}, brug TT:MM")
    return int(m.group(1)) * 60 + int(m.group(2))


class Window(BaseModel):
    """A fixed weekly time window. end <= start means it runs past midnight."""

    days: list[int] = Field(default_factory=lambda: list(range(7)))  # 0 = mandag
    start: str
    end: str
    state: Literal["CHARGE", "HOLD", "NORMAL"]
    enabled: bool = True
    label: str = ""

    @field_validator("start", "end")
    @classmethod
    def _valid_time(cls, v: str) -> str:
        parse_hhmm(v)
        return v

    @field_validator("days")
    @classmethod
    def _valid_days(cls, v: list[int]) -> list[int]:
        if not v or any(d < 0 or d > 6 for d in v):
            raise ValueError("days skal være ugedage 0-6 (0 = mandag)")
        return sorted(set(v))

    @model_validator(mode="after")
    def _not_empty(self) -> "Window":
        if self.start == self.end:
            raise ValueError("start og slut må ikke være ens")
        return self


class Plane(BaseModel):
    """One PV string/roof face. Azimuth: 0 = syd, -90 = øst, 90 = vest (Open-Meteo convention)."""

    name: str = ""
    kwp: float = Field(gt=0, le=50)
    tilt: int = Field(35, ge=0, le=90)
    azimuth: int = Field(0, ge=-180, le=180)


class UserConfig(BaseModel):
    windows: list[Window] = Field(default_factory=list)

    # Automation: solar-aware plan over spot prices
    price_auto: bool = False
    # Compute and show what automation would do, but don't act on it.
    price_suggest_only: bool = True
    # Accept a grid-charging hour only if the plan gets at least this much cheaper (kr).
    min_gain: float = Field(0.3, ge=0, le=20)
    # Grid company (GLN) and its tariff code in DatahubPricelist. With both set, the plan
    # uses the real price per hour: (spot + supplier add-on + tariffs + tax) × VAT.
    grid_gln: str | None = Field(None, pattern=r"^\d{13}$")
    grid_tariff_code: str | None = Field(None, max_length=40)
    # The electricity supplier's own add-on to spot, in øre/kWh INCL. VAT, exactly as the
    # contract states it (Danish consumer prices are quoted incl. VAT).
    supplier_ore: float = Field(0.0, ge=-100, le=500)
    # Used instead of the above while no grid company is chosen or tariffs can't be fetched:
    # everything you pay on top of spot, incl. VAT (kr/kWh).
    buy_addon: float = Field(0.5, ge=0, le=10)

    # Solar forecast (Open-Meteo). Location stays in config.json on your own machine.
    latitude: float | None = Field(None, ge=54, le=58.5)
    longitude: float | None = Field(None, ge=7.5, le=15.5)
    planes: list[Plane] = Field(default_factory=lambda: [
        Plane(name="PV1 øst", kwp=2.0, tilt=35, azimuth=-90),
        Plane(name="PV2 syd", kwp=4.0, tilt=35, azimuth=0),
    ])
    # Plan with only this share of the forecast, so a cloudier day than forecast
    # doesn't leave the battery empty for the evening peak.
    solar_factor: float = Field(0.7, ge=0.2, le=1.0)

    # Battery and house
    battery_kwh: float = Field(7.5, gt=0, le=100)
    # Max battery charge power (from solar and grid) and max discharge power. They differ on
    # most inverters: check charging during the first grid charge, discharging at an evening peak.
    charge_power_kw: float = Field(4.0, gt=0, le=30)
    discharge_power_kw: float = Field(4.0, gt=0, le=30)
    # Used per hour until the app has learned your consumption (needs about 3 days of data).
    default_daily_kwh: float = Field(30, gt=0, le=200)
    # Main-fuse guard: no grid charging if it would take total grid import above this.
    # 3x25 A ≈ 17 kW, 3x20 A ≈ 13.8 kW. Empty = off.
    max_grid_import_kw: float | None = Field(13.0, gt=0, le=100)

    # State-of-charge guards
    charge_stop_soc: int = Field(90, ge=10, le=100)
    reserve_soc: int = Field(20, ge=0, le=90)
    soc_hysteresis: int = Field(5, ge=1, le=20)

    # Max register writes per local day. Writes that switch grid charging OFF are always allowed.
    write_budget: int = Field(12, ge=2, le=200)

    @model_validator(mode="before")
    @classmethod
    def _migrate(cls, data):
        # Before 0.3: `supplier_addon` in kr/kWh excl. VAT.
        if isinstance(data, dict) and "supplier_addon" in data and "supplier_ore" not in data:
            data = {**data, "supplier_ore": round(float(data.pop("supplier_addon") or 0) * 125, 2)}
        # Before 0.4: one `battery_power_kw` for both directions.
        if isinstance(data, dict) and "battery_power_kw" in data:
            data = dict(data)
            kw = data.pop("battery_power_kw")
            data.setdefault("charge_power_kw", kw)
            data.setdefault("discharge_power_kw", kw)
        return data

    @property
    def has_location(self) -> bool:
        return self.latitude is not None and self.longitude is not None

    @model_validator(mode="after")
    def _soc_order(self) -> "UserConfig":
        if self.reserve_soc >= self.charge_stop_soc:
            raise ValueError("reserve_soc skal være lavere end charge_stop_soc")
        return self


class ConfigStore:
    def __init__(self, path: Path):
        self.path = path
        self.config = self._load()

    def _load(self) -> UserConfig:
        if self.path.exists():
            return UserConfig.model_validate(json.loads(self.path.read_text("utf-8")))
        return UserConfig()

    def save(self, config: UserConfig) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(config.model_dump_json(indent=2), "utf-8")
        tmp.replace(self.path)
        self.config = config
