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
