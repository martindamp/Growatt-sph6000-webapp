"""Settings: process environment (deployment) + config.json (user-editable from the UI).

Environment variables are for things that belong to the installation (where the
inverter is, the password, dry-run). Everything the user tunes from the web page
lives in config.json in DATA_DIR, validated by `UserConfig`.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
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
            modbus_host=os.environ.get("MODBUS_HOST", "mbusd"),
            modbus_port=int(os.environ.get("MODBUS_PORT", "5020")),
            modbus_device_id=int(os.environ.get("MODBUS_DEVICE_ID", "1")),
            app_password=password,
            price_area=area,
            dry_run=_env_bool("DRY_RUN", True),
            data_dir=Path(os.environ.get("DATA_DIR", "/data")),
            tz=ZoneInfo(os.environ.get("LOCAL_TZ", "Europe/Copenhagen")),
            settle_seconds=float(os.environ.get("SETTLE_SECONDS", "2")),
            tick_seconds=float(os.environ.get("TICK_SECONDS", "60")),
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


class UserConfig(BaseModel):
    windows: list[Window] = Field(default_factory=list)

    # Spot-price automation
    price_auto: bool = False
    # Compute and show what automation would do, but don't act on it.
    price_suggest_only: bool = True
    # Length of the cheapest contiguous block to charge from grid, in hours (0 = never).
    charge_hours: int = Field(3, ge=0, le=12)
    # Only charge if that block's average spot price is at or below this (kr/kWh, ex. fees).
    max_charge_price: float | None = Field(None, ge=-5, le=20)
    # "always": discharge allowed whenever not charging.
    # "expensive": discharge only in the N most expensive hours, hold the battery otherwise.
    discharge_mode: Literal["always", "expensive"] = "always"
    discharge_hours: int = Field(6, ge=1, le=24)

    # State-of-charge guards
    charge_stop_soc: int = Field(90, ge=10, le=100)
    reserve_soc: int = Field(20, ge=0, le=90)
    soc_hysteresis: int = Field(5, ge=1, le=20)

    # Max register writes per local day. Writes that switch grid charging OFF are always allowed.
    write_budget: int = Field(12, ge=2, le=200)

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
