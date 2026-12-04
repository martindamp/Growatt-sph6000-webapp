"""Your own charges from DataHub, through the Eloverblik customer API.

You create a *refresh token* at eloverblik.dk (Datadeling → Opret token, valid up to a
year). The app swaps it for a 24-hour access token (GET /token, max 2 calls a minute)
and asks `getchargelinkswithcharges` for every charge linked to your metering points
over an interval, with a price series per charge (kr/kWh excl. VAT; PT1H, P1D or PT15M).

The per-kWh price of a bought kWh in hour t is the sum of the distinct per-kWh charges
linked at t across all your metering points. A household with electric heating gets e.g.
EA-002 on the main meter and EA-001 + EA-003 (which cancel) on the D14 child meter.
Monthly subscriptions don't depend on when you use power and are left out.

The refresh token is a key to your meter data: it lives in DATA_DIR/eloverblik.token
(mode 600) or the ELOVERBLIK_TOKEN environment variable, is never returned by the web
API and never logged.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

BASE = "https://api.eloverblik.dk/customerapi/api"
ACCESS_TTL = timedelta(hours=23)          # the access token lives 24 h
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+$")
HOUR = timedelta(hours=1)
_NOT_PER_KWH = {"D01", "D02", "SUBSCRIPTION", "FEE"}


class EloverblikError(Exception):
    pass


def valid_token(token: str) -> bool:
    return 20 < len(token) < 8000 and bool(_TOKEN_RE.match(token))


def _dt(value: str) -> datetime:
    t = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


@dataclass
class ChargeSeries:
    owner: str                     # GLN of the charge owner
    code: str
    name: str
    tax: bool
    points: list[tuple[datetime, datetime, float]] = field(default_factory=list)
    links: list[tuple[datetime, datetime | None, int]] = field(default_factory=list)
    meters: set[str] = field(default_factory=set)

    def price_at(self, t: datetime) -> float | None:
        """Mean price over [t, t+1h), weighted by overlap; None if no point covers t."""
        end = t + HOUR
        total = weight = 0.0
        for a, b, price in self.points:
            overlap = (min(b, end) - max(a, t)).total_seconds()
            if overlap > 0:
                total += price * overlap
                weight += overlap
        return total / weight if weight else None

    def factor_at(self, t: datetime) -> int:
        """Quantity factor of the link in force at t (0 = not linked then)."""
        for a, b, factor in self.links:
            if a <= t and (b is None or t < b):
                return factor
        return 0


def parse_charge_links(payload: dict) -> tuple[list[ChargeSeries], list[str]]:
    """getchargelinkswithcharges response -> per-kWh charge series, and per-meter errors."""
    result = payload.get("result") or {}
    errors = [f"{r.get('meteringPointId')}: {r['error']}"
              for r in result.get("results") or [] if r.get("error")]
    infos: dict[tuple[str, str, str], dict] = {}
    for info in result.get("chargeInformations") or []:
        ident = info.get("chargeIdentifier") or {}
        infos[(ident.get("owner"), ident.get("code"), ident.get("type"))] = info

    series: dict[tuple[str, str], ChargeSeries] = {}
    for r in result.get("results") or []:
        for link in r.get("chargeLinks") or []:
            ident = link.get("chargeIdentifier") or {}
            key = (ident.get("owner"), ident.get("code"), ident.get("type"))
            info = infos.get(key)
            if info is None or str(ident.get("type", "")).upper() in _NOT_PER_KWH:
                continue
            if str(info.get("resolution", "")).upper() == "P1M":
                continue  # monthly subscription
            s = series.get(key[:2])
            if s is None:
                periods = info.get("chargeInformationPeriods") or [{}]
                s = ChargeSeries(owner=key[0] or "", code=key[1] or "",
                                 name=periods[-1].get("name") or key[1] or "",
                                 tax=bool(info.get("taxIndicator")) or str(key[1]).startswith("EA-"))
                s.points = [(_dt(p["from"]), _dt(p["to"]), float(p["price"]))
                            for p in info.get("chargeSeriesPoints") or []
                            if p.get("price") is not None]
                series[key[:2]] = s
            s.meters.add(link.get("meteringPointId") or r.get("meteringPointId") or "")
            for p in link.get("chargeLinkPeriods") or []:
                s.links.append((_dt(p["from"]), _dt(p["to"]) if p.get("to") else None,
                                int(p.get("factor") or 1)))
    return list(series.values()), errors


@dataclass
class Eloverblik:
    token_file: Path
    env_token: str | None = None
    client: httpx.AsyncClient | None = None
    _access: str | None = None
    _access_at: datetime | None = None
    metering_points: list[str] = field(default_factory=list)

    @classmethod
    def from_env(cls, data_dir: Path) -> "Eloverblik":
        return cls(data_dir / "eloverblik.token", os.environ.get("ELOVERBLIK_TOKEN") or None)

    # --- the refresh token ------------------------------------------------------
    @property
    def refresh_token(self) -> str | None:
        if self.token_file.exists():
            return self.token_file.read_text("utf-8").strip() or None
        return self.env_token

    @property
    def configured(self) -> bool:
        return self.refresh_token is not None

    @property
    def from_env_only(self) -> bool:
        return not self.token_file.exists() and self.env_token is not None

    def set_token(self, token: str) -> None:
        token = token.strip()
        if not valid_token(token):
            raise ValueError("Det ligner ikke en token fra eloverblik.dk (tre dele adskilt af punktum).")
        tmp = self.token_file.with_suffix(".tmp")
        tmp.write_text(token, "utf-8")
        tmp.chmod(0o600)
        tmp.replace(self.token_file)
        self._forget()

    def clear_token(self) -> None:
        self.token_file.unlink(missing_ok=True)
        self._forget()

    def _forget(self) -> None:
        self._access = self._access_at = None
        self.metering_points = []

    # --- API ------------------------------------------------------------------
    async def _request(self, client: httpx.AsyncClient, method: str, path: str, bearer: str,
                       json: dict | None = None) -> dict:
        resp = await client.request(method, f"{BASE}{path}", json=json,
                                    headers={"Authorization": f"Bearer {bearer}",
                                             "api-version": "1.0"})
        if resp.status_code in (401, 403):
            self._access = None
            raise EloverblikError("Eloverblik afviste token – er den udløbet? Opret en ny på eloverblik.dk.")
        if resp.status_code == 429:
            raise EloverblikError("Eloverblik: for mange kald – prøver igen senere.")
        if resp.status_code == 503:
            raise EloverblikError("DataHub er ikke tilgængelig lige nu (503).")
        resp.raise_for_status()
        return resp.json()

    async def _access_token(self, client: httpx.AsyncClient, now: datetime) -> str:
        if self._access and self._access_at and now - self._access_at < ACCESS_TTL:
            return self._access
        refresh = self.refresh_token
        if not refresh:
            raise EloverblikError("Ingen Eloverblik-token.")
        body = await self._request(client, "GET", "/token", refresh)
        self._access, self._access_at = body.get("result"), now
        if not self._access:
            raise EloverblikError("Eloverblik gav ingen adgangstoken.")
        return self._access

    async def _metering_points(self, client: httpx.AsyncClient, access: str) -> list[str]:
        body = await self._request(client, "GET", "/meteringpoints/meteringpoints", access)
        ids: list[str] = []
        for mp in body.get("result") or []:
            if mp.get("isMovedOut"):
                continue
            ids.append(mp["meteringPointId"])
            ids += [c["meteringPointId"] for c in mp.get("childMeteringPoints") or []
                    if c.get("meteringPointId")]
        return list(dict.fromkeys(ids))

    async def charges(self, start: datetime, end: datetime,
                      now: datetime | None = None) -> tuple[list[ChargeSeries], list[str]]:
        now = now or datetime.now(timezone.utc)
        client = self.client or httpx.AsyncClient(timeout=60, headers={"User-Agent": "growatt-control"})
        try:
            access = await self._access_token(client, now)
            if not self.metering_points:
                self.metering_points = await self._metering_points(client, access)
            if not self.metering_points:
                raise EloverblikError("Ingen målepunkter knyttet til din token. Tilføj dem på eloverblik.dk.")
            iso = lambda t: t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731
            body = await self._request(client, "POST", "/meteringpoints/meteringpoint/getchargelinkswithcharges",
                                       access, json={"query": [
                                           {"meteringPointId": mp, "from": iso(start), "to": iso(end)}
                                           for mp in self.metering_points]})
            return parse_charge_links(body)
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            raise EloverblikError(f"Kunne ikke hente fra Eloverblik: {type(exc).__name__}") from None
        finally:
            if self.client is None:
                await client.aclose()
