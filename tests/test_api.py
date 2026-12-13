from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.modbus import SimTransport


def settings(tmp_path: Path, dry_run=True) -> Settings:
    return Settings(modbus_host="sim", modbus_port=0, modbus_device_id=1,
                    app_password="hemmelig123", price_area="DK1", dry_run=dry_run,
                    data_dir=tmp_path, tz=ZoneInfo("Europe/Copenhagen"),
                    settle_seconds=0, tick_seconds=3600)


@pytest.fixture
def client(tmp_path):
    sim = SimTransport()
    app = create_app(settings(tmp_path), transport=sim)
    with TestClient(app) as c:
        c.sim = sim
        yield c


def login(c):
    assert c.post("/api/login", json={"password": "hemmelig123"}).status_code == 200
    assert c.get("/api/session").json() == {"auth": True}


def test_requires_login(client):
    assert client.get("/api/session").json() == {"auth": False}
    assert client.get("/api/status").status_code == 401
    assert client.post("/api/login", json={"password": "forkert"}).status_code == 401
    assert client.get("/healthz").json() == {"ok": True}


def test_cookie_is_tamper_proof(client):
    client.cookies.set("gc_session", "9999999999.deadbeef")
    assert client.get("/api/status").status_code == 401


def test_override_in_dry_run_writes_nothing(client):
    login(client)
    st = client.get("/api/status").json()
    assert st["dry_run"] is True and st["inverter"]["state"] == "NORMAL"
    st = client.post("/api/override", json={"state": "CHARGE", "minutes": 60}).json()
    assert st["inverter"]["state"] == "CHARGE"
    assert st["decision"]["source"] == "manuel"
    assert client.sim.writes == []
    log = client.get("/api/log").json()
    assert any(e["kind"] == "dry-write" and e["register"] == 1092 for e in log)
    st = client.delete("/api/override").json()
    assert st["inverter"]["state"] == "NORMAL"


def test_config_validation_and_save(client):
    login(client)
    cfg = client.get("/api/config").json()
    cfg["reserve_soc"] = 95
    r = client.put("/api/config", json=cfg)
    assert r.status_code == 422 and "reserve_soc" in r.json()["detail"]
    cfg["reserve_soc"] = 15
    cfg["windows"] = [{"days": [0, 1, 2, 3, 4], "start": "17:00", "end": "20:00", "state": "HOLD"}]
    assert client.put("/api/config", json=cfg).status_code == 200
    assert client.get("/api/config").json()["windows"][0]["start"] == "17:00"


def test_live_mode_writes_to_inverter(tmp_path):
    sim = SimTransport()
    app = create_app(settings(tmp_path, dry_run=False), transport=sim)
    with TestClient(app) as c:
        login(c)
        c.post("/api/override", json={"state": "HOLD"})
        assert sim.writes == [(1102, 1)]


def test_static_page_served(client):
    r = client.get("/")
    assert r.status_code == 200 and "<html" in r.text.lower()


def test_plan_endpoint(client, monkeypatch):
    login(client)
    from datetime import datetime, timedelta, timezone
    app = client.app
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)

    async def no_fetch(*a, **k):
        return None
    monkeypatch.setattr(app.state.prices, "refresh", no_fetch)
    from app.prices import HourPrice
    app.state.prices.hours = [HourPrice(now - timedelta(hours=30) + timedelta(hours=i),
                                        2.0 if i % 24 < 12 else 0.5) for i in range(40)]
    app.state.prices.fetched_at = now
    r = client.get("/api/plan").json()
    future = [h for h in r["hours"] if not h["past"]]
    assert future and all(h["state"] in ("NORMAL", "HOLD", "CHARGE") for h in future)
    assert future[-1]["start"] < (now + timedelta(hours=11)).astimezone(app.state.controller.tz).isoformat()
    assert all(h["state"] is None for h in r["hours"] if h["past"])
    assert r["solar_source"] == "ingen" and r["load_source"] == "standard"
    assert r["has_location"] is False and "summary" in r


def test_config_accepts_location_and_planes(client):
    login(client)
    cfg = client.get("/api/config").json()
    assert [p["azimuth"] for p in cfg["planes"]] == [-90, 0]
    cfg["latitude"], cfg["longitude"] = 55.4, 10.4
    cfg["planes"].append({"name": "vest", "kwp": 1.5, "tilt": 20, "azimuth": 90})
    assert client.put("/api/config", json=cfg).status_code == 200
    cfg["latitude"] = 40.0
    r = client.put("/api/config", json=cfg)
    assert r.status_code == 422 and "latitude" in r.json()["detail"]


def test_eloverblik_token_is_write_only(client):
    from tests.test_eloverblik import CHARGES, TOKEN, mock
    login(client)
    calls = []
    client.app.state.eloverblik.client = mock(calls, charges=CHARGES)
    assert client.get("/api/eloverblik").json()["configured"] is False
    assert client.put("/api/eloverblik/token", json={"token": "x" * 30}).status_code == 422
    r = client.put("/api/eloverblik/token", json={"token": TOKEN})
    assert r.status_code == 200 and TOKEN not in r.text
    st = client.get("/api/eloverblik").json()
    assert st["configured"] and len(st["metering_points"]) == 3 and TOKEN not in str(st)
    assert {c["code"] for c in st["charges"]} >= {"C", "41000", "EA-002"}
    assert TOKEN not in str(client.get("/api/config").json())
    assert all(TOKEN not in e["message"] for e in client.get("/api/log").json())
    assert client.delete("/api/eloverblik/token").json()["configured"] is False


def test_page_files_are_revalidated(client):
    """After a deploy the browser must not mix an old app.js with a new index.html."""
    for path in ("/", "/app.js", "/style.css"):
        r = client.get(path)
        assert r.status_code == 200 and r.headers["cache-control"] == "no-cache"
        assert r.headers.get("etag")
    etag = client.get("/app.js").headers["etag"]
    assert client.get("/app.js", headers={"If-None-Match": etag}).status_code == 304
