"""Telemetry: the logic of the old growatt-sph-rs485-to-mqtt reader, folded into this app.

Every `interval` seconds the input registers 0-99 and 1000-1099 are read (two requests),
decoded with the register map below (ported 1:1 from that project's mapping/sph.json) and
published on MQTT: `inverter/growattmqtt/<key>` plus retained Home Assistant discovery under
`homeassistant/sensor/growatt_<key>/config`, with the same unique_ids as before, so Home
Assistant keeps its entities and statistics. (The old project's InfluxDB/Grafana output was
dropped on purpose: not used.)

It shares the app's Modbus transport, whose lock keeps the RTU bus single-master. Telemetry
only reads; a broker that is down never stops the polling or the controller.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from typing import Sequence

from .config import TelemetrySettings
from .modbus import ModbusError, Transport

log = logging.getLogger(__name__)

STATE_TOPIC = "inverter/growattmqtt/{key}"
DISCOVERY_TOPIC = "homeassistant/sensor/growatt_{key}/config"
ERROR_LOG_EVERY = 300  # seconds between repeated error messages per source
CONNECT_WAIT = 15      # seconds the first poll waits for the MQTT broker at startup


@dataclass(frozen=True)
class Metric:
    key: str
    register: int
    words: int
    mul: float
    name: str
    unit: str
    device_class: str
    state_class: str


# (start, count) of the input-register blocks read each cycle.
GROUPS: tuple[tuple[int, int], ...] = ((0, 100), (1000, 100))

# Ported from mapping/sph.json, including its unit spellings ("w", "v", "kwh"): Home
# Assistant has its entities and statistics under exactly these.
METRICS: tuple[Metric, ...] = (
    Metric("Ppv", 1, 2, 0.1, "PV Power", "w", "power", "measurement"),
    Metric("Fac", 37, 1, 0.01, "AC Frequency", "Hz", "frequency", "measurement"),
    Metric("Vac", 38, 1, 0.1, "AC Voltage", "v", "voltage", "measurement"),
    Metric("Pac", 35, 2, 0.1, "Inverter Power", "w", "power", "measurement"),
    Metric("Ppv1", 5, 2, 0.1, "PV Power 1", "w", "power", "measurement"),
    Metric("Ppv2", 9, 2, 0.1, "PV Power 2", "w", "power", "measurement"),
    Metric("EPVTotal", 91, 2, 0.1, "EPVTotal", "kWh", "energy", "total_increasing"),
    Metric("SOC", 1014, 1, 1, "State of Charge", "%", "battery", "measurement"),
    Metric("Pactogrid", 1029, 2, 0.1, "AC to Grid", "w", "power", "measurement"),
    Metric("Pactouser", 1021, 2, 0.1, "AC to User", "w", "power", "measurement"),
    Metric("Pcharge", 1011, 2, 0.1, "Charging", "w", "power", "measurement"),
    Metric("Plocalload", 1037, 2, 0.1, "Local Load", "w", "power", "measurement"),
    Metric("Pdischarge", 1009, 2, 0.1, "Discharging", "w", "power", "measurement"),
    Metric("EtoLocalload", 1062, 2, 0.1, "LocalLoadEnergyTotal", "kwh", "energy",
           "total_increasing"),
    Metric("EChargeTotal", 1058, 2, 0.1, "EnergyChargeTotal", "kWh", "energy",
           "total_increasing"),
    Metric("EDischargeTotal", 1054, 2, 0.1, "EnergyDischargeTotal", "kWh", "energy",
           "total_increasing"),
    Metric("EExportTotal", 1050, 2, 0.1, "EnergyExportTotal", "kWh", "energy",
           "total_increasing"),
    Metric("EImportTotal", 1046, 2, 0.1, "EnergyImportTotal", "kWh", "energy",
           "total_increasing"),
)


def _group_of(metric: Metric) -> tuple[int, int]:
    for start, count in GROUPS:
        if start <= metric.register and metric.register + metric.words <= start + count:
            return start, count
    raise ValueError(f"{metric.key}: register {metric.register} ligger uden for GROUPS")


def decode(metric: Metric, block: Sequence[int], start: int) -> float:
    """Same arithmetic as the old lib/registers.py: unsigned, scaled, rounded to 0.1."""
    i = metric.register - start
    raw = (block[i] << 16) + block[i + 1] if metric.words == 2 else block[i]
    return round(float(raw) * metric.mul, 1)


async def read_metrics(transport: Transport) -> dict[str, float]:
    blocks = {start: await transport.read_input(start, count) for start, count in GROUPS}
    out: dict[str, float] = {}
    for m in METRICS:
        start, _ = _group_of(m)
        out[m.key] = decode(m, blocks[start], start)
    return out


# --- MQTT -----------------------------------------------------------------------

def discovery_payload(m: Metric) -> str:
    return json.dumps({
        "state_class": m.state_class,
        "device_class": m.device_class,
        "name": m.name,
        "state_topic": STATE_TOPIC.format(key=m.key),
        "unit_of_measurement": m.unit,
        "unique_id": f"growatt_{m.key}",
        "object_id": f"growatt_{m.key}",
        "device_id": "growatt_inverter",
    })


class MqttSink:
    """paho-mqtt in its own network thread; reconnects by itself. Discovery is
    (re)published on every connect, so a restarted broker without persistence is fine."""

    def __init__(self, host: str, port: int, username: str = "", password: str = ""):
        import paho.mqtt.client as mqtt

        self.host, self.port = host, port
        self.connected = False
        self.refused: str | None = None  # the broker's reason for the last refused login
        self._client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="growatt-control")
        if username:
            self._client.username_pw_set(username, password or None)
        self._client.on_connect = self._on_connect
        self._client.on_disconnect = self._on_disconnect
        self._client.reconnect_delay_set(1, 60)
        self._client.connect_async(host, port)
        self._client.loop_start()

    def _on_connect(self, client, userdata, flags, reason_code, properties=None) -> None:
        if reason_code.is_failure:
            self.refused = str(reason_code)
            return
        self.connected, self.refused = True, None
        log.info("Forbundet til MQTT %s:%s", self.host, self.port)
        for m in METRICS:
            client.publish(DISCOVERY_TOPIC.format(key=m.key), discovery_payload(m), retain=True)

    def _on_disconnect(self, client, userdata, flags, reason_code, properties=None) -> None:
        self.connected = False

    async def wait_connected(self, timeout: float) -> bool:
        """Wait until the broker accepted or refused us, at most `timeout` seconds."""
        deadline = time.monotonic() + timeout
        while not self.connected and self.refused is None and time.monotonic() < deadline:
            await asyncio.sleep(0.1)
        return self.connected

    def publish_values(self, fields: dict[str, float]) -> None:
        if not self.connected:
            why = f" (brokeren svarede: {self.refused})" if self.refused else ""
            raise ConnectionError(f"ikke forbundet til MQTT {self.host}:{self.port}{why}")
        for key, value in fields.items():
            self._client.publish(STATE_TOPIC.format(key=key), str(value))

    async def close(self) -> None:
        self._client.loop_stop()
        self._client.disconnect()


# --- poller ---------------------------------------------------------------------

class Telemetry:
    def __init__(self, transport: Transport, settings: TelemetrySettings, mqtt: MqttSink | None):
        self.t = transport
        self.interval = settings.interval
        self.mqtt = mqtt
        self.last: dict[str, float] | None = None
        self.last_ts: int | None = None
        self.errors: dict[str, str] = {}
        self._logged: dict[str, float] = {}

    @classmethod
    def from_settings(cls, transport: Transport, settings: TelemetrySettings) -> "Telemetry":
        mqtt = (MqttSink(settings.mqtt_host, settings.mqtt_port, settings.mqtt_username,
                         settings.mqtt_password) if settings.mqtt_host else None)
        return cls(transport, settings, mqtt)

    def _fail(self, source: str, exc: Exception) -> None:
        msg = str(exc) or type(exc).__name__
        now = time.monotonic()
        if self.errors.get(source) != msg or now - self._logged.get(source, 0) > ERROR_LOG_EVERY:
            log.warning("Telemetri (%s): %s", source, msg)
            self._logged[source] = now
        self.errors[source] = msg

    def _ok(self, source: str) -> None:
        if self.errors.pop(source, None) is not None:
            log.info("Telemetri (%s) virker igen", source)

    async def poll_once(self) -> dict[str, float] | None:
        try:
            fields = await read_metrics(self.t)
        except ModbusError as exc:
            self._fail("modbus", exc)
            return None
        self._ok("modbus")
        ts = int(time.time())
        self.last, self.last_ts = fields, ts

        if self.mqtt:
            try:
                self.mqtt.publish_values(fields)
                self._ok("mqtt")
            except Exception as exc:  # broker down etc.: keep polling regardless
                self._fail("mqtt", exc)
        return fields

    async def run(self) -> None:
        if self.mqtt:
            # connect_async() returns at once; without this wait the first poll would
            # report "ikke forbundet" on every start, though nothing is wrong.
            await self.mqtt.wait_connected(CONNECT_WAIT)
        while True:
            started = time.monotonic()
            try:
                await self.poll_once()
            except Exception:  # never let the loop die
                log.exception("telemetri fejlede")
            await asyncio.sleep(max(0.5, self.interval - (time.monotonic() - started)))

    def status(self) -> dict:
        return {
            "mqtt": bool(self.mqtt),
            "mqtt_connected": self.mqtt.connected if self.mqtt else None,
            "last": self.last,
            "last_ts": self.last_ts,
            "errors": dict(self.errors),
        }

    async def close(self) -> None:
        if self.mqtt:
            await self.mqtt.close()
