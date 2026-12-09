"""Grid tariffs, Energinet's tariffs and electricity tax from Energi Data Service.

Dataset `DatahubPricelist` (public, no login). Each record is one charge valid from
`ValidFrom` to `ValidTo` (Danish local time) with `Price1`..`Price24` for the local
hours 00..23 (kr/kWh excl. VAT); a missing PriceN means the same as Price1. Energinet's
tariffs and the electricity tax are `P1D`: one price per kWh all day, in Price1.

What you pay for a kWh bought in a given hour:

    (spot + supplier add-on + grid tariff + Energinet tariffs + electricity tax) × 1.25

The supplier's own add-on is in no public register: it comes from the settings, in øre/kWh
incl. VAT as the contract states it. A monthly subscription doesn't depend on when you use
power, so it plays no part in the plan.

Sources, best first: your own charges from DataHub via Eloverblik (`eloverblik.py`, needs
a token you create), this public price list for the grid company chosen in the settings,
and finally a flat add-on.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from .config import UserConfig
from .eloverblik import ChargeSeries, Eloverblik, EloverblikError
from .prices import EDS_GATE, rate_limit_wait

API_URL = "https://api.energidataservice.dk/dataset/DatahubPricelist"
ENERGINET_GLN = "5790000432752"
# Transmission tariff, system tariff, electricity tax (household rate)
ENERGINET_CODES = ("40000", "41000", "EA-001")
PUBLIC_STORE_KEY = "tariffs_public"
VAT = 0.25
REFRESH = timedelta(hours=6)
COMPANIES_REFRESH = timedelta(days=1)

# Words in a tariff's note that mark it as not the plain consumption tariff of a household.
_NOT_PLAIN = ("rabat", "rådighed", "indfødning", "aftagepligt", "skabelon", "flex",
              "produktion", "effekt", "regional", "transport", "egenproducent", "samplaceret")


@dataclass(frozen=True)
class Charge:
    valid_from: datetime        # local, aware
    valid_to: datetime | None
    prices: tuple[float, ...]   # 24 kr/kWh excl. VAT, index = local hour

    def covers(self, t: datetime) -> bool:
        return self.valid_from <= t and (self.valid_to is None or t < self.valid_to)


def parse_charges(records: list[dict], tz: ZoneInfo) -> dict[str, list[Charge]]:
    """Records -> {ChargeTypeCode: charges, newest first}."""
    out: dict[str, list[Charge]] = {}
    for r in records:
        if r.get("ResolutionDuration", "PT1H") not in ("PT1H", "P1D") or r.get("Price1") is None:
            continue
        if r.get("ResolutionDuration") == "P1D":
            r = {k: v for k, v in r.items() if not (k.startswith("Price") and k != "Price1")}
        p1 = float(r["Price1"])
        prices = tuple(float(r.get(f"Price{i}") if r.get(f"Price{i}") is not None else p1)
                       for i in range(1, 25))
        vt = r.get("ValidTo")
        out.setdefault(r["ChargeTypeCode"], []).append(Charge(
            datetime.fromisoformat(r["ValidFrom"]).replace(tzinfo=tz),
            datetime.fromisoformat(vt).replace(tzinfo=tz) if vt else None,
            prices))
    for charges in out.values():
        charges.sort(key=lambda c: c.valid_from, reverse=True)
    return out


def price_at(charges: list[Charge], t: datetime, tz: ZoneInfo) -> float | None:
    local = t.astimezone(tz)
    for c in charges:
        if c.covers(local):
            return c.prices[local.hour]
    return None


def plain_tariffs(records: list[dict], now: datetime) -> list[dict]:
    """Grid companies and their tariffs valid now, plain household C tariff first."""
    naive = now.astimezone(ZoneInfo("Europe/Copenhagen")).replace(tzinfo=None).isoformat()
    companies: dict[str, dict] = {}
    for r in records:
        owner, note = r.get("ChargeOwner"), (r.get("Note") or "").replace("\n", " ").strip()
        if not owner or r.get("GLN_Number") == ENERGINET_GLN:
            continue
        if not (r["ValidFrom"] <= naive and (r.get("ValidTo") is None or r["ValidTo"] > naive)):
            continue
        lower = note.lower()
        if "nettarif" not in lower and "tarif" not in lower:
            continue
        c = companies.setdefault(r["GLN_Number"], {"gln": r["GLN_Number"], "name": owner.strip(),
                                                  "tariffs": {}})
        c["tariffs"][r["ChargeTypeCode"]] = note
    out = []
    for c in companies.values():
        def rank(item):
            code, note = item
            lower = note.lower()
            plain_c = " c" in f" {lower}" or lower.startswith("c") or "c-" in lower
            return (not plain_c, any(w in lower for w in _NOT_PLAIN), "time" in lower, code)
        tariffs = sorted(c["tariffs"].items(), key=rank)
        out.append({"gln": c["gln"], "name": c["name"],
                    "tariffs": [{"code": k, "note": v} for k, v in tariffs]})
    return sorted(out, key=lambda c: c["name"].lower())


def supplier_excl_vat(cfg: UserConfig) -> float:
    """The supplier's add-on (øre incl. VAT in the settings) as kr/kWh excl. VAT."""
    return cfg.supplier_ore / 100 / (1 + VAT)


@dataclass
class TariffService:
    tz: ZoneInfo
    client: httpx.AsyncClient | None = None
    grid: list[Charge] = field(default_factory=list)
    energinet: dict[str, list[Charge]] = field(default_factory=dict)
    fetched_at: datetime | None = None
    error: str | None = None
    companies: list[dict] = field(default_factory=list)
    companies_at: datetime | None = None
    _key: tuple | None = None
    _retry_after: datetime | None = None
    eloverblik: Eloverblik | None = None
    elo_series: list[ChargeSeries] = field(default_factory=list)
    elo_fetched_at: datetime | None = None
    elo_error: str | None = None
    elo_meter_errors: list[str] = field(default_factory=list)
    _elo_retry: datetime | None = None
    # app.store.Store: the last public price list survives restarts. Tariffs change a few
    # times a year, so a stale copy is far better than falling back to "spot only".
    store: Any = None
    _loaded: bool = False

    @property
    def stamp(self) -> tuple:
        """Changes whenever new tariff data arrives (part of the plan's cache key)."""
        return (self.fetched_at, self.elo_fetched_at)

    def _client(self) -> httpx.AsyncClient:
        return self.client or httpx.AsyncClient(timeout=30, headers={"User-Agent": "growatt-control"})

    async def _get(self, client: httpx.AsyncClient, params: dict) -> list[dict]:
        await EDS_GATE.wait()
        resp = await client.get(API_URL, params=params)
        resp.raise_for_status()
        return resp.json().get("records", [])

    async def refresh(self, cfg: UserConfig, now: datetime | None = None, force: bool = False) -> None:
        now = now or datetime.now(timezone.utc)
        await self._refresh_eloverblik(now, force)
        if not self.elo_series:  # the public price list is only the fallback
            await self._refresh_public(cfg, now)

    async def _refresh_eloverblik(self, now: datetime, force: bool = False) -> None:
        if self.eloverblik is None or not self.eloverblik.configured:
            self.elo_series, self.elo_fetched_at, self.elo_error, self.elo_meter_errors = [], None, None, []
            return
        if not force:
            if self.elo_fetched_at and now - self.elo_fetched_at < REFRESH:
                return
            if self._elo_retry and now < self._elo_retry:
                return
        local = now.astimezone(self.tz)
        start = local.replace(hour=0, minute=0, second=0, microsecond=0)
        try:
            series, errors = await self.eloverblik.charges(start, start + timedelta(days=3), now)
        except EloverblikError as exc:
            self.elo_error, self._elo_retry = str(exc), now + timedelta(minutes=15)
            return
        self.elo_meter_errors = errors
        if not series:
            self.elo_error, self._elo_retry = "Eloverblik gav ingen tariffer for dine målepunkter.", now + timedelta(hours=1)
            return
        self.elo_series, self.elo_fetched_at, self.elo_error, self._elo_retry = series, now, None, None

    def _load_cached(self, key: tuple) -> None:
        self._loaded = True
        saved = self.store.get(PUBLIC_STORE_KEY) if self.store else None
        if not saved or tuple(saved.get("key") or ()) != key:
            return
        self.grid = parse_charges(saved["grid"], self.tz).get(key[1], [])
        self.energinet = parse_charges(saved["tso"], self.tz)
        self._key, self.fetched_at = key, datetime.fromisoformat(saved["fetched_at"])

    async def _refresh_public(self, cfg: UserConfig, now: datetime) -> None:
        key = (cfg.grid_gln, cfg.grid_tariff_code)
        if not all(key):
            self.grid, self.energinet, self.fetched_at, self.error, self._key = [], {}, None, None, None
            return
        if not self._loaded:
            self._load_cached(key)
        if key == self._key and self.fetched_at and now - self.fetched_at < REFRESH:
            return
        if key == self._key and self._retry_after and now < self._retry_after:
            return
        client = self._client()
        try:
            # One call for both: the rate limit is tight, and half an answer is no use.
            records = await self._get(client, {
                "filter": json.dumps({"GLN_Number": [cfg.grid_gln, ENERGINET_GLN],
                                      "ChargeTypeCode": [cfg.grid_tariff_code, *ENERGINET_CODES]}),
                "sort": "ValidFrom desc", "limit": "100"})
            grid = [r for r in records if r.get("GLN_Number") == cfg.grid_gln
                    and r.get("ChargeTypeCode") == cfg.grid_tariff_code]
            tso = [r for r in records if r.get("GLN_Number") == ENERGINET_GLN]
        except (httpx.HTTPError, ValueError) as exc:
            resp = getattr(exc, "response", None)
            if key != self._key:  # another grid company: the old tariffs don't apply
                self.grid, self.energinet, self.fetched_at = [], {}, None
            self._key, self._retry_after = key, now + rate_limit_wait(resp, timedelta(minutes=15))
            status = getattr(resp, "status_code", None)
            if self.grid:
                self.error = None  # keep using the last tariffs; they are valid for months
            else:
                self.error = ("Kunne ikke hente tariffer fra Energi Data Service"
                              + (f" (HTTP {status})." if status else f" ({type(exc).__name__}).")
                              + " Prøver igen snart.")
            return
        finally:
            if self.client is None:
                await client.aclose()
        self.grid = parse_charges(grid, self.tz).get(cfg.grid_tariff_code, [])
        self.energinet = parse_charges(tso, self.tz)
        self._key, self.fetched_at, self._retry_after = key, now, None
        if self.store and self.grid:
            self.store.put(PUBLIC_STORE_KEY, {"key": list(key), "grid": grid, "tso": tso,
                                              "fetched_at": now.isoformat()})
        self.error = None if self.grid else "Netselskabets tarif blev ikke fundet – tjek valget under Indstillinger."

    async def load_companies(self, now: datetime | None = None) -> list[dict]:
        now = now or datetime.now(timezone.utc)
        if self.companies and self.companies_at and now - self.companies_at < COMPANIES_REFRESH:
            return self.companies
        client = self._client()
        try:
            # ValidFrom >= start: two years back catches every tariff still in force.
            records = await self._get(client, {
                "start": "StartOfYear-P2Y",
                "filter": json.dumps({"ChargeType": ["D03"]}),
                "columns": "ChargeOwner,GLN_Number,ChargeTypeCode,Note,ValidFrom,ValidTo",
                "limit": "0"})
        finally:
            if self.client is None:
                await client.aclose()
        self.companies, self.companies_at = plain_tariffs(records, now), now
        return self.companies

    def _eloverblik_parts(self, t: datetime) -> dict[str, float] | None:
        parts = {"grid": 0.0, "energinet": 0.0, "tax": 0.0}
        found = False
        for s in self.elo_series:
            factor = s.factor_at(t)
            price = s.price_at(t) if factor else None
            if price is None:
                continue
            found = True
            kind = "tax" if s.tax else "energinet" if s.owner == ENERGINET_GLN else "grid"
            parts[kind] += price * factor
        return parts if found else None

    def source_at(self, t: datetime) -> str | None:
        if self._eloverblik_parts(t) is not None:
            return "eloverblik"
        if self.grid and price_at(self.grid, t, self.tz) is not None:
            return "offentlig"
        return None

    def breakdown(self, t: datetime, cfg: UserConfig) -> dict[str, float] | None:
        """kr/kWh excl. VAT for hour `t`, or None if the tariffs aren't known."""
        parts = self._eloverblik_parts(t)
        if parts is not None:
            return {**parts, "supplier": supplier_excl_vat(cfg)}
        grid = price_at(self.grid, t, self.tz) if self.grid else None
        if grid is None:
            return None
        tso = {code: price_at(self.energinet.get(code, []), t, self.tz) or 0.0
               for code in ENERGINET_CODES}
        return {"grid": grid, "energinet": tso["40000"] + tso["41000"], "tax": tso["EA-001"],
                "supplier": supplier_excl_vat(cfg)}

    def buy_price(self, t: datetime, spot: float, cfg: UserConfig) -> float:
        """What a kWh bought in hour `t` costs (kr, incl. VAT)."""
        b = self.breakdown(t, cfg)
        if b is None:
            return spot + cfg.buy_addon
        return (spot + sum(b.values())) * (1 + VAT)
