"""Eloverblik charges. The response mirrors a real household with electric heating and
solar (main meter, grid-tariff meter, D14 child meter); the IDs are made up."""
import asyncio
import json
import stat
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
import pytest

from app.config import UserConfig
from app.eloverblik import Eloverblik, EloverblikError, parse_charge_links
from app.tariffs import ENERGINET_GLN, VAT, TariffService

TZ = ZoneInfo("Europe/Copenhagen")
GRID_GLN = "5790000392261"
MAIN, NET, D14 = "571313100000000001", "571313100000000002", "571313100000000003"
DAY = datetime(2026, 12, 4, tzinfo=TZ)              # local midnight
TOKEN = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ0ZXN0In0.c2lnbmF0dXJlLXBhcnQ"

# TREFOR-like Nettarif C: 00-06 low, 06-17 mid, 17-21 peak, 21-24 mid
C_PRICES = [0.0429] * 6 + [0.1288] * 11 + [0.3863] * 4 + [0.1288] * 3


def iso(t):
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def info(owner, code, typ, resolution, points, name, tax=False):
    return {"chargeIdentifier": {"owner": owner, "code": code, "type": typ}, "taxIndicator": tax,
            "resolution": resolution, "pricingCategory": None,
            "chargeInformationPeriods": [{"name": name, "description": "", "from": iso(DAY - timedelta(days=300)),
                                          "to": None, "vatClassification": "D02"}],
            "chargeSeriesPoints": points}


def daily(price, days=3):
    return [{"from": iso(DAY + timedelta(days=d)), "to": iso(DAY + timedelta(days=d + 1)), "price": price}
            for d in range(days)]


def hourly(prices, days=3):
    return [{"from": iso(DAY + timedelta(days=d, hours=h)), "to": iso(DAY + timedelta(days=d, hours=h + 1)),
             "price": prices[h]} for d in range(days) for h in range(24)]


def link(mp, owner, code, typ):
    return {"meteringPointId": mp, "chargeIdentifier": {"owner": owner, "code": code, "type": typ},
            "chargeLinkPeriods": [{"factor": 1, "from": iso(DAY - timedelta(days=300)), "to": None}]}


CHARGES = {"result": {
    "results": [
        {"meteringPointId": MAIN, "error": None, "chargeLinks": [
            link(MAIN, ENERGINET_GLN, "41004", "D01"),
            link(MAIN, ENERGINET_GLN, "41000", "D03"),
            link(MAIN, ENERGINET_GLN, "40000", "D03"),
            link(MAIN, ENERGINET_GLN, "EA-002", "D03")]},
        {"meteringPointId": NET, "error": None, "chargeLinks": [
            link(NET, GRID_GLN, "E-86", "D01"),
            link(NET, GRID_GLN, "C", "D03")]},
        {"meteringPointId": D14, "error": None, "chargeLinks": [
            link(D14, ENERGINET_GLN, "EA-003", "D03"),
            link(D14, ENERGINET_GLN, "EA-001", "D03")]},
    ],
    "chargeInformations": [
        info(ENERGINET_GLN, "41004", "D01", "P1M", [{"from": iso(DAY), "to": iso(DAY + timedelta(days=31)), "price": 15.58}], "TSO - System Abonnement"),
        info(ENERGINET_GLN, "41000", "D03", "P1D", daily(0.072), "Systemtarif"),
        info(ENERGINET_GLN, "40000", "D03", "P1D", daily(0.043), "Transmissions nettarif"),
        info(ENERGINET_GLN, "EA-002", "D03", "P1D", daily(0.008), "Reduceret elafgift", tax=True),
        info(ENERGINET_GLN, "EA-001", "D03", "P1D", daily(0.008), "Elafgift", tax=True),
        info(ENERGINET_GLN, "EA-003", "D03", "P1D", daily(-0.008), "Negativt reduceret elafgift", tax=True),
        info(GRID_GLN, "E-86", "D01", "P1M", [{"from": iso(DAY), "to": iso(DAY + timedelta(days=31)), "price": 45}], "Net abo C egenproducent"),
        info(GRID_GLN, "C", "D03", "PT1H", hourly(C_PRICES), "Nettarif C"),
    ]}}

METERING_POINTS = {"result": [
    {"meteringPointId": MAIN, "isMovedOut": False, "childMeteringPoints": [
        {"parentMeteringPointId": MAIN, "meteringPointId": D14, "typeOfMP": "D14"}]},
    {"meteringPointId": NET, "isMovedOut": False, "childMeteringPoints": []},
]}


def mock(calls, token_status=200, charges=CHARGES):
    def handler(request):
        calls.append((request.method, request.url.path, request.headers.get("authorization"),
                      request.content))
        path = request.url.path
        if path.endswith("/token"):
            if token_status != 200:
                return httpx.Response(token_status)
            return httpx.Response(200, json={"result": "ACCESS"})
        assert request.headers["authorization"] == "Bearer ACCESS"
        if path.endswith("/meteringpoints/meteringpoints"):
            return httpx.Response(200, json=METERING_POINTS)
        if path.endswith("/getchargelinkswithcharges"):
            return httpx.Response(200, json=charges)
        return httpx.Response(404)
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def elo(tmp_path, calls, **kw):
    e = Eloverblik(tmp_path / "eloverblik.token", client=mock(calls, **kw))
    e.set_token(TOKEN)
    return e


def utc_of_local(hour, day=0):
    return (DAY + timedelta(days=day, hours=hour)).astimezone(timezone.utc)


def test_parse_keeps_per_kwh_charges_once():
    series, errors = parse_charge_links(CHARGES)
    assert not errors
    assert sorted(s.code for s in series) == ["40000", "41000", "C", "EA-001", "EA-002", "EA-003"]


def test_buy_price_from_own_charges(tmp_path):
    calls = []
    svc = TariffService(TZ, eloverblik=elo(tmp_path, calls))
    cfg = UserConfig(supplier_ore=6.25)        # 0.05 kr excl. VAT
    asyncio.run(svc.refresh(cfg, utc_of_local(8)))
    assert svc.elo_error is None and svc.source_at(utc_of_local(17)) == "eloverblik"
    peak = svc.breakdown(utc_of_local(17), cfg)
    assert peak["grid"] == pytest.approx(0.3863)
    assert peak["energinet"] == pytest.approx(0.115)
    assert peak["tax"] == pytest.approx(0.008)           # EA-002, EA-001 and EA-003 cancel
    assert svc.buy_price(utc_of_local(17), 1.0, cfg) == pytest.approx((1.0 + 0.05 + 0.3863 + 0.115 + 0.008) * (1 + VAT))
    assert svc.breakdown(utc_of_local(3, day=1), cfg)["grid"] == pytest.approx(0.0429)   # tomorrow too
    # the query asked for all three meters (child included) from local midnight, 3 days
    body = json.loads(calls[-1][3])
    assert [q["meteringPointId"] for q in body["query"]] == [MAIN, D14, NET]
    assert body["query"][0]["from"] == "2026-12-03T23:00:00Z" and body["query"][0]["to"] == "2026-12-06T23:00:00Z"
    assert calls[0][2] == f"Bearer {TOKEN}"               # refresh token only on /token


def test_cached_for_six_hours_and_access_token_reused(tmp_path):
    calls = []
    svc = TariffService(TZ, eloverblik=elo(tmp_path, calls))
    asyncio.run(svc.refresh(UserConfig(), utc_of_local(8)))
    asyncio.run(svc.refresh(UserConfig(), utc_of_local(9)))
    assert len(calls) == 3
    asyncio.run(svc.refresh(UserConfig(), utc_of_local(15)))
    assert [c[1].rsplit("/", 1)[-1] for c in calls[3:]] == ["getchargelinkswithcharges"]


def test_rejected_token_falls_back_to_public_or_flat(tmp_path):
    calls = []
    svc = TariffService(TZ, eloverblik=elo(tmp_path, calls, token_status=401))
    cfg = UserConfig(buy_addon=0.6)
    asyncio.run(svc.refresh(cfg, utc_of_local(8)))
    assert "udløbet" in svc.elo_error
    assert svc.buy_price(utc_of_local(17), 1.0, cfg) == 1.6
    assert svc.source_at(utc_of_local(17)) is None


def test_hours_outside_the_fetched_interval_are_not_guessed(tmp_path):
    calls = []
    svc = TariffService(TZ, eloverblik=elo(tmp_path, calls))
    asyncio.run(svc.refresh(UserConfig(), utc_of_local(8)))
    assert svc.breakdown(utc_of_local(12, day=5), UserConfig()) is None


def test_token_storage(tmp_path):
    e = Eloverblik(tmp_path / "eloverblik.token")
    assert not e.configured
    with pytest.raises(ValueError):
        e.set_token("not a token")
    e.set_token(f"  {TOKEN}\n")
    assert e.refresh_token == TOKEN
    assert stat.S_IMODE((tmp_path / "eloverblik.token").stat().st_mode) == 0o600
    e.clear_token()
    assert not e.configured
    assert Eloverblik(tmp_path / "x", env_token=TOKEN).from_env_only


def test_charges_without_token_raise(tmp_path):
    with pytest.raises(EloverblikError):
        asyncio.run(Eloverblik(tmp_path / "t", client=mock([])).charges(DAY, DAY + timedelta(days=1)))


def test_public_price_list_only_fetched_as_fallback(tmp_path):
    calls, public = [], []

    def handler(request):
        public.append(request)
        return httpx.Response(500)
    svc = TariffService(TZ, client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
                        eloverblik=elo(tmp_path, calls))
    cfg = UserConfig(grid_gln=GRID_GLN, grid_tariff_code="C")
    asyncio.run(svc.refresh(cfg, utc_of_local(8)))
    assert not public and svc.source_at(utc_of_local(17)) == "eloverblik"
