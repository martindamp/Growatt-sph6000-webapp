import asyncio
import json
import time

import pytest

from app.config import TelemetrySettings
from app.modbus import ModbusError, SimTransport
from app.telemetry import METRICS, Telemetry, _group_of, decode, discovery_payload, read_metrics


def run(coro):
    return asyncio.run(coro)


def test_every_metric_fits_in_a_group():
    for m in METRICS:
        start, count = _group_of(m)
        assert start <= m.register and m.register + m.words <= start + count


def test_keys_match_the_old_mapping():
    # Grafana panels and Home Assistant entities hang on these names.
    assert [m.key for m in METRICS] == [
        "Ppv", "Fac", "Vac", "Pac", "Ppv1", "Ppv2", "EPVTotal",
        "SOC", "Pactogrid", "Pactouser", "Pcharge", "Plocalload", "Pdischarge",
        "EtoLocalload", "EChargeTotal", "EDischargeTotal", "EExportTotal", "EImportTotal"]


def test_decode_matches_old_registers_py():
    by_key = {m.key: m for m in METRICS}
    block = [0] * 100
    block[1], block[2] = 1, 2            # (1 << 16) + 2 = 65538 → ×0.1
    block[37] = 5001                     # 50.01 Hz
    assert decode(by_key["Ppv"], block, 0) == 6553.8
    assert decode(by_key["Fac"], block, 0) == 50.0  # old code rounds to 0.1 as well
    block2 = [0] * 100
    block2[14] = 87
    assert decode(by_key["SOC"], block2, 1000) == 87.0


def test_read_metrics_from_simulator():
    values = run(read_metrics(SimTransport()))
    assert set(values) == {m.key for m in METRICS}
    assert values["Ppv"] == 1200.0
    assert values["Ppv1"] + values["Ppv2"] == 1200.0
    assert values["Vac"] == 230.0 and values["Fac"] == 50.0
    assert all(isinstance(v, float) for v in values.values())


def test_discovery_payload_keeps_old_ids():
    m = next(m for m in METRICS if m.key == "Plocalload")
    p = json.loads(discovery_payload(m))
    assert p["unique_id"] == "growatt_Plocalload"
    assert p["state_topic"] == "inverter/growattmqtt/Plocalload"
    assert p["device_class"] == "power" and p["state_class"] == "measurement"


class FakeMqtt:
    def __init__(self, connected=True, starting=False):
        self.connected = connected
        self.starting = starting
        self.sent: dict[str, str] = {}

    def publish_values(self, fields):
        if not self.connected:
            raise ConnectionError("ikke forbundet")
        self.sent.update({f"inverter/growattmqtt/{k}": str(v) for k, v in fields.items()})

    async def close(self):
        pass


def test_poll_publishes_to_mqtt():
    mqtt = FakeMqtt()
    tel = Telemetry(SimTransport(), TelemetrySettings(), mqtt)
    fields = run(tel.poll_once())
    assert fields and tel.errors == {}
    assert len(mqtt.sent) == len(METRICS)
    assert mqtt.sent["inverter/growattmqtt/SOC"] == str(fields["SOC"])
    assert tel.status()["last"] == fields


def test_broker_down_keeps_polling():
    tel = Telemetry(SimTransport(), TelemetrySettings(), FakeMqtt(connected=False))
    assert run(tel.poll_once()) is not None
    assert "mqtt" in tel.errors
    tel.mqtt.connected = True
    run(tel.poll_once())
    assert tel.errors == {}


def test_modbus_error_is_reported_and_sinks_skipped():
    class Broken(SimTransport):
        async def read_input(self, address, count=1):
            raise ModbusError("timeout")

    mqtt = FakeMqtt()
    tel = Telemetry(Broken(), TelemetrySettings(), mqtt)
    assert run(tel.poll_once()) is None
    assert tel.errors == {"modbus": "timeout"} and mqtt.sent == {}

    tel.t = SimTransport()
    assert run(tel.poll_once()) is not None
    assert tel.errors == {}


def test_settings_from_env(monkeypatch):
    monkeypatch.setenv("MQTT_HOST", "mosquitto")
    monkeypatch.setenv("TELEMETRY_SECONDS", "0.1")
    s = TelemetrySettings.from_env()
    assert s.enabled and s.mqtt_host == "mosquitto" and s.interval == 1.0
    monkeypatch.delenv("MQTT_HOST")
    assert not TelemetrySettings.from_env().enabled


@pytest.mark.parametrize("host,expected", [("", "USB /dev/ttyUSB0"), ("sim", "simulator"),
                                           ("mbusd", "Modbus-TCP mbusd:5020")])
def test_modbus_where(monkeypatch, host, expected):
    from app.config import Settings
    monkeypatch.setenv("APP_PASSWORD", "hemmelig123")
    monkeypatch.setenv("MODBUS_HOST", host)
    assert Settings.from_env().modbus_where.startswith(expected)


def test_app_uses_serial_transport_by_default(tmp_path, monkeypatch):
    from app.config import Settings
    from app.main import create_app
    from app.modbus import ModbusSerialTransport
    monkeypatch.setenv("APP_PASSWORD", "hemmelig123")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.delenv("MODBUS_HOST", raising=False)
    monkeypatch.setenv("SERIAL_DEVICE", "/dev/does-not-exist")

    async def build():  # pymodbus clients need a running loop, as under uvicorn
        return create_app(Settings.from_env())

    app = run(build())
    assert isinstance(app.state.inverter.t, ModbusSerialTransport)
    assert app.state.telemetry.t is app.state.inverter.t  # one transport, one bus master
    assert app.state.telemetry.mqtt is None


def test_not_yet_connected_at_startup_is_not_an_error():
    """connect_async() returns at once: the first polls must not report "ikke forbundet"."""
    mqtt = FakeMqtt(connected=False, starting=True)
    tel = Telemetry(SimTransport(), TelemetrySettings(interval=5, live_interval=2), mqtt)
    assert run(tel.poll_once()) is not None
    assert tel.errors == {} and mqtt.sent == {}
    mqtt.connected, mqtt.starting = True, False
    run(tel.poll_once())  # publishes at once, not a full interval later
    assert tel.errors == {} and mqtt.sent


def test_mqtt_sink_starting_window():
    import app.telemetry as t
    sink = t.MqttSink.__new__(t.MqttSink)
    sink.connected, sink.ever_connected, sink.refused = False, False, None
    sink.started = time.monotonic()
    assert sink.starting
    sink.refused = "Not authorized"
    assert not sink.starting            # a refusal is reported at once
    sink.refused, sink.started = None, time.monotonic() - t.CONNECT_GRACE - 1
    assert not sink.starting            # and so is a broker that never answers
    sink.started, sink.ever_connected = time.monotonic(), True
    assert not sink.starting            # a later disconnect is an error too


def test_live_every_poll_mqtt_on_its_own_interval(monkeypatch):
    import app.telemetry as t
    clock = [1000.0]
    monkeypatch.setattr(t.time, "monotonic", lambda: clock[0])
    mqtt = FakeMqtt()
    published = []
    mqtt.publish_values = lambda fields: published.append(clock[0])
    tel = Telemetry(SimTransport(), TelemetrySettings(interval=15, live_interval=2), mqtt)
    for _ in range(10):  # 10 polls, 2 s apart = 18 s
        run(tel.poll_once())
        assert tel.live and tel.live["pv_w"] == 1200
        clock[0] += 2
    assert published == [1000.0, 1016.0]


def test_live_matches_the_controllers_own_read():
    from zoneinfo import ZoneInfo
    from app.inverter import Inverter

    class Frozen(SimTransport):
        def _step(self):  # keep SOC still so both reads see the same registers
            pass

    sim = Frozen()
    tel = Telemetry(sim, TelemetrySettings(), None)
    run(tel.poll_once())
    inv = Inverter(sim, store=None, tz=ZoneInfo("Europe/Copenhagen"), budget_limit=lambda: 10)
    assert tel.live == run(inv.read_live())


def test_fresh_live_expires():
    from datetime import timedelta
    tel = Telemetry(SimTransport(), TelemetrySettings(live_interval=2), None)
    assert tel.fresh_live() is None
    run(tel.poll_once())
    assert tel.fresh_live() == tel.live
    assert tel.fresh_live(tel.live_at + timedelta(seconds=30)) is None
