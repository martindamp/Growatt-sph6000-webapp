# CLAUDE.md — growatt-sph6000-webapp

Web app that controls a Growatt SPH 6000TL3 BH-UP over local Modbus RTU on a USB-RS485
adapter, and publishes its readings to MQTT (replaces the old growatt-sph-rs485-to-mqtt reader).
FastAPI backend in `app/`, vanilla JS page in `web/`, Docker Compose deploy.
UI text, README and log messages are Danish; code and comments English.

## Commands
- Tests: `python -m pytest` (no hardware; uses `SimTransport`)
- Run locally: `APP_PASSWORD=dev-dev-dev MODBUS_HOST=sim DATA_DIR=./data uvicorn --factory app.main:create_app --port 8080`
- Read-only register scan / bus soak test: `python tools/scan_registers.py --serial /dev/ttyUSB0 [--soak MIN]`
  (or `--host` for Modbus-TCP)

## Invariants (don't break)
- Control = registers 1102 + 1092 only. Write order lives in `inverter.plan_writes()`:
  AC charge OFF before the window; window ON before AC charge. Never write 1044.
- `is_safety_write()` (1092=0) must bypass the write budget.
- Every real write is read back; a mismatch is a failure (cloud override).
- `DRY_RUN` defaults to true.
- Prices: dataset `DayAheadPrices` (15-min, DKK/MWh), fetched from yesterday (estimates).
  `Elspotprices` is dead since 2025-10.
- Planner (`app/planner.py`) owner rules, covered by `tests/test_planner.py`: a solar-surplus
  hour is always NORMAL and never a grid-charge hour; exported solar is worth 0; grid charge
  only in real-price (not estimated) hours, not in the last `TAIL_HOURS`, and only above `min_gain`.
- Open-Meteo radiation is the mean of the PRECEDING hour: value stamped T → hour T−1h.
  Azimuth 0 = south, −90 = east (config.json, Open-Meteo). The page shows compass degrees
  (south 180, east 90) and converts only in `web/app.js` (`compassFromAzimuth`).
- The user's location lives only in `config.json` on their machine; never commit one.
- Buy price per hour (`tariffs.TariffService.buy_price`): (spot + supplier add-on + grid
  tariff + Energinet 40000/41000 + tax EA-001) × 1.25, from public `DatahubPricelist`.
  Grid tariffs are PT1H (Price1..24 = local hours, missing = Price1); Energinet's are P1D.
  `start=` on that dataset filters ValidFrom >= start, not "valid at". No login/token needed.
- Tariff sources, best first: Eloverblik (`app/eloverblik.py`, the user's own charge links via
  `getchargelinkswithcharges`; sum of distinct per-kWh charges across all their metering points
  incl. child meters) → public DatahubPricelist for the chosen grid company → flat `buy_addon`.
  The public list is only fetched while Eloverblik gives nothing.
- The Eloverblik refresh token is a secret: `DATA_DIR/eloverblik.token` (0600) or env
  `ELOVERBLIK_TOKEN`; write-only over the API, never logged, never in config.json. Tests use
  made-up metering point IDs: never put the user's real IDs in the repo.
- Fuse guard (`fuse_overload`) blocks CHARGE for 30 min, manual included.
- The browser must not decide the clock: server sends local-time ISO strings, `web/app.js`
  reads HH:MM from them (`hhmm`, `hourOf`).
- Repo is public: no secrets, `.env` is gitignored.
- Chart colours for the three states and for sol/forbrug (`--c-pv`, `--c-load`) are validated
  (dataviz validator, dark) against `--card` #1a1d27; re-validate if you change either.
  The chart is three panels on one hour axis: never put kWh and kr on one y-axis.
- One process owns the serial port. Controller and telemetry share ONE transport; its lock
  keeps the RTU bus single-master. Never open a second client on the port.
- Telemetry (`app/telemetry.py`) only reads. Keys, topics `inverter/growattmqtt/<key>`,
  discovery `unique_id` `growatt_<key>` are copied from the old sph.json: Home Assistant
  entities/statistics hang on them. Units must be HA's spellings (W, V, kWh): HA 2026 rejects
  the old lowercase "w"/"v"/"kwh" and the sensors go unavailable.
  InfluxDB/Grafana from the old project were dropped on purpose (owner doesn't use them).
- Prices to HA (`app/price_mqtt.py`): `sensor.elpris` must equal `TariffService.buy_price`, the
  planner's figure. It only publishes; the controller's tick does the fetching.
- The poller in telemetry.py always runs: it reads every `LIVE_SECONDS` (2) for the page's
  "Lige nu" (`/api/status` `live`, `live_updated`) and publishes to MQTT every
  `TELEMETRY_SECONDS`. Live figures are decoded by `inverter.decode_live`, the same function
  the controller's `read_live()` uses. The controller still reads on its own tick.
- Transport choice: `MODBUS_HOST` empty → serial (`SERIAL_DEVICE`, `SERIAL_BAUDRATE`),
  `sim` → simulator, otherwise Modbus-TCP (mbusd, optional compose profile).

## Gotchas
- pymodbus 3.10+ uses `device_id=` (not `slave=`); `client.close()` is sync. Async clients
  need a running event loop at construction (uvicorn's factory call has one; tests must wrap).
- The container runs as uid 1000: serial access via `group_add` `SERIAL_GID` (dialout, 20).
- Live input registers (1014 SOC etc.) are unconfirmed on this exact model; the scan shows them.
- The load profile is learned from `read_live()` load_w/pv_w (table `energy_hour`); wrong live
  registers mean a wrong plan.
- Open-Meteo answers 429 from shared cloud IPs; mock it in tests (`httpx.MockTransport`).
