// Swing Board: a static app. The data is one encrypted file the GitHub Action writes; this page decrypts it
// with your passphrase (Web Crypto, on your phone) and shows it. Nothing is sent anywhere except GitHub,
// and only when you tap a button that starts a workflow.
import { ghDispatch, ghToken, repo, setGhToken } from "./github.js";

const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
const usd = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" });
const usd0 = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", maximumFractionDigits: 0 });
const M = "−";
const money = (v) => (v == null ? "—" : (v < 0 ? M : "") + usd.format(Math.abs(v)));
const whole = (v) => (v == null ? "—" : (v < 0 ? M : "") + usd0.format(Math.abs(v)));
const signed = (v) => (v == null ? "—" : (v > 0 ? "+" : v < 0 ? M : "") + usd.format(Math.abs(v)));
const pct = (v, d = 2) => (v == null ? "—" : (v > 0 ? "+" : v < 0 ? M : "") + Math.abs(v).toFixed(d) + "%");
const plain = (v, d = 1) => (v == null ? "—" : (v < 0 ? M : "") + Math.abs(v).toFixed(d) + "%");
const num = (v, d = 2) => (v == null ? "—" : (v < 0 ? M : "") + Math.abs(v).toFixed(d));
const tone = (v) => (v > 0 ? "up" : v < 0 ? "down" : "muted");
const ago = (ts) => {
  const s = (Date.now() - (ts > 1e12 ? ts : ts * 1000)) / 1000;
  if (s < 90) return "just now";
  if (s < 3600) return `${Math.round(s / 60)} min ago`;
  if (s < 86400) return `${Math.round(s / 3600)} h ago`;
  return `${Math.round(s / 86400)} d ago`;
};
const RATING = { strong_buy: "Strong buy", buy: "Buy", hold: "Hold" };
const ACTION = { sell: "Sell", trim: "Trim", add: "Add", keep: "Keep" };
const chip = (cls, text) => `<span class="act act-${cls}">${esc(text)}</span>`;
const earn = (sym) => {
  const e = D?.earnings?.[sym];
  if (!e) return "";
  const when = new Date(e.date + "T12:00").toLocaleDateString([], { month: "short", day: "numeric" });
  return `<span class="pill ${e.days <= 10 ? "warn" : ""}">Earnings ${e.estimated ? "~" : ""}${when}${e.estimated ? " (est.)" : ""}</span>`;
};
const fact = (label, value) => `<div><div class="label">${esc(label)}</div><div class="num">${value}</div></div>`;

const SECTIONS = [
  { key: "home", label: "Home", icon: "⌂", primary: true },
  { key: "trades", label: "Trades", icon: "⇅", primary: true },
  { key: "auto", label: "Auto", icon: "◈", primary: true },
  { key: "week", label: "Week", icon: "★" },
  { key: "portfolio", label: "Portfolio", icon: "◎", primary: true },
  { key: "market", label: "Market", icon: "↗" },
  { key: "record", label: "Record", icon: "✓" },
  { key: "settings", label: "Settings", icon: "⚙" },
];
let D = null; // the decrypted data

// ---------------------------------------------------------------- decrypt
const b64 = (s) => Uint8Array.from(atob(s), (c) => c.charCodeAt(0));

async function decrypt(env, pass) {
  const base = await crypto.subtle.importKey("raw", new TextEncoder().encode(pass), "PBKDF2", false, ["deriveKey"]);
  const key = await crypto.subtle.deriveKey({ name: "PBKDF2", salt: b64(env.salt), iterations: env.iter, hash: "SHA-256" },
    base, { name: "AES-GCM", length: 256 }, false, ["decrypt"]);
  const pt = await crypto.subtle.decrypt({ name: "AES-GCM", iv: b64(env.iv) }, key, b64(env.ct));
  return JSON.parse(new TextDecoder().decode(pt));
}

// A new version of the app was published: fetch the start page past the browser's cache, then reload into it.
const APP_VERSION = "__APP_VERSION__";
async function updateIfNew(meta) {
  if (!meta?.v || APP_VERSION.startsWith("__") || meta.v === APP_VERSION) return false;
  if (sessionStorage.getItem("sbUpdatedTo") === meta.v) return false;  // tried once already: don't loop
  sessionStorage.setItem("sbUpdatedTo", meta.v);
  try { await fetch("./", { cache: "reload" }); await fetch("index.html", { cache: "reload" }); } catch { /* reload anyway */ }
  location.reload();
  return true;
}

let loadedOnce = false;
async function load() {
  if (!loadedOnce) {
    try { if (await updateIfNew(await (await fetch(`meta.json?t=${Date.now()}`, { cache: "no-store" })).json())) return; } catch { /* offline */ }
  }
  const pass = localStorage.getItem("sbPass");
  if (!pass) return lockScreen();
  let env;
  try {
    env = await (await fetch(`data.enc.json?t=${Date.now()}`, { cache: "no-store" })).json();
  } catch (e) {
    $("#view").innerHTML = `<div class="empty">No data yet. The first build may still be running (Actions tab on GitHub).</div>`;
    return;
  }
  try {
    D = await decrypt(env, pass);
  } catch {
    localStorage.removeItem("sbPass");
    return lockScreen("That passphrase didn't open the data. Try again.");
  }
  $("#modeBadge").hidden = !D.demo;
  $("#updated").textContent = D.builtAt ? `Updated ${ago(D.builtAt)}` : "";
  banners();
  route();
  const asked = +localStorage.getItem(REFRESH_AT) || 0;  // a refresh asked for before the app was reopened: keep waiting
  const firstLoad = !loadedOnce; loadedOnce = true;
  if (firstLoad && !D.demo && Date.now() - asked < 5 * 60_000 && (D.builtAt || 0) * 1000 < asked) waitForNewData(D.builtAt || 0);
  else if (sentOrders().length && !waitTimer) waitForNewData(D.builtAt || 0);  // an order's result isn't in yet
  else if (firstLoad && !D.demo && ghToken() && marketHours() && Date.now() / 1000 - (D.builtAt || 0) > 35 * 60) refresh();  // stale: GitHub skipped a run
}

function lockScreen(msg = "") {
  $("#tabbar").hidden = true;
  $("#view").innerHTML = `<div class="lock card"><h2>Unlock</h2>
    <p>Your portfolio data is encrypted. Enter the passphrase you saved as <code>SITE_PASSPHRASE</code> in GitHub. It stays on this device.</p>
    ${msg ? `<p class="down">${esc(msg)}</p>` : ""}
    <form id="unlock"><div class="field"><input id="pass" type="password" autocomplete="current-password" placeholder="Passphrase" required></div>
    <button class="btn primary">Unlock</button></form></div>`;
  $("#unlock").onsubmit = (e) => {
    e.preventDefault();
    localStorage.setItem("sbPass", $("#pass").value);
    $("#tabbar").hidden = false;
    $("#view").innerHTML = `<div class="empty">Decrypting…</div>`;
    load();
  };
}

function banners() {
  const b = $("#banner");
  const msgs = [];
  if (D.login && !D.demo) {
    if (!D.login.connected) msgs.push(`Schwab login needed. <button class="btn small" data-go="settings">Log in</button>`);
    else if (D.login.login_expires_in_hours != null && D.login.login_expires_in_hours < 36)
      msgs.push(`Schwab login expires in ${Math.round(D.login.login_expires_in_hours)} h. <button class="btn small" data-go="settings">Log in again</button>`);
  }
  (D.errors || []).filter((e) => !e.startsWith("Schwab login")).forEach((e) => msgs.push(esc(e)));
  b.hidden = !msgs.length;
  b.innerHTML = msgs.map((m) => `<div>${m}</div>`).join("");
  $$("[data-go]", b).forEach((x) => (x.onclick = () => (location.hash = x.dataset.go)));
}

// ---------------------------------------------------------------- shell
function buildNav() {
  const primary = SECTIONS.filter((s) => s.primary);
  $("#tabbar").innerHTML = primary.map((s) => `<button data-tab="${s.key}"><span aria-hidden="true">${s.icon}</span>${s.label}</button>`).join("")
    + `<button data-tab="more"><span aria-hidden="true">☰</span>More</button>`;
  $("#sidebar").innerHTML = SECTIONS.map((s) => `<button data-tab="${s.key}"><span aria-hidden="true">${s.icon}</span>${s.label}</button>`).join("");
  $$("[data-tab]").forEach((b) => (b.onclick = () => (location.hash = b.dataset.tab)));
  $("#reload").onclick = refresh;
}

// ↻: with a GitHub token, start a price refresh at Schwab and show it when it lands (about 1–2 min).
// Without one, it only re-reads the latest published data. Scheduled refreshes run either way.
const REFRESH_AT = "sbRefreshAt";
let waitTimer = null;

function etNow() {  // today's date and minutes since midnight, New York time
  const f = Object.fromEntries(new Intl.DateTimeFormat("en-US", { timeZone: "America/New_York", year: "numeric", month: "2-digit",
    day: "2-digit", hour: "2-digit", minute: "2-digit", weekday: "short", hourCycle: "h23" }).formatToParts(new Date()).map((x) => [x.type, x.value]));
  return { date: `${f.year}-${f.month}-${f.day}`, min: +f.hour * 60 + +f.minute, weekday: !["Sat", "Sun"].includes(f.weekday) };
}
// The full analysis runs by itself at 9:31 am Eastern. If it hasn't yet today, the next refresh runs it (~6 min).
const fullDue = () => { const t = etNow(); return !D?.demo && t.weekday && t.min >= 9 * 60 + 31 && D?.fullRunDate !== t.date; };
const marketHours = () => { const t = etNow(); return t.weekday && t.min >= 9 * 60 && t.min <= 16 * 60 + 30; };

async function refresh() {
  const btn = $("#reload");
  if (!ghToken() || !D || D.demo) { $("#view").innerHTML = `<div class="empty">Loading…</div>`; return load(); }
  const since = D.builtAt || 0;
  const last = +localStorage.getItem(REFRESH_AT) || 0;
  if (Date.now() - last > 90_000) {  // one request per 1.5 min: repeat taps just keep waiting for it
    btn.disabled = true;
    try {
      await ghDispatch("build.yml", { mode: "quick" });
      localStorage.setItem(REFRESH_AT, String(Date.now()));
    } catch (e) {
      btn.disabled = false;
      $("#updated").textContent = `Couldn't start a refresh: ${e.message}`;
      return;
    }
  }
  waitForNewData(since);
}

function waitForNewData(since) {
  clearTimeout(waitTimer);
  const btn = $("#reload"), started = Date.now(), full = fullDue();
  btn.disabled = true;
  $("#updated").textContent = full ? "Running today's analysis… ~6 min" : "Getting prices… ~2 min";
  const tick = async () => {
    try {
      const meta = await (await fetch(`meta.json?t=${Date.now()}`, { cache: "no-store" })).json();
      if (await updateIfNew(meta)) return;
      if ((meta.builtAt || 0) > since && (!full || meta.mode === "full")) { waitTimer = null; btn.disabled = false; return load(); }
    } catch { /* not published yet: keep waiting */ }
    if (Date.now() - started > (full ? 12 : 6) * 60_000) {
      waitTimer = null;
      btn.disabled = false;
      $("#updated").textContent = `Updated ${ago(D.builtAt)} · refresh still running, tap ↻ again soon`;
      return;
    }
    waitTimer = setTimeout(tick, 10_000);
  };
  waitTimer = setTimeout(tick, 20_000);
}

function route() {
  if (!D) return;
  const key = location.hash.replace(/^#/, "") || "home";
  const views = { home, trades, auto, week, portfolio, market, record, settings, more };
  const fn = views[key] || home;
  const sec = SECTIONS.find((s) => s.key === key);
  $$("[data-tab]").forEach((b) => b.classList.toggle("active", b.dataset.tab === key || (b.dataset.tab === "more" && sec && !sec.primary)));
  document.title = `${sec ? sec.label : "Home"} · Swing Board`;
  window.scrollTo(0, 0);
  try { $("#view").innerHTML = fn(); bind(); }
  catch (e) { $("#view").innerHTML = `<div class="empty">Something went wrong: ${esc(e.message)}</div>`; console.error(e); }
}

function bind() {
  $$("[data-go]").forEach((x) => (x.onclick = () => (location.hash = x.dataset.go)));
  const s = $("#settingsForm");
  if (s) bindSettings();
  if ($("#botControls")) bindAuto();
  $$("[data-order]").forEach((x) => (x.onclick = () => openOrder(x.dataset.order, x.dataset.sym)));
  $$("#orderAcct").forEach((x) => (x.onchange = () => { localStorage.setItem(ORDER_ACCT, x.value); route(); }));
}

// ---------------------------------------------------------------- views
function regimeLine() {
  const r = D.market?.regime;
  if (!r) return "";
  return `<b>${esc(r.regime)}</b> · grade ${r.score != null ? Math.round(r.score) : "—"}/100 (${esc(r.band || "")}), ${esc(r.direction || "")}`;
}

function home() {
  const t = D.portfolio?.totals || {};
  const act = (D.plan || []).filter((h) => h.action !== "keep");
  const entries = (D.alerts || []).filter((a) => a.key.startsWith("entry:")).slice(0, 3);
  const b = D.budget || {};
  return `
  <section class="card">
    <div class="hero-label">Total value</div>
    <div class="hero num">${money(t.value)}</div>
    <div class="num ${tone(t.dayPL)}">${signed(t.dayPL)} (${pct(t.dayPLPct)}) <span class="muted">today</span></div>
    <div class="kpis">
      <div class="kpi"><div class="label">Cash</div><div class="value">${whole(t.cash)}</div></div>
      <div class="kpi"><div class="label">Unrealized P/L</div><div class="value ${tone(t.unrealizedPL)}">${whole(t.unrealizedPL)}</div></div>
      <div class="kpi"><div class="label">Holdings</div><div class="value">${(D.portfolio?.positions || []).length}</div></div>
    </div>
  </section>
  ${botCard()}
  ${ordersCard(true)}
  <section class="card"><h2>Do this</h2>
    ${act.length || entries.length ? "" : `<p class="muted">Nothing to change right now. Every holding has a stop; the rules will flag it if one is hit.</p>`}
    ${act.map((h) => `<div class="item"><div class="item-head"><span class="sym">${esc(h.symbol)}</span>${chip(h.action, ACTION[h.action])}</div>
      <p class="why">${esc(h.why.join(" "))}</p>${planButton(h)}</div>`).join("")}
    ${entries.map((a) => `<div class="item"><div class="item-head"><span>${esc(a.text)}</span>${chip("buy", "Buy range")}</div>
      ${buyButton(a.key.split(":")[1])}</div>`).join("")}
    ${act.length ? `<button class="btn small" data-go="portfolio">Every holding →</button>` : ""}
  </section>
  <section class="card"><h2>Market</h2>
    <p>${regimeLine()}</p>
    <p class="small muted">Risk per trade: ${plain(b.riskPct, 2)} of the account (${whole(b.riskDollars)}), up to ${b.maxOpenTrades ?? "—"} open swing trades.</p>
  </section>
  <section class="card"><h2>Best setups now</h2>${bestNow()}
    <button class="btn small" data-go="trades">All setups →</button></section>
  <section class="card"><h2>This week's top 5</h2>${weekRows((D.week?.picks || []).slice(0, 5), true)}
    <button class="btn small" data-go="week">Full list →</button></section>
  <p class="small muted">Built ${D.builtAt ? ago(D.builtAt) : "—"} (${esc(D.mode)} run). Full analysis: ${esc(D.fullRunDate || "—")}.</p>`;
}

const ZONE = { in: ["In buy range", "up"], below: ["Below buy range", "up"], above: ["Above buy range", "warn"], unknown: ["No live price", "muted"] };

function bestNow() {
  const open = (D.setups || []).filter((s) => !s.held);
  const ready = open.filter((s) => s.zone !== "above").slice(0, 5);
  const above = open.filter((s) => s.zone === "above").length;
  return `${ready.length ? setupList(ready, true) : `<p class="muted">None in their buy range right now.</p>`}
    ${above ? `<p class="small muted">${above} more ran above their buy range: don't chase them. They come back if they pull back into range,
      and tomorrow morning's analysis finds new ones.</p>` : ""}`;
}

function setupList(list, compact = false) {
  if (!list.length) return `<p class="muted">No setups right now. That's normal in a weak or choppy market.</p>`;
  const cash = D.portfolio?.totals?.cash ?? 0;
  return list.map((s) => `<div class="item">
    <div class="item-head"><span><span class="sym">${esc(s.symbol)}</span> <span class="small muted">${esc(s.description || "")}</span></span>
      <span class="pill">${esc(s.style === "short" ? "Short" : "Medium")} · ${esc(s.styleLabel)}</span></div>
    ${earn(s.symbol) ? `<div class="chips">${earn(s.symbol)}${D.earnings[s.symbol].days <= s.maxDays + 1 ? ` <span class="small warn">Reports during this trade's time limit: the auto-trader skips it.</span>` : ""}</div>` : ""}
    <p class="why">${esc(s.label)}${s.quality?.length ? ` <span class="muted">(${esc(s.quality.join(", "))})</span>` : ""}</p>
    ${s.zone ? `<p class="small"><span class="${ZONE[s.zone][1]}">${ZONE[s.zone][0]}</span>${s.livePrice ? ` · now ${money(s.livePrice)}` : ""}${s.zone === "above"
      ? ` (${plain(s.abovePct)} over): don't chase it, buy only if it pulls back into range.` : s.zone === "below" ? ": a buy now fills at the lower price." : ""}</p>` : ""}
    <div class="facts">
      ${fact("Buy range", `${money(s.entryLow)}–${money(s.entryHigh)}`)}
      ${fact("Stop", money(s.stop))}
      ${fact("Target", money(s.target))}
      ${fact("Shares", s.shares)}
      ${compact ? "" : fact("Cost", whole(s.cost))}
      ${compact ? "" : fact("Risk if stopped", whole(s.riskDollars))}
      ${compact ? "" : fact("Time limit", `${s.maxDays} days`)}
      ${compact ? "" : fact("Setup record", s.record?.n ? `${s.record.avgR >= 0 ? "+" : ""}${num(s.record.avgR)}R · ${s.record.winRate}% wins (${s.record.n})` : "new")}
    </div>
    ${s.sizeNote ? `<p class="small muted">${esc(s.sizeNote)}</p>` : ""}
    ${!compact && s.cost > cash ? `<p class="small warn">${s.cashShares ? `Your ${whole(cash)} cash covers ${s.cashShares} share${s.cashShares > 1 ? "s" : ""}.` : `You don't have the cash for this yet.`}
      The full size needs ${whole(s.cost - cash)} more: sell or trim something first, or buy fewer shares.</p>` : ""}
    ${s.held ? `<p class="small muted">You already own it.</p>` : buyButton(s.symbol)}
  </div>`).join("");
}

function trades() {
  const b = D.budget || {};
  const list = D.setups || [];
  return `<section class="card"><h2>Swing setups</h2>
    <p class="small">Each setup has a buy range, a stop, a target and a time limit. Shares are sized so hitting the stop loses about
      <b>${whole(b.riskDollars)}</b> (${plain(b.riskPct, 2)} of the account; less when the market is weak), and no position is more than 25% of the account.</p>
    <p class="small muted">Market: ${regimeLine()} · up to ${b.maxOpenTrades ?? "—"} open swing trades.
      Short = 2–5 days, medium = 1–3 weeks. If a setup doesn't reach its buy range within 3 days, skip it.</p></section>
  ${ordersCard()}
  <section class="card">${setupList(list)}</section>`;
}

function weekRows(picks, compact = false) {
  if (!picks.length) return `<p class="muted">No list yet: it's built on Monday morning.</p>`;
  return picks.map((p) => `<div class="item">
    <div class="item-head"><span><span class="muted">#${p.rank}</span> <span class="sym">${esc(p.symbol)}</span>
      <span class="small muted">${esc(p.sector || "")}</span></span>${chip(p.rating, RATING[p.rating])}</div>
    ${compact ? "" : `<p class="why">${esc((p.why || []).join("; "))}</p>`}
    <div class="facts">
      ${fact("Since Monday", `<span class="${tone(p.sinceListPct)}">${pct(p.sinceListPct)}</span>`)}
      ${fact("vs S&P 500", `<span class="${tone(p.vsSpyPct)}">${pct(p.vsSpyPct)}</span>`)}
      ${compact ? "" : fact("Buy range", p.entryLow ? `${money(p.entryLow)}–${money(p.entryHigh)}` : "—")}
      ${compact ? "" : fact("Stop", money(p.stop))}
    </div>
    ${p.inEntryZone ? `<p class="small up">In its buy range now.</p>` : ""}
    ${p.belowStop ? `<p class="small down">Below its stop: the idea is off.</p>` : ""}
    ${compact ? "" : buyButton(p.symbol)}
  </div>`).join("");
}

function week() {
  const w = D.week;
  if (!w) return `<div class="empty">No weekly list yet. It's built on Monday morning (or the first full run of the week).</div>`;
  const reg = w.regime || {};
  return `<section class="card"><h2>Week of ${esc(w.week)}</h2>
    <p class="small">Top-down: the market grade (${reg.score != null ? Math.round(reg.score) : "—"}, ${esc(reg.regime || "")}) picks which stock traits count,
      the strongest sectors (${esc((w.sectors?.sectors || []).join(", "))}) set where to look, then ${w.poolSize ?? "—"} stocks were scored and the best 50 got a chart read.
      Ratings come from the chart: <b>strong buy</b> = a setup now and a top-15 score; <b>buy</b> = uptrend or a setup; <b>hold</b> = wait for a better entry.</p>
    <p class="small muted">S&P 500 since Monday: ${pct(w.spySinceListPct)}. Every buy is graded at Friday's close against it.</p></section>
  <section class="card">${weekRows(w.picks || [])}</section>`;
}

function portfolio() {
  const plan = D.plan || [];
  const r = D.risk || {};
  const m = r.metrics || {};
  return `${ordersCard()}<section class="card"><h2>Your holdings: the plan</h2>
    <p class="small muted">Every holding has a stop that only moves up (highest price minus 2.5× its average daily range), so a winner keeps its gains.
      Holdings bought from a setup also have a target and a time limit.</p>
    ${plan.map((h) => `<div class="item">
      <div class="item-head"><span><span class="sym">${esc(h.symbol)}</span> <span class="small muted">${plain(h.weightPct)} of account</span></span>${chip(h.action, ACTION[h.action])}</div>
      <p class="why">${esc(h.why.join(" "))}</p>
      ${earn(h.symbol) ? `<div class="chips">${earn(h.symbol)}${D.earnings[h.symbol].days <= 3 ? ` <span class="small warn">A stop can't protect against an earnings gap: decide before the report.</span>` : ""}</div>` : ""}
      <div class="facts">
        ${fact("Price", money(h.price))}
        ${fact("Stop", `${money(h.stop)}${h.stopDistancePct != null ? ` <span class="muted">(${plain(h.stopDistancePct)} away)</span>` : ""}`)}
        ${h.target ? fact("Target", money(h.target)) : ""}
        ${fact("P/L", `<span class="${tone(h.unrealizedPLPct)}">${pct(h.unrealizedPLPct, 1)}</span>`)}
        ${fact("Trend", esc(h.trend || "—"))}
        ${fact("Trait score", h.percentile != null ? `beats ${h.percentile}% of stocks` : "—")}
      </div>
      ${planButton(h)}
      ${h.signals?.length ? `<details><summary>Chart signals</summary><ul class="small">${h.signals.map((s) => `<li>${esc(s)}</li>`).join("")}</ul></details>` : ""}
    </div>`).join("") || `<p class="muted">No holdings.</p>`}
  </section>
  <section class="card"><h2>Risk</h2>
    <div class="kpis">
      <div class="kpi"><div class="label">Beta (vs S&P 500)</div><div class="value">${num(m.beta)}</div></div>
      <div class="kpi"><div class="label">Volatility (yearly)</div><div class="value">${plain(m.annualVolPct)}</div></div>
      <div class="kpi"><div class="label">Worst drop (1 yr)</div><div class="value">${plain(m.maxDrawdownPct)}</div></div>
      <div class="kpi"><div class="label">Largest position</div><div class="value">${plain(m.largestPositionPct)}</div></div>
    </div>
    ${(r.clusters || []).map((c) => `<p class="small">Move together: <b>${esc(c.symbols.join(", "))}</b> = ${plain(c.weight)} of the account.</p>`).join("")}
    <p class="small muted">Beta 2 means it tends to move about twice as much as the S&P 500, both ways.</p>
  </section>`;
}

function market() {
  const h = D.market?.health || {};
  const sec = D.market?.sectors || [];
  return `<section class="card"><h2>Market grade</h2>
    <div class="hero num">${h.score != null ? Math.round(h.score) : "—"}<span class="muted" style="font-size:16px"> /100 ${esc(h.band || "")}</span></div>
    <p>${regimeLine()}</p>
    ${(h.components || []).map((c) => `<div class="small" style="margin:8px 0"><div class="item-head"><span>${esc(c.label || c.key)}</span><span class="num">${Math.round(c.score)}</span></div>
      <div class="bar-track"><div class="bar-fill" style="width:${Math.max(2, Math.min(100, c.score))}%"></div></div></div>`).join("")}
    <p class="small muted">The grade doesn't mean "buy" or "sell". It sets how much risk each trade takes and which stock traits the list favors.</p></section>
  <section class="card"><h2>Sectors</h2><div class="scroll"><table class="t"><tr><th>Sector</th><th>Rank</th><th>1 mo</th><th>3 mo</th><th>vs S&P (3 mo)</th></tr>
    ${sec.map((s) => `<tr><td>${esc(s.sector)}</td><td>${s.rank ?? "—"}</td><td class="${tone(s.return1MPct)}">${pct(s.return1MPct, 1)}</td>
      <td class="${tone(s.return3MPct)}">${pct(s.return3MPct, 1)}</td><td class="${tone(s.vsSpy3MPct)}">${pct(s.vsSpy3MPct, 1)}</td></tr>`).join("")}
  </table></div></section>`;
}

function stat(s) {
  return s && s.n ? `${s.avgEdgePct >= 0 ? "+" : ""}${num(s.avgEdgePct)}% vs S&P · ${s.hitRate}% beat it (${s.n})` : "not graded yet";
}

function record() {
  const rec = D.record || {};
  const w = rec.weekly || {};
  const st = rec.setups || {};
  const rules = D.rules || {};
  const active = rules.active?.rules?.setups || {};
  return `<section class="card"><h2>Weekly list</h2>
    <p>${stat(w.overall)}</p>
    ${Object.entries(w.byRating || {}).map(([k, v]) => `<p class="small">${esc(RATING[k] || k)}: ${stat(v)}</p>`).join("")}
    <p class="small muted">Each buy on the list is graded from Monday to Friday's close against the S&P 500.</p></section>
  <section class="card"><h2>Setups (in R)</h2>
    <p class="small muted">R = what the trade made divided by what it risked. +2R means it made twice its risk; −1R means it hit its stop.</p>
    <div class="scroll"><table class="t"><tr><th>Setup</th><th>Live trades</th><th>Wins</th><th>Avg</th><th>Past year</th><th>Stop / target</th><th>On</th></tr>
    ${Object.entries(st).map(([k, v]) => { const bt = rec.backtest?.[k]?.current; return `<tr><td>${esc(k)}</td><td>${v.n}</td><td>${v.winRate != null ? v.winRate + "%" : "—"}</td>
      <td class="${tone(v.avgR)}">${v.avgR != null ? num(v.avgR) + "R" : "—"}</td>
      <td>${bt?.older?.n ? `${num(bt.older.avgR)}R / ${num(bt.recent.avgR)}R` : "—"}</td>
      <td>${active[k] ? `${active[k].stopAtr} ATR / ${active[k].targetR}R` : "—"}</td><td>${active[k]?.enabled === false ? "off" : "yes"}</td></tr>`; }).join("")}
    </table></div>
    <p class="small muted">"Past year" = the same rules replayed on the last year of daily prices (older half / recent half), from Saturday's tune.</p></section>
  <section class="card"><h2>Closed trades</h2>
    ${(rec.journal || []).length ? `<div class="scroll"><table class="t"><tr><th>Stock</th><th>Closed</th><th>Return</th><th>R</th><th>Setup</th></tr>
    ${rec.journal.map((j) => `<tr><td>${esc(j.symbol)}</td><td>${esc(j.closed)}</td><td class="${tone(j.returnPct)}">${pct(j.returnPct, 1)}</td>
      <td>${j.r != null ? num(j.r) : "—"}</td><td>${esc(j.setup || "held")}</td></tr>`).join("")}</table></div>` : `<p class="muted">None yet. When you sell a holding, it lands here.</p>`}
  </section>
  ${labCard()}
  <section class="card"><h2>Rule changes</h2>
    ${D.tuner?.frozen !== false ? `<p class="small"><b>Self-tuning is paused.</b> About 30 trades per half-year is too few to tell a better setting from luck,
      so it reports what it <i>would</i> change and changes nothing until the backtest proves the tuner helps.</p>
      ${(D.tuner?.wouldChange || []).length ? `<p class="small muted">Would have changed: ${esc(D.tuner.wouldChange.join("; "))}</p>` : ""}`
      : `<p class="small muted">Each Saturday the app tests other stop/target sizes and trait weights on past data and keeps a change only if it does better in both the older and the recent half.</p>`}
    ${(rules.history || []).map((v) => `<p class="small"><b>v${v.version}</b>${v.active ? " (in use)" : ""} · ${esc(v.note)} <span class="muted">${v.created_at ? ago(v.created_at) : ""}</span></p>`).join("")}
    <h3>Trait weights (playbook) v${rules.playbook?.version ?? 1}</h3>
    ${(rules.playbookHistory || []).map((v) => `<p class="small"><b>v${v.version}</b>${v.active ? " (in use)" : ""} · ${esc(v.note)}</p>`).join("") || `<p class="small muted">Starting weights.</p>`}
  </section>`;
}

function labCard() {
  const L = D.lab;
  if (!L) return `<section class="card"><h2>Backtest lab</h2><p class="small muted">No backtest yet. On GitHub: Actions → Backtest → Run workflow
    (needs the Schwab login). It replays today's rules and each proposed change on ~20 years of daily prices, using who was really
    in the S&P 500 / Nasdaq-100 at the time.</p></section>`;
  const r1 = (x) => (x == null ? "—" : (x > 0 ? "+" : "") + num(x));
  const base = L.variants[0] || {};
  return `<section class="card"><h2>Backtest lab</h2>
    <p class="small muted">${esc(L.window?.start)} to ${esc(L.window?.end)} · ${L.data?.symbols} stocks · results from ${esc(L.window?.holdoutStart)} on are a holdout no rule was tuned on.
      SPY buy-and-hold: ${plain(L.spy?.cagrPct)} a year, worst drop ${plain(L.spy?.maxDrawdownPct)}.</p>
    ${L.variants.map((v, i) => `<div class="item">
      <div class="item-head"><span>${i === 0 ? "<b>Today's rules</b>" : esc(v.name)}</span>
        <span class="num ${tone(v.account?.cagrPct)}" style="white-space:nowrap">${pct(v.account?.cagrPct, 1)} <span class="muted small">/yr</span></span></div>
      <div class="facts">
        ${fact("Trades", v.signals.n ?? "—")}
        ${fact("Avg per trade", `<span class="${tone(v.signals.avgR)}">${r1(v.signals.avgR)}R</span>${v.signals.ci95R != null ? ` <span class="muted">±${num(v.signals.ci95R)}</span>` : ""}`)}
        ${fact("Wins", `${v.signals.winRate ?? "—"}%`)}
        ${fact("$1k account: worst drop", plain(v.account?.maxDrawdownPct))}
        ${fact("Holdout (unseen)", `<span class="${tone(v.holdout.avgR)}">${r1(v.holdout.avgR)}R</span> <span class="muted">(${v.holdout.n ?? 0})</span>`)}
        ${fact("Luck-adjusted", v.dsr != null ? `${Math.round(v.dsr * 100)}% real` : "—")}
      </div></div>`).join("")}
    <details><summary>Today's rules by setup and era</summary>
      <p class="small">${Object.entries(base.bySetup || {}).map(([k, s]) => `${esc(k)}: ${s.n} trades, ${r1(s.avgR)}R`).join(" · ")}</p>
      <p class="small">${(base.eras || []).map((e) => `${esc(e.era)}: ${r1(e.avgR)}R (${e.n})`).join(" · ")}</p></details>
    <details><summary>How to read this</summary><ul class="small">
      <li>R = profit divided by the risk at entry. "±" is the 95% range: if two versions' ranges overlap a lot, the difference may be luck.</li>
      <li>Avg R isn't comparable between exit styles (dip-buy exits use a wider emergency stop), so the $1k account column is the fair comparison.</li>
      <li>A change is worth adopting only if it beats today's rules in most eras <i>and</i> in the holdout.</li>
      <li>"Luck-adjusted" is the deflated Sharpe ratio: the chance the account's edge is real after allowing for how many versions were tried.</li>
      ${(L.notes || []).map((n) => `<li>${esc(n)}</li>`).join("")}</ul></details>
  </section>`;
}

function more() {
  return `<section class="card">${SECTIONS.filter((s) => !s.primary).map((s) => `<button class="btn" style="width:100%;margin:4px 0;text-align:left" data-go="${s.key}">${s.icon} ${s.label}</button>`).join("")}</section>`;
}

function settings() {
  const login = D.login || {};
  const sch = D.schwab || {};
  const loginUrl = sch.appKey && sch.callbackUrl
    ? `https://api.schwabapi.com/v1/oauth/authorize?client_id=${encodeURIComponent(sch.appKey)}&redirect_uri=${encodeURIComponent(sch.callbackUrl)}` : "";
  return `<section class="card"><h2>Schwab</h2>
    <p>${D.demo ? "Demo data (no Schwab app key set)." : login.connected
      ? `<span class="status-dot status-ok"></span>Connected. Login expires in ${Math.round(login.login_expires_in_hours)} h (Schwab's 7-day limit).`
      : `<span class="status-dot status-bad"></span>Not connected.`}</p>
    ${loginUrl ? `<a class="btn primary" href="${esc(loginUrl)}">Log in to Schwab</a>` : `<p class="small muted">Add SCHWAB_APP_KEY and SCHWAB_CALLBACK_URL as GitHub secrets first.</p>`}
    <p class="small muted">After you log in, Schwab sends you back to this site's login page, which hands the one-time code to a GitHub workflow.
      That needs the GitHub token below.</p></section>
  <section class="card"><h2>GitHub token (for login and "run now")</h2>
    <form id="settingsForm">
      <div class="field"><label for="gh">Fine-grained token with <b>Actions: read and write</b> on ${esc(repo().full)} only</label>
        <input id="gh" type="password" placeholder="${ghToken() ? "Saved on this device" : "github_pat_…"}" autocomplete="off"></div>
      <div class="stack"><button class="btn">Save</button>${ghToken() ? `<button type="button" id="ghClear" class="btn">Remove</button>` : ""}</div>
    </form>
    <p class="small muted">Stored only on this device. It can start this repo's workflows and nothing else.</p></section>
  <section class="card"><h2>Run now</h2>
    <div class="stack"><button class="btn" data-run="full">◆ Full analysis (~8 min)</button></div>
    <p class="small muted">Normally it runs by itself: the full analysis at 9:31 am each weekday and price checks every 30 minutes until the close.
      For fresh prices any time, tap ↻ at the top: it pulls them from Schwab and shows them in about 2 minutes
      (about 6 if today's 9:31 analysis hasn't run yet: then it runs that first).</p></section>
  <section class="card"><h2>Data collection</h2>${collectedCard()}</section>
  <section class="card"><h2>This device</h2><button id="forget" class="btn">Lock (forget the passphrase)</button></section>`;
}

function collectedCard() {
  const c = D.collected;
  if (!c || !c.snapshotDays) return `<p class="small muted">Starts after the first weekday close with a Schwab login: option prices for every stock,
    upcoming earnings dates and VIX levels, saved daily (Schwab keeps no option history, so the app builds its own to test option signals later).</p>`;
  const sy = Object.entries(c.symbols || {});
  return `<p class="small">${c.snapshotDays} day${c.snapshotDays > 1 ? "s" : ""} of option snapshots (${esc(c.firstDay)} to ${esc(c.lastDay)}, ${c.stocksLastDay} stocks on the last day).
    Earnings dates: ${c.earningsKnown} confirmed, ${c.earningsEstimated} estimated.</p>
    ${sy.length ? `<p class="small muted">Index symbols Schwab serves: ${sy.map(([k, v]) => `${esc(k)} ${v ? "✓" : "✗"}`).join(" · ")}</p>` : ""}
    <p class="small muted">Option signals need about a year of history before they can be trusted.</p>`;
}

function bindSettings() {
  $("#settingsForm").onsubmit = (e) => {
    e.preventDefault();
    const v = $("#gh").value.trim();
    if (v) { setGhToken(v); route(); }
  };
  const clr = $("#ghClear");
  if (clr) clr.onclick = () => { setGhToken(""); route(); };
  $("#forget").onclick = () => { localStorage.removeItem("sbPass"); location.reload(); };
  $$("[data-run]").forEach((b) => (b.onclick = async () => {
    b.disabled = true;
    try {
      await ghDispatch("build.yml", { mode: b.dataset.run });
      b.textContent = "Started. Tap ↻ in a few minutes.";
    } catch (e) { b.textContent = e.message; }
  }));
}

// ---------------------------------------------------------------- order buttons
// Buy / Sell / Trim send a sealed order to the "Place order" workflow, which checks it and places it at Schwab.
// Buys use only real cash (never borrowed money, even in a margin account); sells only shares you own.
const SENT = "sbOrdersSent";
const ORDER_ACCT = "sbOrderAcct";
const tradeAcct = () => {
  const list = D.trade?.accounts || [];
  return list.find((a) => a.id === localStorage.getItem(ORDER_ACCT)) || list[0] || null;
};
const setupFor = (sym) => (D.setups || []).find((s) => s.symbol === sym);
const heldIn = (sym) => tradeAcct()?.held?.[sym] || null;
const sellLimit = (price) => Math.floor(price * 0.997 * 100) / 100;

function sentOrders() {
  let list = [];
  try { list = JSON.parse(localStorage.getItem(SENT) || "[]"); } catch { /* ignore */ }
  const done = new Set((D?.trade?.recent || []).map((r) => r.id));
  return list.filter((o) => !done.has(o.id) && Date.now() - o.at < 15 * 60_000);
}

function buyButton(sym) {
  const s = setupFor(sym), a = tradeAcct();
  if (!s || !a || s.held || s.zone === "above" || a.botSymbols?.includes(sym)) return "";
  return `<div class="order-row"><button class="btn small primary" data-order="buy" data-sym="${esc(sym)}">Buy ${esc(sym)}…</button></div>`;
}

// Should this holding's sell orders at Schwab change? Compares them with the plan's stop and target.
// Never suggests lowering a stop you set higher; trailing stops move on their own, so only their share count is checked.
function exitsAdvice(h) {
  const held = heldIn(h.symbol);
  if (!held || !h.stop || !h.price || !["keep", "add"].includes(h.action)) return null;
  if (tradeAcct()?.botSymbols?.includes(h.symbol)) return null;
  const ex = held.exits || {}, why = [];
  let stop = ex.stop && ex.stop > h.stop ? ex.stop : h.stop;
  if (stop >= h.price * 0.995) return null;            // the plan says sell, not protect
  const target = h.target && h.target > h.price * 1.001 ? h.target : null;
  if (!ex.stop) why.push(`No stop order at Schwab: set one at ${money(stop)}.`);
  else if (!ex.trailing && h.stop > ex.stop * 1.005) why.push(`Raise the stop from ${money(ex.stop)} to ${money(h.stop)} (the plan's stop has moved up).`);
  if (ex.stop && (ex.stopQty || 0) < held.qty) why.push(`The stop covers ${ex.stopQty || 0} of your ${held.qty} shares.`);
  if (target && !ex.target) why.push(`No target order: add a limit sell at ${money(target)}.`);
  else if (target && ex.target && Math.abs(ex.target / target - 1) > 0.02) why.push(`Move the target from ${money(ex.target)} to ${money(target)}.`);
  if (ex.trailing) stop = ex.stop;                     // keep your trailing stop's level as the floor if it's replaced
  return why.length ? { why, stop, target, qty: held.qty, old: ex } : null;
}

function exitsBlock(h) {
  const adv = exitsAdvice(h);
  if (!adv) return "";
  return `<div class="exits-tip"><p class="small"><b>Update sell orders:</b> ${esc(adv.why.join(" "))}</p>
    <div class="order-row"><button class="btn small" data-order="protect" data-sym="${esc(h.symbol)}">Update ${esc(h.symbol)} sell orders…</button></div></div>`;
}

function planButton(h) {
  if (h.action === "add") return buyButton(h.symbol).replace(`>Buy ${esc(h.symbol)}…<`, `>Buy more ${esc(h.symbol)}…<`) + exitsBlock(h);
  if (h.action === "keep") return exitsBlock(h);
  if (h.action !== "sell" && h.action !== "trim") return "";
  if (!tradeAcct()) return "";
  if (tradeAcct().botSymbols?.includes(h.symbol)) return `<p class="small muted">The auto-trader manages its own ${esc(h.symbol)} shares.</p>`;
  if (!heldIn(h.symbol)) return `<p class="small muted">Not held in ${esc(tradeAcct().name)}, so no button here.</p>`;
  return `<div class="order-row"><button class="btn small ${h.action === "sell" ? "danger" : ""}" data-order="${h.action}" data-sym="${esc(h.symbol)}">
    ${h.action === "sell" ? "Sell" : "Trim"} ${esc(h.symbol)}…</button></div>`;
}

const STATUS = { FILLED: ["Filled", "add"], WORKING: ["Working", "hold"], QUEUED: ["Queued", "hold"], ACCEPTED: ["Working", "hold"],
  PENDING_ACTIVATION: ["Working", "hold"], AWAITING_PARENT_ORDER: ["Working", "hold"], CANCELED: ["Cancelled", "keep"],
  EXPIRED: ["Expired, not filled", "keep"], REJECTED: ["Rejected", "sell"], REPLACED: ["Replaced", "keep"] };

function ordersCard(onlyIfAny = false) {
  const sent = sentOrders(), recent = (D.trade?.recent || []).slice(0, 8);
  if (onlyIfAny && !sent.length && !recent.some((r) => Date.now() / 1000 - r.at < 86400)) return "";
  const a = tradeAcct();
  const rows = sent.map((o) => `<div class="item"><div class="item-head"><span><span class="sym">${esc(o.symbol)}</span>
      <span class="small muted">${esc(o.kind === "protect" ? "update sell orders," : o.kind)} ${o.qty}</span></span>${chip("hold", "Sending to Schwab…")}</div>
      <p class="small muted">Takes about a minute to place, then the app refreshes.</p></div>`).join("")
    + recent.map((r) => {
      const [word, cls] = r.status === "placed" || r.status === "error"
        ? (STATUS[r.schwabStatus] || ["Placed", "add"]) : ["Not placed", "sell"];
      return `<div class="item"><div class="item-head"><span><span class="sym">${esc(r.symbol || "—")}</span>
        <span class="small muted">${esc(r.kind === "protect" ? "update sell orders," : r.kind || "")} ${r.qty ?? ""} · ${r.at ? ago(r.at) : ""}</span></span>${chip(cls, word)}</div>
        <p class="small">${esc(r.message || "")}</p>
        ${(r.notes || []).map((n) => `<p class="small muted">${esc(n)}</p>`).join("")}</div>`;
    }).join("");
  const list = D.trade?.accounts || [];
  return `<section class="card"><h2>Orders from the app</h2>
    ${list.length > 1 ? `<div class="field"><label for="orderAcct">Account the buttons trade in</label><select id="orderAcct">
      ${list.map((x) => `<option value="${esc(x.id)}" ${a && x.id === a.id ? "selected" : ""}>${esc(x.name)}</option>`).join("")}</select></div>` : ""}
    ${a ? `<p class="small muted">${list.length > 1 ? "" : `Account: <b>${esc(a.name)}</b> · `}${whole(a.cash)} cash to spend.
      Buys use only real cash (minus open buy orders and the auto-trader's money), never borrowed money; sells only shares you own.</p>`
      : `<p class="small warn">No account found in your Schwab login, so the order buttons are off.</p>`}
    ${rows || `<p class="muted small">None yet. Tap Buy, Sell or Trim on a setup or holding.</p>`}</section>`;
}

function openOrder(kind, sym) {
  const a = tradeAcct();
  if (!a) return;
  let o, intro;
  if (kind === "protect") {
    const h = (D.plan || []).find((x) => x.symbol === sym), adv = h && exitsAdvice(h);
    if (!adv) return;
    o = { kind, symbol: sym, price: h.price, stop: adv.stop, target: adv.target, max: adv.qty, qty: adv.qty, old: adv.old };
    intro = `<p class="small">${esc(adv.why.join(" "))}</p><p class="small muted">This cancels every open sell order for ${esc(sym)} at Schwab,
      checks they're gone, then places the new stop${adv.target ? " and target as a pair (when one fills, Schwab cancels the other)" : ""},
      good till cancelled. If Schwab refuses the new orders, your old stop is put back. Works any time, even with the market closed.</p>`;
  } else if (kind === "buy") {
    const s = setupFor(sym);
    if (!s) return;
    const limit = s.entryHigh, max = Math.floor(a.cash / limit);
    o = { kind, symbol: sym, limit, stop: s.stop, target: s.target, max, qty: Math.max(0, Math.min(s.shares || 0, max)) };
    intro = `<p class="small">${esc(s.label)} · ${esc(s.styleLabel || "")}. Limit buy at the top of the buy range, today only.
      If it fills, Schwab holds the stop and target (good till cancelled) until one of them hits.</p>`;
  } else {
    const h = (D.plan || []).find((x) => x.symbol === sym), held = heldIn(sym);
    if (!h || !held || !h.price) return;
    const cost = held.avgPrice || 0;
    o = { kind, symbol: sym, price: h.price, limit: sellLimit(h.price), max: held.qty, planStop: h.stop || null,
      stop: kind === "trim" ? Math.max(cost, h.stop || 0) || null : null,
      qty: kind === "trim" ? Math.max(1, Math.floor(held.qty / 2)) : held.qty };
    intro = `<p class="small">${esc(h.why.join(" "))}</p><p class="small muted">Limit sell about 0.3% under the price (${money(o.limit)} now), today only.
      Any stop or target orders already open for ${esc(sym)} are cancelled first so the shares can be sold.
      ${kind === "trim" ? `The shares you keep get a stop at ${money(o.stop)} (your cost or the current stop, whichever is higher).` : ""}</p>`;
  }
  const sheet = document.createElement("div");
  sheet.className = "sheet-back";
  sheet.innerHTML = `<div class="sheet card" role="dialog" aria-modal="true" aria-label="Confirm order">
    <div class="item-head"><h2>${kind === "buy" ? "Buy" : kind === "sell" ? "Sell" : kind === "protect" ? "Update sell orders:" : "Trim"} ${esc(sym)}</h2>${chip(kind === "buy" ? "buy" : kind === "protect" ? "hold" : kind, "Real order")}</div>
    ${intro}
    ${kind === "protect" ? `<div class="field"><label for="oStop">New stop</label><input id="oStop" type="number" inputmode="decimal" step="0.01" value="${o.stop.toFixed(2)}" style="max-width:120px"></div>
      <div class="field"><label for="oTarget">New target (leave empty for none)</label><input id="oTarget" type="number" inputmode="decimal" step="0.01" value="${o.target ? o.target.toFixed(2) : ""}" style="max-width:120px"></div>` : ""}
    <div class="field"><label for="oQty">Shares${kind === "buy" ? ` (cash covers up to ${o.max})` : ` (you hold ${o.max} in this account)`}</label>
      <input id="oQty" type="number" inputmode="numeric" min="1" max="${o.max}" step="1" value="${o.qty}" style="max-width:120px"></div>
    <div class="facts" id="oFacts"></div>
    <p class="small muted">Account: <b>${esc(a.name)}</b>. ${kind === "buy" ? "Paid with real cash only, never borrowed. " : ""}Schwab checks the order before it's placed.${kind === "protect" ? "" : " It goes out only 9:30 am–4 pm Eastern."}</p>
    <p class="small warn" id="oMsg"></p>
    <div class="stack"><button class="btn" id="oCancel">Cancel</button><button class="btn primary" id="oGo">Place order</button></div></div>`;
  document.body.appendChild(sheet);
  const qtyEl = $("#oQty", sheet), go = $("#oGo", sheet), msg = $("#oMsg", sheet);
  const facts = () => {
    const q = parseInt(qtyEl.value, 10) || 0;
    if (kind === "protect") {
      o.stop = parseFloat($("#oStop", sheet).value) || 0;
      o.target = parseFloat($("#oTarget", sheet).value) || null;
    }
    $("#oFacts", sheet).innerHTML = kind === "protect"
      ? `${fact("Price now", money(o.price))}${fact("Old stop", o.old.stop ? money(o.old.stop) : "none")}${fact("New stop", money(o.stop))}
         ${fact("Old target", o.old.target ? money(o.old.target) : "none")}${fact("New target", o.target ? money(o.target) : "none")}
         ${fact("Locked in at stop", whole(q * o.stop))}`
      : kind === "buy"
      ? `${fact("Limit", money(o.limit))}${fact("Stop", money(o.stop))}${fact("Target", money(o.target))}
         ${fact("Cost", whole(q * o.limit))}${fact("Risk if stopped", whole(q * (o.limit - o.stop)))}${fact("Gain at target", whole(q * (o.target - o.limit)))}`
      : `${fact("Price now", money(o.price))}${fact("Limit", money(o.limit))}${fact("About", whole(q * o.limit))}
         ${kind === "trim" ? fact("Keeps", `${o.max - q} sh`) : ""}`;
    const badPx = kind === "protect" && !(o.stop > 0 && o.stop < o.price * 0.995 && (!o.target || o.target > o.price * 1.001));
    const bad = !(q >= 1 && q <= o.max) || badPx;
    go.disabled = bad;
    msg.textContent = badPx ? `The stop must be under the price (${money(o.price)}) and the target above it.` : bad ? (o.max < 1 ? (kind === "buy" ? `Not enough cash for 1 share (${whole(a.cash)}). The app never borrows.` : "No shares to sell.")
      : `Use 1 to ${o.max} shares.`) : (!ghToken() ? "Add your GitHub token in Settings first." : "");
    if (!ghToken()) go.disabled = true;
  };
  facts();
  qtyEl.oninput = facts;
  if (kind === "protect") { $("#oStop", sheet).oninput = facts; $("#oTarget", sheet).oninput = facts; }
  const close = () => sheet.remove();
  $("#oCancel", sheet).onclick = close;
  sheet.onclick = (e) => { if (e.target === sheet) close(); };
  go.onclick = async () => {
    const qty = parseInt(qtyEl.value, 10);
    go.disabled = true;
    msg.textContent = "Sending…";
    const cmd = { kind, id: crypto.randomUUID(), ts: Date.now() / 1000, symbol: sym, qty, accountId: a.id,
      limit: o.limit, stop: o.stop, target: o.target ?? null, planStop: o.planStop ?? null };
    try {
      const env = await seal(cmd, localStorage.getItem("sbPass") || "");
      await ghDispatch("trade.yml", { command: JSON.stringify(env) });
    } catch (e) { msg.textContent = e.message; go.disabled = false; return; }
    const list = sentOrders();
    list.push({ id: cmd.id, kind, symbol: sym, qty, at: Date.now() });
    localStorage.setItem(SENT, JSON.stringify(list));
    close();
    route();
    waitForNewData(D.builtAt || 0);
  };
}

// ---------------------------------------------------------------- auto-trader
const WANT = "sbBotWant";

function botWant() {
  // The settings to send next: what the last build applied, plus anything sent since that hasn't been applied yet.
  const b = D.bot || {};
  const applied = { ts: b.control?.ts || 0, enabled: !!b.enabled, live: !!b.live, accountId: b.accountId || null,
    resetId: b.control?.resetId || null, amount: b.start || null, addId: b.control?.addId || null, addAmount: null };
  try {
    const w = JSON.parse(localStorage.getItem(WANT) || "null");
    if (w && w.ts > applied.ts && Date.now() / 1000 - w.ts < 3600) return { ...w, waiting: true };
  } catch { /* ignore */ }
  return applied;
}

async function seal(obj, pass) {
  const enc = new TextEncoder();
  const salt = crypto.getRandomValues(new Uint8Array(16)), iv = crypto.getRandomValues(new Uint8Array(12));
  const base = await crypto.subtle.importKey("raw", enc.encode(pass), "PBKDF2", false, ["deriveKey"]);
  const key = await crypto.subtle.deriveKey({ name: "PBKDF2", salt, iterations: 310000, hash: "SHA-256" },
    base, { name: "AES-GCM", length: 256 }, false, ["encrypt"]);
  const ct = new Uint8Array(await crypto.subtle.encrypt({ name: "AES-GCM", iv }, key, enc.encode(JSON.stringify(obj))));
  const b = (u) => btoa(String.fromCharCode(...u));
  return { v: 1, salt: b(salt), iter: 310000, iv: b(iv), ct: b(ct) };
}

async function sendBot(changes) {
  const { waiting, ...base } = botWant();
  const want = { ...base, ...changes, ts: Date.now() / 1000 };
  const env = await seal(want, localStorage.getItem("sbPass") || "");
  await ghDispatch("control.yml", { command: JSON.stringify(env) });
  localStorage.setItem(WANT, JSON.stringify(want));
}

function botChips(b, w) {
  return `${chip(w.enabled ? "add" : "keep", w.enabled ? "On" : "Off")} ${chip(w.live ? "sell" : "hold", w.live ? "Real money" : "Practice")}`;
}

function botCard() {
  const b = D.bot;
  if (!b || !b.start) return "";
  const w = botWant();
  return `<section class="card"><div class="item-head"><h2>Auto-trader</h2><span>${botChips(b, w)}</span></div>
    <div class="num"><b>${money(b.equity)}</b> <span class="${tone(b.pnl)}">${signed(b.pnl)} (${pct(b.pnlPct)})</span>
      <span class="muted">from ${whole(b.start)}</span></div>
    <p class="small muted">${b.positions.length} open trade${b.positions.length === 1 ? "" : "s"}${b.pending.length ? `, ${b.pending.length} buy order${b.pending.length > 1 ? "s" : ""} waiting` : ""}.</p>
    <button class="btn small" data-go="auto">Open →</button></section>`;
}

function auto() {
  const b = D.bot;
  if (!b) return `<section class="card"><h2>Auto-trader</h2><p class="muted">It appears after the next run.</p></section>`;
  const w = botWant();
  const inTrades = b.positions.reduce((a, p) => a + (p.value || 0), 0);
  const accts = b.accounts || [];
  const acctName = (accts.find((a) => a.id === (w.accountId || b.accountId)) || {}).name;
  return `
  <section class="card">
    <div class="item-head"><h2>Auto-trader</h2><span>${botChips(b, w)}</span></div>
    ${b.start ? `<div class="hero-label">Its money now</div>
    <div class="hero num">${money(b.equity)}</div>
    <div class="num ${tone(b.pnl)}">${signed(b.pnl)} (${pct(b.pnlPct)}) <span class="muted">on ${whole(b.start)} put in${b.added ? ` (incl. ${whole(b.added)} added)` : ""}</span></div>
    <div class="kpis">
      <div class="kpi"><div class="label">Ready to spend</div><div class="value">${money(b.cash)}</div></div>
      <div class="kpi"><div class="label">In trades</div><div class="value">${money(inTrades)}</div></div>
      <div class="kpi"><div class="label">Settling (next day)</div><div class="value">${money(b.unsettled)}</div></div>
      <div class="kpi"><div class="label">In buy orders</div><div class="value">${money(b.reserved)}</div></div>
    </div>
    <p class="small muted">${b.stats.trades ? `${b.stats.trades} closed trades · ${b.stats.winRate}% wins · average ${num(b.stats.avgR)}R` : "No closed trades yet."}
      </p>
    ${acctName ? `<p class="small">Trades in <b>${esc(acctName)}</b></p>` : ""}`
    : `<p>Pick an amount below and press <b>Set amount</b>, then turn it on. It starts in <b>practice</b>: pretend orders against real prices, so you can watch it first.</p>`}
    ${b.paused ? `<p class="warn">${esc(b.paused)}</p>` : ""}
    ${w.waiting ? `<p class="warn small">Sent. It applies in 1–3 minutes: tap ↻ at the top to check.</p>` : ""}
  </section>

  ${b.start && b.scan?.status ? `<section class="card"><h2>Last check for buys</h2>
    <p class="small"><b>${esc(b.scan.at || "")}</b> · ${esc(b.scan.status)}</p>
    ${(b.scan.notes || []).map((n) => `<div class="item"><div class="item-head"><span class="sym">${esc(n.symbol)}</span>${chip("keep", "Skipped")}</div>
      <p class="small">${esc(n.why)}</p></div>`).join("")}
    <p class="small muted">It checks at every refresh. Setups outside their buy range aren't listed.</p></section>` : ""}

  <section class="card" id="botControls"><h2>Controls</h2>
    ${!ghToken() ? `<p class="warn small">Add your GitHub token in Settings first: the buttons send your settings through it.</p>` : ""}
    ${accts.length ? `<div class="field"><label for="botAcct">Account it trades in</label>
      <select id="botAcct" ${b.positions.length || b.pending.length ? "disabled" : ""}>
        <option value="">Choose…</option>
        ${accts.map((a) => `<option value="${esc(a.id)}" ${a.id === w.accountId ? "selected" : ""}>${esc(a.name)} · ${whole(a.cashForTrading)} cash</option>`).join("")}
      </select>
      <p class="small muted">Only the account picked here is ever used. It can be changed only while the bot has no open trades or buy orders.
        It spends only the account's real cash, never borrowed money, even in a margin account.</p></div>` : ""}
    <div class="stack"><button class="btn primary" id="botToggle" ${!w.amount ? "disabled" : ""}>${w.enabled ? "Turn off" : "Turn on"}</button></div>
    <p class="small muted">Off = no new buys (unfilled buy orders are cancelled). Open trades keep their stop-loss and target at Schwab.</p>
    <form id="botReset" class="field" style="margin-top:14px">
      <label for="botAmt">${b.start ? "Reset its money to" : "Amount it can trade with"}</label>
      <div class="stack"><input id="botAmt" type="number" min="50" step="1" inputmode="decimal" value="${esc(w.amount || 500)}" style="max-width:140px">
        <button class="btn">${b.start ? "Reset" : "Set amount"}</button></div>
    </form>
    <p class="small muted">The amount is a running total: wins add to it, losses come out of it. Reset sets it back to the number above
      and clears its record. Open trades keep running and count inside the new amount.</p>
    ${b.start ? `<form id="botAdd" class="field" style="margin-top:14px">
      <label for="botAddAmt">Add money (keeps its trades and record)</label>
      <div class="stack"><input id="botAddAmt" type="number" min="1" step="1" inputmode="decimal" placeholder="200" style="max-width:140px">
        <button class="btn">Add</button></div>
    </form>
    <p class="small muted">Adds to what it has now: open trades stay, and the amount you added counts as money put in, not profit.
      ${w.live ? "In real-money mode it still spends only cash that's actually in the account." : ""}</p>` : ""}
    <div class="stack" style="margin-top:14px">${w.live
      ? `<button class="btn" id="botLive" data-live="0" ${b.positions.length || b.pending.length ? "disabled" : ""}>Back to practice</button>`
      : `<button class="btn" id="botLive" data-live="1" ${!b.start ? "disabled" : ""}>Switch to real money</button>`}</div>
    <p class="small muted">${w.live ? "Real orders go to Schwab. To go back to practice, its open trades must close first."
      : "Practice places pretend orders against live prices. Switching to real money clears practice trades and starts real trading with the same amount."}</p>
    <p class="small" id="botMsg"></p>
  </section>

  <section class="card"><h2>Open trades</h2>
    ${b.positions.length ? b.positions.map((p) => `<div class="item">
      <div class="item-head"><span class="sym">${esc(p.symbol)}</span><span class="num ${tone(p.pnl)}">${signed(p.pnl)} (${pct(p.pnlPct)})</span></div>
      ${earn(p.symbol) ? `<div class="chips">${earn(p.symbol)}</div>` : ""}
      <div class="facts">${fact("Shares", p.qty)}${fact("Bought", money(p.entry))}${fact("Now", money(p.price))}
        ${fact("Stop", money(p.stop))}${fact("Target", money(p.target))}${fact("Since", esc(p.since))}</div>
      ${p.closing ? `<p class="small warn">Selling (${esc(p.closeReason || "")}).</p>` : p.protected === false ? `<p class="small warn">Stop/target not in place: it re-places them next run.</p>` : ""}
    </div>`).join("") : `<p class="muted">None.</p>`}
    ${b.pending.length ? `<h3>Buy orders waiting</h3>${b.pending.map((p) => `<div class="item"><div class="item-head"><span class="sym">${esc(p.symbol)}</span>
      <span class="small">${p.qty} up to ${money(p.limit)}</span></div><p class="small muted">Stop ${money(p.stop)} · target ${money(p.target)} · cancels at the close if not filled.</p></div>`).join("")}` : ""}
  </section>

  <section class="card"><h2>Closed trades</h2>
    ${b.closed.length ? `<div class="scroll"><table class="t"><tr><th>Stock</th><th>Closed</th><th>Why</th><th>P/L</th><th>R</th></tr>
      ${b.closed.map((c) => `<tr><td>${esc(c.symbol)}</td><td>${esc(c.closed)}</td><td>${esc(c.reason)}</td>
        <td class="${tone(c.pnl)}">${signed(c.pnl)}</td><td>${num(c.r)}</td></tr>`).join("")}</table></div>` : `<p class="muted">None yet.</p>`}
  </section>

  <section class="card"><h2>What it did</h2>
    ${b.log.length ? b.log.slice(0, 30).map((l) => `<div class="small ${l.level === "warn" ? "warn" : ""}" style="padding:4px 0">
      <span class="muted">${new Date(l.t * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" })}</span> ${esc(l.text)}</div>`).join("")
      : `<p class="muted">Nothing yet.</p>`}
  </section>

  <section class="card"><h2>How it trades</h2>
    <ul class="small">
      <li>Buys only the app's swing setups, and only while the price is inside the setup's buy range, between 9:45 am and 3:50 pm ET.</li>
      <li>Each trade risks up to ${b.rules.riskPct}% of its money (less in a weak market) and uses at most ${b.rules.maxPositionPct}% of it.
        ${b.rules.maxTrades ? `Up to ${b.rules.maxTrades} trades at once.` : "No limit on how many trades at once: its cash, the size of each trade and the sector limits below hold it back."} No fractional shares.</li>
      <li>Every buy carries its own stop-loss and target, held at Schwab (good-till-cancelled). Trades stay protected even if a run is late.</li>
      <li>The stop trails up as the price rises. A trade that runs out of time is sold.</li>
      <li>It never borrows (only the account's real cash, even in a margin account), never touches stocks you own yourself, and waits for sale money to settle (next business day) before reusing it.</li>
      <li>It skips stocks that report earnings during the trade's time limit, and sells before a confirmed report (a stop can't protect against an earnings gap).</li>
      <li>One trade per sector, except up to ${b.rules.topSectorTrades ?? 2} in each of the day's ${b.rules.topSectors ?? 3} strongest sectors on the sector board,
        and never more than ${b.rules.sectorRiskPct ?? 4}% of its money at risk in one sector. If its money falls ${b.rules.killDrawdownPct ?? 10}% from its best since the last reset, it stops buying until you turn it back on.</li>
      <li>Real orders are checked with Schwab's order preview first; a buy that fails the check is never sent.</li>
      ${b.rules.pdtGuard === false ? "" : `<li>Small margin accounts: it stops buying after 2 day trades in 5 days (pattern-day-trader guard, kept until Schwab's handling of the 2026 rule change is confirmed).</li>`}
    </ul>
    <p class="small muted">It checks every 30 minutes during the day (GitHub can run late). For an emergency stop, cancel its orders in the Schwab app.</p>
  </section>`;
}

function bindAuto() {
  const msg = $("#botMsg");
  const go = async (changes, btn) => {
    if (btn) btn.disabled = true;
    msg.textContent = "Sending…";
    try { await sendBot(changes); route(); }
    catch (e) { msg.textContent = e.message; if (btn) btn.disabled = false; }
  };
  const w = botWant();
  const acct = $("#botAcct");
  if (acct) acct.onchange = () => acct.value && go({ accountId: acct.value });
  $("#botToggle").onclick = (e) => {
    if (!w.enabled && w.live && !confirm(`Turn on REAL-money trading? It will place real orders in Schwab with up to ${whole(w.amount)}.`)) return;
    go({ enabled: !w.enabled }, e.target);
  };
  $("#botReset").onsubmit = (e) => {
    e.preventDefault();
    const amount = parseFloat($("#botAmt").value);
    if (!(amount >= 50)) { msg.textContent = "Use at least $50."; return; }
    if (D.bot.start && !confirm(`Reset the bot's money to ${whole(amount)} and clear its record?`)) return;
    go({ amount, resetId: crypto.randomUUID() });
  };
  const add = $("#botAdd");
  if (add) add.onsubmit = (e) => {
    e.preventDefault();
    const amount = parseFloat($("#botAddAmt").value);
    if (!(amount >= 1)) { msg.textContent = "Enter an amount to add."; return; }
    if (!confirm(`Add ${whole(amount)} to the auto-trader? Open trades and its record stay as they are.`)) return;
    go({ addAmount: amount, addId: crypto.randomUUID() });
  };
  $("#botLive").onclick = (e) => {
    const live = e.target.dataset.live === "1";
    if (live && !confirm(`Switch to REAL money? Practice trades are cleared, and ${w.enabled ? "it will start placing real orders in Schwab" : "real orders start once you turn it on"}, using up to ${whole(w.amount)}.`)) return;
    go({ live }, e.target);
  };
}

buildNav();
window.addEventListener("hashchange", route);
load();
