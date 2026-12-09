import asyncio
import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx

from app.config import UserConfig
from app.tariffs import (
    ENERGINET_CODES,
    ENERGINET_GLN,
    TariffService,
    parse_charges,
    plain_tariffs,
    price_at,
    supplier_excl_vat,
)

TZ = ZoneInfo("Europe/Copenhagen")
GLN = "5790000705689"


def rec(code, valid_from, valid_to, prices, gln=GLN, owner="Radius Elnet A/S", note="Nettarif C"):
    # Energinet's charges and the tax come as one daily price (P1D), like the real data
    res = "P1D" if gln == ENERGINET_GLN else "PT1H"
    r = {"ChargeOwner": owner, "GLN_Number": gln, "ChargeType": "D03", "ChargeTypeCode": code,
         "Note": note, "ValidFrom": valid_from, "ValidTo": valid_to, "ResolutionDuration": res}
    for i in range(1, 25):
        r[f"Price{i}"] = prices[i - 1] if i <= len(prices) else None
    return r


# Radius C, winter 2026: 00-06 low, 06-17 mid, 17-21 peak, 21-24 mid
WINTER = [0.106] * 6 + [0.319] * 11 + [0.956] * 4 + [0.319] * 3
GRID = [rec("DT_C_01", "2026-10-01T00:00:00", "2027-01-01T00:00:00", WINTER),
        rec("DT_C_01", "2027-01-01T00:00:00", None, [0.2] * 24)]
TSO = [rec("40000", "2026-01-01T00:00:00", "2027-01-01T00:00:00", [0.05], ENERGINET_GLN, None, "Transmission"),
       rec("41000", "2026-01-01T00:00:00", "2027-01-01T00:00:00", [0.07], ENERGINET_GLN, None, "System"),
       rec("EA-001", "2026-01-01T00:00:00", "2028-01-01T00:00:00", [0.008], ENERGINET_GLN, None, "Elafgift")]


def utc(*a):
    return datetime(*a, tzinfo=timezone.utc)


def test_price_follows_local_hour_and_validity():
    charges = parse_charges(GRID, TZ)["DT_C_01"]
    assert price_at(charges, utc(2026, 12, 4, 16), TZ) == 0.956     # 17:00 local: peak
    assert price_at(charges, utc(2026, 12, 4, 4), TZ) == 0.106      # 05:00 local
    assert price_at(charges, utc(2026, 12, 31, 23), TZ) == 0.2      # 00:00 local, new period
    assert price_at(charges, utc(2026, 9, 1, 12), TZ) is None       # before any record


def test_missing_hour_prices_mean_price1():
    c = parse_charges([TSO[2]], TZ)["EA-001"]
    assert price_at(c, utc(2026, 12, 4, 17), TZ) == 0.008


def service():
    def handler(request):  # like Energi Data Service: every record matching the filter
        f = json.loads(request.url.params["filter"])
        records = [r for r in GRID + TSO if r["GLN_Number"] in f["GLN_Number"]
                   and r["ChargeTypeCode"] in f["ChargeTypeCode"]]
        return httpx.Response(200, json={"records": records})
    return TariffService(TZ, client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


def test_buy_price_adds_everything_and_vat():
    svc = service()
    cfg = UserConfig(grid_gln=GLN, grid_tariff_code="DT_C_01", supplier_ore=5.0)   # 0.04 kr excl. VAT
    asyncio.run(svc.refresh(cfg, utc(2026, 12, 4, 8)))
    assert svc.error is None
    peak = svc.buy_price(utc(2026, 12, 4, 16), 1.0, cfg)
    assert abs(peak - (1.0 + 0.04 + 0.956 + 0.05 + 0.07 + 0.008) * 1.25) < 1e-9
    night = svc.buy_price(utc(2026, 12, 4, 2), 1.0, cfg)
    assert peak - night > 1.0                                       # tariff makes the evening dear


def test_without_grid_company_flat_addon():
    svc = TariffService(TZ)
    cfg = UserConfig(buy_addon=0.6)
    asyncio.run(svc.refresh(cfg))                                   # no company: no calls
    assert svc.buy_price(utc(2026, 12, 4, 16), 1.0, cfg) == 1.6
    assert svc.breakdown(utc(2026, 12, 4, 16), cfg) is None


def test_fetch_error_falls_back_and_backs_off():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(503)
    svc = TariffService(TZ, client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    cfg = UserConfig(grid_gln=GLN, grid_tariff_code="DT_C_01", buy_addon=0.5)
    asyncio.run(svc.refresh(cfg, utc(2026, 12, 4, 8)))
    assert "HTTP 503" in svc.error and "http" not in svc.error.split("(")[0].lower() and svc.buy_price(utc(2026, 12, 4, 16), 1.0, cfg) == 1.5
    asyncio.run(svc.refresh(cfg, utc(2026, 12, 4, 8, 5)))
    assert len(calls) == 1


def test_company_list_puts_plain_c_tariff_first():
    now = utc(2026, 12, 4, 8)
    records = [
        rec("31ES_AHJS", "2026-10-01T00:00:00", None, [1], note="Effektbetaling A høj samplaceret"),
        rec("RAB_C", "2026-10-01T00:00:00", None, [1], note="Rabat Nettarif C"),
        rec("DT_C_01", "2026-10-01T00:00:00", "2027-01-01T00:00:00", [1]),
        rec("OLD_C", "2025-01-01T00:00:00", "2026-01-01T00:00:00", [1]),      # expired
        rec("40000", "2026-01-01T00:00:00", None, [1], ENERGINET_GLN, None, "Transmissions nettarif"),
    ]
    out = plain_tariffs(records, now)
    assert [c["name"] for c in out] == ["Radius Elnet A/S"]
    codes = [t["code"] for t in out[0]["tariffs"]]
    assert codes[0] == "DT_C_01" and "OLD_C" not in codes


def test_supplier_addon_is_entered_as_on_the_contract():
    cfg = UserConfig(supplier_ore=6.5)                    # "6,5 øre/kWh" incl. VAT
    assert abs(supplier_excl_vat(cfg) - 0.052) < 1e-12
    # settings saved before the change (kr excl. VAT) are converted
    assert UserConfig.model_validate({"supplier_addon": 0.052}).supplier_ore == 6.5


def test_tariffs_survive_restart_and_rate_limit(tmp_path):
    from app.store import Store
    store = Store(tmp_path / "t.db")
    cfg = UserConfig(grid_gln=GLN, grid_tariff_code="DT_C_01", buy_addon=0.0)
    svc = service()
    svc.store = store
    asyncio.run(svc.refresh(cfg, utc(2026, 12, 4, 8)))
    peak = svc.buy_price(utc(2026, 12, 4, 16), 1.0, cfg)

    calls = []
    def limited(request):
        calls.append(1)
        return httpx.Response(429, headers={"Retry-After": "28"})
    again = TariffService(TZ, client=httpx.AsyncClient(transport=httpx.MockTransport(limited)),
                          store=store)                       # restarted, EDS busy
    later = utc(2026, 12, 4, 20)                             # past REFRESH: it tries, gets 429
    asyncio.run(again.refresh(cfg, later))
    assert calls and again.error is None and again.source_at(utc(2026, 12, 4, 16)) == "offentlig"
    assert again.buy_price(utc(2026, 12, 4, 16), 1.0, cfg) == peak   # not "spot + 0"
    n = len(calls)
    asyncio.run(again.refresh(cfg, later + timedelta(seconds=20)))   # waits as asked
    assert len(calls) == n
    asyncio.run(again.refresh(cfg, later + timedelta(seconds=40)))
    assert len(calls) > n


def test_cached_tariffs_of_another_company_are_not_used(tmp_path):
    from app.store import Store
    store = Store(tmp_path / "t.db")
    svc = service()
    svc.store = store
    asyncio.run(svc.refresh(UserConfig(grid_gln=GLN, grid_tariff_code="DT_C_01"), utc(2026, 12, 4, 8)))
    other = UserConfig(grid_gln="5790000000000", grid_tariff_code="X", buy_addon=0.5)
    down = TariffService(TZ, client=httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: httpx.Response(503))), store=store)
    asyncio.run(down.refresh(other, utc(2026, 12, 4, 9)))
    assert down.source_at(utc(2026, 12, 4, 16)) is None and "503" in down.error


def test_one_call_fetches_grid_and_energinet():
    calls = []
    svc = service()
    inner = svc.client._transport.handler
    svc.client._transport.handler = lambda r: (calls.append(r), inner(r))[1]
    asyncio.run(svc.refresh(UserConfig(grid_gln=GLN, grid_tariff_code="DT_C_01"), utc(2026, 12, 4, 8)))
    assert len(calls) == 1 and svc.grid and set(svc.energinet) == set(ENERGINET_CODES)


def test_eds_gate_spaces_calls():
    import time
    from app.prices import EdsGate
    gate = EdsGate(spacing=0.2)

    async def three():
        t = time.monotonic()
        await asyncio.gather(gate.wait(), gate.wait(), gate.wait())
        return time.monotonic() - t

    assert 0.35 < asyncio.run(three()) < 0.6
