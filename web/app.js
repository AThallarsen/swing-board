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
const fact = (label, value) => `<div><div class="label">${esc(label)}</div><div class="num">${value}</div></div>`;

const SECTIONS = [
  { key: "home", label: "Home", icon: "⌂", primary: true },
  { key: "trades", label: "Trades", icon: "⇅", primary: true },
  { key: "week", label: "Week", icon: "★", primary: true },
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

async function load() {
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
  $("#reload").onclick = () => { $("#view").innerHTML = `<div class="empty">Loading…</div>`; load(); };
}

function route() {
  if (!D) return;
  const key = location.hash.replace(/^#/, "") || "home";
  const views = { home, trades, week, portfolio, market, record, settings, more };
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
  <section class="card"><h2>Do this</h2>
    ${act.length || entries.length ? "" : `<p class="muted">Nothing to change right now. Every holding has a stop; the rules will flag it if one is hit.</p>`}
    ${act.map((h) => `<div class="item"><div class="item-head"><span class="sym">${esc(h.symbol)}</span>${chip(h.action, ACTION[h.action])}</div>
      <p class="why">${esc(h.why.join(" "))}</p></div>`).join("")}
    ${entries.map((a) => `<div class="item"><div class="item-head"><span>${esc(a.text)}</span>${chip("buy", "Buy range")}</div></div>`).join("")}
    ${act.length ? `<button class="btn small" data-go="portfolio">Every holding →</button>` : ""}
  </section>
  <section class="card"><h2>Market</h2>
    <p>${regimeLine()}</p>
    <p class="small muted">Risk per trade: ${plain(b.riskPct, 2)} of the account (${whole(b.riskDollars)}), up to ${b.maxOpenTrades ?? "—"} open swing trades.</p>
  </section>
  <section class="card"><h2>Best setups now</h2>${setupList((D.setups || []).filter((s) => !s.held).slice(0, 5), true)}
    <button class="btn small" data-go="trades">All setups →</button></section>
  <section class="card"><h2>This week's top 5</h2>${weekRows((D.week?.picks || []).slice(0, 5), true)}
    <button class="btn small" data-go="week">Full list →</button></section>
  <p class="small muted">Built ${D.builtAt ? ago(D.builtAt) : "—"} (${esc(D.mode)} run). Full analysis: ${esc(D.fullRunDate || "—")}.</p>`;
}

function setupList(list, compact = false) {
  if (!list.length) return `<p class="muted">No setups right now. That's normal in a weak or choppy market.</p>`;
  const cash = D.portfolio?.totals?.cash ?? 0;
  return list.map((s) => `<div class="item">
    <div class="item-head"><span><span class="sym">${esc(s.symbol)}</span> <span class="small muted">${esc(s.description || "")}</span></span>
      <span class="pill">${esc(s.style === "short" ? "Short" : "Medium")} · ${esc(s.styleLabel)}</span></div>
    <p class="why">${esc(s.label)}${s.quality?.length ? ` <span class="muted">(${esc(s.quality.join(", "))})</span>` : ""}</p>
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
    ${s.held ? `<p class="small muted">You already own it.</p>` : ""}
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
  return `<section class="card"><h2>Your holdings: the plan</h2>
    <p class="small muted">Every holding has a stop that only moves up (highest price minus 2.5× its average daily range), so a winner keeps its gains.
      Holdings bought from a setup also have a target and a time limit.</p>
    ${plan.map((h) => `<div class="item">
      <div class="item-head"><span><span class="sym">${esc(h.symbol)}</span> <span class="small muted">${plain(h.weightPct)} of account</span></span>${chip(h.action, ACTION[h.action])}</div>
      <p class="why">${esc(h.why.join(" "))}</p>
      <div class="facts">
        ${fact("Price", money(h.price))}
        ${fact("Stop", `${money(h.stop)}${h.stopDistancePct != null ? ` <span class="muted">(${plain(h.stopDistancePct)} away)</span>` : ""}`)}
        ${h.target ? fact("Target", money(h.target)) : ""}
        ${fact("P/L", `<span class="${tone(h.unrealizedPLPct)}">${pct(h.unrealizedPLPct, 1)}</span>`)}
        ${fact("Trend", esc(h.trend || "—"))}
        ${fact("Trait score", h.percentile != null ? `beats ${h.percentile}% of stocks` : "—")}
      </div>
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
  <section class="card"><h2>Rule changes</h2>
    <p class="small muted">Each Saturday the app tests other stop/target sizes and trait weights on past data and keeps a change only if it does better in both the older and the recent half.</p>
    ${(rules.history || []).map((v) => `<p class="small"><b>v${v.version}</b>${v.active ? " (in use)" : ""} · ${esc(v.note)} <span class="muted">${v.created_at ? ago(v.created_at) : ""}</span></p>`).join("")}
    <h3>Trait weights (playbook) v${rules.playbook?.version ?? 1}</h3>
    ${(rules.playbookHistory || []).map((v) => `<p class="small"><b>v${v.version}</b>${v.active ? " (in use)" : ""} · ${esc(v.note)}</p>`).join("") || `<p class="small muted">Starting weights.</p>`}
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
    <div class="stack"><button class="btn" data-run="quick">↻ Prices &amp; plan (~2 min)</button><button class="btn" data-run="full">◆ Full analysis (~8 min)</button></div>
    <p class="small muted">Normally it runs by itself: the full analysis each weekday morning and price checks every 30 minutes until the close.</p></section>
  <section class="card"><h2>This device</h2><button id="forget" class="btn">Lock (forget the passphrase)</button></section>`;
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

buildNav();
window.addEventListener("hashchange", route);
load();
