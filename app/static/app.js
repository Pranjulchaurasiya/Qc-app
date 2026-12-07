"use strict";
/* Garment QC – vendor / QC / approver page.
   Live mode : LiveKit call, the server QC agent watches the vendor camera and verifies (data topic "qc").
   Local mode: no LiveKit configured – the page captures frames from this device's camera and uploads them. */

const $ = (s) => document.querySelector(s);
const S = {
  authEnabled: true, token: null, role: null, user: null,
  insp: null, mode: null, room: null, stream: null, current: null,
  facing: "environment", readings: {}, drafts: {}, poll: null,
};
const STATUS_LABEL = { pending: "Pending", pass: "Pass", fail: "Fail", manual_review: "Review" };
// The vendor sees plain words and one small mark per check, no coloured rows (user request 2026-12-07).
// QC keeps Pass / Fail / Review and the green / light-red rows.
const RETRY_RE = /^(Reshow|Unable to read)/;
function vendorStatus(c) {
  if (c.status === "pass") return { key: "done", mark: "✓", label: "Done" };
  if (c.status === "fail") return { key: "notok", mark: "✕", label: "Not OK" };
  if (c.status === "manual_review") return RETRY_RE.test(c.reason || "") ? { key: "retake", mark: "↻", label: "Retake" }
    : { key: "qc", mark: "◷", label: "With QC" };
  return { key: "todo", mark: "○", label: "To do" };
}
const FIELD_LABEL = { weight_g: "Weight (g)", gsm: "GSM", supplier_code: "Supplier code" };

/* ---------------- helpers ---------------- */
function el(tag, attrs = {}, ...children) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") e.className = v;
    else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
    else if (v !== undefined && v !== null && v !== false) e.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat()) if (c !== null && c !== undefined) e.append(c instanceof Node ? c : String(c));
  return e;
}
function toast(msg, ms = 3500) {
  const t = $("#toast"); t.textContent = msg; t.hidden = false;
  clearTimeout(toast._t); toast._t = setTimeout(() => (t.hidden = true), ms);
}
function log(msg) {
  const li = el("li", {}, `${new Date().toLocaleTimeString()}  ${msg}`);
  $("#log").prepend(li);
  while ($("#log").children.length > 60) $("#log").lastChild.remove();
}
// "Hold it steady – photo in 3… 2… 1…" after a Capture tap (the agent / local capture waits this long)
function countdown(seconds, text) {
  clearInterval(countdown._t);
  let left = Math.round(seconds);
  const tick = () => {
    if (left <= 0) { clearInterval(countdown._t); flash("Capturing…", "info", 3000); return; }
    flash(`${text} ${left}…`, "info", 1500); left -= 1;
  };
  tick(); countdown._t = setInterval(tick, 1000);
  return new Promise((r) => setTimeout(r, Math.round(seconds) * 1000));
}
function flash(text, kind = "info", ms = 4000) {
  const f = $("#flash"); f.textContent = text; f.className = `flash ${kind}`; f.hidden = false;
  clearTimeout(flash._t); flash._t = setTimeout(() => (f.hidden = true), ms);
}
function show(view) {
  for (const v of document.querySelectorAll(".view")) v.hidden = v.id !== view;
}
async function api(path, opts = {}) {
  const headers = { ...(opts.headers || {}) };
  if (S.authEnabled && S.token) headers.Authorization = `Bearer ${S.token}`;
  if (!S.authEnabled) headers["X-Role"] = S.role || "vendor";
  let body = opts.body;
  if (opts.json !== undefined) { headers["Content-Type"] = "application/json"; body = JSON.stringify(opts.json); }
  const r = await fetch(`/api${path}`, { method: opts.method || "GET", headers, body });
  if (r.status === 401 && S.authEnabled && S.token) { logout(); throw new Error("Session expired – sign in again"); }
  if (!r.ok) {
    let msg = r.statusText;
    try { const j = await r.json(); msg = typeof j.detail === "string" ? j.detail : JSON.stringify(j.detail); } catch {}
    const e = new Error(msg); e.status = r.status; throw e;
  }
  return (r.headers.get("content-type") || "").includes("json") ? r.json() : r;
}
const isVendor = () => S.role === "vendor";
const isReviewer = () => S.role === "qc" || S.role === "approver";

/* ---------------- auth ---------------- */
$("#login-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const fd = new FormData(ev.target);
  try {
    const r = await fetch("/api/auth/login", { method: "POST", body: new URLSearchParams(fd) });
    if (!r.ok) throw new Error("Wrong username or password");
    const j = await r.json();
    S.token = j.access_token;
    sessionStorage.setItem("qc_token", S.token);
    await afterLogin();
  } catch (e) { toast(e.message); }
});
async function afterLogin() {
  const me = await api("/auth/me");
  S.user = me; S.role = me.role;
  $("#who-name").textContent = S.authEnabled ? me.username : "";
  $("#who-role").textContent = me.role;
  $("#who-role").hidden = !S.authEnabled;
  $("#role-switch").hidden = S.authEnabled;
  $("#btn-logout").hidden = !S.authEnabled;
  $("#whoami").hidden = false;
  await goHome();
}
$("#role-picker").onchange = async (ev) => {
  S.role = ev.target.value;
  try { localStorage.setItem("qc_role", S.role); } catch {}
  await afterLogin();
};
function logout() {
  leaveInspection();
  S.token = null; sessionStorage.removeItem("qc_token");
  $("#toast").hidden = true;
  $("#whoami").hidden = true; show("view-login");
}
$("#btn-logout").onclick = logout;
$("#btn-home").onclick = () => goHome();

/* ---------------- home ---------------- */
async function goHome() {
  leaveInspection();
  show("view-home");
  $("#vendor-home").hidden = !isVendor();
  $("#qc-filters").hidden = isVendor();
  $("#insp-list-title").textContent = isVendor() ? "My inspections" : "Inspections";
  $("#srm-card").hidden = !(S.role === "qc" || S.role === "admin");
  $("#srm-fetch").hidden = S.role !== "admin";
  if (isVendor()) await renderPOs();
  await renderInspections();
}
async function renderPOs() {
  const pos = await api("/pos");
  const box = $("#po-list"); box.replaceChildren();
  if (!pos.length) box.append(el("p", { class: "muted" }, "No purchase orders assigned to you."));
  for (const po of pos) {
    const size = el("select", {}, po.sizes.map((s) => el("option", { value: s }, s)));
    const start = el("button", { class: "primary", onclick: async () => {
      try {
        const insp = await api("/inspections", { method: "POST", json: { po_id: po.id, color_name: po.color_name, size: size.value } });
        openInspection(insp.id);
      } catch (e) { toast(e.message); }
    } }, "Start video inspection");
    box.append(el("div", { class: "card po-card" },
      el("div", {}, el("b", {}, po.po_number), "  ", el("span", { class: "muted" }, po.asn_number || "")),
      el("div", { class: "small" }, `Article ${po.article_number} · ${po.color_name} · Qty ${po.order_qty}`),
      el("div", { class: "row" }, el("span", { class: "small muted" }, "Size"), size, start)));
  }
}
async function renderInspections() {
  const status = isVendor() ? "" : $("#status-filter").value;
  const list = await api(`/inspections${status ? `?status=${encodeURIComponent(status)}` : ""}`);
  const box = $("#insp-list"); box.replaceChildren();
  if (!list.length) box.append(el("p", { class: "muted" }, "No inspections yet."));
  for (const i of list) {
    const label = i.status === "in_progress" ? (isVendor() ? "Resume" : "Join live") : "Open";
    box.append(el("div", { class: "card list-item" },
      el("div", {},
        el("b", {}, `#${i.id} · ${i.po_number}`), " ",
        el("span", { class: "small muted" }, `${i.article_number} · ${i.color_name} · ${i.size} · ${i.progress}`)),
      el("div", { class: "row" },
        el("span", { class: `chip ${i.status}` }, i.status.replaceAll("_", " ")),
        el("button", { class: i.status === "in_progress" ? "primary" : "ghost", onclick: () => openInspection(i.id) }, label))));
  }
}
$("#status-filter").onchange = renderInspections;

/* ---------------- inspection screen ---------------- */
async function openInspection(id) {
  leaveInspection();
  show("view-insp");
  $("#log").replaceChildren();
  $("#checklist").replaceChildren();   // don't carry expanded rows over from another inspection / role
  S.readings = {}; S.drafts = {}; S.current = null; S.refs = null;
  await refresh(id);
  await loadRefs();
  const live = S.insp.status === "in_progress";
  $("#vendor-controls").hidden = !live || !(isVendor() || S.role === "qc");
  $("#btn-camera").hidden = !isVendor();
  $("#ref-upload").hidden = !(S.role === "qc" || S.role === "admin");
  if (live && isVendor()) startGeo();   // geofence: where the phone is while the photos are taken
  if (live) await connectVideo();
  else { S.mode = "closed"; $("#mode-chip").textContent = "Inspection closed"; $("#video-placeholder").textContent = "Inspection closed – see checklist and report"; }
  S.poll = setInterval(() => {
    refresh().catch(() => {});
    if (JSON.stringify(S.refs || {}).includes('"features_status":"pending"')) loadRefs();   // AI still reading the sample
  }, 5000);
}
/* ---------------- geofence: the vendor's phone shares its location (user request 2026-12-07) ----------------
   One "Allow" in the browser. Sent when it first arrives, then at most every 30 s (sooner after a move of 25 m+).
   Each photo is stored with the latest location and compared with the factory point on the server. */
function startGeo() {
  stopGeo();
  const box = $("#geo-status");
  const say = (ok, text) => { box.hidden = false; box.className = `geo-status ${ok ? "ok" : "warn"}`; box.textContent = text; };
  if (!navigator.geolocation) { say(false, "This phone cannot share its location."); sendGeo({ reason: "not supported by the browser" }); return; }
  let last = null;
  S.geoWatch = navigator.geolocation.watchPosition((p) => {
    const fix = { lat: p.coords.latitude, lng: p.coords.longitude, accuracy: Math.round(p.coords.accuracy) };
    const moved = last && geoDistance(last, fix) > 25;
    if (!last || moved || Date.now() - last.t > 30000) { last = { ...fix, t: Date.now() }; sendGeo(fix); }
    say(true, "✓ Location shared with QC");
  }, (e) => {
    const why = { 1: "permission denied", 2: "position unavailable", 3: "timed out" }[e.code] || "error";
    say(false, `Location not shared (${why}). Allow location for this site so QC can confirm you are at the factory.`);
    sendGeo({ reason: why });
  }, { enableHighAccuracy: true, maximumAge: 30000, timeout: 20000 });
}
function stopGeo() {
  if (S.geoWatch != null && navigator.geolocation) navigator.geolocation.clearWatch(S.geoWatch);
  S.geoWatch = null;
  $("#geo-status").hidden = true;
}
function geoDistance(a, b) {   // metres, good enough for "did the phone move"
  const r = 6371000, rad = Math.PI / 180;
  const x = (b.lng - a.lng) * rad * Math.cos(((a.lat + b.lat) / 2) * rad), y = (b.lat - a.lat) * rad;
  return Math.sqrt(x * x + y * y) * r;
}
function sendGeo(body) {
  if (!S.insp || S.insp.status !== "in_progress") return;
  api(`/inspections/${S.insp.id}/location`, { method: "POST", json: body }).catch(() => {});
}
function leaveInspection() {
  clearInterval(S.poll); S.poll = null;
  stopGeo();
  if (S.room) { S.room.disconnect(); S.room = null; }
  if (S.stream) { S.stream.getTracks().forEach((t) => t.stop()); S.stream = null; }
  const v = $("#cam"); if (v) v.srcObject = null;
  $("#banner").hidden = true; $("#readings-form").hidden = true; $("#last-result").hidden = true; $("#guide-box").hidden = true; S.guideNo = null; $("#flash").hidden = true; $("#zoom-row").hidden = true;
  $("#video-placeholder").hidden = false; $("#video-placeholder").textContent = "Camera off";
  S.insp = null; S.mode = null;
}
async function loadRefs() {
  // What QC matches each check against: PP sample, SRM tag / TF artwork, sealer ... + this size's tag values
  if (isVendor() || !S.insp) return;
  try { S.refs = await api(`/inspections/${S.insp.id}/references`); renderInspection(); } catch { S.refs = null; }
}
async function refresh(id) {
  S.insp = await api(`/inspections/${id || S.insp.id}`);
  if (isReviewer()) {   // QC's saved history (not for vendors: it carries the AI's reasons)
    try { S.history = await api(`/inspections/${S.insp.id}/history`); } catch { S.history = null; }
  }
  renderInspection();
}
function renderInspection() {
  const i = S.insp;
  document.body.dataset.role = S.role;   // role-specific styles (vendor screen is plainer than QC's)
  const meta = $("#insp-meta"); meta.replaceChildren();
  for (const [k, v] of [["Inspection", `#${i.id}`], ["PO", i.po_number], ["ASN", i.asn_number || "-"], ["Article", i.article_number],
    ["Color", i.color_name], ["Size", i.size], ["Vendor", i.vendor_code], ["Type", i.inspection_type.replaceAll("_", " ")]]) {
    meta.append(el("span", {}, el("span", { class: "muted" }, `${k} `), el("b", {}, v)));
  }
  // anti-fraud: the vendor writes this code on a slip and keeps it next to the garment in every photo
  const code = $("#session-code");
  code.hidden = !i.session_code;
  if (i.session_code) {
    code.replaceChildren(el("span", { class: "code-label" }, "Session code"), el("b", { class: "code-value" }, i.session_code),
      el("span", {}, isVendor() ? "Write this code on a slip and keep it next to the garment in every photo."
        : "The vendor keeps this code on a slip in every photo."));
  }
  const done = i.checks.filter((c) => c.status !== "pending").length;
  if (isVendor()) {   // short summary instead of the "tap a check" hint
    const n = { done: 0, fix: 0, todo: 0 };
    for (const c of i.checks) { const k = vendorStatus(c).key; n[k === "todo" ? "todo" : k === "done" || k === "qc" ? "done" : "fix"]++; }
    $("#checklist-hint").textContent = `${n.done} done · ${n.fix} to redo · ${n.todo} to do`;
  } else $("#checklist-hint").textContent = isReviewer() ? "" : "tap a check to jump to it";
  // QC presses the same button to take the photo from the vendor's live camera; asking QC for help is vendor-only
  $("#btn-capture").textContent = isVendor() ? "Take photo" : "Take photo from vendor's camera";
  $("#btn-help").hidden = !isVendor();
  $("#activity-card").hidden = isVendor();   // the vendor has the instruction and the last-photo line; the AI's reasons are QC's
  $("#btn-skip").textContent = isVendor() ? "Skip" : "Skip check";   // short words: three buttons fit one phone row
  $("#btn-help").textContent = "Ask QC";
  $("#progress-bar").style.width = `${(done / i.checks.length) * 100}%`;
  $("#progress-text").textContent = `${done} of ${i.checks.length} checks completed`;
  const sc = $("#status-chip"); sc.className = `chip ${i.status}`; sc.textContent = i.status.replaceAll("_", " ");

  const ol = $("#checklist");
  // QC / approver: a decision queue and one open check instead of the plain list (user request 2026-12-07).
  // Compact beside the live video; wide (no video) once the call is over.
  const review = isReviewer();
  $("#view-insp").classList.toggle("qc-live", review && S.mode === "live");
  $("#view-insp").classList.toggle("qc-wide", review && S.mode !== "live");
  ol.hidden = review; $("#qc-review").hidden = !review;
  if (review) renderReview();
  const open = new Set([...ol.querySelectorAll(".check.open")].map((x) => +x.dataset.no));
  // the 5 s poll rebuilds the list: remember which QC comment box had focus so typing isn't interrupted
  const focused = document.activeElement?.closest?.(".review-row") ? document.activeElement : null;
  const focusNo = focused ? +focused.closest(".check").dataset.no : null;
  const caret = focused ? [focused.selectionStart, focused.selectionEnd] : null;
  ol.replaceChildren();
  if (!review) for (const c of i.checks) ol.append(renderCheck(c, open.has(c.check_no)));
  if (focusNo !== null) {
    const input = ol.querySelector(`.check[data-no="${focusNo}"] .review-row input`);
    if (input) { input.focus(); input.setSelectionRange(...caret); }
  }

  const allDone = i.checks.every((c) => c.status !== "pending");
  $("#btn-submit").hidden = !(isVendor() && i.status === "in_progress");
  $("#btn-submit").disabled = !allDone;
  $("#btn-submit").textContent = allDone ? "Submit inspection" : `Submit inspection (${i.checks.length - done} checks left)`;
  $("#decision").hidden = !(S.role === "approver" && i.status === "submitted");

  if (S.mode === "local" && isVendor() && S.current === null) selectCheck(firstPending());
}
/* ---------------- QC review panel ---------------- */
const QC_GROUPS = [["decide", "To decide"], ["fail", "Failed"], ["pending", "Not captured yet"], ["pass", "Passed"]];
function qcGroup(c) { return c.status === "manual_review" ? "decide" : c.status; }
function qcAiPill(c) {
  if (c.status !== "manual_review") return el("span", { class: `qc-state ${c.status}` }, STATUS_LABEL[c.status] || c.status);
  if (["pass", "fail"].includes(c.ai_suggestion)) return el("span", { class: `qc-pill ${c.ai_suggestion}` }, `AI: ${STATUS_LABEL[c.ai_suggestion]}`);
  return el("span", { class: "qc-pill unsure" }, RETRY_RE.test(c.reason || "") ? "Reshow" : "AI unsure");
}
async function qcReview(c, status, comment) {
  try {
    await api(`/inspections/${S.insp.id}/checks/${c.check_no}/review`, { method: "POST",
      json: { status, comment, corrective_action: status === "fail" ? comment : "" } });
    log(`QC marked check ${c.check_no} ${STATUS_LABEL[status]}`);
    delete S.drafts[c.check_no];
    S.qcOpen = null;   // move on to the next check that needs a decision
    await refresh();
  } catch (e) { toast(e.message); }
}
async function qcRetake(c, comment) {
  if (!confirm(`Ask the vendor to show check ${c.check_no} again? Its result is cleared; the old photo stays in the audit trail.`)) return;
  try {
    await api(`/inspections/${S.insp.id}/checks/${c.check_no}/reset`, { method: "POST", json: { reason: comment } });
    log(`QC asked for check ${c.check_no} again`);
    delete S.drafts[c.check_no];
    if (S.mode === "live") sendMsg({ type: "goto", check_no: c.check_no });   // the agent asks the vendor right away
    await refresh();
  } catch (e) { toast(e.message); }
}
function renderReview() {
  const box = $("#qc-review"), i = S.insp, live = S.mode === "live";
  const focused = document.activeElement?.id === "qc-comment" ? document.activeElement : null;
  const caret = focused ? [focused.selectionStart, focused.selectionEnd] : null;
  const groups = Object.fromEntries(QC_GROUPS.map(([k]) => [k, i.checks.filter((c) => qcGroup(c) === k)]));
  if (!checkByNo(S.qcOpen ?? -1)) S.qcOpen = null;
  if (S.qcOpen === null) S.qcOpen = (groups.decide[0] || groups.fail[0] || {}).check_no ?? null;
  S.qcFold = S.qcFold || {};

  const counts = el("div", { class: "qc-counts" },
    ...[["pass", "passed"], ["decide", "to decide"], ["fail", "failed"], ["pending", "not captured"]].map(([k, w]) =>
      el("span", { class: `qc-count ${k}` }, el("b", {}, groups[k].length), ` ${w}`)));

  const queue = el("div", { class: "qc-queue" }), folds = el("div", { class: "qc-queue" });
  for (const [k, title] of QC_GROUPS) {
    const list = groups[k];
    if (!list.length) continue;
    const rows = list.map((c) => el("div", { class: `qc-row g-${k}${c.check_no === S.qcOpen ? " open" : ""}`, role: "button", tabindex: "0",
      onclick: () => { S.qcOpen = c.check_no; renderReview(); },
      onkeydown: (ev) => { if (ev.key === "Enter") { S.qcOpen = c.check_no; renderReview(); } } },
      el("span", { class: "qc-no" }, c.check_no), el("span", { class: "qc-title" }, c.title), qcAiPill(c)));
    const foldable = k === "pass" || k === "pending" || (live && k === "fail");
    if (!foldable) { queue.append(el("div", { class: "qc-group-title" }, title), ...rows); continue; }
    const det = el("details", { class: "qc-fold" }, el("summary", {}, `${title}: ${list.length}`), ...rows);
    const start = S.qcFold[k] ?? !live;       // open after the call, folded beside the live video
    det.open = start;
    det.addEventListener("toggle", () => { if (det.open !== start) S.qcFold[k] = det.open; });   // only a click counts
    folds.append(det);
  }
  const detail = qcDetail(checkByNo(S.qcOpen ?? -1), live);
  // beside the live video: the open check right under "To decide", the folded lists after it
  box.replaceChildren(counts, qcLocation(), live ? el("div", { class: "qc-layout" }, queue, detail, folds)
    : el("div", { class: "qc-layout" }, el("div", {}, queue, folds), detail), qcHistory(live));

  if (focused) {
    const input = $("#qc-comment");
    if (input) { input.focus(); input.setSelectionRange(...caret); }
  }
}
function qcHistory(live) {
  // saved history of the inspection from the server: same for every QC user, kept after a reload
  const items = S.history || [];
  if (!items.length) return null;
  const det = el("details", { class: "qc-history" }, el("summary", {}, `History: ${items.length} events`),
    el("ol", { class: "qc-history-list" }, ...items.map((e) => el("li", { class: `h-${e.level || "none"}` },
      el("span", { class: "h-time" }, new Date(e.at).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })),
      el("span", { class: "h-text" }, e.check_no ? el("b", {}, `${e.check_no} · `) : null, e.text,
        e.detail ? el("span", { class: "h-detail" }, e.detail) : null)))));
  det.open = S.qcFold?.history ?? !live;
  det.addEventListener("toggle", () => { S.qcFold = S.qcFold || {}; S.qcFold.history = det.open; });
  return det;
}
function qcLocation() {
  // where the vendor's phone is now vs the vendor's factory point (geofence)
  const g = S.insp.location;
  if (!g) return null;
  const map = g.lat != null ? el("a", { href: `https://maps.google.com/?q=${g.lat},${g.lng}`, target: "_blank", rel: "noopener" }, "Map") : null;
  const text = { at_factory: `✓ ${g.message}`, away: `⚠ Vendor is away from the factory: ${g.message}`,
    not_shared: `⚠ ${g.message}`, stale: `⚠ ${g.message}`, no_site: g.message }[g.state] || g.message;
  const confirm = (g.state === "no_site" || g.state === "away") && g.lat != null && ["in_progress", "submitted"].includes(S.insp.status)
    ? el("button", { class: "ghost small", onclick: async () => {
        const away = g.state === "away";
        if (!confirm_(away ? "Replace the saved factory location with where the vendor is now? Later inspections are checked against it."
          : "Save where the vendor is now as this vendor's factory location? Later inspections are checked against it.")) return;
        try { S.insp = await api(`/inspections/${S.insp.id}/factory-location`, { method: "POST", json: {} }); renderInspection(); log("Factory location saved"); }
        catch (e) { toast(e.message); }
      } }, g.state === "away" ? "Use this as factory location" : "Confirm as factory location")
    : null;
  return el("div", { class: `qc-location ${g.level}` }, el("span", {}, text), map, confirm);
}
const confirm_ = (msg) => window.confirm(msg);
function qcDetail(c, live) {
  if (!c) return el("div", { class: "qc-detail empty" }, "Nothing waiting for a decision.");
  const editable = ["in_progress", "submitted"].includes(S.insp.status);
  // Previous / Next: open the check before / after (by number, wrapping 1 <-> 20). They only change what QC looks at -
  // they do not move the vendor's call (that is "Ask vendor for this check"), so the vendor's countdown is not restarted.
  const nos = S.insp.checks.map((x) => x.check_no).sort((a, b) => a - b);
  const at = nos.indexOf(c.check_no);
  const step = (no, label, cls) => el("button", { class: `ghost small qc-step ${cls}`, title: `Open check ${no}`,
    onclick: (ev) => { ev.stopPropagation(); S.qcOpen = no; renderReview(); } }, label);
  const prev = step(nos[(at - 1 + nos.length) % nos.length], "‹ Previous", "qc-prev");
  const next = step(nos[(at + 1) % nos.length], "Next check ›", "qc-next");
  const d = el("div", { class: "qc-detail" },
    el("div", { class: "qc-detail-head" }, el("span", {}, `${c.check_no} · ${c.title}`),
      el("span", { class: "qc-head-right" }, c.critical ? el("span", { class: "crit" }, "critical") : null, prev, next)));
  if (c.status === "pending") {
    d.append(el("div", { class: "small muted" }, "Not captured yet. ", el("b", {}, "Show: "), c.instruction));
    // the approved sample / SRM artwork is shown before the photo too, so QC knows what to look for on the video
    const ref = refBox(c.check_no);
    d.append(el("div", { class: "qc-media" }, el("div", {}, el("div", { class: "qc-cap" }, "Vendor's photo"),
      el("div", { class: "small muted" }, "Not taken yet")), el("div", {}, el("div", { class: "qc-cap" }, "Approved / expected"),
      ref || el("div", { class: "small muted" }, "No reference for this check"))));
  } else {
    const photo = el("div", {}, el("div", { class: "qc-cap" }, "Vendor's photo"),
      (c.evidence_ids || []).length ? evidenceStrip(c.evidence_ids.slice(-1)) : el("div", { class: "small muted" }, "No photo"));
    const ref = refBox(c.check_no);
    d.append(el("div", { class: "qc-media" }, photo, el("div", {}, el("div", { class: "qc-cap" }, "Approved / expected"),
      ref || el("div", { class: "small muted" }, "No reference for this check"))));
    d.append(el("div", { class: "qc-kv" },
      c.expected_value ? el("div", {}, el("span", { class: "muted" }, "Expected "), c.expected_value) : null,
      c.observed_value ? el("div", {}, el("span", { class: "muted" }, "Read "), c.observed_value) : null,
      c.reason ? el("div", {}, el("span", { class: "muted" }, "Why "), c.reason) : null));
    if (c.ai_suggestion && c.status === "manual_review") {
      // green box for an AI Pass, light red for an AI Fail, with a bar showing how sure the AI is (2026-12-07)
      const pct = c.confidence != null ? Math.round(c.confidence * 100) : null;
      d.append(el("div", { class: `qc-ai ${c.ai_suggestion}` },
        el("div", {}, el("b", {}, `AI suggests ${STATUS_LABEL[c.ai_suggestion] || c.ai_suggestion}`), pct != null ? ` · ${pct}% sure` : ""),
        pct != null ? el("div", { class: "qc-sure", role: "meter", "aria-valuenow": pct, "aria-valuemin": 0, "aria-valuemax": 100,
          "aria-label": `AI is ${pct}% sure` }, el("div", { class: "qc-sure-fill", style: `width: ${pct}%` })) : null));
    } else if (c.ai_status && c.ai_status !== c.status) {
      d.append(el("div", { class: "qc-ai" }, `System said ${STATUS_LABEL[c.ai_status]}; QC changed it to ${STATUS_LABEL[c.status]}.`));
    }
    if (c.integrity) {
      const bad = c.integrity.level !== "ok";
      d.append(el("div", { class: `qc-integrity ${c.integrity.level}` }, bad ? `⚠ ${c.integrity.messages.join(" ")}`
        : (c.integrity.same_garment === "yes" ? "✓ Same garment as check 1, new photo" : "✓ New photo")
          + (c.integrity.geo?.state === "at_factory" ? " · at the factory" : "")));
    }
    if (c.corrective_action) d.append(el("div", { class: "small" }, el("span", { class: "muted" }, "Corrective action "), c.corrective_action));
    if (c.reviewer_comment) d.append(el("div", { class: "small" }, el("span", { class: "muted" }, "QC comment "), c.reviewer_comment));
  }

  if (editable && c.status !== "pending") {
    const comment = el("input", { id: "qc-comment", placeholder: "Comment or corrective action", value: S.drafts[c.check_no] || "" });
    comment.addEventListener("input", () => { S.drafts[c.check_no] = comment.value; });   // survives the 5 s refresh
    const btn = (label, cls, fn) => el("button", { class: cls, onclick: (ev) => { ev.stopPropagation(); fn(); } }, label);
    const other = (s) => (s === "pass" ? "fail" : "pass");
    const buttons = [];
    const ai = c.status === "manual_review" && ["pass", "fail"].includes(c.ai_suggestion) ? c.ai_suggestion : null;
    if (ai) {
      buttons.push(btn(live ? "Agree" : `Agree: ${STATUS_LABEL[ai]}`, "primary", () => qcReview(c, ai, comment.value)));
      buttons.push(btn(live ? "Change" : `Change to ${STATUS_LABEL[other(ai)]}`, "", () => qcReview(c, other(ai), comment.value)));
    } else if (c.status === "manual_review") {
      buttons.push(btn("Pass", "", () => qcReview(c, "pass", comment.value)), btn("Fail", "", () => qcReview(c, "fail", comment.value)));
    } else {
      buttons.push(btn(`Change to ${STATUS_LABEL[other(c.status)]}`, "", () => qcReview(c, other(c.status), comment.value)));
      if (!live) buttons.push(btn("Back to review", "ghost", () => qcReview(c, "manual_review", comment.value)));
    }
    if (S.insp.status === "in_progress") buttons.push(btn(live ? "Retake" : "Retake photo", "ghost", () => qcRetake(c, comment.value)));
    d.append(comment, el("div", { class: "qc-buttons" }, ...buttons));
  }
  if (live && S.insp.status === "in_progress") {
    d.append(el("button", { class: "ghost small qc-ask", onclick: () => { sendMsg({ type: "goto", check_no: c.check_no }); log(`Asked the vendor for check ${c.check_no}`); } },
      "Ask vendor for this check"));
  }
  return d;
}
function renderCheck(c, isOpen) {
  // green for a pass, light red for a fail - also when it is the AI's suggestion still waiting for QC
  const aiSays = c.status === "manual_review" && ["pass", "fail"].includes(c.ai_suggestion) ? c.ai_suggestion : null;
  const tone = ["pass", "fail"].includes(c.status) ? c.status : aiSays;
  const flagged = c.integrity && c.integrity.level !== "ok";   // session code missing / maybe another garment
  const vs = isVendor() ? vendorStatus(c) : null;
  const li = el("li", { class: `check${vs ? " vstatus-" + vs.key : tone ? " tone-" + tone : ""}${c.check_no === S.current ? " current" : ""}${isOpen ? " open" : ""}`, "data-no": c.check_no });
  li.append(el("div", { class: "check-top" },
    el("span", { class: "check-no" }, c.check_no),
    el("span", { class: "check-title" }, c.title, c.critical ? el("span", { class: "crit" }, "  CRITICAL") : null,
      flagged ? el("span", { class: `integrity-mark ${c.integrity.level}`, title: c.integrity.messages.join(" ") }, c.integrity.level === "alert" ? "  ⚠ CHECK PHOTO" : "  ⚠ photo") : null),
    vs ? el("span", { class: `vstatus ${vs.key}` }, el("span", { class: "vmark", "aria-hidden": "true" }, c.check_no === S.current && vs.key === "todo" ? "→" : vs.mark),
           c.check_no === S.current && vs.key === "todo" ? "Now" : vs.label)
      : el("span", { class: `chip ${aiSays || c.status}` }, STATUS_LABEL[c.status] || c.status,
      c.ai_suggestion && c.status === "manual_review" ? ` · AI: ${STATUS_LABEL[c.ai_suggestion] || c.ai_suggestion}` : "")));
  const d = el("div", { class: "check-detail" },
    el("div", {}, el("b", {}, "Show: "), c.instruction),
    c.expected_value ? el("div", {}, el("b", {}, "Expected: "), c.expected_value) : null,
    c.observed_value ? el("div", {}, el("b", {}, "Observed: "), c.observed_value) : null,
    c.reason ? el("div", {}, el("b", {}, "Reason: "), c.reason) : null,
    flagged ? el("div", { class: `integrity ${c.integrity.level}` }, el("b", {}, c.integrity.level === "alert" ? "Possible wrong photo: " : "Photo not confirmed: "),
      c.integrity.messages.join(" ")) : null,
    c.integrity && !flagged && c.integrity.same_garment === "yes"
      ? el("div", { class: "integrity ok" }, el("b", {}, "Same garment: "), "matches the garment shown at check 1") : null,
    // the AI's own verdict + how sure it is of THAT verdict (92% on "Fail" = 92% sure it is not OK)
    c.ai_suggestion && c.status === "manual_review"
      ? el("div", {}, el("b", {}, "AI suggests: "), el("span", { class: `chip ${c.ai_suggestion}` }, STATUS_LABEL[c.ai_suggestion] || c.ai_suggestion),
          c.confidence != null ? ` ${Math.round(c.confidence * 100)}% sure – QC to confirm` : " – QC to confirm")
      : c.confidence !== null && c.confidence !== undefined ? el("div", {}, el("b", {}, "Confidence: "), `${Math.round(c.confidence * 100)}%`) : null,
    el("div", {}, el("b", {}, "Evidence: "), `${c.evidence_count} frame(s)`),
    (c.evidence_ids || []).length ? evidenceStrip(c.evidence_ids) : null,
    refBox(c.check_no),
    c.ai_status && c.ai_status !== c.status ? el("div", {}, el("b", {}, "System result: "), STATUS_LABEL[c.ai_status]) : null,
    c.reviewer_comment ? el("div", {}, el("b", {}, "QC comment: "), c.reviewer_comment) : null,
    c.corrective_action ? el("div", {}, el("b", {}, "Corrective action: "), c.corrective_action) : null);
  if (isReviewer() && ["in_progress", "submitted"].includes(S.insp.status) && c.status !== "pending") {
    const comment = el("input", { placeholder: "QC comment / corrective action", value: S.drafts[c.check_no] || "" });
    comment.addEventListener("input", () => { S.drafts[c.check_no] = comment.value; });  // survives the 5 s refresh
    const btn = (status, cls, label) => el("button", { class: cls, onclick: async (ev) => {
      ev.stopPropagation();
      try {
        await api(`/inspections/${S.insp.id}/checks/${c.check_no}/review`, { method: "POST",
          json: { status, comment: comment.value, corrective_action: status === "fail" ? comment.value : "" } });
        log(`QC marked check ${c.check_no} ${STATUS_LABEL[status]}`);
        delete S.drafts[c.check_no];
        await refresh();
      } catch (e) { toast(e.message); }
    } }, label);
    comment.addEventListener("click", (ev) => ev.stopPropagation());
    // Reset: the photo was wrong / unclear - back to Pending so the vendor captures again (old photos kept for audit)
    const reset = S.insp.status === "in_progress" ? el("button", { class: "ghost", title: "Vendor captures this check again", onclick: async (ev) => {
      ev.stopPropagation();
      if (!confirm(`Reset check ${c.check_no}? Its result is cleared and the vendor captures it again. The old photo stays in the audit trail.`)) return;
      try {
        await api(`/inspections/${S.insp.id}/checks/${c.check_no}/reset`, { method: "POST", json: { reason: comment.value } });
        log(`QC reset check ${c.check_no} - vendor to capture again`);
        delete S.drafts[c.check_no];
        if (S.mode === "live") sendMsg({ type: "goto", check_no: c.check_no });   // agent asks the vendor right away
        await refresh();
      } catch (e) { toast(e.message); }
    } }, "Reset") : null;
    d.append(el("div", { class: "review-row" }, comment, btn("pass", "pass", "Pass"), btn("fail", "fail", "Fail"), btn("manual_review", "review", "Review"), reset));
  }
  // QC: opening a check only shows its details. Sending the vendor there is this explicit button (a plain click used
  // to send "goto", so the agent restarted that check and its photo countdown - phone test 2026-12-04).
  if (S.mode === "live" && S.role === "qc" && S.insp.status === "in_progress") {
    d.append(el("div", { class: "review-row" }, el("button", { class: "ghost", title: "The AI agent asks the vendor to show this check now",
      onclick: (ev) => { ev.stopPropagation(); sendMsg({ type: "goto", check_no: c.check_no }); log(`Asked the vendor for check ${c.check_no}`); } },
      "Ask vendor for this check")));
  }
  li.append(d);
  li.addEventListener("click", () => {
    li.classList.toggle("open");
    if (S.insp.status !== "in_progress" || !isVendor()) return;
    if (S.mode === "live") { sendMsg({ type: "goto", check_no: c.check_no }); log(`Asked agent to go to check ${c.check_no}`); }
    else if (S.mode === "local") selectCheck(c.check_no);
  });
  return li;
}
/* hover over a photo / reference thumbnail: a large preview next to the mouse (user request 2026-12-07).
   One listener for every strip, so thumbnails drawn later (5 s refresh) need nothing. Touch screens have no hover:
   a tap still opens the full image. */
(function hoverPreview() {
  const box = $("#hover-preview"), big = box.querySelector("img"), cap = box.querySelector(".hover-cap");
  const place = (ev) => {
    const w = box.offsetWidth, h = box.offsetHeight, gap = 18;
    let x = ev.clientX + gap, y = ev.clientY + gap;
    if (x + w > innerWidth - 8) x = Math.max(8, ev.clientX - w - gap);   // flip left near the right edge
    if (y + h > innerHeight - 8) y = Math.max(8, innerHeight - h - 8);
    box.style.left = `${x}px`; box.style.top = `${y}px`;
  };
  document.addEventListener("mouseover", (ev) => {
    const img = ev.target.closest?.(".evidence-strip img");
    if (!img || !img.src || matchMedia("(hover: none)").matches) return;
    big.onload = () => place(ev);   // size is known only once the picture has loaded
    big.src = img.src;
    cap.textContent = img.alt || "";
    box.hidden = false;
    place(ev);
  });
  document.addEventListener("mousemove", (ev) => { if (!box.hidden) place(ev); });
  document.addEventListener("mouseout", (ev) => { if (ev.target.closest?.(".evidence-strip img")) box.hidden = true; });
  document.addEventListener("scroll", () => { box.hidden = true; }, true);
})();
/* captured frames: fetched with the role header / token, cached as blob URLs so polling doesn't re-download */
const thumbCache = new Map();
function evidenceStrip(ids) {
  const box = el("div", { class: "evidence-strip" });
  for (const id of ids.slice(-4)) {
    const img = el("img", { alt: `Evidence ${id}`, title: "Click to open full size" });
    img.addEventListener("click", (ev) => { ev.stopPropagation(); if (img.src) window.open(img.src, "_blank"); });
    box.append(img);
    let p = thumbCache.get(id);
    if (!p) {
      p = api(`/inspections/${S.insp.id}/evidence/${id}`).then((r) => r.blob()).then((b) => URL.createObjectURL(b));
      p.catch(() => thumbCache.delete(id));
      thumbCache.set(id, p);
    }
    p.then((url) => { img.src = url; }).catch(() => img.replaceWith(el("span", {}, "(image unavailable)")));
  }
  return box;
}
const KIND_LABEL = { pps: "PP sample", sealer: "Sealer", main_label: "Main label", size_label: "Size label",
  packing: "Inner pack", barcode_tag: "Barcode tag (SRM)", taffeta: "TF label (SRM)" };
const TAG_ROWS = [["size", "Size"], ["inch_size", "Inch size"], ["color", "Color"], ["ean", "EAN"], ["article", "Article"],
  ["design_no", "Design no"], ["style", "Style"], ["season", "Season"], ["mrp", "MRP"], ["product", "Product (MC)"],
  ["mc_name", "MC name"], ["mc_code", "MC code"]];
function refBox(no) {
  // QC only: the approved images and the PO's tag values for this check, to match the vendor's photo against
  if (isVendor() || !S.refs) return null;
  const refs = S.refs.checks[String(no)] || [];
  const tag = S.refs.tag_checks.includes(no) ? S.refs.tag : null;
  if (!refs.length && !tag) return null;
  const box = el("div", { class: "ref-box" }, el("b", {}, "Match against: "));
  if (tag) {
    box.append(el("table", { class: "tag-table" }, TAG_ROWS.filter(([k]) => tag[k]).map(([k, label]) =>
      el("tr", {}, el("td", {}, label), el("td", {}, el("b", {}, k === "mrp" ? `₹ ${tag[k]}` : tag[k]))))));
  }
  if (refs.length) {
    const strip = el("div", { class: "evidence-strip" });
    for (const r of refs) {
      const img = el("img", { alt: KIND_LABEL[r.kind] || r.kind, title: `${KIND_LABEL[r.kind] || r.kind} – click to open full size` });
      img.addEventListener("click", (ev) => { ev.stopPropagation(); if (img.src) window.open(img.src, "_blank"); });
      strip.append(el("span", { class: "ref-item" }, img,
        el("span", { class: "ref-cap" }, `${KIND_LABEL[r.kind] || r.kind}${r.size ? ` · ${r.size}` : ""}`)));
      const key = `ref${r.id}`;
      let p = thumbCache.get(key);
      if (!p) {
        p = api(`/pos/${S.insp.po_id}/references/${r.id}/file`).then((x) => x.blob()).then((b) => URL.createObjectURL(b));
        p.catch(() => thumbCache.delete(key));
        thumbCache.set(key, p);
      }
      p.then((url) => { img.src = url; }).catch(() => img.replaceWith(el("span", {}, "(image unavailable)")));
    }
    box.append(strip);
    // Features the AI read from the sample photo - the check compares the vendor's capture with each one
    for (const r of refs.filter((x) => x.features_status !== "")) {
      const feats = Object.entries(r.features || {});
      if (feats.length) {
        box.append(el("div", { class: "small muted" }, `${KIND_LABEL[r.kind] || r.kind} features (read by AI from the photo):`),
          el("table", { class: "tag-table" }, feats.map(([k, v]) =>
            el("tr", {}, el("td", {}, k.replaceAll("_", " ").toLowerCase().replace(/^\w/, (s) => s.toUpperCase())), el("td", {}, el("b", {}, v))))));
      } else if (r.features_status === "pending") {
        box.append(el("div", { class: "small muted" }, "Reading the sample's features…"));
      } else if (r.features_status !== "done" && isReviewer()) {
        box.append(el("button", { class: "ghost small", onclick: async (ev) => {
          ev.stopPropagation();
          try { await api(`/pos/${S.insp.po_id}/references/${r.id}/features`, { method: "POST" }); toast("Reading the sample's features…"); setTimeout(loadRefs, 20000); }
          catch (e) { toast(e.message); }
        } }, r.features_status === "no_ai" ? "AI off – read features later" : "Read sample features"));
      }
    }
  }
  return box;
}
function srmSummary(r) {
  const kinds = {};
  for (const x of r.references) kinds[x.kind] = (kinds[x.kind] || 0) + 1;
  return `PO ${r.po.po_number} ${r.created ? "created" : "updated"} – sizes ${r.po.sizes.join(", ")}. `
    + (Object.keys(kinds).length ? "Stored: " + Object.entries(kinds).map(([k, n]) => `${KIND_LABEL[k] || k} ×${n}`).join(", ") + ". " : "")
    + (r.skipped_pages.length ? `Skipped (size not on PO): ${r.skipped_pages.join(", ")}. ` : "")
    + ((r.notes || []).length ? `Not fetched: ${r.notes.join(" ")}` : "");
}
$("#srm-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const fd = new FormData(ev.target);
  for (const [k, v] of [...fd.entries()]) if (v instanceof File && !v.size) fd.delete(k);   // send only chosen files
  const out = $("#srm-result"); out.textContent = "Loading…";
  try {
    out.textContent = srmSummary(await api("/pos/srm-files", { method: "POST", body: fd }));
    ev.target.reset();
  } catch (e) { out.textContent = ""; toast(e.message, 6000); }
});
// Option B: only the PO number - the SRM label API sends the PO TXT, barcode and TF PDFs (admin)
$("#srm-fetch").addEventListener("click", async () => {
  const f = $("#srm-form"), po = f.po_number.value.trim(), btn = $("#srm-fetch");
  if (!/^\d{10}$/.test(po)) { toast("Type the 10-digit PO number first", 4000); f.po_number.focus(); return; }
  const out = $("#srm-result"); out.textContent = `Fetching PO ${po} from SRM… (up to a minute)`; btn.disabled = true;
  try {
    out.textContent = srmSummary(await api("/pos/srm-fetch", { method: "POST",
      json: { po_number: po, vendor_code: f.vendor_code.value.trim() } }));
    f.reset();
  } catch (e) { out.textContent = ""; toast(e.message, 8000); }
  finally { btn.disabled = false; }
});
const firstPending = () => (S.insp.checks.find((c) => c.status === "pending") || {}).check_no ?? null;
const checkByNo = (no) => S.insp.checks.find((c) => c.check_no === no);

/* Guide box on the vendor's camera (user request 2026-12-07): its shape follows what the check needs - the whole
   garment, a tall price tag, a sewn-in label, a small trim, a document - and it is drawn over the real camera
   picture, not the whole black box (a phone held upright sends a tall picture with black bars beside it).
   shape: [kind, aspect w/h or null, share of the picture], caption shown in the box. */
const GUIDE = {
  1: ["fill", null, 0.9, "Whole garment, flat"], 2: ["fit", 0.62, 0.8, "Price tag"], 3: ["fit", 0.62, 0.8, "Price tag – PRODUCT line"],
  4: ["fit", 1.7, 0.75, "Main label"], 5: ["fit", 1.5, 0.6, "Size label"], 6: ["fit", 1.6, 0.75, "Taffeta label"],
  7: ["fit", 1, 0.55, "Trim / button"], 8: ["fill", null, 0.85, "Garment on the scale + display"], 9: ["fill", null, 0.9, "Tape on the garment"],
  10: ["fit", 1, 0.6, "GSM cut-out on the scale"], 11: ["fill", null, 0.85, "Print"], 12: ["fit", 1, 0.65, "Fabric close up"],
  13: ["fit", 1, 0.7, "Embroidery / applique"], 14: ["fit", 0.72, 0.9, "Packing list"], 15: ["fill", null, 0.85, "Inner pack"],
  16: ["fill", null, 0.9, "Whole garment, flat"], 17: ["fill", null, 0.85, "Carton marking"], 18: ["fit", 1, 0.6, "Pocketing + tag"],
  19: ["fit", 0.4, 0.8, "Zip"], 20: ["fill", null, 0.85, "Poly bag print"],
};
function placeGuide() {
  const box = $("#guide-box"), v = $("#cam"), wrap = box.parentElement;
  const g = S.guideNo != null ? GUIDE[S.guideNo] : null;
  if (!g || !v || !v.videoWidth || !v.videoHeight || $("#video-placeholder").hidden === false) { box.hidden = true; return; }
  // where the camera picture really is inside the box (object-fit: contain)
  const W = wrap.clientWidth, H = wrap.clientHeight, k = Math.min(W / v.videoWidth, H / v.videoHeight);
  const pw = v.videoWidth * k, ph = v.videoHeight * k, px = (W - pw) / 2, py = (H - ph) / 2;
  const [kind, aspect, share, caption] = g;
  let w, h;
  if (kind === "fill") { w = pw * share; h = ph * share; }
  else {   // a shape of its own: as big as `share` of the picture allows
    w = Math.min(pw * share, ph * share * aspect); h = w / aspect;
  }
  Object.assign(box.style, { left: `${px + (pw - w) / 2}px`, top: `${py + (ph - h) / 2}px`, width: `${w}px`, height: `${h}px` });
  box.dataset.cap = caption;
  box.classList.toggle("cap-inside", kind === "fill" || py + (ph + h) / 2 + 26 > H);
  box.hidden = false;
}
addEventListener("resize", () => placeGuide());
$("#cam").addEventListener("loadedmetadata", () => placeGuide());
$("#cam").addEventListener("resize", () => placeGuide());   // the phone was turned, or the stream changed size
function setBanner(no, title, text) {
  $("#banner").hidden = no === null;
  const step = typeof no === "number" && S.insp;
  $("#banner-no").textContent = isVendor() && step ? `Check ${no} of ${S.insp.checks.length}` : (no ?? "");
  S.guideNo = isVendor() && step && S.mode && S.mode !== "closed" ? no : null;
  placeGuide();
  $("#banner-title").textContent = title || "";
  // Close-up checks: a phone cannot focus nearer than ~10-15 cm - closer makes it blurrier, not bigger
  const tip = isVendor() && /close up/i.test(text || "") ? "  Hold it about 15 cm away – use Zoom or tap the video to focus." : "";
  $("#banner-text").textContent = (text || "") + tip;
}
function resultTone(status, suggestion) {
  // the AI's own Pass / Fail colours the message even while QC still has to confirm it (green / red, not yellow)
  return status === "manual_review" && ["pass", "fail"].includes(suggestion) ? suggestion : status;
}
function resultText(status, suggestion) {
  if (status === "manual_review" && ["pass", "fail"].includes(suggestion)) return `AI: ${STATUS_LABEL[suggestion]} – QC to confirm`;
  return STATUS_LABEL[status] || status;
}
function lastResult(no, title, status, reason) {
  // vendor: one quiet line under the buttons saying what happened to the last photo
  const box = $("#last-result");
  if (!isVendor()) { box.hidden = true; return; }
  const vs = vendorStatus({ status, reason });
  const said = { done: "photo accepted", qc: "photo sent to QC", retake: "show it again", notok: "not OK", todo: "" }[vs.key];
  box.className = `last-result ${vs.key}`;
  box.replaceChildren(el("span", { class: "vmark", "aria-hidden": "true" }, vs.mark), ` Check ${no}, ${title}: ${said}`);
  box.hidden = false;
}
function renderReadings(no, fields) {
  const form = $("#readings-form");
  const box = $("#readings-fields"); box.replaceChildren();
  form.hidden = !fields || !fields.length || !isVendor();
  form.dataset.no = no ?? "";
  if (form.hidden) return;
  $("#readings-title").textContent = `Check ${no}: enter the reading shown on camera`;
  for (const f of fields) {
    const prev = (S.readings[no] || {})[f] ?? "";
    box.append(el("label", { class: "small" }, FIELD_LABEL[f] || f.replaceAll("_", " "),
      el("input", { name: f, value: prev, required: true, type: f === "supplier_code" ? "text" : "number", step: "any", inputmode: f === "supplier_code" ? "text" : "decimal" })));
  }
  $("#btn-readings").textContent = S.mode === "live" ? "Send reading" : "Save reading";
}
$("#readings-form").addEventListener("submit", (ev) => {
  ev.preventDefault();
  const no = +ev.target.dataset.no;
  const values = Object.fromEntries(new FormData(ev.target));
  S.readings[no] = values;
  const msg = { type: "readings", check_no: no };
  if ("supplier_code" in values) msg.supplier_code = values.supplier_code.trim();
  else msg.measured = Object.fromEntries(Object.entries(values).map(([k, v]) => [k, Number(v)]));
  if (S.mode === "live") { sendMsg(msg); log(`Sent reading for check ${no}`); flash("Reading sent – keep the display on camera", "info"); }
  else { toast("Reading saved – now press Capture now"); }
});

/* ---------------- video ---------------- */
function cameraBlockedReason() {
  if (navigator.mediaDevices?.getUserMedia) return null;
  if (!window.isSecureContext)
    return `Camera is blocked because this page is opened over http://. Phones only allow the camera on https:// – open the https link instead (see README → "Testing from a phone"). Current address: ${location.origin}`;
  return "This browser does not support camera access. Use Safari (iPhone) or Chrome (Android).";
}

async function connectVideo() {
  const blocked = isVendor() ? cameraBlockedReason() : null;
  if (blocked) {
    S.mode = "closed";
    $("#mode-chip").textContent = "Camera blocked";
    $("#vendor-controls").hidden = true;
    $("#video-placeholder").hidden = false;
    $("#video-placeholder").textContent = blocked;
    toast(blocked);
    return;
  }
  let tok = null;
  try { tok = await api(`/inspections/${S.insp.id}/video-token`, { method: "POST" }); }
  catch (e) { if (e.status !== 503) { toast(e.message); } }
  if (tok && window.LivekitClient) return startLive(tok);
  return startLocal();
}

async function startLive(tok) {
  const LK = window.LivekitClient;
  S.mode = "live";
  $("#mode-chip").textContent = "Live call · AI agent";
  // adaptiveStream off: it would size the vendor video to the box on screen; QC needs full detail to inspect
  const room = new LK.Room({ adaptiveStream: false, dynacast: true });
  S.room = room;
  room.on(LK.RoomEvent.DataReceived, (payload, participant, kind, topic) => {
    if (topic !== "qc") return;
    try {
      const m = JSON.parse(new TextDecoder().decode(payload));
      // only the server agent may announce instructions / results; only the vendor asks for help
      const from = participant?.identity || "";
      // The agent joins hidden, so the browser does not know it as a participant: its messages arrive with no
      // sender (phone test 2026-12-03: every instruction / countdown / result was dropped). Only the server issues
      // a hidden token; vendor and QC always have an identity - so "no sender" means the agent.
      const fromAgent = !participant || from.startsWith("qc-agent-");
      if (m.type === "help" ? !from.startsWith("vendor-") : !fromAgent) return;
      onAgentMessage(m, participant);
    } catch {}
  });
  room.on(LK.RoomEvent.TrackSubscribed, (track, pub, participant) => {
    if (track.kind === "video" && participant.identity.startsWith("vendor-") && !isVendor()) {
      pub.setVideoQuality(LK.VideoQuality.HIGH);
      track.attach($("#cam")); $("#video-placeholder").hidden = true; placeGuide();
    } else if (track.kind === "audio") {
      const a = track.attach(); a.hidden = true; document.body.append(a);
    }
  });
  room.on(LK.RoomEvent.LocalTrackPublished, (pub) => {
    if (pub.track && pub.track.kind === "video") {
      pub.track.attach($("#cam")); $("#video-placeholder").hidden = true; placeGuide();
      setupCameraControls();
    }
  });
  room.on(LK.RoomEvent.ParticipantConnected, (p) => log(`${p.name || p.identity} joined the call`));
  room.on(LK.RoomEvent.ParticipantDisconnected, (p) => log(`${p.name || p.identity} left the call`));
  room.on(LK.RoomEvent.Disconnected, () => log("Disconnected from the call"));
  try {
    // Strict networks (office Wi-Fi, factories) may block the direct video path: allow more time for the
    // fallback, and "?relay=1" forces LiveKit's relay over port 443 (TURN/TLS) to test or work around it.
    const relay = new URLSearchParams(location.search).get("relay") === "1";
    await room.connect(tok.url, tok.token, {
      peerConnectionTimeout: 30000,
      ...(relay ? { rtcConfig: { iceTransportPolicy: "relay" } } : {}),
    });
    if (relay) log("Using relay connection (port 443)");
    log(`Joined video call ${tok.room}`);
    if (isVendor()) {
      await room.localParticipant.setCameraEnabled(true, { facingMode: S.facing, resolution: { width: 1920, height: 1080, frameRate: 30 } });
    } else {
      $("#video-placeholder").textContent = "Waiting for vendor camera…";
    }
    await room.localParticipant.setMicrophoneEnabled(true).catch(() => log("Microphone not available"));
  } catch (e) {
    toast(`Video call failed: ${e.message}`);
    log(`Video call failed: ${e.message}`);
    return;
  }
  if (isVendor() || S.role === "qc") {
    try {
      const r = await api(`/inspections/${S.insp.id}/agent`, { method: "POST" });
      log(r.status === "already_running" ? "AI inspector already in the call" : "AI inspector is joining…");
    } catch (e) { toast(`Agent: ${e.message}`); }
  }
}
function sendMsg(obj) {
  if (!S.room) return;
  S.room.localParticipant.publishData(new TextEncoder().encode(JSON.stringify(obj)), { reliable: true, topic: "qc" })
    .catch((e) => toast(`Send failed: ${e.message}`));
}
function onAgentMessage(m, participant) {
  switch (m.type) {
    case "agent_ready": log("AI inspector joined – follow the instructions on screen"); break;
    case "instruction":
      S.current = m.check_no;
      setBanner(m.check_no, m.title, m.instruction + (m.attempt > 1 ? `  (try ${m.attempt})` : ""));
      renderReadings(m.check_no, m.input_fields);
      for (const li of document.querySelectorAll(".check")) li.classList.toggle("current", +li.dataset.no === m.check_no);
      if (isVendor() && S.insp) renderInspection();   // the vendor's row marker says "Now" at once
      log(`Check ${m.check_no}: ${m.title}`);
      break;
    case "countdown":   // the photo countdown is for the vendor holding the garment; QC only gets a log line
      if (isVendor()) {
        refocus();
        // then the AI looks at it (5-20 s): say so, so the screen does not look stuck; the result replaces it
        countdown(m.seconds, "Hold it steady – photo in").then(() => flash("Photo taken – checking it…", "info", 60000));
      } else {
        log(`Check ${m.check_no ?? "-"}: taking the photo in ${m.seconds} s`);
        setTimeout(() => flash(`Check ${m.check_no}: photo taken – AI is checking it…`, "info", 60000), m.seconds * 1000);
      }
      break;
    case "waiting_for_input": flash("Enter the reading below, then keep it on camera", "info", 6000); break;
    case "reshow": flash(`Show again: ${m.reason}`, "warn", 5000); log(`Reshow check ${m.check_no}: ${m.reason}`); break;
    case "result":
      flash(`${m.title}: ${resultText(m.status, m.suggestion)}`, resultTone(m.status, m.suggestion), 5000);
      lastResult(m.check_no, m.title, m.status, m.reason);
      log(`Check ${m.check_no} → ${STATUS_LABEL[m.status] || m.status}. ${m.reason || ""}`);
      refresh().catch(() => {});
      break;
    case "skipped": log(`Check ${m.check_no} skipped (${m.reason})`); refresh().catch(() => {}); break;
    case "no_video": flash(m.message, "fail", 6000); log(m.message); break;
    case "done":
      setBanner("✓", "All checks done", m.pending_checks.length ? `Still pending: ${m.pending_checks.join(", ")} – tap a check to redo it` : "Review results and submit the inspection");
      renderReadings(null, []);
      log("AI inspector finished"); refresh().catch(() => {});
      break;
    case "error": toast(m.message); log(`Agent error: ${m.message}`); break;
    case "help": if (!isVendor()) { toast(`Vendor asks for help on check ${m.check_no ?? "-"}`, 8000); log(`Vendor asked for help (check ${m.check_no ?? "-"})`); } break;
  }
}

/* ---------- camera focus + zoom ----------
   Android Chrome: continuous autofocus, a refocus during the photo countdown, tap the video to focus there, zoom.
   iPhone Safari autofocuses by itself and lets pages change only the zoom (newer iOS). Every control is shown
   only when the phone supports it. Close labels / barcodes: a phone camera cannot focus nearer than ~10-15 cm,
   so hold the item about 15 cm away and zoom in (the zoomed video is also what the AI agent receives). */
function camTrack() {
  if (S.mode === "live" && S.room) {
    return S.room.localParticipant.getTrackPublication(window.LivekitClient.Track.Source.Camera)?.track?.mediaStreamTrack || null;
  }
  return S.stream?.getVideoTracks()[0] || null;
}
async function applyCam(adv) {
  const t = camTrack();
  if (!t) return false;
  try { await t.applyConstraints({ advanced: [adv] }); return true; } catch { return false; }
}
async function setupCameraControls() {
  const t = camTrack();
  let c = {};
  try { c = t?.getCapabilities?.() || {}; } catch { c = {}; }
  S.camCaps = c;
  const modes = c.focusMode || [];
  if (modes.includes("continuous")) await applyCam({ focusMode: "continuous" });   // keep following the item
  const row = $("#zoom-row"), z = $("#zoom");
  if (isVendor() && c.zoom && c.zoom.max > c.zoom.min) {
    z.min = c.zoom.min; z.max = Math.min(c.zoom.max, c.zoom.min * 8); z.step = c.zoom.step || 0.1;
    z.value = t.getSettings?.().zoom ?? c.zoom.min;
    $("#zoom-val").textContent = `${(+z.value).toFixed(1)}×`;
    row.hidden = false;
  } else row.hidden = true;
}
async function refocus() {
  // Just before a photo: focus once more on what is in front of the camera now, then keep following it.
  const modes = S.camCaps?.focusMode || [];
  if (!modes.includes("single-shot")) return;
  await applyCam({ focusMode: "single-shot" });
  if (modes.includes("continuous")) setTimeout(() => applyCam({ focusMode: "continuous" }), 1500);
}
$("#zoom").addEventListener("input", (e) => {
  $("#zoom-val").textContent = `${(+e.target.value).toFixed(1)}×`;
  applyCam({ zoom: +e.target.value });
});
$("#cam").addEventListener("click", async (e) => {
  // Tap on the video: focus on that spot (barcode, label) where the phone supports it.
  if (!isVendor() || !camTrack()) return;
  const v = e.currentTarget, r = v.getBoundingClientRect();
  if (!v.videoWidth) return;
  const scale = Math.min(r.width / v.videoWidth, r.height / v.videoHeight);   // object-fit: contain
  const w = v.videoWidth * scale, h = v.videoHeight * scale;
  const x = (e.clientX - r.left - (r.width - w) / 2) / w, y = (e.clientY - r.top - (r.height - h) / 2) / h;
  if (x < 0 || x > 1 || y < 0 || y > 1) return;
  const ring = $("#focus-ring");
  ring.style.left = `${e.clientX - r.left}px`; ring.style.top = `${e.clientY - r.top}px`; ring.hidden = false;
  clearTimeout(ring._t); ring._t = setTimeout(() => (ring.hidden = true), 900);
  const modes = S.camCaps?.focusMode || [];
  const ok = navigator.mediaDevices.getSupportedConstraints?.().pointsOfInterest
    && await applyCam({ pointsOfInterest: [{ x, y }], ...(modes.includes("single-shot") ? { focusMode: "single-shot" } : {}) });
  if (!ok) { await refocus(); if (!S.focusTipShown) { S.focusTipShown = true; toast("This phone focuses by itself – hold the item ~15 cm away and use Zoom"); } }
  else if (modes.includes("continuous")) setTimeout(() => applyCam({ focusMode: "continuous" }), 1500);
});

async function startLocal() {
  S.mode = "local";
  $("#mode-chip").textContent = "Local test mode (no video call)";
  if (!isVendor()) {
    $("#vendor-controls").hidden = true;   // nothing to control without a live call
    $("#video-placeholder").textContent = "No live video in local test mode – tap a check on the right to see the photo the vendor captured. Live video needs LiveKit (see README).";
    return;
  }
  log("Video call not configured – using this device's camera (local test mode)");
  await openLocalCamera();
  selectCheck(firstPending());
}
async function openLocalCamera() {
  if (S.stream) S.stream.getTracks().forEach((t) => t.stop());
  if (!navigator.mediaDevices?.getUserMedia) { toast("Camera needs HTTPS or localhost"); return; }
  try {
    const video = (facingMode) => ({ video: { facingMode, width: { ideal: 1920 }, height: { ideal: 1080 } }, audio: false });
    // "exact" makes phones really switch; fall back to "ideal" on devices with only one camera
    S.stream = await navigator.mediaDevices.getUserMedia(video({ exact: S.facing }))
      .catch(() => navigator.mediaDevices.getUserMedia(video({ ideal: S.facing })));
    $("#cam").srcObject = S.stream; $("#video-placeholder").hidden = true; placeGuide();
    await setupCameraControls();
  } catch (e) { toast(`Camera: ${e.message}`); $("#video-placeholder").textContent = "Camera blocked – allow camera access"; }
}
function selectCheck(no) {
  S.current = no;
  for (const li of document.querySelectorAll(".check")) li.classList.toggle("current", +li.dataset.no === no);
  if (no !== null && isVendor() && S.insp) renderInspection();   // "Now" at once (not for null: renderInspection would select again, forever)
  if (no === null) { setBanner("✓", "All checks captured", "Review results and submit the inspection"); renderReadings(null, []); return; }
  const c = checkByNo(no);
  setBanner(no, c.title, c.instruction);
  renderReadings(no, c.input_fields);
}
async function captureLocal() {
  const no = S.current;
  if (no === null) return toast("All checks are done");
  const c = checkByNo(no);
  if (c.input_fields.length && !S.readings[no]) return toast("Enter the reading first");
  const v = $("#cam");
  if (!v.videoWidth) return toast("Camera not ready");
  $("#btn-capture").disabled = true;
  refocus();
  await countdown(S.captureDelay ?? 3, "Hold it steady – photo in");   // same pause as the live agent
  const canvas = document.createElement("canvas");
  canvas.width = v.videoWidth; canvas.height = v.videoHeight;
  canvas.getContext("2d").drawImage(v, 0, 0);
  const blob = await new Promise((r) => canvas.toBlob(r, "image/jpeg", 0.92));
  const fd = new FormData();
  fd.append("frame", blob, `check-${no}.jpg`);
  const rd = S.readings[no] || {};
  if ("supplier_code" in rd) fd.append("supplier_code", rd.supplier_code);
  else if (Object.keys(rd).length) fd.append("measured", JSON.stringify(Object.fromEntries(Object.entries(rd).map(([k, x]) => [k, Number(x)]))));
  $("#btn-capture").disabled = true;
  flash("Checking…", "info", 20000);
  try {
    const res = await api(`/inspections/${S.insp.id}/checks/${no}/evidence`, { method: "POST", body: fd });
    const retry = res.status === "manual_review" && /^(Reshow|Unable to read)/.test(res.reason);
    flash(retry ? `${res.title}: ${res.reason}` : `${res.title}: ${resultText(res.status, res.ai_suggestion)}`,
      retry ? "warn" : resultTone(res.status, res.ai_suggestion), 5000);
    log(`Check ${no} → ${STATUS_LABEL[res.status]}. ${res.reason}`);
    lastResult(no, res.title, res.status, res.reason);
    await refresh();
    if (!retry) selectCheck(firstPending());
  } catch (e) { toast(e.message); flash(e.message, "fail"); }
  finally { $("#btn-capture").disabled = false; }
}

/* ---------------- buttons ---------------- */
$("#btn-capture").onclick = () => {
  if (S.mode === "live") { sendMsg({ type: "capture" }); flash("Capture asked…", "info", 2000); }
  else captureLocal();
};
$("#btn-skip").onclick = () => {
  if (S.mode === "live") { sendMsg({ type: "skip" }); log("Skipped current check"); return; }
  const pend = S.insp.checks.filter((c) => c.status === "pending").map((c) => c.check_no);
  const next = pend.find((n) => n > (S.current ?? 0)) ?? pend[0] ?? null;
  selectCheck(next === S.current ? null : next);
};
$("#btn-help").onclick = () => { sendMsg({ type: "help", check_no: S.current }); toast(S.mode === "live" ? "QC team notified" : "Help needs a live video call"); };
$("#btn-camera").onclick = async () => {
  S.facing = S.facing === "environment" ? "user" : "environment";
  const opts = { facingMode: S.facing, resolution: { width: 1920, height: 1080, frameRate: 30 } };
  try {
    if (S.mode === "live" && S.room) {
      // Turning the camera off and on only un-mutes the same track (the new facing mode is ignored),
      // so restart the published track with the other camera instead.
      const pub = S.room.localParticipant.getTrackPublication(window.LivekitClient.Track.Source.Camera);
      if (pub?.track) await pub.track.restartTrack(opts);
      else await S.room.localParticipant.setCameraEnabled(true, opts);
      await setupCameraControls();   // the other camera has its own focus / zoom range
    } else if (S.mode === "local") await openLocalCamera();
    toast(S.facing === "user" ? "Front camera" : "Back camera");
  } catch (e) { toast(`Could not switch camera: ${e.message}`); }
};
$("#btn-submit").onclick = async () => {
  try {
    await api(`/inspections/${S.insp.id}/submit`, { method: "POST" });
    sendMsg({ type: "stop" });
    toast("Inspection submitted to QC");
    await goHome();
  } catch (e) { toast(e.message); }
};
$("#btn-report").onclick = async () => {
  try {
    const r = await api(`/inspections/${S.insp.id}/report.xlsx`);
    const url = URL.createObjectURL(await r.blob());
    const a = el("a", { href: url, download: `QC_${S.insp.po_number}_${S.insp.id}.xlsx` });
    document.body.append(a); a.click(); a.remove(); setTimeout(() => URL.revokeObjectURL(url), 5000);
  } catch (e) { toast(e.message); }
};
for (const b of document.querySelectorAll("#decision button")) {
  b.onclick = async () => {
    try {
      await api(`/inspections/${S.insp.id}/decision`, { method: "POST", json: {
        decision: b.dataset.decision, note: $("#decision-note").value, record_exception: $("#decision-exception").checked } });
      toast("Decision saved"); await refresh();
    } catch (e) { toast(e.message, 6000); }
  };
}
$("#ref-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const fd = new FormData(ev.target);
  fd.append("color_name", S.insp.color_name);
  try {
    await api(`/pos/${S.insp.po_id}/references`, { method: "POST", body: fd });
    toast("Reference uploaded"); ev.target.reset();
    await loadRefs();
  } catch (e) { toast(e.message); }
});

/* ---------------- start ---------------- */
(async () => {
  try {
    const cfg = await (await fetch("/api/auth/config")).json();
    S.authEnabled = cfg.auth_enabled;
  } catch {}
  if (!S.authEnabled) {   // no login: pick a role from the dropdown
    let saved = null;
    try { saved = localStorage.getItem("qc_role"); } catch {}
    S.role = ["vendor", "qc", "approver", "admin"].includes(saved) ? saved : "vendor";
    $("#role-picker").value = S.role;
    try { await afterLogin(); } catch (e) { toast(e.message, 8000); }
    return;
  }
  S.token = sessionStorage.getItem("qc_token");
  if (S.token) { try { await afterLogin(); return; } catch { S.token = null; } }
  show("view-login");
})();

/* the pinned video sits right under the sticky top bar, whose height changes when it wraps on a phone */
(() => {
  const bar = document.querySelector(".topbar");
  if (!bar) return;
  const set = () => document.documentElement.style.setProperty("--topbar-h", `${bar.offsetHeight}px`);
  set();
  if (window.ResizeObserver) new ResizeObserver(set).observe(bar); else window.addEventListener("resize", set);
})();
