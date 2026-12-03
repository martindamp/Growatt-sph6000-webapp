"use strict";

const $ = (sel, el = document) => el.querySelector(sel);
const LABELS = { NORMAL: "Normal", HOLD: "Hold", CHARGE: "Lad fra net" };
const DAYS = ["Man", "Tir", "Ons", "Tor", "Fre", "Lør", "Søn"];
const SOURCES = {
  manuel: "manuelt valg", spotpris: "spotpris", tidsvindue: "tidsvindue", standard: "standard",
  "soc-loft": "SOC-grænse", "soc-reserve": "SOC-reserve", "soc-ukendt": "SOC ukendt",
};

let status = null;
let prices = null;
let busy = false;

// ---------------------------------------------------------------- api
async function api(path, opts = {}) {
  const res = await fetch(path, {
    ...opts,
    headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
    credentials: "same-origin",
  });
  if (res.status === 401 && path !== "/api/login") {
    showLogin();
    throw new Error("unauthorized");
  }
  let body = null;
  try { body = await res.json(); } catch { /* empty */ }
  if (!res.ok) throw new Error((body && body.detail) || `HTTP ${res.status}`);
  return body;
}

// ---------------------------------------------------------------- formatting
const nf0 = new Intl.NumberFormat("da-DK", { maximumFractionDigits: 0 });
const nf2 = new Intl.NumberFormat("da-DK", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
function watts(w) {
  if (w == null) return "–";
  return Math.abs(w) >= 1000 ? `${nf2.format(w / 1000)} kW` : `${nf0.format(w)} W`;
}
// The server sends local wall-clock ISO strings ("2026-12-03T16:00:00+01:00"). Read the
// clock straight from them so the page shows the inverter's time zone, not the browser's.
function hhmm(iso) { return iso.slice(11, 16).replace(":", "."); }
function hourOf(iso) { return Number(iso.slice(11, 13)); }
let TZ = "Europe/Copenhagen";
function fmtStamp(iso, opts) {  // for UTC timestamps (the log)
  return new Date(iso).toLocaleString("da-DK", { timeZone: TZ, ...opts });
}
function text(el, value) { el.textContent = value; return el; }
function make(tag, cls, value) {
  const el = document.createElement(tag);
  if (cls) el.className = cls;
  if (value != null) el.textContent = value;
  return el;
}

// ---------------------------------------------------------------- views
function showLogin() {
  $("#app-view").hidden = true;
  $("#login-view").hidden = false;
  $("#password").focus();
}
function showApp() {
  $("#login-view").hidden = true;
  $("#app-view").hidden = false;
}

$("#login-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  text($("#login-error"), "");
  try {
    await api("/api/login", { method: "POST", body: JSON.stringify({ password: $("#password").value }) });
    $("#password").value = "";
    start();
  } catch (err) {
    text($("#login-error"), err.message === "unauthorized" ? "Forkert adgangskode" : err.message);
  }
});
$("#logout").addEventListener("click", async () => {
  await api("/api/logout", { method: "POST" }).catch(() => {});
  showLogin();
});

// ---------------------------------------------------------------- status
function renderAlerts(s) {
  const box = $("#alerts");
  box.replaceChildren();
  const add = (kind, msg) => box.append(make("div", `alert ${kind}`, msg));
  if (s.modbus_ok === false) add("err", `Ingen forbindelse til inverteren: ${s.error}`);
  for (const w of (s.inverter && s.inverter.warnings) || []) add("warn", w);
  if (s.live_error) add("warn", `Live-data kunne ikke læses: ${s.live_error}`);
  if (s.price_error) add("warn", s.price_error);
  if (s.backoff_until) add("warn", `En skrivning fejlede. Automatikken prøver igen kl. ${hhmm(s.backoff_until)}.`);
  if (s.budget && s.budget.used >= s.budget.limit)
    add("warn", `Dagens write-budget (${s.budget.limit}) er brugt. Kun stop af netladning er tilladt indtil midnat.`);
}

function renderStatus(s) {
  status = s;
  if (s.tz) TZ = s.tz;
  renderAlerts(s);

  const badge = $("#mode-badge");
  badge.className = `mode ${s.dry_run ? "dry" : "live"}`;
  text(badge, s.dry_run ? "DRY RUN – skriver intet" : "LIVE");

  const current = s.inverter ? s.inverter.state : null;
  for (const b of document.querySelectorAll(".state")) {
    b.setAttribute("aria-pressed", String(b.dataset.state === current));
  }
  $("#auto-btn").hidden = !s.override;

  const dec = $("#decision");
  dec.replaceChildren();
  if (s.decision) {
    dec.append("Inverteren står i ", make("strong", null, current ? LABELS[current] : "ukendt"),
      `. Grund: ${SOURCES[s.decision.source] || s.decision.source} – ${s.decision.reason}.`);
    if (s.override && s.override.until) dec.append(` Automatikken tager over kl. ${hhmm(s.override.until)}.`);
    if (s.action && s.action !== "allerede i den tilstand") dec.append(make("span", "muted", ` (${s.action})`));
  }
  const sug = $("#suggestion");
  sug.hidden = !s.suggestion;
  if (s.suggestion) text(sug, `Spotpris-automatikken ville nu vælge ${LABELS[s.suggestion.state]} (${s.suggestion.reason}). Foreslå-kun er slået til, så intet udføres.`);

  // live tiles
  const L = s.live;
  text($("#t-soc"), L && L.soc != null ? `${L.soc} %` : "–");
  text($("#t-batt"), !L ? "" :
    L.battery_charge_w > 0 ? `lader ${watts(L.battery_charge_w)}` :
    L.battery_discharge_w > 0 ? `aflader ${watts(L.battery_discharge_w)}` : "hviler");
  text($("#t-pv"), L ? watts(L.pv_w) : "–");
  text($("#t-load"), L ? watts(L.load_w) : "–");
  if (L) {
    const imp = L.grid_import_w || 0, exp = L.grid_export_w || 0;
    text($("#t-grid"), imp >= exp ? watts(imp) : watts(exp));
    text($("#t-grid-sub"), imp >= exp ? (imp ? "køber fra net" : "") : "sælger til net");
  } else {
    text($("#t-grid"), "–"); text($("#t-grid-sub"), "");
  }
  text($("#live-note"), s.updated ? `Opdateret ${hhmm(s.updated)}. Live-registre er ikke bekræftet på din inverter før registerscan.` : "");

  // inverter card
  const kv = $("#inv-kv");
  kv.replaceChildren();
  const row = (k, v) => kv.append(make("dt", null, k), make("dd", null, v));
  if (s.inverter) {
    row("Tilstand", current ? LABELS[current] : "ukendt kombination");
    row("Priority mode (1044)", s.inverter.priority);
    row("Battery-First slot 1", s.inverter.window);
    row("Register 1102 / 1092", `${s.inverter.registers["1102"]} / ${s.inverter.registers["1092"]}`);
  }
  if (s.budget) row("Skrivninger i dag", `${s.budget.used} af ${s.budget.limit}`);
  row("Prisområde", s.price_area || "");
  $("#window-btn").hidden = !(s.inverter && !s.inverter.window_full_day);
}

async function refreshStatus() {
  try { renderStatus(await api("/api/status")); } catch (e) { if (e.message !== "unauthorized") console.error(e); }
}

for (const b of document.querySelectorAll(".state")) {
  b.addEventListener("click", async () => {
    if (busy) return;
    const state = b.dataset.state;
    if (state === "CHARGE" && !confirm("Start ladning af batteriet fra elnettet?")) return;
    const minutes = $("#duration").value ? Number($("#duration").value) : null;
    busy = true;
    document.querySelectorAll(".state").forEach((x) => (x.disabled = true));
    try {
      renderStatus(await api("/api/override", { method: "POST", body: JSON.stringify({ state, minutes }) }));
      refreshLog();
    } catch (e) { alert(`Kunne ikke skifte: ${e.message}`); }
    finally {
      busy = false;
      document.querySelectorAll(".state").forEach((x) => (x.disabled = false));
    }
  });
}
$("#auto-btn").addEventListener("click", async () => {
  renderStatus(await api("/api/override", { method: "DELETE" }));
  refreshLog();
});
$("#window-btn").addEventListener("click", async () => {
  if (!confirm("Skriv Battery-First slot 1 = 00:00–23:59 til inverteren? (3 skrivninger)")) return;
  try {
    const r = await api("/api/window/full-day", { method: "POST" });
    text($("#window-msg"), r.message);
  } catch (e) { text($("#window-msg"), e.message); }
  refreshStatus(); refreshLog();
});

// ---------------------------------------------------------------- price chart
function niceStep(range) {
  const raw = range / 4;
  const pow = Math.pow(10, Math.floor(Math.log10(raw)));
  for (const m of [1, 2, 2.5, 5, 10]) if (raw <= m * pow) return m * pow;
  return 10 * pow;
}

function barPath(x, y0, y1, w) {
  // rounded data-end (4px), square at the baseline; works for negative bars too
  const h = Math.abs(y1 - y0);
  const r = Math.min(4, w / 2, h);
  if (y1 <= y0) { // positive: grows up, rounded top
    return `M${x},${y0}V${y1 + r}Q${x},${y1} ${x + r},${y1}H${x + w - r}Q${x + w},${y1} ${x + w},${y1 + r}V${y0}Z`;
  }
  return `M${x},${y0}V${y1 - r}Q${x},${y1} ${x + r},${y1}H${x + w - r}Q${x + w},${y1} ${x + w},${y1 - r}V${y0}Z`;
}

function svg(tag, attrs = {}) {
  const el = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, v);
  return el;
}

function renderChart() {
  const box = $("#chart");
  box.classList.remove("loading");
  box.replaceChildren();
  const bars = (prices && prices.days || []).flatMap((d) => d.hours.map((h) => ({ ...h, day: d.date })));
  if (!bars.length) {
    box.append(make("p", "muted", prices && prices.error ? prices.error : "Ingen priser endnu."));
    return;
  }
  const W = Math.max(320, box.clientWidth), H = 220;
  const m = { l: 40, r: 8, t: 14, b: 30 };
  const pw = W - m.l - m.r, ph = H - m.t - m.b;
  const vals = bars.map((b) => b.kr_kwh);
  const lo = Math.min(0, ...vals), hiRaw = Math.max(0.01, ...vals);
  const step = niceStep(hiRaw - lo);
  const yMin = Math.floor(lo / step) * step, yMax = Math.ceil(hiRaw / step) * step;
  const y = (v) => m.t + ph - ((v - yMin) / (yMax - yMin)) * ph;
  const band = pw / bars.length;
  const bw = Math.max(2, Math.min(24, band - 2));

  const root = svg("svg", { viewBox: `0 0 ${W} ${H}`, role: "img",
    "aria-label": "Spotpris pr. time med planlagt tilstand. Se tabelvisningen for alle værdier." });

  for (let v = yMin; v <= yMax + 1e-9; v += step) {
    const yy = Math.round(y(v)) + 0.5;
    root.append(svg("line", { class: v === 0 ? "baseline" : "gridline", x1: m.l, x2: W - m.r, y1: yy, y2: yy }));
    const t = svg("text", { class: "tick", x: m.l - 6, y: yy + 4, "text-anchor": "end" });
    t.textContent = nf2.format(v).replace(/,00$/, "");
    root.append(t);
  }
  if (yMin !== 0) {
    const yy = Math.round(y(0)) + 0.5;
    root.append(svg("line", { class: "baseline", x1: m.l, x2: W - m.r, y1: yy, y2: yy }));
  }

  const y0 = y(0);
  const tickEvery = band < 9 ? 6 : 3;  // fewer hour labels on narrow screens so they don't touch
  const tip = $("#tooltip");
  bars.forEach((b, i) => {
    const x = m.l + i * band + (band - bw) / 2;
    const path = svg("path", { class: "bar", d: barPath(x, y0, y(b.kr_kwh), bw), fill: `var(--c-${b.state})` });
    root.append(path);
    const hour = hourOf(b.start);
    if (hour % tickEvery === 0) {
      const t = svg("text", { class: "tick", x: m.l + i * band + band / 2, y: H - m.b + 14, "text-anchor": "middle" });
      t.textContent = String(hour).padStart(2, "0");
      root.append(t);
    }
    if (i > 0 && b.day !== bars[i - 1].day) {
      const xx = Math.round(m.l + i * band) + 0.5;
      root.append(svg("line", { class: "baseline", x1: xx, x2: xx, y1: m.t, y2: H - m.b }));
      const t = svg("text", { class: "day-label", x: xx + 4, y: m.t + 10 });
      t.textContent = "i morgen";
      root.append(t);
    }
    const hit = svg("rect", { class: "hit", x: m.l + i * band, y: m.t, width: band, height: ph, tabindex: 0,
      "aria-label": `${hhmm(b.start)}: ${nf2.format(b.kr_kwh)} kr/kWh, ${LABELS[b.state]}` });
    const show = (ev) => {
      path.classList.add("active");
      tip.replaceChildren(
        make("div", "tv", `${nf2.format(b.kr_kwh)} kr/kWh`),
        (() => { const l = make("div", "tl"); const k = make("span", "k"); k.style.background = `var(--c-${b.state})`; l.append(k, `${LABELS[b.state]} · ${hhmm(b.start)}`); return l; })(),
      );
      tip.hidden = false;
      const r = ev && ev.clientX != null ? { x: ev.clientX, y: ev.clientY } : (() => { const bb = hit.getBoundingClientRect(); return { x: bb.x + bb.width / 2, y: bb.y }; })();
      const tw = tip.offsetWidth;
      tip.style.left = `${Math.min(window.innerWidth - tw - 8, Math.max(8, r.x - tw / 2))}px`;
      tip.style.top = `${r.y - tip.offsetHeight - 12}px`;
    };
    const hide = () => { path.classList.remove("active"); tip.hidden = true; };
    hit.addEventListener("pointermove", show);
    hit.addEventListener("pointerleave", hide);
    hit.addEventListener("focus", () => show(null));
    hit.addEventListener("blur", hide);
    root.append(hit);
  });

  // now marker
  const now = Date.now();
  const idx = bars.findIndex((b) => { const s = new Date(b.start).getTime(); return now >= s && now < s + 3600e3; });
  if (idx >= 0) {
    const frac = (now - new Date(bars[idx].start).getTime()) / 3600e3;
    const xx = Math.round(m.l + (idx + frac) * band) + 0.5;
    root.append(svg("line", { class: "now", x1: xx, x2: xx, y1: m.t - 4, y2: H - m.b }));
    const t = svg("text", { class: "now-label", x: xx, y: m.t - 6, "text-anchor": "middle" });
    t.textContent = "nu";
    root.append(t);
  }
  box.append(root);

  // table view
  const tb = $("#price-table tbody");
  tb.replaceChildren(...bars.map((b) => {
    const tr = document.createElement("tr");
    tr.append(make("td", null, `${b.day === bars[0].day ? "i dag" : "i morgen"} ${hhmm(b.start)}`),
      make("td", null, nf2.format(b.kr_kwh)), make("td", null, LABELS[b.state]));
    return tr;
  }));

  const notes = [];
  for (const d of prices.days) {
    const label = d.date === bars[0].day ? "I dag" : "I morgen";
    if (d.charge_avg != null && !d.note) notes.push(`${label}: ladeblok i snit ${nf2.format(d.charge_avg)} kr/kWh.`);
    if (d.note) notes.push(`${label}: ${d.note}`);
  }
  if (prices.days.length < 2) notes.push("Morgendagens priser kommer ca. kl. 13.");
  if (!prices.auto) notes.push("Automatikken er slået fra – farverne viser hvad den ville gøre.");
  else if (prices.suggest_only) notes.push("Foreslå-kun: planen vises, men udføres ikke.");
  text($("#price-note"), notes.join(" "));
  text($("#price-sub"), `Spotpris ${prices.area} pr. time, ekskl. afgifter, nettarif og moms.`);
}

async function refreshPrices() {
  $("#chart").classList.add("loading");
  try { prices = await api("/api/prices"); } catch (e) { if (e.message === "unauthorized") return; }
  renderChart();
}
let resizeTimer;
window.addEventListener("resize", () => { clearTimeout(resizeTimer); resizeTimer = setTimeout(renderChart, 150); });

// ---------------------------------------------------------------- settings
function windowRow(w) {
  const node = $("#window-row").content.firstElementChild.cloneNode(true);
  const days = $(".days", node);
  DAYS.forEach((name, i) => {
    const l = document.createElement("label");
    const c = document.createElement("input");
    c.type = "checkbox"; c.value = String(i); c.checked = w.days.includes(i);
    l.append(c, make("span", null, name));
    days.append(l);
  });
  $("[name=start]", node).value = w.start;
  $("[name=end]", node).value = w.end;
  $("[name=state]", node).value = w.state;
  $("[name=label]", node).value = w.label || "";
  $("[name=enabled]", node).checked = w.enabled;
  $(".remove", node).addEventListener("click", () => node.remove());
  return node;
}

function fillForm(cfg) {
  const f = $("#cfg-form");
  for (const k of ["price_auto", "price_suggest_only"]) f.elements[k].checked = cfg[k];
  for (const k of ["charge_hours", "discharge_mode", "discharge_hours", "charge_stop_soc",
    "reserve_soc", "soc_hysteresis", "write_budget"]) f.elements[k].value = cfg[k];
  f.elements.max_charge_price.value = cfg.max_charge_price ?? "";
  $("#windows").replaceChildren(...cfg.windows.map(windowRow));
}

function readForm() {
  const f = $("#cfg-form");
  const num = (k) => Number(f.elements[k].value);
  return {
    price_auto: f.elements.price_auto.checked,
    price_suggest_only: f.elements.price_suggest_only.checked,
    charge_hours: num("charge_hours"),
    max_charge_price: f.elements.max_charge_price.value === "" ? null : num("max_charge_price"),
    discharge_mode: f.elements.discharge_mode.value,
    discharge_hours: num("discharge_hours"),
    charge_stop_soc: num("charge_stop_soc"),
    reserve_soc: num("reserve_soc"),
    soc_hysteresis: num("soc_hysteresis"),
    write_budget: num("write_budget"),
    windows: [...document.querySelectorAll("#windows .win")].map((n) => ({
      days: [...n.querySelectorAll(".days input:checked")].map((c) => Number(c.value)),
      start: $("[name=start]", n).value,
      end: $("[name=end]", n).value,
      state: $("[name=state]", n).value,
      label: $("[name=label]", n).value.trim(),
      enabled: $("[name=enabled]", n).checked,
    })),
  };
}

$("#add-window").addEventListener("click", () => {
  $("#windows").append(windowRow({ days: [0, 1, 2, 3, 4, 5, 6], start: "02:00", end: "05:00", state: "CHARGE", enabled: true }));
});

$("#cfg-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const msg = $("#cfg-msg");
  text(msg, "Gemmer …");
  try {
    fillForm(await api("/api/config", { method: "PUT", body: JSON.stringify(readForm()) }));
    text(msg, "Gemt.");
    refreshStatus(); refreshPrices(); refreshLog();
  } catch (err) { text(msg, `Ikke gemt: ${err.message}`); }
});

// ---------------------------------------------------------------- log
async function refreshLog() {
  let rows;
  try { rows = await api("/api/log?limit=40"); } catch { return; }
  $("#log").replaceChildren(...rows.map((r) => {
    const li = make("li", `k-${r.kind}`);
    const t = make("time", null, fmtStamp(r.ts, { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" }));
    t.dateTime = r.ts;
    li.append(t, make("span", null, r.message));
    return li;
  }));
}

// ---------------------------------------------------------------- boot
let timers = [];
async function start() {
  timers.forEach(clearInterval);
  try {
    if (!(await api("/api/session")).auth) return showLogin();
    renderStatus(await api("/api/status"));
  } catch { return; }
  showApp();
  try { fillForm(await api("/api/config")); } catch { /* shown via status */ }
  refreshPrices();
  refreshLog();
  timers = [
    setInterval(refreshStatus, 5000),
    setInterval(refreshLog, 15000),
    setInterval(refreshPrices, 5 * 60 * 1000),
  ];
}
start();
