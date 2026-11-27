"use strict";
// TIA dashboard. All state comes from the server (tia/state.py). Polls /api/version every 2 s.

const TOKEN = new URLSearchParams(location.search).get("t") || "";
const S = { tab: "review", data: null, version: -1, bill: null, billId: null, filter: "all", q: "",
            preview: null, events: [], confirmUntil: 0, logActor: "all", zoom: 1, details: false };

// ------------------------------------------------------------------ helpers
const $ = (sel, el = document) => el.querySelector(sel);
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

// Indian grouping on the decimal STRING ("1396896.00" -> "₹13,96,896.00"); never a float.
function inr(s) {
  if (s === null || s === undefined || s === "") return "—";
  s = String(s); let neg = s.startsWith("-"); if (neg) s = s.slice(1);
  let [w, f = "00"] = s.split(".");
  let last3 = w.slice(-3), rest = w.slice(0, -3);
  if (rest) last3 = "," + last3;
  rest = rest.replace(/\B(?=(\d{2})+(?!\d))/g, ",");
  return (neg ? "-" : "") + "₹" + rest + last3 + "." + (f + "00").slice(0, 2);
}
const pages = (b) => (b.pages || []).map((p) => "p." + p).join(" + ");
function pageTitle(b) { return (b.page_refs || []).map((r) => `${r.file.split(/[\\/]/).pop()} page ${r.page}`).join(", "); }
const chip = (txt, cls) => `<span class="chip ${esc(cls || txt)}">${esc(txt)}</span>`;
const TRIAGE = { auto_ok: ["nothing to question", "ok"], needs_review: ["needs review", "warn"], blocked: ["✗ blocked", "block"] };
const srcLabel = (s) => s.startsWith("agent_vision_") ? "AI vision (you accepted)" : s.startsWith("system_suggestion_") ? "suggestion (you accepted)" : s.startsWith("ai_") ? "AI (accepted)" : s;
const triageChip = (t) => (TRIAGE[t] ? chip(TRIAGE[t][0], TRIAGE[t][1]) : "");
const sevIcon = { block: "✗", warn: "⚠", info: "i" };

async function api(path, body) {
  const opt = { headers: { "X-TIA-Token": TOKEN } };
  if (body !== undefined) {
    opt.method = "POST";
    opt.headers["Content-Type"] = "application/json";
    opt.headers["X-TIA-Click"] = "1";
    opt.body = JSON.stringify(body);
  }
  const r = await fetch(path, opt);
  const j = await r.json().catch(() => ({ ok: false, code: "BAD_RESPONSE", error: "server sent no JSON" }));
  if (!j.ok) throw j;
  return j;
}
// Plain-language messages (tia/messages.py): a sentence + the exact fix steps; the code only under "Details".
let MSG = {};
async function loadMessages() { try { MSG = (await api("/api/messages")).messages; } catch (e) { MSG = {}; } }
function explainCode(code, msg) {
  const m = MSG[code];
  if (m) return m;
  let say = String(msg || "Something needs attention.").trim();
  say = say.charAt(0).toUpperCase() + say.slice(1);
  return { say: /[.!?]$/.test(say) ? say : say + ".", fix: ["Click “Ask AI” (or ask in chat): the AI explains this case."] };
}
const fixList = (fix) => (fix && fix.length ? `<ol class="fix">${fix.map((x) => `<li>${esc(x)}</li>`).join("")}</ol>` : "");
const codeDetails = (code, msg) => (code ? `<details class="codes"><summary>Details</summary><span class="mono">${esc(code)}</span>${msg ? ": " + esc(msg) : ""}</details>` : "");
function explainHtml(code, msg, fallback) {
  const m = explainCode(code, msg || fallback);
  return `<div class="say">${esc(m.say)}</div>${fixList(m.fix)}${codeDetails(code, msg)}`;
}
function toast(msg, ms = 4000) {
  const t = $("#toast"); t.textContent = msg; t.classList.remove("hidden", "err");
  clearTimeout(toast._t); toast._t = setTimeout(() => t.classList.add("hidden"), ms);
}
function showErr(e) {   // stays until clicked: the user reads the steps
  const t = $("#toast");
  clearTimeout(toast._t);
  t.innerHTML = explainHtml(e.code || "", e.error || String(e)) + `<div class="muted close">Click to close</div>`;
  t.classList.remove("hidden"); t.classList.add("err");
  if (e.code === "STALE_BILL" && S.billId) openBill(S.billId);
}

// ------------------------------------------------------------------ live polling
async function poll() {
  try {
    const v = await api("/api/version");
    $("#live").classList.remove("stale"); $("#live").textContent = "● live";
    if (v.version !== S.version) {
      const before = S.version;
      S.version = v.version;
      await loadState();
      if (S.billId && S.tab === "review") await openBill(S.billId, before);
      if (S.tab === "log") await loadEvents();
    }
  } catch (e) {
    $("#live").classList.add("stale");
    $("#live").textContent = e.code === "FIRM_PROFILE_TAMPERED" ? "● firm profile tampered" : "● offline";
    if (e.code) $("#banner").innerHTML = explainHtml(e.code, e.error), $("#banner").classList.remove("hidden");
  }
}
async function loadState() {
  S.data = await api("/api/state");
  S.ready = null;
  $("#banner").classList.add("hidden");
  const f = S.data.firm.profile.fields;
  $("#firm-badge").innerHTML = `<span class="lock">🔒</span> <b>${esc(f.company_name.value)}</b> · ${esc(f.gstin.value)} · ${esc(f.state.value)} · profile ${esc(S.data.firm.hash)}`;
  const ov = S.data.overview;
  setCount("review", ov.by_status.review); setCount("duplicates", S.data.duplicates.length);
  setCount("post", ov.by_status.approved);
  render();
}
function setCount(tab, n) {
  const b = $(`#tabs button[data-tab="${tab}"]`);
  b.innerHTML = b.dataset.label + (n ? `<span class="count">${n}</span>` : "");
}

// ------------------------------------------------------------------ tabs
function render() {
  if (!S.data) return;
  document.querySelectorAll("#tabs button").forEach((b) => b.classList.toggle("on", b.dataset.tab === S.tab));
  const fn = { review, overview, bills, duplicates, ledgers, firm, post, log }[S.tab];
  $("#main").classList.toggle("full", S.tab === "review");
  if (S.tab === "review" && S.bill && S.bill.bill.id === S.billId) return renderBill();
  $("#main").innerHTML = fn();
}

function overview() {
  const o = S.data.overview, t = o.totals, st = o.by_status;
  const card = (k, v, tab, filter) => `<div class="card ${tab ? "clickable" : ""}" ${tab ? `data-go="${tab}" data-filter="${filter || ""}"` : ""}><div class="k">${k}</div><div class="v">${v}</div></div>`;
  const checks = ["extract", "firm", "tally_ledgers", "tally_duplicates", "portal"].map((k) => {
    const c = o.checks[k];
    return `<tr><td>${esc(k.replace("tally_", "Tally ").replace("_", " "))}</td><td>${c ? chip(c.ok ? "ok" : "failed", c.ok ? "ok" : "bad") : chip("not run", "skipped")}</td><td class="muted">${c ? esc(c.at.replace("T", " ")) : ""}</td></tr>`;
  }).join("");
  return `
  <div class="cards">
    ${card("Bills", o.bills, "bills", "all")}${card("To review", st.review, "bills", "review")}
    ${card("Approved", st.approved, "bills", "approved")}${card("Rejected", st.rejected, "bills", "rejected")}
    ${card("Skipped (duplicates)", st.skipped, "duplicates")}${card("Blockers", o.blockers.length, "bills", "blocked")}
    ${card("Suggestions waiting", o.pending_suggestions, "bills", "suggest")}
  </div>
  <div class="cards">
    ${card("Nothing to question", (o.by_triage || {}).auto_ok ?? 0, "bills", "auto_ok")}${card("Needs review", (o.by_triage || {}).needs_review ?? 0, "bills", "needs_review")}
    ${card("Blocked (✗)", (o.by_triage || {}).blocked ?? 0, "bills", "blocked")}
  </div>
  <div class="muted" style="margin:-6px 0 12px">“Nothing to question” means every key field was confirmed by a second reading and no check failed. It is not an approval: each bill still needs your Yes.</div>
  <div class="cards">
    ${card("Taxable", inr(t.taxable_total))}${card("CGST", inr(t.cgst))}${card("SGST", inr(t.sgst))}
    ${card("IGST", inr(t.igst))}${card("Total (excl. skipped/rejected)", inr(t.total))}${card("Approved total", inr(o.approved_total))}
  </div>
  <div class="grid2">
    <div class="panel"><h3>Blockers</h3>${o.blockers.length ? `<table>${o.blockers.map((b) =>
      `<tr class="click" data-bill="${esc(b.bill)}"><td>${esc(b.bill)}</td><td class="muted">${esc((b.pages || []).map((p) => "p." + p).join("+"))}</td><td>${esc(explainCode(b.code, b.msg).say)}</td></tr>`).join("")}</table>` : `<div class="empty">No blockers.</div>`}</div>
    <div class="panel"><h3>Last checks</h3><table>${checks}</table>
      <p class="muted">Tally checks, posting and reports are started from chat: ask the AI.</p></div>
  </div>`;
}

function billMatches(b) {
  const f = S.filter;
  if (f === "blocked" && !b.blockers.length) return false;
  if (f === "suggest" && !b.suggestions) return false;
  if ((f === "auto_ok" || f === "needs_review") && (b.triage !== f || b.status !== "review")) return false;
  if (["review", "approved", "rejected", "skipped", "posted"].includes(f) && b.status !== f) return false;
  if (S.q) {
    const hay = `${b.id} ${b.invoice_no} ${b.seller} ${b.seller_gstin} ${b.total} ${pages(b)}`.toLowerCase();
    if (!hay.includes(S.q.toLowerCase())) return false;
  }
  return true;
}
function bills() {
  const rows = S.data.bills.filter(billMatches);
  const fb = (k, label) => `<button data-filter="${k}" class="${S.filter === k ? "on" : ""}">${label}</button>`;
  return `<div class="row filters" style="margin-bottom:12px">
    ${fb("all", "All")}${fb("review", "To review")}${fb("auto_ok", "Nothing to question")}${fb("needs_review", "Needs review")}${fb("blocked", "✗ Blocked")}${fb("suggest", "Suggestions waiting")}
    ${fb("approved", "Approved")}${fb("rejected", "Rejected")}${fb("skipped", "Skipped")}
    <input class="txt" id="q" placeholder="Search invoice no, seller, GSTIN, page…" value="${esc(S.q)}" style="flex:1;min-width:200px">
  </div>
  <div class="panel tablewrap"><table>
    <thead><tr><th>Bill</th><th>Pages</th><th>Seller</th><th>Invoice no</th><th>Date</th><th class="num">Total</th><th>Status</th><th>Flags</th><th>Source</th></tr></thead>
    <tbody>${rows.map((b) => `<tr class="click" data-bill="${esc(b.id)}">
      <td class="mono">${esc(b.id)}</td><td title="${esc(pageTitle(b))}">${esc(pages(b))}</td>
      <td>${esc(b.seller || "—")}<div class="muted mono">${esc(b.seller_gstin || "")}</div></td>
      <td>${esc(b.invoice_no || "—")}</td><td>${esc(b.invoice_date || "—")}</td><td class="num">${inr(b.total)}</td>
      <td>${chip(b.status)} ${b.status === "review" ? triageChip(b.triage) : ""}</td>
      <td>${b.blockers.length ? `<span class="chip block" title="${esc(b.blockers.map((c) => explainCode(c).say).join(" | "))}">✗ ${b.blockers.length} to fix</span>` : ""} ${b.warnings ? chip("⚠ " + b.warnings, "warn") : ""} ${b.suggestions ? chip("AI " + b.suggestions, "info") : ""}</td>
      <td><span class="src ${esc(b.source)}">${esc(b.source)}</span></td></tr>`).join("") || `<tr><td colspan="9" class="empty">No bills match.</td></tr>`}</tbody>
  </table></div>`;
}

function duplicates() {
  const g = S.data.duplicates;
  if (!g.length) return `<div class="panel empty">No duplicates found in this batch${S.data.overview.checks.tally_duplicates ? " or in Tally" : ". Tally not checked yet."}</div>`;
  const title = { in_batch: "Duplicate in this batch", in_tally: "Already in Tally", conflict: "⚠ Possible duplicate: same invoice no, different amounts" };
  return g.map((grp) => `<div class="panel"><h3>${esc(title[grp.kind] || grp.kind)} <span class="muted">${esc(grp.reason || "")}</span></h3>
    ${grp.kind === "in_tally" ? `<p>${grp.tally.map((v) => `Tally voucher ${esc(v.number)} dated ${esc(v.date)}, ref ${esc(v.reference)}, ${esc(v.party)}`).join("<br>")}</p>` : ""}
    <div class="thumbs">${grp.detail.map((d) => `<div class="dup">
      <div class="row"><b class="mono">${esc(d.id)}</b> ${chip(d.status)} <span class="muted">${esc((d.pages || []).map((p) => "p." + p).join("+"))}</span>
      <button class="btn small" data-bill="${esc(d.id)}">Open</button></div>
      <div class="muted">${esc(d.seller || "")} · ${esc(d.invoice_no || "")} · ${esc(d.invoice_date || "")} · taxable ${inr(d.taxable_total)} · total ${inr(d.total)}</div>
      <div class="muted mono" style="word-break:break-all">${esc(d.irn ? "IRN " + d.irn.slice(0, 16) + "…" : "")}</div>
      ${(d.page_images || []).map((src) => `<img src="/page/${esc(src.split(/[\\/]/).pop())}?t=${esc(TOKEN)}" alt="scan">`).join("")}
    </div>`).join("")}</div></div>`).join("");
}

function ledgers() {
  const L = S.data.ledgers;
  const head = `<div class="row" style="margin-bottom:12px">
    <span class="muted">${L.checked ? "Last read " + esc((S.data.overview.checks.tally_ledgers || {}).at || "") : "Not read from Tally yet."} Party ledgers match by GSTIN; tax ledgers by GST duty head.</span></div>`;
  const stateCell = (p) => p.state_ok === undefined || p.state_ok === null ? `<span class="muted">${esc(p.gstin_state || "—")}</span>`
    : (p.state_ok ? chip("✓ " + p.ledger_state, "ok") : chip(`✗ ledger ${p.ledger_state} ≠ GSTIN ${p.gstin_state}`, "bad"));
  const partyCell = (p) => ({ exists: chip("✓ exists", "exists") + " " + esc(p.ledger), create: chip("will be created", "create") + ` <span class="muted">${esc(p.ledger || "")}</span>`,
    name_only: chip("⚠ name only", "name_only") + ` <span class="muted">${esc(p.msg)}</span>`, ambiguous: chip("ambiguous", "ambiguous") + " " + esc((p.candidates || []).join(", ")),
    not_checked: chip("not checked", "not_checked") }[p.status] || esc(p.status));
  const sellers = L.sellers.map((r) => `<tr><td>${esc(r.seller || "—")}<div class="muted mono">${esc(r.gstin || "")}</div></td>
    <td>${r.bills.length}</td><td>${esc(r.supply || "—")}</td><td>${partyCell(r.party)}</td><td>${stateCell(r.party)}</td>
    <td>${r.purchase.map((p) => `${esc(p.rate)}%: ${p.ledger ? esc(p.ledger) : ""} ${chip(p.status)}`).join("<br>") || '<span class="muted">—</span>'}</td></tr>`).join("");
  const taxes = Object.entries(L.tax).map(([h, v]) => `<tr><td>${esc(h)}</td><td>${esc(v.ledgers.join(", ") || "—")}</td><td>${chip(v.status, v.status === "ok" ? "ok" : (v.status === "missing" ? "missing" : "ambiguous"))}</td></tr>`).join("");
  return head + `<div class="panel tablewrap"><h3>Sellers → party ledgers</h3><table>
    <thead><tr><th>Seller</th><th>Bills</th><th>Supply</th><th>Party ledger in Tally</th><th>Ledger state vs GSTIN state</th><th>Purchase ledger</th></tr></thead>
    <tbody>${sellers || `<tr><td colspan="6" class="empty">No bills.</td></tr>`}</tbody></table></div>
    <div class="grid2"><div class="panel"><h3>Tax ledgers (by GSTDUTYHEAD)</h3><table>${L.checked ? taxes : '<tr><td class="empty">Refresh from Tally.</td></tr>'}</table></div>
    <div class="panel"><h3>Purchase & round-off</h3><table class="kv"><tr><td>Purchase ledgers in Tally</td><td>${esc(L.purchase_ledgers.join(", ") || "—")}</td></tr>
    <tr><td>Round-off ledger</td><td>${esc(L.round_off || "—")}</td></tr></table>
    <p class="muted">Nothing is created without your confirmation. Masters are created in build step 7.</p></div></div>`;
}

function firm() {
  const p = S.data.firm.profile.fields;
  const row = ([k, v]) => `<tr><td>${esc(k)}</td><td>${esc(Array.isArray(v.value) ? v.value.map((x) => typeof x === "object" ? JSON.stringify(x) : x).join(", ") : (v.value ?? "—"))}</td><td><span class="src">${esc(v.source)}</span></td></tr>`;
  return `<div class="panel"><h3><span class="lock">🔒</span> Locked firm profile <span class="muted mono">sha256 ${esc(S.data.firm.hash)}…</span></h3>
    <p class="muted">Read-only for this session. To change the firm or registration, start a new session (<span class="mono">tia session new</span>).</p>
    <table class="kv">${Object.entries(p).map(row).join("")}</table></div>`;
}

function post() {   // "Ready to post": read-only. Posting is started from chat.
  const r = S.ready;
  if (!r) { loadReady(); return `<div class="panel empty">Loading…</div>`; }
  const modeLbl = { accounting_invoice: "Accounting invoice", item_invoice: "Item invoice" };
  const rows = r.bills.map((b) => `<tr class="click" data-bill="${esc(b.id)}"><td class="mono">${esc(b.id)}</td><td>${esc(b.seller || "")}</td>
    <td>${esc(b.invoice_no || "")}</td><td>${esc(modeLbl[b.mode] || "—")}</td><td class="num">${inr(b.total)}</td>
    <td>${b.status === "posted" ? chip("posted", "ok") + (b.post && b.post.readback && !b.post.readback.ok ? " " + chip("read-back failed", "bad") : "")
        : b.problem ? chip("not ready", "bad") + ` <span class="muted">${esc(explainCode(b.problem.code, b.problem.msg).say)}</span>`
        : b.post && b.post.status === "failed" ? chip("last post failed", "bad") + ` <span class="muted">${esc(explainCode(b.post.code, b.post.error).say)}</span>`
        : b.post && b.post.status === "unknown" ? chip("post outcome unknown: check Tally", "warn") : chip("ready", "ok")}</td></tr>`).join("");
  return `<div class="cards">
      <div class="card"><div class="k">Ready to post</div><div class="v">${r.count}</div></div>
      <div class="card"><div class="k">Total</div><div class="v">${inr(r.total)}</div></div>
      ${Object.entries(r.by_mode).map(([m, n]) => `<div class="card"><div class="k">${esc(modeLbl[m])}</div><div class="v">${n}</div></div>`).join("")}
    </div>
    <div class="panel"><p>${esc(r.how)}</p><p class="muted">A bill changed after you approved it drops out of this list until you approve it again.</p></div>
    <div class="panel tablewrap"><table><thead><tr><th>Bill</th><th>Seller</th><th>Invoice no</th><th>Mode</th><th class="num">Total</th><th>State</th></tr></thead>
    <tbody>${rows || '<tr><td colspan="6" class="empty">No approved bills yet.</td></tr>'}</tbody></table></div>`;
}
async function loadReady() { try { S.ready = await api("/api/ready"); if (S.tab === "post") $("#main").innerHTML = post(); } catch (e) { showErr(e); } }

async function loadEvents() { S.events = (await api("/api/events?since=0")).events; if (S.tab === "log") $("#main").innerHTML = log(); }
function log() {
  const ev = S.events.slice().reverse().filter((e) => S.logActor === "all" || e.actor === S.logActor);
  const fb = (k) => `<button data-actor="${k}" class="${S.logActor === k ? "on" : ""}">${k}</button>`;
  return `<div class="row filters" style="margin-bottom:12px">${fb("all")}${fb("user")}${fb("ai")}${fb("system")}</div>
  <div class="panel tablewrap"><table><thead><tr><th>#</th><th>Time</th><th>Actor</th><th>Bill</th><th>Action</th><th>Details</th><th>Profile</th></tr></thead><tbody>
  ${ev.map((e) => `<tr><td>${e.id}</td><td class="muted">${esc(e.ts.replace("T", " "))}</td><td>${chip(e.actor, e.actor === "user" ? "ok" : e.actor === "ai" ? "info" : "skipped")}</td>
    <td>${e.bill_id ? `<a href="#" data-bill="${esc(e.bill_id)}" class="mono">${esc(e.bill_id)}</a>` : ""}</td><td>${esc(e.action)}</td>
    <td class="mono" style="max-width:520px;word-break:break-word">${esc(e.payload ? JSON.stringify(e.payload) : "")}</td><td class="mono muted">${esc(e.profile_hash)}</td></tr>`).join("")}
  </tbody></table></div>`;
}

// ------------------------------------------------------------------ Review: one bill per screen
// The AI pre-fills fields (source "ai", highlighted) and the Tally side is proposed automatically (highlighted).
// The user's Approve is the confirmation of every value shown; the AI can never approve.
const AMOUNTS = new Set(["taxable_total", "cgst", "sgst", "igst", "cess", "round_off", "total"]);
const ITEM_COLS = [["desc", "Description"], ["hsn", "HSN"], ["qty", "Qty"], ["unit", "Unit"], ["rate", "Rate"], ["discount", "Disc %"], ["taxable", "Value"], ["gst_rate", "GST %"]];
const CHARGE_COLS = [["desc", "Charge"], ["hsn", "HSN/SAC"], ["amount", "Amount"], ["gst_rate", "GST %"]];
const LABEL = { "seller.name": "Seller", "seller.gstin": "Seller GSTIN", "buyer.name": "Buyer", "buyer.gstin": "Buyer GSTIN",
  invoice_no: "Invoice no", invoice_date: "Invoice date", irn: "IRN", place_of_supply: "Place of supply", items: "Line items",
  charges: "Charges", taxable_total: "Taxable value", cgst: "CGST", sgst: "SGST", igst: "IGST", cess: "Cess", round_off: "Round off", total: "Total" };
const getf = (b, k) => k.includes(".") ? (b[k.split(".")[0]] || {})[k.split(".")[1]] : b[k];
const editable = (b) => ["review", "rejected"].includes(b.status);
const MODE_LBL = { accounting_invoice: "Accounting invoice", item_invoice: "Item invoice" };
const ZOOMS = [0.5, 0.75, 1, 1.5, 2, 3];

// plain-language warnings: tia/messages.py via /api/messages (the rule code stays in Details)
const cap = (s) => { s = String(s || ""); return s.charAt(0).toUpperCase() + s.slice(1); };
const plain = (f) => (MSG[f.code] ? MSG[f.code].say : cap(f.msg));
const plainFix = (f) => fixList((MSG[f.code] || {}).fix);

const order = () => (S.data.bills || []).map((b) => b.id);
const firstToReview = () => ((S.data.bills || []).find((b) => b.status === "review") || (S.data.bills || [])[0] || {}).id;
function nextToReview(fromId) {
  const all = S.data.bills || [], i = all.findIndex((b) => b.id === fromId);
  const n = all.slice(i + 1).concat(all.slice(0, Math.max(i, 0))).find((b) => b.status === "review" && b.id !== fromId);
  return n ? n.id : null;
}

function review() {
  if (!(S.data.bills || []).length) return `<div class="panel empty">No bills in this session yet.</div>`;
  if (!S.billId || !order().includes(S.billId)) S.billId = firstToReview();
  if (!S.bill || S.bill.bill.id !== S.billId) { openBill(S.billId); return `<div class="panel empty">Loading…</div>`; }
  return reviewHtml();
}

async function openBill(id, sinceVersion) {
  try {
    const prevRev = S.bill && S.bill.bill.id === id ? S.bill.bill.rev : null;
    if (!S.bill || S.bill.bill.id !== id) { S.editing = null; S.draft = null; S.tedit = null; S.confirmUntil = 0; }
    const r = await api("/api/bill/" + encodeURIComponent(id));
    if (S.billId && S.billId !== id) return;                // the user moved on meanwhile
    S.bill = r; S.billId = id;
    const ev = r.events, last = ev[ev.length - 1] || {};
    const own = last.actor === "user" || (last.action === "revalidated" && (ev[ev.length - 2] || {}).actor === "user");
    if (prevRev !== null && prevRev !== r.bill.rev && !own) {
      S.changed = `This bill was just changed by ${last.actor === "ai" ? "the AI" : "the system"}. Check it again before approving.`;
      S.confirmUntil = 0;
    }
    renderBill();
  } catch (e) { showErr(e); }
}
function go(id) {
  if (!id) return;
  S.tab = "review"; S.billId = id; S.changed = null; S.confirmUntil = 0; S.editing = null; S.tedit = null; S.apnote = "";
  render();
}
function renderBill() {
  if (S.tab !== "review" || !S.bill) return;
  const sc = $(".rv-scan"), fm = $(".rv-form"), keep = sc && S.shownId === S.bill.bill.id;
  const pos = keep ? [sc.scrollTop, sc.scrollLeft, fm.scrollTop] : [0, 0, 0];
  $("#main").innerHTML = reviewHtml();
  S.shownId = S.bill.bill.id;
  const sc2 = $(".rv-scan"), fm2 = $(".rv-form");
  if (sc2) { sc2.scrollTop = pos[0]; sc2.scrollLeft = pos[1]; fm2.scrollTop = pos[2]; }
  const f = $("#fedit") || $("#tsearch") || $("#ccedit") || $(".cell");
  if (f && S.focus) { f.focus(); S.focus = false; if (f.setSelectionRange) { const n = f.value.length; f.setSelectionRange(n, n); } }
}

// ---- fields
function fmtDay(iso) {
  const d = new Date(String(iso || "").slice(0, 10) + "T00:00:00");
  return isNaN(d) ? String(iso || "") : d.toLocaleDateString("en-IN", { day: "2-digit", month: "short", year: "numeric" });
}
function aiTitle(b, k) {
  const n = (b.ai_notes || {})[k];
  return n ? `Filled in by the AI${n.source === "agent_vision" ? " from the scan" : n.source === "mapping" ? " from this supplier's past bills" : ""}: ${n.reason}` : "Filled in by the AI";
}
function fld(b, k, label, extra = "") {
  const v = getf(b, k), src = (b.field_sources || {})[k] || "", amt = AMOUNTS.has(k), ed = editable(b);
  if (S.editing === k) {
    return `<div class="f ${extra}"><label>${esc(label)}</label><div class="fe"><input class="txt" id="fedit" value="${esc(S.draft ?? v ?? "")}">
      <button class="btn small primary" data-save="${esc(k)}">Save</button><button class="btn small" data-cancel="1">Cancel</button></div>
      ${amt ? '<div class="hint">exactly as printed, e.g. 26568.00</div>' : k === "invoice_date" ? '<div class="hint">YYYY-MM-DD</div>' : ""}</div>`;
  }
  const ai = src === "ai";
  return `<div class="f ${extra}"><label>${esc(label)}</label><div class="v ${amt ? "num" : ""} ${ai ? "ai" : ""} ${ed ? "editable" : ""}"
    ${ed ? `data-edit="${esc(k)}"` : ""} title="${esc(ai ? aiTitle(b, k) : ed ? "Click to change" : "")}">${amt ? inr(v) : esc(v ?? "—")}</div></div>`;
}
function linesTable(b, key, cols) {
  const rows = b[key] || [], ed = editable(b);
  if (S.editing === key) {
    const d = S.draft;
    return `<div class="tablewrap"><table class="lines"><thead><tr>${cols.map(([, l]) => `<th>${esc(l)}</th>`).join("")}<th></th></tr></thead><tbody>
      ${d.map((it, i) => `<tr>${cols.map(([c]) => `<td><input class="txt cell" data-cell="${i}:${c}" value="${esc(it[c] ?? "")}"></td>`).join("")}
        <td><button class="btn small" data-delrow="${i}" title="Remove line">✕</button></td></tr>`).join("")}</tbody></table></div>
      <div class="row" style="margin-top:8px"><button class="btn small" data-addrow="1">+ line</button>
      <button class="btn small primary" data-savelines="${esc(key)}">Save</button><button class="btn small" data-cancel="1">Cancel</button></div>`;
  }
  const ai = (b.field_sources || {})[key] === "ai";
  const isNum = (c) => ["qty", "rate", "taxable", "amount", "discount", "gst_rate"].includes(c);
  return `<div class="tablewrap ${ai ? "aibox" : ""}" title="${esc(ai ? aiTitle(b, key) : "")}"><table class="lines"><thead><tr>${cols.map(([c, l]) => `<th class="${isNum(c) ? "num" : ""}">${esc(l)}</th>`).join("")}</tr></thead><tbody>
    ${rows.map((it) => `<tr>${cols.map(([c]) => `<td class="${isNum(c) ? "num" : ""}">${["rate", "taxable", "amount"].includes(c) ? inr(it[c]) : esc(it[c] ?? "")}</td>`).join("")}</tr>`).join("")
      || `<tr><td colspan="${cols.length}" class="empty">None.</td></tr>`}</tbody></table></div>
    ${ed ? `<div class="row" style="margin-top:6px"><button class="btn small" data-editlines="${esc(key)}">Edit lines</button></div>` : ""}`;
}

// ---- Tally box
const tHi = (T, k) => ["auto", "ai", "mapping"].includes(T.sources[k]) ? "ai" : "";
function tTitle(b, T, k) {
  const s = T.sources[k];
  if (s === "auto") return "Proposed automatically" + (T.why && typeof T.why[k] === "string" ? ": " + T.why[k] : "");
  if (s === "ai" || s === "mapping") return aiTitle(b, "tally." + k);
  return "";
}
function ledgerShort(T, name) {
  if (!name) return `<span class="missing">not chosen</span>`;
  const i = T.info[name];
  if (!i || !i.exists) return `${esc(name)} <span class="muted">(not in Tally yet)</span>`;
  return esc(name);
}
function tEditor(kind) {
  const t = S.tedit;
  return `<div class="tsearch"><input class="txt" id="tsearch" placeholder="Search ${kind === "stock" ? "stock items" : "ledgers"} in Tally…" value="${esc(t.q || "")}" style="width:100%">
    <div class="tres">${(t.results || []).map((r) => `<div class="tpick" data-pick="${esc(r.name)}"><b>${esc(r.name)}</b>
      <span class="muted">${esc(kind === "stock" ? [r.info.unit, r.info.hsn && "HSN " + r.info.hsn, r.info.closing && "stock " + r.info.closing].filter(Boolean).join(" · ")
        : [r.info.group, r.info.gstin, r.info.state, r.info.duty_head && "duty " + r.info.duty_head, r.info.affects_stock ? "affects inventory" : ""].filter(Boolean).join(" · "))}</span></div>`).join("")}
      ${t.missing ? `<div class="muted" style="padding:6px">${esc(t.missing)}</div>${kind === "ledger" && t.q ? `<button class="btn small" data-pick="${esc(t.q)}">Use “${esc(t.q)}” (created only after you confirm in chat)</button>` : ""}` : ""}
      ${t.error ? `<div class="chip bad">${esc(t.error)}</div>` : ""}</div>
    <button class="btn small" data-cancel="1">Cancel</button></div>`;
}
function tCell(b, T, key, idx, sub, kind, value, hiKey) {
  const id = `${key}|${idx ?? ""}|${sub ?? ""}`;
  if (S.tedit && S.tedit.id === id) return tEditor(kind);
  const ed = editable(b), hk = hiKey || key;
  return `<div class="v ${tHi(T, hk)} ${ed ? "editable" : ""}" ${ed ? `data-tedit="${esc(id)}" data-kind="${kind}"` : ""} title="${esc(tTitle(b, T, hk) || (ed ? "Click to search Tally" : ""))}">
    ${kind === "stock" ? (value ? esc(value) : `<span class="missing">not chosen</span>`) : ledgerShort(T, value)}</div>`;
}
function tSelect(b, T, key, opts, cur) {
  if (!editable(b)) return `<div class="v">${esc(MODE_LBL[cur] || cur || "—")}</div>`;
  return `<select class="${tHi(T, key)}" data-tsel="${key}" title="${esc(tTitle(b, T, key))}">${opts.map((o) => `<option value="${esc(o)}" ${o === cur ? "selected" : ""}>${esc(MODE_LBL[o] || o)}</option>`).join("")}</select>`;
}
function tallyBox(b, T) {
  const s = T.side, ed = editable(b);
  let body = `<div class="fgrid">
    <div class="f"><label>Mode</label>${tSelect(b, T, "mode", ["accounting_invoice", "item_invoice"], s.mode)}</div>
    <div class="f"><label>Supplier ledger</label>${tCell(b, T, "party_ledger", null, null, "ledger", s.party_ledger)}</div>`;
  if (s.mode !== "item_invoice") body += `<div class="f"><label>Purchase ledger</label>${tCell(b, T, "purchase_ledger", null, null, "ledger", s.purchase_ledger)}</div>`;
  body += `</div>`;
  if (s.mode === "item_invoice") {
    body += `<div class="tablewrap" style="margin-top:8px"><table class="lines"><thead><tr><th>Bill line</th><th>Stock item</th><th>Godown</th><th>Purchase ledger</th></tr></thead><tbody>
    ${(b.items || []).map((bi, i) => { const it = (s.items || [])[i] || {}; return `<tr><td>${esc(bi.desc || "")}<div class="muted">${esc(bi.qty || "")} ${esc(bi.unit || "")}</div></td>
      <td>${tCell(b, T, "items", i, "stock_item", "stock", it.stock_item, "items")}</td>
      <td>${ed ? `<select class="${tHi(T, "items")}" data-tsel="items|${i}|godown"><option value="">—</option>${T.godowns.map((g) => `<option ${g === it.godown ? "selected" : ""}>${esc(g)}</option>`).join("")}</select>` : esc(it.godown || "—")}</td>
      <td>${tCell(b, T, "items", i, "purchase_ledger", "ledger", it.purchase_ledger, "items")}</td></tr>`; }).join("")}</tbody></table></div>`;
  }
  return `<div class="sec"><h3>Tally</h3>${body}</div>`;
}

// ---- warning strip
function strip(b, T, blockers) {
  const ov = b.overrides || {};
  const items = [];
  if (S.changed) items.push(`<div class="w warn"><span>↻</span><div>${esc(S.changed)}</div></div>`);
  (b.suggestions || []).filter((s) => s.status === "pending").forEach((s) => items.push(`<div class="w warn"><span>?</span>
    <div>Suggested correction for <b>${esc(LABEL[s.field] || s.field)}</b>: <b>${esc(typeof s.value === "object" ? JSON.stringify(s.value) : s.value)}</b>
      <div class="sub">${esc(s.reason)}</div></div>
    <div class="acts"><button class="btn small primary" data-sugg="${s.id}" data-accept="1">Use it</button><button class="btn small" data-sugg="${s.id}" data-accept="0">Dismiss</button></div></div>`));
  (b.flags || []).forEach((f, i) => {
    if (f.severity === "info" || ov[f.code]) return;
    const blk = f.severity === "block";
    items.push(`<div class="w ${blk ? "block" : "warn"}"><span>${blk ? "✗" : "!"}</span><div>${esc(plain(f))}${plainFix(f)}</div>
      <div class="acts">${blk && b.status !== "posted" ? `<a data-override="${esc(f.code)}">Override…</a>` : ""}<a data-ask="${i}">Ask AI</a></div></div>`);
  });
  T.warnings.forEach((w, i) => {
    // once per supplier: "these are expenses/consumables, not stock" (stored for this company; later bills reuse it)
    const ns = w.code === "GOODS_NOT_IN_STOCK" && b.status !== "posted" && b.status !== "approved"
      ? (w.severity === "block" ? `<button class="btn small primary" data-notstock="1">These are expenses/consumables, not stock</button>`
        : `<a data-notstock="0">Undo for this supplier</a>`) : "";
    items.push(`<div class="w ${w.severity === "block" ? "block" : "warn"}"><span>${w.severity === "block" ? "✗" : "!"}</span>
    <div>${esc(w.code === "GOODS_NOT_IN_STOCK" ? cap(w.msg) : plain(w))}${plainFix(w)}</div><div class="acts">${ns}<a data-askw="${i}">Ask AI</a></div></div>`);
  });
  if (b.copy_post && !b.post) {
    const c = b.copy_post;
    items.unshift(c.status === "posted" ? `<div class="w ok"><span>✓</span><div>Posted to the TRIAL COPY${c.readback && !c.readback.ok ? ", but the read-back found problems: " + esc(c.readback.problems.join("; ")) : " and read back correctly"}. It is still approved for the live company.</div></div>`
      : `<div class="w block"><span>✗</span><div>The post to the TRIAL COPY ${esc(c.status === "unknown" ? "may or may not have reached Tally (no answer in time)" : "did not go through")}.${explainHtml(c.code, c.error)}</div></div>`);
  }
  if (b.post) {
    const p = b.post;
    items.unshift(p.status === "posted" ? `<div class="w ok"><span>✓</span><div>Posted to Tally${p.readback && !p.readback.ok ? ", but the read-back found problems: " + esc(p.readback.problems.join("; ")) : " and read back correctly"}.</div></div>`
      : `<div class="w block"><span>✗</span><div>The last post ${esc(p.status === "unknown" ? "may or may not have reached Tally (no answer in time): look in the Day Book, never post it again" : "did not go through")}.${explainHtml(p.code, p.error)}</div></div>`);
  }
  if (!items.length) items.push(`<div class="w ok"><span>✓</span><div>Nothing to fix. Check the highlighted values against the scan, then approve.</div></div>`);
  return `<div class="strip">${items.join("")}</div>`;
}

// ---- details (closed by default)
function details(b, T) {
  if (!S.details) return `<button class="btn link" id="dtoggle">▸ Details</button>`;
  const s = T.side, ov = b.overrides || {}, src = b.field_sources || {}, orig = b.original_values || {};
  const flags = (b.flags || []).map((f, i) => `<tr><td>${chip(f.severity, f.severity === "block" ? "block" : f.severity === "warn" ? "warn" : "info")}</td><td class="mono">${esc(f.code)}</td>
    <td>${esc(f.msg)}${ov[f.code] ? `<div class="muted">Overridden: ${esc(ov[f.code].note)}</div>` : ""}</td><td><a data-ask="${i}">Ask AI</a></td></tr>`).join("") || `<tr><td class="muted">No flags.</td></tr>`;
  const tw = T.warnings.map((w) => `<tr><td>${chip(w.severity, w.severity === "block" ? "block" : "warn")}</td><td class="mono">${esc(w.code)}</td><td>${esc(w.msg)}</td><td></td></tr>`).join("");
  const unconf = (b.triage_reasons || []).filter((r) => r.startsWith("unconfirmed:")).map((r) => LABEL[r.slice(12)] || r.slice(12));
  const keys = [...new Set([...Object.keys(src), ...Object.keys(orig)])].sort();
  const val = (v) => typeof v === "object" && v !== null ? (Array.isArray(v) ? `${v.length} line(s)` : JSON.stringify(v)) : (v ?? "empty");
  const srcRows = keys.map((k) => `<tr><td>${esc(LABEL[k] || k)}</td><td>${chip(src[k] || "—", src[k] === "ai" ? "warn" : src[k] === "user" ? "ok" : "")}</td>
    <td class="muted">${orig[k] ? esc(`${val(orig[k].value)} (${orig[k].source})`) : ""}</td><td class="muted">${esc(((b.ai_notes || {})[k] || {}).reason || "")}</td></tr>`).join("");
  const fc = b.firm_check;
  const firmHtml = fc ? fc.map((c) => `<tr><td>${esc(c.check)}</td><td>${c.result === "ok" ? chip("✓", "ok") : c.result === "fail" ? chip("✗", "bad") : c.result === "na" ? chip("–", "skipped") : chip("?", "warn")}</td><td>${esc(c.detail || "")}</td></tr>`).join("")
    : `<tr><td class="muted">Not run yet.</td></tr>`;
  const tRow = (l, key, html) => `<div class="f"><label>${esc(l)}</label>${html}</div>`;
  const tally = [
    tRow("Voucher type", "voucher_type", tSelect(b, T, "voucher_type", T.voucher_types.length ? T.voucher_types : [s.voucher_type || ""], s.voucher_type)),
    ...Object.entries(s.tax_ledgers || {}).map(([h, v]) => tRow(`${h} ledger`, "tax_ledgers", tCell(b, T, "tax_ledgers", h, null, "ledger", v))),
    tRow("Round-off ledger", "round_off_ledger", tCell(b, T, "round_off_ledger", null, null, "ledger", s.round_off_ledger)),
    ...(s.charge_ledgers || []).map((v, i) => tRow(`Charge: ${((b.charges || [])[i] || {}).desc || i + 1}`, "charge_ledgers", tCell(b, T, "charge_ledgers", i, null, "ledger", v))),
    tRow("Cost centre", "cost_centre", S.tedit && S.tedit.id === "cost_centre||" ? `<div class="fe"><input class="txt" id="ccedit" value="${esc(s.cost_centre || "")}"><button class="btn small primary" data-savecc="1">Save</button><button class="btn small" data-cancel="1">Cancel</button></div>`
      : `<div class="v ${editable(b) ? "editable" : ""}" ${editable(b) ? 'data-tedit="cost_centre||" data-kind="text"' : ""}>${esc(s.cost_centre || "none")}</div>`),
  ].join("");
  const ledgerInfo = Object.values(T.info || {}).map((i) => `<tr><td>${esc(i.name)}</td><td class="muted">${esc([i.group, i.gstin, i.state, i.duty_head && "duty " + i.duty_head, i.affects_stock ? "affects inventory" : null,
    i.gst ? `GST ${i.gst.type_of_supply || ""} ${i.gst.hsn || "no HSN"} ${(i.gst.rates || {}).IGST || "?"}%` : (i.gst_applicable ? "GST " + i.gst_applicable : null)].filter(Boolean).join(" · "))}</td></tr>`).join("");
  return `<button class="btn link" id="dtoggle">▾ Details</button>
  <div class="details">
    <div class="sec"><h3>Checks</h3><table>${flags}${tw}</table>
      ${unconf.length ? `<p class="muted">Not confirmed by a second, independent reading: ${esc(unconf.join(", "))}.</p>` : ""}</div>
    <div class="sec"><h3>Other fields</h3><div class="fgrid">${fld(b, "buyer.name", "Buyer")}${fld(b, "buyer.gstin", "Buyer GSTIN")}${fld(b, "place_of_supply", "Place of supply")}${fld(b, "cess", "Cess")}${fld(b, "irn", "IRN", "wide")}</div></div>
    <div class="sec"><h3>Charges <span class="muted">freight, cartage, packing</span></h3>${linesTable(b, "charges", CHARGE_COLS)}</div>
    <div class="sec"><h3>Tally (more)</h3><div class="fgrid">${tally}</div>
      <table style="margin-top:8px">${ledgerInfo}</table><p class="muted">Ledger lists read ${esc((T.lists_at || "never").replace("T", " "))}.</p></div>
    <div class="sec"><h3>Where each value came from</h3><table><thead><tr><th>Field</th><th>Source</th><th>First reading</th><th>AI's note</th></tr></thead><tbody>${srcRows}</tbody></table></div>
    <div class="sec"><h3>Firm Check</h3><table>${firmHtml}</table>${(b.portal_badges || []).length ? `<div class="row" style="margin-top:8px">${b.portal_badges.map((x) => chip(x.label, x.kind)).join(" ")}</div>` : ""}</div>
    <div class="sec"><h3>Bill</h3><table class="kv"><tr><td>Id</td><td class="mono">${esc(b.id)}</td></tr><tr><td>Revision</td><td>${b.rev}</td></tr>
      <tr><td>Status</td><td>${esc(b.status)} · ${esc(b.triage || "")}</td></tr><tr><td>Pages</td><td>${esc(pages(b))} <span class="muted">${esc(pageTitle(b))}</span></td></tr></table>
      ${b.status === "review" ? `<div class="f" style="margin-top:8px"><label>Approval note (optional)</label><input class="txt" id="apnote" value="${esc(S.apnote || "")}" style="width:100%"></div>` : ""}</div>
    <div class="sec"><h3>History</h3><table>${S.bill.events.slice().reverse().map((e) => `<tr><td class="muted">${esc(e.ts.replace("T", " "))}</td><td>${chip(e.actor, e.actor === "user" ? "ok" : e.actor === "ai" ? "info" : "skipped")}</td><td>${esc(e.action)}</td><td class="mono">${esc(e.payload ? JSON.stringify(e.payload) : "")}</td></tr>`).join("")}</table></div>
  </div>`;
}

function cleanBar() {   // "Approve all N clean bills": one click, one user approval per bill
  const c = S.data.clean || { bills: [], waiting: [] };
  const wait = (c.waiting || []).reduce((a, w) => a + w.bills.length, 0);
  if (!c.bills.length && !wait) return "";
  const cleanIds = new Set(c.bills.map((x) => x.id));
  const flaggedLeft = (S.data.bills || []).filter((x) => x.status === "review" && !cleanIds.has(x.id)).length;
  if (flaggedLeft && S.bill && !cleanIds.has(S.bill.bill.id))   // flagged bills first; the clean ones wait at the end
    return c.bills.length ? `<div class="cleanbar muted">${c.bills.length} clean bill(s) wait at the end of the list: after the ${flaggedLeft} bill(s) that need a look, approve them in one click.</div>` : "";
  const conf = Date.now() < S.cleanUntil;
  const list = c.bills.map((x) => `<tr class="click" data-bill="${esc(x.id)}"><td>${esc(x.seller || "")}</td><td>${esc(x.invoice_no || "")}</td><td>${esc(x.date || "")}</td><td class="num">${inr(x.total)}</td></tr>`).join("");
  return `<div class="cleanbar">
    ${c.bills.length ? `<div class="row"><div class="grow"><b>${c.bills.length} clean bill(s)</b> · ${inr(c.total)}
      <div class="muted">No warnings of any kind, every key value read twice, Tally box complete, supplier already checked by you.</div></div>
      <button class="btn primary" id="cleanyes">${conf ? `Confirm: approve ${c.bills.length} bill(s) · ${inr(c.total)}` : `Approve all ${c.bills.length} clean bills`}</button></div>
      <details><summary>Show the ${c.bills.length} bill(s)</summary><table>${list}</table></details>` : ""}
    ${wait ? `<div class="muted">${wait} more clean bill(s) are from supplier(s) you have not checked yet: open one bill of each (${(c.waiting || []).map((w) => `<a href="#" data-bill="${esc(w.open_first)}">${esc(w.seller || w.gstin)}</a>`).join(", ")}) and approve it on its own; the rest then join this list.</div>` : ""}
  </div>`;
}

function bulkPanel() {
  const k = S.bill.bulk;
  if (!k || !k.bills.length) return "";
  const conf = Date.now() < S.bulkUntil;
  return `<div class="sec"><h3>Same supplier, nothing to fix</h3>
    <p class="muted">You checked this bill on its own. These ${k.bills.length} bill(s) from the same supplier have no warnings and
    nothing waiting; each is approved with the Tally side shown for it.</p>
    <table>${k.bills.map((x) => `<tr class="click" data-bill="${esc(x.id)}"><td>${esc(x.invoice_no || "")}</td>
      <td>${esc(x.date || "")}</td><td>${esc(MODE_LBL[x.mode] || "")}</td><td class="num">${inr(x.total)}</td></tr>`).join("")}</table>
    <div class="row" style="margin-top:8px"><button class="btn primary" id="bulkyes">${conf ? `Confirm: approve ${k.bills.length} bill(s) · ${inr(k.bills.reduce((a, x) => a + Number(x.total || 0), 0).toFixed(2))}` : `Approve all ${k.bills.length}`}</button></div></div>`;
}

function reviewHtml() {
  const { bill: b, blockers, tally: T } = S.bill;
  const pend = (b.suggestions || []).filter((s) => s.status === "pending");
  const tblocks = T.warnings.filter((w) => w.severity === "block");
  const canYes = b.status === "review" && !blockers.length && !pend.length && !tblocks.length;
  const why = b.status === "approved" ? "Approved" : b.status === "posted" ? "Posted to Tally" : b.status === "rejected" ? "Rejected" : b.status === "skipped" ? "Skipped (duplicate)"
    : blockers.length || tblocks.length ? "Fix the red items first" : pend.length ? "Use or dismiss the suggested correction first" : "";
  const ids = order(), idx = ids.indexOf(b.id), armed = Date.now() < S.confirmUntil;
  const z = S.zoom || 1;
  const anyAi = Object.values(b.field_sources || {}).includes("ai") || Object.values(T.sources).some((x) => ["auto", "ai", "mapping"].includes(x));
  const buyerTrouble = (b.flags || []).some((f) => f.severity !== "info" && f.code.startsWith("BUYER_") && !(b.overrides || {})[f.code]);
  const hasCharges = (b.charges || []).length;
  return `<div class="rv">
    <div class="rv-scan">
      <div class="zoombar"><button class="btn small" data-zoom="-1" title="Zoom out (−)">−</button><span>${Math.round(z * 100)}%</span>
        <button class="btn small" data-zoom="1" title="Zoom in (+)">+</button><button class="btn small" data-zoom="0">Fit</button>
        <span class="muted">${esc(pages(b))}</span></div>
      <div class="pages">${(b.page_images || []).map((src) => `<img src="/page/${esc(src.split(/[\\/]/).pop())}?t=${esc(TOKEN)}" alt="scan page" style="width:${z * 100}%">`).join("") || '<div class="empty">No scan image.</div>'}</div>
    </div>
    <div class="rv-form">
      ${cleanBar()}
      ${strip(b, T, blockers)}
      <div class="sec"><h3>Seller</h3><div class="fgrid">${fld(b, "seller.name", "Name")}${fld(b, "seller.gstin", "GSTIN")}</div>
        ${b.layout ? `<div class="muted" title="Positions learned from bill ${esc(b.layout.from_bill || "")}; fields read the same there need no second look by the AI. A layout reading is never an approval.">Read using saved layout from ${esc(fmtDay(b.layout.learned_at))}</div>` : ""}</div>
      ${buyerTrouble ? `<div class="sec"><h3>Buyer</h3><div class="fgrid">${fld(b, "buyer.name", "Name")}${fld(b, "buyer.gstin", "GSTIN")}</div></div>` : ""}
      <div class="sec"><h3>Invoice</h3><div class="fgrid">${fld(b, "invoice_no", "Invoice no")}${fld(b, "invoice_date", "Date")}</div></div>
      <div class="sec"><h3>Items</h3>${linesTable(b, "items", ITEM_COLS)}</div>
      ${hasCharges ? `<div class="sec"><h3>Charges</h3>${linesTable(b, "charges", CHARGE_COLS)}</div>` : ""}
      <div class="sec amounts"><h3>Amounts</h3>${fld(b, "taxable_total", "Taxable value")}${fld(b, "cgst", "CGST")}${fld(b, "sgst", "SGST")}${fld(b, "igst", "IGST")}
        ${b.cess && b.cess !== "0.00" ? fld(b, "cess", "Cess") : ""}${fld(b, "round_off", "Round off")}${fld(b, "total", "Total", "total")}</div>
      ${tallyBox(b, T)}
      ${bulkPanel()}
      ${anyAi ? `<p class="legend"><span class="sw ai"></span> Highlighted values were filled in by the AI or proposed automatically. Check them against the scan: Approve confirms everything shown.</p>` : ""}
      ${details(b, T)}
    </div>
  </div>
  <div class="bar">
    <button class="btn" id="prev" ${idx > 0 ? "" : "disabled"} title="Previous bill (←)">◀ Prev</button>
    <div class="prog"><b>Bill ${idx + 1} of ${ids.length}</b><div class="muted">${esc((b.seller || {}).name || "")} · ${esc(b.invoice_no || "no invoice no")} · ${inr(b.total)}</div></div>
    <div class="grow muted">${esc(why)}</div>
    <button class="btn primary big" id="yes" ${canYes ? "" : "disabled"} title="${esc(why || "Approve (A)")}">${armed ? `Press A again to approve ${inr(b.total)}` : "Approve <kbd>A</kbd>"}</button>
    <button class="btn danger big" id="no" ${b.status === "posted" || b.status === "rejected" ? "disabled" : ""} title="Reject (R)">Reject <kbd>R</kbd></button>
    ${["approved", "rejected", "skipped"].includes(b.status) ? `<button class="btn" id="reopen">Reopen</button>` : ""}
    <button class="btn" id="next" ${idx < ids.length - 1 ? "" : "disabled"} title="Next bill (→)">Next ▶</button>
  </div>`;
}

// ------------------------------------------------------------------ actions
async function act(path, body, okMsg) {
  try {
    await api(path, body); if (okMsg) toast(okMsg);
    S.editing = null; S.draft = null; S.tedit = null; S.ready = null;
    await poll(); if (S.billId) await openBill(S.billId);
    return true;
  } catch (e) { showErr(e); return false; }
}
async function askAI(billId, context) {
  try {
    const r = await api("/api/help", { bill_id: billId, context });
    toast("Paste this into chat: " + r.message, 12000);  // shown first: clipboard can stall without focus
    const timeout = new Promise((_, no) => setTimeout(() => no(new Error("timeout")), 1500));
    try { await Promise.race([navigator.clipboard.writeText(r.message), timeout]); toast("Copied. Paste into chat: " + r.message, 8000); }
    catch { /* message is already on screen */ }
  } catch (e) { showErr(e); }
}
function saveTally(field, value) { const b = S.bill.bill; return act(`/api/bill/${b.id}/edit`, { rev: b.rev, field: "tally." + field, value, note: null }, "Saved"); }
function pickTally(name) {
  const [key, idx, sub] = S.tedit.id.split("|"), s = S.bill.tally.side;
  if (key === "tax_ledgers") return saveTally(key, { ...s.tax_ledgers, [idx]: name });
  if (key === "charge_ledgers") { const v = [...s.charge_ledgers]; v[+idx] = name; return saveTally(key, v); }
  if (key === "items") { const v = (s.items || []).map((x) => ({ ...x })); v[+idx] = { ...(v[+idx] || {}), [sub]: name }; return saveTally(key, v); }
  return saveTally(key, name);
}
let searchTimer = null;
async function runSearch() {
  const t = S.tedit; if (!t) return;
  const q = t.q || "";
  try {
    let r = await api(`/api/search?kind=${t.kind}&q=${encodeURIComponent(q)}`);
    if (!r.results.length && q && !t.refetched) { t.refetched = true; r = await api(`/api/search?kind=${t.kind}&q=${encodeURIComponent(q)}&refetch=1`); }
    if (S.tedit !== t) return;
    t.results = r.results; t.missing = r.missing; t.error = r.error; S.focus = true; renderBill();
  } catch (e) { showErr(e); }
}
function zoom(step) {
  const i = ZOOMS.indexOf(S.zoom || 1);
  S.zoom = step === 0 ? 1 : ZOOMS[Math.min(ZOOMS.length - 1, Math.max(0, i + step))];
  renderBill();
}
async function approveClick() {
  const b = S.bill.bill;
  if (Date.now() < S.confirmUntil) {
    S.confirmUntil = 0;
    const ok = await act(`/api/bill/${b.id}/approve`, { rev: b.rev, side_digest: S.bill.tally.digest, note: (S.apnote || "").trim() || null }, `Approved ${b.invoice_no || b.id}`);
    if (ok) { S.apnote = ""; const n = nextToReview(b.id); if (n) go(n); }
    return;
  }
  S.confirmUntil = Date.now() + 5000; renderBill(); setTimeout(() => { if (S.bill) renderBill(); }, 5100);
}
async function rejectClick() {
  const b = S.bill.bill;
  const note = prompt_("Why reject this bill?");
  if (!note) return;
  if (await act(`/api/bill/${b.id}/reject`, { rev: b.rev, note }, "Rejected")) { const n = nextToReview(b.id); if (n) go(n); }
}
function step(d) { const ids = order(), i = ids.indexOf(S.billId); if (ids[i + d]) go(ids[i + d]); }

document.addEventListener("click", async (ev) => {
  const tt = ev.target.closest("#toast");
  if (tt && !ev.target.closest("summary")) { tt.classList.add("hidden"); return; }
  const t = ev.target.closest("button, tr, a, .card, img, [data-edit], [data-pick], [data-tedit]");
  if (!t) return;
  if (t.tagName === "A") ev.preventDefault();
  if (t.dataset.tab) { S.tab = t.dataset.tab; S.ready = null; S.editing = null; S.tedit = null; if (S.tab === "log") await loadEvents(); return render(); }
  if (t.dataset.go) { S.tab = t.dataset.go; if (t.dataset.filter) S.filter = t.dataset.filter; return render(); }
  if (t.dataset.filter && t.closest(".filters")) { S.filter = t.dataset.filter; return render(); }
  if (t.dataset.actor) { S.logActor = t.dataset.actor; return render(); }
  if (t.dataset.bill) return go(t.dataset.bill);
  if (t.dataset.zoom !== undefined) return zoom(+t.dataset.zoom);
  if (t.tagName === "IMG" && t.closest(".rv-scan")) return zoom((S.zoom || 1) > 1 ? 0 : 2);
  if (!S.bill || S.tab !== "review") return;
  const b = S.bill.bill;
  if (t.id === "prev") return step(-1);
  if (t.id === "next") return step(1);
  if (t.id === "yes") return approveClick();
  if (t.id === "no") return rejectClick();
  if (t.id === "dtoggle") { S.details = !S.details; return renderBill(); }
  if (t.id === "cleanyes") {
    const c = S.data.clean;
    if (Date.now() < S.cleanUntil) { S.cleanUntil = 0; return act("/api/approve_clean", { bills: c.bills.map((x) => ({ id: x.id, rev: x.rev, side_digest: x.side_digest })) }, `Approved ${c.bills.length} clean bill(s)`); }
    S.cleanUntil = Date.now() + 5000; renderBill(); setTimeout(() => { if (S.bill) renderBill(); }, 5100); return;
  }
  if (t.id === "bulkyes") {
    const k = S.bill.bulk;
    if (Date.now() < S.bulkUntil) { S.bulkUntil = 0; return act("/api/bulk_approve", { ref: k.ref, bills: k.bills.map((x) => ({ id: x.id, rev: x.rev, side_digest: x.side_digest })) }, `Approved ${k.bills.length} bill(s)`); }
    S.bulkUntil = Date.now() + 5000; renderBill(); setTimeout(() => { if (S.bill) renderBill(); }, 5100); return;
  }
  if (t.id === "reopen") return act(`/api/bill/${b.id}/reopen`, { note: null }, "Back to review");
  if (t.dataset.override) { const note = prompt_("Why is this bill OK anyway? (a note is required)"); if (note) act(`/api/bill/${b.id}/override`, { rev: b.rev, code: t.dataset.override, note }, "Override recorded"); return; }
  if (t.dataset.cancel) { S.editing = null; S.draft = null; S.tedit = null; return renderBill(); }
  if (t.dataset.edit) { S.editing = t.dataset.edit; S.draft = getf(b, t.dataset.edit) ?? ""; S.tedit = null; S.focus = true; return renderBill(); }
  if (t.dataset.save) return act(`/api/bill/${b.id}/edit`, { rev: b.rev, field: t.dataset.save, value: String($("#fedit").value).trim(), note: null }, "Saved");
  if (t.dataset.editlines) { S.editing = t.dataset.editlines; S.draft = JSON.parse(JSON.stringify(b[t.dataset.editlines] || [])); if (!S.draft.length) S.draft.push({}); return renderBill(); }
  if (t.dataset.addrow) { S.draft.push({}); return renderBill(); }
  if (t.dataset.delrow !== undefined) { S.draft.splice(+t.dataset.delrow, 1); return renderBill(); }
  if (t.dataset.savelines) {
    const rows = S.draft.map((r) => Object.fromEntries(Object.entries(r).filter(([, v]) => v !== "" && v !== null && v !== undefined)))
      .filter((r) => Object.keys(r).length);
    return act(`/api/bill/${b.id}/edit`, { rev: b.rev, field: t.dataset.savelines, value: rows, note: null }, "Saved");
  }
  if (t.dataset.tedit) { S.tedit = { id: t.dataset.tedit, kind: t.dataset.kind, q: "", results: [] }; S.editing = null; S.focus = true; renderBill(); if (t.dataset.kind !== "text") runSearch(); return; }
  if (t.dataset.pick) return pickTally(t.dataset.pick);
  if (t.dataset.savecc) return saveTally("cost_centre", $("#ccedit").value.trim() || null);
  if (t.dataset.sugg) return act(`/api/suggestion/${t.dataset.sugg}`, { rev: b.rev, accept: t.dataset.accept === "1" }, t.dataset.accept === "1" ? "Used" : "Dismissed");
  if (t.dataset.ask !== undefined) { const f = b.flags[+t.dataset.ask]; return askAI(b.id, { code: f.code, severity: f.severity, msg: f.msg, page: f.page, invoice_no: b.invoice_no, rev: b.rev }); }
  if (t.dataset.notstock !== undefined) return act(`/api/bill/${b.id}/not_stock`, { confirm: t.dataset.notstock === "1" },
    t.dataset.notstock === "1" ? "Saved for this supplier: expenses/consumables, not stock" : "Withdrawn for this supplier");
  if (t.dataset.askw !== undefined) { const w = S.bill.tally.warnings[+t.dataset.askw]; return askAI(b.id, { code: w.code, severity: w.severity, msg: w.msg, topic: "tally side", invoice_no: b.invoice_no, rev: b.rev }); }
});
// window.prompt is a blocking dialog; kept for reject / override notes only, on explicit user clicks.
function prompt_(msg, def) { return window.prompt(msg, def); } // eslint-disable-line no-alert

document.addEventListener("change", (ev) => {
  const k = ev.target.dataset.tsel; if (!k || !S.bill) return;
  const v = ev.target.value || null;
  if (k.startsWith("items|")) { const i = +k.split("|")[1]; const items = (S.bill.tally.side.items || []).map((x) => ({ ...x })); items[i] = { ...(items[i] || {}), godown: v }; return saveTally("items", items); }
  return saveTally(k, v);
});
document.addEventListener("input", (ev) => {
  const el = ev.target;
  if (el.id === "q") { S.q = el.value; const pos = el.selectionStart; render(); const q = $("#q"); q.focus(); q.setSelectionRange(pos, pos); return; }
  if (el.id === "fedit") { S.draft = el.value; return; }
  if (el.id === "apnote") { S.apnote = el.value; return; }
  if (el.dataset.cell) { const [i, c] = el.dataset.cell.split(":"); S.draft[+i][c] = el.value; return; }
  if (el.id === "tsearch") { S.tedit.q = el.value; S.tedit.refetched = false; clearTimeout(searchTimer); searchTimer = setTimeout(runSearch, 250); }
});
document.addEventListener("keydown", (ev) => {
  const typing = ["INPUT", "TEXTAREA", "SELECT"].includes(ev.target.tagName);
  if (ev.key === "Escape" && S.bill && (S.editing || S.tedit)) { S.editing = null; S.tedit = null; return renderBill(); }
  if (ev.key === "Enter" && ev.target.id === "fedit") return $("[data-save]")?.click();
  if (ev.key === "Enter" && ev.target.id === "ccedit") return $("[data-savecc]")?.click();
  if (typing || ev.ctrlKey || ev.altKey || ev.metaKey || S.tab !== "review" || !S.bill || S.editing || S.tedit) return;
  const k = ev.key.toLowerCase();
  if (k === "a") { ev.preventDefault(); $("#yes")?.click(); }           // a disabled button ignores .click()
  else if (k === "r") { ev.preventDefault(); $("#no")?.click(); }
  else if (ev.key === "ArrowRight") { ev.preventDefault(); $("#next")?.click(); }
  else if (ev.key === "ArrowLeft") { ev.preventDefault(); $("#prev")?.click(); }
  else if (k === "+" || k === "=") zoom(1);
  else if (k === "-") zoom(-1);
});

document.querySelectorAll("#tabs button").forEach((b) => (b.dataset.label = b.textContent));
loadMessages().then(() => { poll(); setInterval(poll, 2000); });
