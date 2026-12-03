# CLAUDE.md — growatt-sph6000-webapp

Web app that controls a Growatt SPH 6000TL3 BH-UP over local Modbus (via mbusd).
FastAPI backend in `app/`, vanilla JS page in `web/`, Docker Compose deploy.
UI text, README and log messages are Danish; code and comments English.

## Commands
- Tests: `python -m pytest` (no hardware; uses `SimTransport`)
- Run locally: `APP_PASSWORD=dev-dev-dev MODBUS_HOST=sim DATA_DIR=./data uvicorn --factory app.main:create_app --port 8080`
- Read-only register scan / bus soak test: `python tools/scan_registers.py --host ... [--soak MIN]`

## Invariants (don't break)
- Control = registers 1102 + 1092 only. Write order lives in `inverter.plan_writes()`:
  AC charge OFF before the window; window ON before AC charge. Never write 1044.
- `is_safety_write()` (1092=0) must bypass the write budget.
- Every real write is read back; a mismatch is a failure (cloud override).
- `DRY_RUN` defaults to true.
- Prices: dataset `DayAheadPrices` (15-min, DKK/MWh). `Elspotprices` is dead since 2025-10.
- The browser must not decide the clock: server sends local-time ISO strings, `web/app.js`
  reads HH:MM from them (`hhmm`, `hourOf`).
- Repo is public: no secrets, `.env` is gitignored.
- Chart colours for the three states are validated (dataviz validator, dark, all-pairs)
  against `--card` #1a1d27; re-validate if you change either.

## Gotchas
- pymodbus 3.10+ uses `device_id=` (not `slave=`); `client.close()` is sync.
- Live input registers (1014 SOC etc.) are unconfirmed on this exact model; the scan shows them.
