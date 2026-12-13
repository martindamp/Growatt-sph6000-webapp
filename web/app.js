"use strict";

const $ = (sel, el = document) => el.querySelector(sel);
const LABELS = { NORMAL: "Normal", HOLD: "Hold", CHARGE: "Lad fra net" };
const DAYS = ["Man", "Tir", "Ons", "Tor", "Fre", "Lør", "Søn"];
const SOURCES = {
  manuel: "manuelt valg", plan: "sol- og prisplan", tidsvindue: "tidsvindue", standard: "standard",
  sikring: "hovedsikring",
  "soc-loft": "SOC-grænse", "soc-reserve": "SOC-reserve", "soc-ukendt": "SOC ukendt",
};

let status = null;
let plan = null;
let config = null;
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
function hhmms(iso) { return iso.slice(11, 19).replaceAll(":", "."); }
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
  if (s.tariff_error) add("warn", s.tariff_error);
  if (s.fuse_until) add("warn", `Netladning er sat på pause til kl. ${hhmm(s.fuse_until)} for ikke at overbelaste hovedsikringen.`);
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
  if (s.suggestion) text(sug, `Planen ville nu vælge ${LABELS[s.suggestion.state]} (${s.suggestion.reason}). Foreslå-kun er slået til, så intet udføres.`);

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
  const liveAt = s.live_updated || s.updated;
  text($("#live-note"), liveAt ? `Opdateret ${hhmms(liveAt)}.` : "");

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

// ---------------------------------------------------------------- plan chart
// Three panels on one shared hour axis (never two scales on one panel):
//   1. spot price, bar coloured by planned state (grey for hours already gone)
//   2. sun (bars) and house consumption (line), kWh per hour
//   3. planned battery level, % (with reserve and grid-charge stop as references)
function niceStep(range, n = 4) {
  const raw = range / n;
  const pow = Math.pow(10, Math.floor(Math.log10(raw)));
  for (const m of [1, 2, 2.5, 5, 10]) if (raw <= m * pow) return m * pow;
  return 10 * pow;
}

function barPath(x, y0, y1, w) {
  // rounded data-end (4px), square at the baseline; works for negative bars too
  const h = Math.abs(y1 - y0);
  const r = Math.min(4, w / 2, h);
  if (y1 <= y0) {
    return `M${x},${y0}V${y1 + r}Q${x},${y1} ${x + r},${y1}H${x + w - r}Q${x + w},${y1} ${x + w},${y1 + r}V${y0}Z`;
  }
  return `M${x},${y0}V${y1 - r}Q${x},${y1} ${x + r},${y1}H${x + w - r}Q${x + w},${y1} ${x + w},${y1 - r}V${y0}Z`;
}

function svg(tag, attrs = {}) {
  const el = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, v);
  return el;
}
function svgText(cls, x, yy, value, anchor = "start") {
  const t = svg("text", { class: cls, x, y: yy, "text-anchor": anchor });
  t.textContent = value;
  return t;
}
const nf1 = new Intl.NumberFormat("da-DK", { minimumFractionDigits: 1, maximumFractionDigits: 1 });
const nf3 = new Intl.NumberFormat("da-DK", { minimumFractionDigits: 3, maximumFractionDigits: 3 });
const fmt = (v, f = nf2) => (v == null ? "–" : f.format(v));

function axis(root, scale, ticks, x0, x1, label) {
  for (const v of ticks) {
    const yy = Math.round(scale(v)) + 0.5;
    root.append(svg("line", { class: v === 0 ? "baseline" : "gridline", x1: x0, x2: x1, y1: yy, y2: yy }));
    root.append(svgText("tick", x0 - 6, yy + 4, nf2.format(v).replace(/,00$/, ""), "end"));
  }
  if (label) root.append(svgText("panel-label", x0, Math.round(scale(ticks[ticks.length - 1])) - 5, label));
}
function ticksFor(lo, hi, n) {
  const step = niceStep(hi - lo || 1, n);
  const a = Math.floor(lo / step) * step, b = Math.ceil(hi / step) * step;
  const out = [];
  for (let v = a; v <= b + 1e-9; v += step) out.push(Math.round(v * 1000) / 1000);
  return out;
}

function renderChart() {
  const box = $("#chart");
  box.classList.remove("loading");
  box.replaceChildren();
  const bars = (plan && plan.hours || []).filter((h) => h.price != null);
  const val = (b) => (b.buy != null ? b.buy : b.price);
  if (!bars.length) {
    box.append(make("p", "muted", plan && plan.price_error ? plan.price_error : "Ingen priser endnu."));
    return;
  }
  const W = Math.max(320, box.clientWidth);
  const m = { l: 40, r: 8 };
  const P = [{ t: 18, h: 130 }, { t: 0, h: 80 }, { t: 0, h: 60 }];
  const GAP = 26;
  P[1].t = P[0].t + P[0].h + GAP;
  P[2].t = P[1].t + P[1].h + GAP;
  const H = P[2].t + P[2].h + 26;
  const pw = W - m.l - m.r;
  const band = pw / bars.length;
  const bw = Math.max(2, Math.min(24, band - 2));
  const x = (i) => m.l + i * band;
  const cx = (i) => x(i) + band / 2;

  const root = svg("svg", { viewBox: `0 0 ${W} ${H}`, role: "img",
    "aria-label": "Plan pr. time: spotpris med tilstand, sol og forbrug, og batteriets ladning. Se tabelvisningen for alle værdier." });

  // 1. price
  const prices = bars.map(val);
  const pt = ticksFor(Math.min(0, ...prices), Math.max(0.01, ...prices), 4);
  const yP = (v) => P[0].t + P[0].h - ((v - pt[0]) / (pt[pt.length - 1] - pt[0])) * P[0].h;
  axis(root, yP, pt, m.l, W - m.r, plan.tariffs ? "Købspris inkl. tarif, afgift og moms, kr/kWh" : "Købspris (spot + fast tillæg), kr/kWh");
  if (pt[0] !== 0) root.append(svg("line", { class: "baseline", x1: m.l, x2: W - m.r, y1: Math.round(yP(0)) + 0.5, y2: Math.round(yP(0)) + 0.5 }));
  const priceBars = bars.map((b, i) => {
    const fill = b.past || !b.state ? "var(--c-past)" : `var(--c-${b.state})`;
    const p = svg("path", { class: "bar", d: barPath(x(i) + (band - bw) / 2, yP(0), yP(val(b)), bw), fill });
    root.append(p);
    return p;
  });

  // 2. sun + consumption
  const kwh = bars.flatMap((b) => [b.pv, b.load]).filter((v) => v != null);
  const et = ticksFor(0, Math.max(0.5, ...kwh), 3);
  const yE = (v) => P[1].t + P[1].h - (v / et[et.length - 1]) * P[1].h;
  axis(root, yE, et, m.l, W - m.r, "Sol og forbrug, kWh");
  bars.forEach((b, i) => {
    if (b.pv == null || b.pv <= 0) return;
    root.append(svg("path", { class: "bar", d: barPath(x(i) + (band - bw) / 2, yE(0), yE(b.pv), bw),
      fill: "var(--c-pv)", opacity: b.past ? 0.55 : 1 }));
  });
  // consumption as a step line: one level per hour
  let d = "";
  bars.forEach((b, i) => {
    if (b.load == null) return;
    const yy = yE(b.load);
    d += (d && bars[i - 1] && bars[i - 1].load != null ? `L${x(i)},${yy}` : `M${x(i)},${yy}`) + `H${x(i + 1)}`;
  });
  if (d) root.append(svg("path", { class: "series", d, stroke: "var(--c-load)" }));

  // 3. planned SOC
  const yS = (v) => P[2].t + P[2].h - (v / 100) * P[2].h;
  axis(root, yS, [0, 50, 100], m.l, W - m.r, "Batteri, %");
  if (config) {
    for (const ref of [config.reserve_soc, config.charge_stop_soc]) {
      const yy = Math.round(yS(ref)) + 0.5;
      root.append(svg("line", { class: "ref", x1: m.l, x2: W - m.r, y1: yy, y2: yy }));
    }
  }
  let sd = "";
  const first = bars.findIndex((b) => !b.past);
  if (first >= 0 && plan.soc0 != null) sd = `M${x(first)},${yS(plan.soc0)}`;
  bars.forEach((b, i) => {
    if (b.soc == null) return;
    sd += `${sd ? "L" : "M"}${x(i + 1)},${yS(b.soc)}`;
  });
  if (sd) root.append(svg("path", { class: "series", d: sd, stroke: "var(--c-soc)" }));

  // hour ticks + day separators (under the last panel; separators through all panels)
  const tickEvery = band < 9 ? 6 : 3;
  bars.forEach((b, i) => {
    const hour = hourOf(b.start);
    if (hour % tickEvery === 0) root.append(svgText("tick", cx(i), H - 8, String(hour).padStart(2, "0"), "middle"));
    if (i > 0 && b.start.slice(0, 10) !== bars[i - 1].start.slice(0, 10)) {
      const xx = Math.round(x(i)) + 0.5;
      root.append(svg("line", { class: "baseline", x1: xx, x2: xx, y1: P[0].t, y2: P[2].t + P[2].h }));
      root.append(svgText("day-label", xx + 4, P[0].t + 10, "i morgen"));
    }
  });

  // now marker
  const now = Date.now();
  const idx = bars.findIndex((b) => { const s = new Date(b.start).getTime(); return now >= s && now < s + 3600e3; });
  if (idx >= 0) {
    const xx = Math.round(x(idx + (now - new Date(bars[idx].start).getTime()) / 3600e3)) + 0.5;
    root.append(svg("line", { class: "now", x1: xx, x2: xx, y1: P[0].t - 4, y2: P[2].t + P[2].h }));
    root.append(svgText("now-label", xx, P[0].t - 6, "nu", "middle"));
  }

  // shared hover: one hit column per hour across all three panels
  const tip = $("#tooltip");
  const hover = svg("line", { class: "hover-line", y1: P[0].t, y2: P[2].t + P[2].h, visibility: "hidden" });
  root.append(hover);
  bars.forEach((b, i) => {
    const label = b.past ? "Tidligere" : LABELS[b.state] || "–";
    const hit = svg("rect", { class: "hit", x: x(i), y: P[0].t, width: band, height: P[2].t + P[2].h - P[0].t, tabindex: 0,
      "aria-label": `${hhmm(b.start)}: ${fmt(val(b))} kr/kWh, ${label}, sol ${fmt(b.pv, nf1)} kWh, forbrug ${fmt(b.load, nf1)} kWh` +
        (b.soc != null ? `, batteri ${nf0.format(b.soc)} %` : "") });
    const show = (ev) => {
      priceBars[i].classList.add("active");
      hover.setAttribute("x1", cx(i)); hover.setAttribute("x2", cx(i)); hover.setAttribute("visibility", "visible");
      const head = make("div", "tl");
      const k = make("span", "k"); k.style.background = b.past || !b.state ? "var(--c-past)" : `var(--c-${b.state})`;
      head.append(k, `${label} · ${hhmm(b.start)}`);
      const rows = [make("div", "tv", `${fmt(val(b))} kr/kWh`), head];
      if (b.parts) {
        rows.push(make("div", null, plan.tariff_source === "eloverblik" ? "Tariffer fra dine målepunkter (DataHub)" : "Tariffer fra netselskabets prisliste"));
        const p = b.parts;
        rows.push(make("div", null, `Spot ${fmt(b.price)} + nettarif ${fmt(p.grid)} + Energinet ${fmt(p.energinet)}`),
          make("div", null, `+ elafgift ${fmt(p.tax, nf3)} + elhandler ${fmt(p.supplier)}, + ${nf0.format(plan.vat * 100)} % moms`));
      } else {
        rows.push(make("div", null, `Spot ${fmt(b.price)} + fast tillæg ${fmt(plan.buy_addon)}`));
      }
      rows.push(
        make("div", null, `Sol ${fmt(b.pv, nf1)} · forbrug ${fmt(b.load, nf1)} kWh${b.past ? " (målt)" : ""}`));
      if (b.soc != null) rows.push(make("div", null, `Batteri ${nf0.format(b.soc)} % ved timens slut`));
      if (b.grid_out > 0.05) rows.push(make("div", null, `Sælger ${nf1.format(b.grid_out)} kWh (batteriet er fuldt)`));
      if (b.reason) rows.push(make("div", "reason", b.reason));
      tip.replaceChildren(...rows);
      tip.hidden = false;
      const r = ev && ev.clientX != null ? { x: ev.clientX, y: ev.clientY } : (() => { const bb = hit.getBoundingClientRect(); return { x: bb.x + bb.width / 2, y: bb.y + 40 }; })();
      const tw = tip.offsetWidth;
      tip.style.left = `${Math.min(window.innerWidth - tw - 8, Math.max(8, r.x - tw / 2))}px`;
      tip.style.top = `${Math.max(8, r.y - tip.offsetHeight - 14)}px`;
    };
    const hide = () => { priceBars[i].classList.remove("active"); hover.setAttribute("visibility", "hidden"); tip.hidden = true; };
    hit.addEventListener("pointermove", show);
    hit.addEventListener("pointerleave", hide);
    hit.addEventListener("focus", () => show(null));
    hit.addEventListener("blur", hide);
    root.append(hit);
  });
  box.append(root);

  // table view
  const today = bars[0].start.slice(0, 10);
  $("#plan-table tbody").replaceChildren(...bars.map((b) => {
    const tr = document.createElement("tr");
    tr.append(make("td", null, `${b.start.slice(0, 10) === today ? "i dag" : "i morgen"} ${hhmm(b.start)}`),
      make("td", null, fmt(val(b))), make("td", null, fmt(b.price)),
      make("td", null, b.past ? "(tidligere)" : LABELS[b.state]),
      make("td", null, fmt(b.pv, nf1)), make("td", null, fmt(b.load, nf1)),
      make("td", null, b.soc == null ? "–" : nf0.format(b.soc)), make("td", null, b.reason || ""));
    return tr;
  }));

  // summary + notes
  const s = plan.summary;
  text($("#plan-summary"), `Resten af planen: sol ${nf1.format(s.pv_kwh)} kWh, forbrug ${nf1.format(s.load_kwh)} kWh, ` +
    `køb ${nf1.format(s.import_kwh)} kWh, salg ${nf1.format(s.export_kwh)} kWh, ` +
    (s.grid_charge_hours ? `${s.grid_charge_hours} timer med netladning.` : "ingen netladning."));
  const notes = [];
  if (plan.solar_source === "open-meteo") notes.push(`Sol fra Open-Meteo, planlagt med ${nf0.format(plan.solar_factor * 100)} % af prognosen.`);
  else if (plan.solar_source === "profil") notes.push("Sol fra de seneste dages målinger (ingen prognose).");
  else notes.push(plan.has_location ? "Ingen solprognose lige nu – planen regner uden sol." : "Indtast din position under Indstillinger for at få solprognose.");
  notes.push(plan.load_source === "profil" ? `Forbrug lært af ${plan.profile_days} dages målinger.` : "Forbruget er et standardgæt, indtil appen har målt i ca. 3 dage.");
  if (!bars.some((b) => b.start.slice(0, 10) !== today)) notes.push("Morgendagens priser kommer ca. kl. 13.");
  if (!plan.auto) notes.push("Automatikken er slået fra – farverne viser hvad den ville gøre.");
  else if (plan.suggest_only) notes.push("Foreslå-kun: planen vises, men udføres ikke.");
  if (plan.solar_error) notes.push(plan.solar_error);
  if (plan.tariff_source === "eloverblik") notes.push("Tariffer og afgifter hentet fra dine egne målepunkter i DataHub.");
  if (plan.tariff_error) notes.push(`${plan.tariff_error}${plan.tariffs ? "" : " Bruger det faste tillæg indtil videre."}`);
  else if (!plan.tariffs) notes.push("Vælg dit netselskab under Indstillinger, så planen kender de rigtige tariffer.");
  text($("#plan-note"), notes.join(" "));
  text($("#plan-sub"), `Hvad en købt kWh koster pr. time (spotpris ${plan.area}${plan.tariffs ? " + tariffer, afgift og moms" : " + fast tillæg"}). Stiplede linjer: reserve og netladegrænse.`);
}

async function refreshPlan() {
  $("#chart").classList.add("loading");
  try { plan = await api("/api/plan"); } catch (e) { if (e.message === "unauthorized") return; }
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

// The page shows compass degrees (north 0, east 90, south 180, west 270); the server and
// Open-Meteo use azimuth from south (south 0, east -90, west 90). Convert only here.
function compassFromAzimuth(az) { return (((Number(az) + 180) % 360) + 360) % 360; }
function azimuthFromCompass(deg) {
  const az = ((((Number(deg) - 180) % 360) + 540) % 360) - 180;  // -180..179
  return az === -180 && Number(deg) === 360 ? 180 : az;
}

function planeRow(p) {
  const node = $("#plane-row").content.firstElementChild.cloneNode(true);
  for (const k of ["name", "kwp", "tilt"]) $(`[name=${k}]`, node).value = p[k] ?? "";
  $("[name=compass]", node).value = p.azimuth == null ? "" : compassFromAzimuth(p.azimuth);
  $(".remove", node).addEventListener("click", () => node.remove());
  return node;
}

const NUMS = ["min_gain", "buy_addon", "supplier_ore", "solar_factor", "battery_kwh", "charge_power_kw", "discharge_power_kw",
  "default_daily_kwh", "charge_stop_soc", "reserve_soc", "soc_hysteresis", "write_budget"];
const OPTIONAL = ["latitude", "longitude", "max_grid_import_kw"];  // empty = null

let companies = null;
function fillTariffs(gln, code) {
  const f = $("#cfg-form");
  const sel = f.elements.grid_tariff_code;
  const c = (companies || []).find((x) => x.gln === gln);
  const opts = c ? c.tariffs : (code ? [{ code, note: code }] : []);
  sel.replaceChildren(...opts.map((t) => { const o = make("option", null, `${t.note} (${t.code})`); o.value = t.code; return o; }));
  sel.disabled = !opts.length;
  if (code && opts.some((t) => t.code === code)) sel.value = code;
}
function fillCompanies(cfg) {
  const sel = $("#cfg-form").elements.grid_gln;
  const none = make("option", null, "Intet valgt – brug fast tillæg"); none.value = "";
  const list = companies || [];
  const opts = list.map((c) => { const o = make("option", null, c.name); o.value = c.gln; return o; });
  if (cfg.grid_gln && !list.some((c) => c.gln === cfg.grid_gln)) {
    const o = make("option", null, `GLN ${cfg.grid_gln}`); o.value = cfg.grid_gln; opts.push(o);
  }
  sel.replaceChildren(none, ...opts);
  sel.value = cfg.grid_gln || "";
  fillTariffs(cfg.grid_gln, cfg.grid_tariff_code);
}
async function loadCompanies() {
  try {
    companies = await api("/api/tariffs/companies");
    text($("#tariff-msg"), "");
  } catch (e) {
    if (e.message === "unauthorized") return;
    text($("#tariff-msg"), `${e.message}. Prøv igen senere.`);
  }
  if (config) fillCompanies(config);
}

function fillForm(cfg) {
  config = cfg;
  fillCompanies(cfg);
  const f = $("#cfg-form");
  // Skip a field the page doesn't have rather than stop: one missing field must not
  // leave every field after it empty.
  for (const k of ["price_auto", "price_suggest_only"]) if (f.elements[k]) f.elements[k].checked = cfg[k];
  for (const k of [...NUMS, ...OPTIONAL]) if (f.elements[k]) f.elements[k].value = cfg[k] ?? "";
  $("#windows").replaceChildren(...cfg.windows.map(windowRow));
  $("#planes").replaceChildren(...cfg.planes.map(planeRow));
}

function readForm() {
  const f = $("#cfg-form");
  const out = {
    price_auto: f.elements.price_auto.checked,
    price_suggest_only: f.elements.price_suggest_only.checked,
    windows: [...document.querySelectorAll("#windows .win")].map((n) => ({
      days: [...n.querySelectorAll(".days input:checked")].map((c) => Number(c.value)),
      start: $("[name=start]", n).value,
      end: $("[name=end]", n).value,
      state: $("[name=state]", n).value,
      label: $("[name=label]", n).value.trim(),
      enabled: $("[name=enabled]", n).checked,
    })),
    planes: [...document.querySelectorAll("#planes .plane")].map((n) => ({
      name: $("[name=name]", n).value.trim(),
      kwp: Number($("[name=kwp]", n).value),
      tilt: Number($("[name=tilt]", n).value),
      azimuth: azimuthFromCompass($("[name=compass]", n).value),
    })),
  };
  for (const k of NUMS) out[k] = Number(f.elements[k].value);
  for (const k of OPTIONAL) out[k] = f.elements[k].value === "" ? null : Number(f.elements[k].value);
  out.grid_gln = f.elements.grid_gln.value || null;
  out.grid_tariff_code = out.grid_gln ? f.elements.grid_tariff_code.value || null : null;
  return out;
}

// ---------------------------------------------------------------- eloverblik
const GLN_NAMES = { "5790000432752": "Energinet" };  // others come from the company list
function renderEloverblik(st) {
  const status = $("#elo-status");
  status.className = "small";
  const names = Object.fromEntries((companies || []).map((c) => [c.gln, c.name]));
  if (!st.configured) {
    text(status, "Ingen token – bruger netselskabet valgt ovenfor.");
  } else if (st.error) {
    status.className = "small err";
    text(status, `${st.error} Indtil da bruges netselskabet valgt ovenfor.`);
  } else if (st.fetched_at) {
    text(status, `Forbundet${st.from_env ? " (token fra .env)" : ""}: ${st.metering_points.length} målepunkter, hentet ${fmtStamp(st.fetched_at, { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" })}. Planen bruger disse tariffer:`);
  } else {
    text(status, "Token gemt – henter …");
  }
  $("#elo-charges").replaceChildren(...(st.charges || []).map((c) =>
    make("li", null, `${c.name} (${c.code}) – ${GLN_NAMES[c.owner] || names[c.owner] || `netselskab ${c.owner}`}`)));
  for (const e of st.meter_errors || []) $("#elo-charges").append(make("li", null, `Fejl: ${e}`));
  $("#elo-clear").hidden = !st.configured || st.from_env;
}
async function refreshEloverblik() {
  try { renderEloverblik(await api("/api/eloverblik")); } catch { /* status shown elsewhere */ }
}
$("#elo-save").addEventListener("click", async () => {
  const input = $("#elo-token");
  const token = input.value.trim();
  if (!token) return input.focus();
  text($("#elo-status"), "Gemmer og henter fra Eloverblik …");
  try {
    renderEloverblik(await api("/api/eloverblik/token", { method: "PUT", body: JSON.stringify({ token }) }));
    input.value = "";
    refreshPlan(); refreshLog();
  } catch (e) { $("#elo-status").className = "small err"; text($("#elo-status"), `Ikke gemt: ${e.message}`); }
});
$("#elo-clear").addEventListener("click", async () => {
  if (!confirm("Fjern Eloverblik-token fra denne maskine?")) return;
  renderEloverblik(await api("/api/eloverblik/token", { method: "DELETE" }));
  refreshPlan(); refreshLog();
});

$("#cfg-form").elements.grid_gln.addEventListener("change", (e) => fillTariffs(e.target.value, null));

$("#add-plane").addEventListener("click", () => {
  $("#planes").append(planeRow({ name: "", kwp: 1, tilt: 35, azimuth: 0 }));
});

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
    refreshStatus(); refreshPlan(); refreshLog();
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
  loadCompanies().then(refreshEloverblik);
  refreshPlan();
  refreshLog();
  timers = [
    setInterval(refreshStatus, 2000),
    setInterval(refreshLog, 15000),
    setInterval(refreshPlan, 5 * 60 * 1000),
  ];
}
start();
