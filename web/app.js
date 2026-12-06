/* Fabriq AI web app - vanilla JS, no build step. */
"use strict";

const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmt = (n, d = 1) => (n === null || n === undefined || Number.isNaN(+n)) ? "-" : (+n).toLocaleString("en-IN", { maximumFractionDigits: d, minimumFractionDigits: 0 });
const inr = (n) => "₹" + fmt(n, 0);
const hm = (m) => (m >= 60 ? Math.floor(m / 60) + "h " : "") + (m % 60 ? (m % 60) + "m" : "");
const delta = (v, unit, d) => v >= 0 ? `<b>${fmt(v, d)} ${unit}</b> saved` : `<b>${fmt(-v, d)} ${unit}</b> more`;
const store = {
  get(k, d) { try { const v = localStorage.getItem("oc." + k); return v === null ? d : JSON.parse(v); } catch { return d; } },
  set(k, v) { try { localStorage.setItem("oc." + k, JSON.stringify(v)); } catch { /* private mode */ } },
};

const S = {
  cfg: null, garments: [], selected: new Set(store.get("selected", [])), filter: "all", plan: null,
  device: null, chat: store.get("chat", []), pin: sessionStorage.getItem("oc.pin") || "", scanImage: null, editing: null,
  soil: {},
};

function toast(msg, err = false) {
  const t = $("#toast"); t.textContent = msg; t.className = "show" + (err ? " err" : "");
  clearTimeout(toast.t); toast.t = setTimeout(() => (t.className = ""), err ? 5000 : 2800);
}

async function api(path, opts = {}) {
  const o = { ...opts };
  if (o.json !== undefined) { o.body = JSON.stringify(o.json); o.headers = { "Content-Type": "application/json", ...(o.headers || {}) }; o.method = o.method || "POST"; delete o.json; }
  const r = await fetch(path, o);
  let data = null; try { data = await r.json(); } catch { /* empty */ }
  if (!r.ok) throw new Error((data && data.detail) || `Request failed (${r.status})`);
  return data;
}

/* ------------------------------------------------------------------ tabs */
function showTab(name) {
  $$(".tabs button").forEach((b) => b.classList.toggle("on", b.dataset.tab === name));
  $$(".tab").forEach((s) => s.classList.toggle("on", s.id === "tab-" + name));
  store.set("tab", name);
  if (name === "impact") loadImpact();
  if (name === "advisor") renderChatContext();
  window.scrollTo({ top: 0, behavior: "smooth" });
}
$$(".tabs button").forEach((b) => b.addEventListener("click", () => showTab(b.dataset.tab)));

/* ------------------------------------------------------------- wardrobe */
const FAMILY_ICON = { wool: "\u{1F9F6}", silk: "\u{1F458}", viscose: "\u{1F45A}", synthetic: "\u{1F3BD}", denim: "\u{1F456}", linen: "\u{1F454}", cotton: "\u{1F455}", unknown: "❔" };

async function loadGarments() {
  S.garments = (await api("/api/garments")).garments;
  const ids = new Set(S.garments.map((g) => g.id));
  S.selected = new Set([...S.selected].filter((i) => ids.has(i)));
  renderWardrobe();
}

function renderWardrobe() {
  const q = $("#search").value.trim().toLowerCase();
  const fams = ["all", ...new Set(S.garments.map((g) => g.limits.care_class))];
  $("#filters").innerHTML = fams.map((f) => `<button data-f="${f}" class="${S.filter === f ? "on" : ""}">${{ all: "All", regular: "Everyday", wool: "Wool", delicate: "Delicates" }[f] || f}</button>`).join("");
  $$("#filters button").forEach((b) => b.onclick = () => { S.filter = b.dataset.f; renderWardrobe(); });
  const list = S.garments.filter((g) => (S.filter === "all" || g.limits.care_class === S.filter) &&
    (!q || `${g.name} ${g.fabric} ${g.colour} ${g.stain}`.toLowerCase().includes(q)));
  $("#grid").innerHTML = list.length ? list.map((g) => {
    const L = g.limits, stain = L.stain_family;
    return `<div class="g ${S.selected.has(g.id) ? "sel" : ""}" data-id="${esc(g.id)}" role="button" tabindex="0" aria-pressed="${S.selected.has(g.id)}">
      <span class="tick">✓</span><button class="edit" data-edit="${esc(g.id)}">Edit</button>
      <div class="ph">${g.image ? `<img src="${esc(g.image)}" alt="" loading="lazy">` : FAMILY_ICON[L.fabric_family] || "\u{1F455}"}</div>
      <div class="body"><div class="name">${esc(g.name)}</div>
        <div class="lim">${esc(g.fabric || "fabric?")} · max ${L.max_temp_c}°C · ${L.max_rpm} rpm</div>
        <span class="chip">${esc(L.colour_group)}</span>${stain ? `<span class="chip bad">${esc(g.stain)}</span>` : ""}${L.needs_check ? `<span class="chip warn">check</span>` : ""}
      </div></div>`;
  }).join("") : `<div class="empty">No garments here yet. Take a photo or type one in.</div>`;
  $$("#grid .g").forEach((el) => {
    const toggle = () => { const id = el.dataset.id; S.selected.has(id) ? S.selected.delete(id) : S.selected.add(id); store.set("selected", [...S.selected]); renderWardrobe(); };
    el.addEventListener("click", (e) => { if (!e.target.closest(".edit")) toggle(); });
    el.addEventListener("keydown", (e) => { if (e.key === " " || e.key === "Enter") { e.preventDefault(); toggle(); } });
  });
  $$("#grid .edit").forEach((b) => b.onclick = () => openGarment(S.garments.find((g) => g.id === b.dataset.edit)));
  $("#selbar").hidden = S.selected.size === 0;
  $("#selCount").textContent = `${S.selected.size} selected`;
}
$("#search").addEventListener("input", renderWardrobe);
$("#clearSel").onclick = () => { S.selected.clear(); store.set("selected", []); renderWardrobe(); };
$("#planBtn").onclick = () => { showTab("plan"); makePlan(); };

/* --------------------------------------------------------------- scanning */
async function shrink(file, max = 1024, quality = 0.82) {
  const bmp = await createImageBitmap(file);
  const scale = Math.min(1, max / Math.max(bmp.width, bmp.height));
  const c = document.createElement("canvas"); c.width = Math.round(bmp.width * scale); c.height = Math.round(bmp.height * scale);
  c.getContext("2d").drawImage(bmp, 0, 0, c.width, c.height);
  const blob = await new Promise((r) => c.toBlob(r, "image/jpeg", quality));
  const t = document.createElement("canvas"); const ts = Math.min(1, 240 / Math.max(c.width, c.height));
  t.width = Math.round(c.width * ts); t.height = Math.round(c.height * ts); t.getContext("2d").drawImage(c, 0, 0, t.width, t.height);
  return { blob, thumb: t.toDataURL("image/jpeg", 0.7) };
}

async function scanFile(file) {
  if (!file) return;
  let shrunk;
  try { shrunk = await shrink(file); } catch { return toast("Could not read that image", true); }
  const fd = new FormData(); fd.append("file", shrunk.blob, "photo.jpg");
  runScan(fd, shrunk.thumb);
}
async function scanSample(name) {
  const fd = new FormData(); fd.append("sample", name);
  runScan(fd, `/static/samples/${name}`);
}
async function runScan(fd, img) {
  $("#scanOut").innerHTML = `<div class="card scan-card"><img src="${esc(img)}" alt=""><div class="spinner"></div><div><b>Reading your photo…</b><br><small>The AI describes fabric, colour, stain and care label. Fabriq AI's rules decide the wash.</small></div></div>`;
  try {
    const r = await api("/api/scan", { method: "POST", body: fd });
    $("#scanOut").innerHTML = "";
    if (r.status === "not_clothing") return toast(r.message, true);
    if (r.status === "ai_unavailable") { toast("AI not reachable - please type the details", true); return openGarment(null, { image: img }, r); }
    openGarment(null, { ...r.garment, image: img, source: r.source === "gemini" ? "photo + AI" : "sample (saved AI answer)" }, r);
  } catch (e) { $("#scanOut").innerHTML = ""; toast("Scan failed: " + e.message, true); }
}
$("#camInput").onchange = (e) => { scanFile(e.target.files[0]); e.target.value = ""; };

/* live camera (laptop webcam or phone camera); falls back to the phone's camera picker */
const cam = { stream: null, devices: [], index: 0 };
async function openCamera() {
  if (!navigator.mediaDevices?.getUserMedia || !window.isSecureContext) return $("#camInput").click();
  try {
    const dev = cam.devices[cam.index];
    cam.stream = await navigator.mediaDevices.getUserMedia({ video: dev ? { deviceId: { exact: dev.deviceId } } : { facingMode: "environment", width: { ideal: 1280 } }, audio: false });
    $("#camVideo").srcObject = cam.stream;
    cam.devices = (await navigator.mediaDevices.enumerateDevices()).filter((d) => d.kind === "videoinput");
    $("#camSwitch").hidden = cam.devices.length < 2;
    if (!$("#camDlg").open) $("#camDlg").showModal();
  } catch (e) {
    toast(e.name === "NotAllowedError" ? "Camera permission denied - allow it in the browser, or use Upload" : "No camera found - opening the file picker", true);
    $("#camInput").click();
  }
}
function closeCamera() {
  cam.stream?.getTracks().forEach((t) => t.stop()); cam.stream = null;
  if ($("#camDlg").open) $("#camDlg").close();
}
$("#camBtn").onclick = openCamera;
$("#camCancel").onclick = closeCamera;
$("#camDlg").addEventListener("cancel", closeCamera);
$("#camSwitch").onclick = () => { cam.stream?.getTracks().forEach((t) => t.stop()); cam.index = (cam.index + 1) % cam.devices.length; openCamera(); };
$("#camShot").onclick = () => {
  const v = $("#camVideo");
  if (!v.videoWidth) return toast("Camera not ready yet", true);
  const c = document.createElement("canvas"); c.width = v.videoWidth; c.height = v.videoHeight;
  c.getContext("2d").drawImage(v, 0, 0);
  closeCamera();
  c.toBlob((blob) => scanFile(new File([blob], "camera.jpg", { type: "image/jpeg" })), "image/jpeg", 0.9);
};
$("#fileInput").onchange = (e) => { scanFile(e.target.files[0]); e.target.value = ""; };
$("#typeBtn").onclick = () => openGarment(null, {});

/* ---------------------------------------------------------- garment form */
function openGarment(g, prefill = {}, scan = null) {
  const f = $("#garmentForm"); f.reset(); S.editing = g ? g.id : null;
  const d = { ...(g || {}), ...prefill };
  S.scanImage = d.image || null;
  $("#gTitle").textContent = g ? "Edit garment" : (scan ? "Check what the AI read" : "Add garment");
  f.category.innerHTML = S.cfg.categories.map((c) => `<option>${c}</option>`).join("");
  for (const k of ["name", "category", "fabric", "colour", "stain", "label_max_temp_c", "label_tumble_dry", "label_iron", "value_inr"]) {
    if (d[k] !== undefined && d[k] !== null && f[k]) f[k].value = d[k];
  }
  if (!d.stain && f.stain) f.stain.value = "none";
  f.label_hand_wash.checked = !!d.label_hand_wash;
  $$(".form-grid label").forEach((l) => l.classList.remove("flag"));
  let ai = "";
  if (scan && scan.garment) {
    const u = scan.understood || {};
    const src = scan.source === "gemini" ? `Read by Gemini (${esc(scan.model)}, ${scan.seconds}s)` : `Saved AI answer for this sample (${esc(scan.model)}, ${esc(scan.recorded)}) - live AI was unavailable`;
    ai = `<b>${src}</b><br>${esc(scan.garment.observation || "")}<br>
      Fabriq AI understood: <span class="chip">${esc(u.fabric_family)}</span><span class="chip">${esc(u.colour_group)}</span>${u.stain_family ? `<span class="chip bad">${esc(u.stain_family)} stain</span>` : ""}
      <br><small>AI's own confidence: ${Math.round((scan.garment.confidence || 0) * 100)}% (self-reported, not a measured accuracy).</small>
      ${u.needs_review ? `<br><b style="color:var(--warn)">Please check: ${esc((u.review_fields || []).join(", ") || "details")}</b>` : ""}`;
    for (const fld of u.review_fields || []) {
      const key = ["fabric", "colour", "stain"].find((k) => fld.toLowerCase().includes(k));
      if (key) f[key].closest("label").classList.add("flag");
    }
  } else if (scan && scan.status === "ai_unavailable") {
    ai = `<b style="color:var(--warn)">AI unavailable</b> - nothing was guessed. Type the fabric, colour and stain.`;
  }
  $("#gAi").innerHTML = ai;
  $("#gDelete").hidden = !g;
  $("#gCancel").textContent = g ? "Cancel" : "Discard";
  $("#gSave").textContent = g ? "Save changes" : "\u{1F4CC} Save to my wardrobe";
  $("#gKeep").textContent = g ? "Changes are saved permanently. Delete removes it from your wardrobe for good."
    : (S.cfg.storage === "cloud database" ? "Saved permanently in the cloud with its photo - it stays after restarts and on every device. "
                                          : "Saved in your wardrobe with its photo. ") + "Discard if this was only a one-off check.";
  $("#garmentDlg").showModal();
}
$("#gCancel").onclick = () => { $("#garmentDlg").close(); if (!S.editing) toast("Discarded - nothing was saved"); };
$("#gDelete").onclick = async () => {
  if (!S.editing || !confirm("Delete this garment from your wardrobe permanently?")) return;
  await api(`/api/garments/${encodeURIComponent(S.editing)}`, { method: "DELETE" });
  S.selected.delete(S.editing); $("#garmentDlg").close(); toast("Deleted"); loadGarments();
};
$("#garmentForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = e.target, num = (v) => v === "" ? null : Number(v);
  const body = {
    name: f.name.value.trim(), category: f.category.value, fabric: f.fabric.value.trim(), colour: f.colour.value.trim(),
    stain: f.stain.value.trim() || "none", label_max_temp_c: num(f.label_max_temp_c.value), label_hand_wash: f.label_hand_wash.checked || null,
    label_tumble_dry: f.label_tumble_dry.value || null, label_iron: f.label_iron.value || null, value_inr: num(f.value_inr.value),
    image: S.scanImage, source: S.editing ? undefined : (S.scanImage ? "photo + confirmed" : "typed"), confidence: 1,
  };
  try {
    const r = S.editing ? await api(`/api/garments/${encodeURIComponent(S.editing)}`, { method: "PUT", json: body })
                        : await api("/api/garments", { json: body });
    $("#garmentDlg").close();
    S.selected.add(r.garment.id); store.set("selected", [...S.selected]);
    toast(S.editing ? "Saved" : "\u{1F4CC} Saved to your wardrobe - and selected");
    await loadGarments();
    if (S.plan) makePlan(true);
  } catch (err) { toast(err.message, true); }
});

/* ------------------------------------------------------------------ plan */
function fillModelControls() {
  const m = $("#model");
  m.innerHTML = S.cfg.models.map((x) => `<option value="${x.id}">${esc(x.id)} - ${esc(x.name)}</option>`).join("");
  m.value = store.get("model", S.cfg.default_model);
  $("#water").value = store.get("water", "soft_medium");
  fillBaselines();
  m.onchange = () => { store.set("model", m.value); fillBaselines(); if (S.plan) makePlan(true); };
  $("#water").onchange = () => { store.set("water", $("#water").value); if (S.plan) makePlan(true); };
  $("#baseline").onchange = () => { store.set("baseline", $("#baseline").value); if (S.plan) makePlan(true); };
}
function fillBaselines() {
  const model = S.cfg.models.find((x) => x.id === $("#model").value);
  const opts = model.baselines.filter((b) => model.programmes.find((p) => p.id === b.programme_id).care_classes.includes("regular"));
  $("#baseline").innerHTML = opts.map((b) => `<option value="${b.programme_id}@${b.temp_c}">${esc(b.label)} (${b.kwh} kWh, ${b.litres} L)</option>`).join("");
  const want = store.get("baseline", "cottons@40");
  $("#baseline").value = opts.some((b) => `${b.programme_id}@${b.temp_c}` === want) ? want : "cottons@40";
}
$("#replan").onclick = () => makePlan();

async function makePlan(quiet = false) {
  if (!S.selected.size) { $("#planOut").innerHTML = `<div class="empty">Select garments in the Wardrobe first.</div>`; return; }
  if (!quiet) $("#planOut").innerHTML = `<div class="card scan-card"><div class="spinner"></div><b>Calculating from the Bosch manual data…</b></div>`;
  try {
    S.plan = await api("/api/plan", { json: {
      garment_ids: [...S.selected], model_id: $("#model").value, water: $("#water").value, soil: S.soil,
      baseline: $("#baseline").value, washes_per_week: +$("#wpw").value || 4,
      inr_per_kwh: +$("#tkwh").value || null, inr_per_kl: +$("#tkl").value || null,
    } });
    renderPlan(); renderProjection(); renderChatContext();
  } catch (e) { $("#planOut").innerHTML = `<div class="card">${esc(e.message)}</div>`; }
}

function renderPlan() {
  const P = S.plan, T = P.totals;
  const loads = P.loads.map((L, i) => {
    const sav = L.savings, cons = L.consumption;
    const money = sav ? (sav.kwh * P.tariffs.inr_per_kwh + sav.litres / 1000 * P.tariffs.inr_per_kl) : 0;
    const rules = L.rules.map((r) => `<li class="${r.kind}"><b>${esc(r.title)}</b>${esc(r.detail)}${r.garments ? ` <small>(${esc(r.garments.join(", "))})</small>` : ""}<span class="src">Source: ${esc(r.source)}</span></li>`).join("");
    const care = L.garments.map((g) => {
      const aw = g.after_wash, bits = [];
      if (g.pretreat.length) bits.push(`<li><b>Before:</b> ${esc(g.pretreat.join(" "))}</li>`);
      for (const k of ["tumble_dry", "iron", "bleach", "dry_clean", "drying_tip"]) if (aw[k]) bits.push(`<li><b>${{ tumble_dry: "Drying", iron: "Ironing", bleach: "Bleach", dry_clean: "Dry clean", drying_tip: "Drying" }[k]}:</b> ${esc(aw[k].text)} <small>(${esc(aw[k].source)})</small></li>`);
      return `<div class="gcare"><b>${esc(g.name)}</b> ${g.protected ? `<span class="chip bad">\u{1F6E1} protected: ${esc(g.protected_from)}</span>` : ""} ${g.needs_check ? `<span class="chip warn">please check details</span>` : ""}<ul>${bits.join("")}</ul></div>`;
    }).join("");
    return `<article class="card load ${L.damage_prevented ? "safe" : ""}">
      <div class="load-head"><div><h3>${esc(L.name)}</h3><small>${L.garments.length} item(s) · ~${fmt(L.weight_kg)} kg${L.runs > 1 ? ` · ${L.runs} washes` : ""}</small></div>
        <div class="soil" role="group" aria-label="Soiling">${["light", "normal", "heavy"].map((s) => `<button data-load="${L.load_key}" data-soil="${s}" class="${L.soil === s ? "on" : ""}">${s}</button>`).join("")}</div></div>
      <div class="settings">
        <div class="setting"><small>Programme</small><b>${esc(L.programme)}</b></div>
        <div class="setting"><small>Temperature</small><b>${L.temp_c}°C</b> <small>max ${L.max_temp_c}°C</small></div>
        <div class="setting"><small>Spin</small><b>${L.spin_rpm} rpm</b></div>
        <div class="setting" title="${esc(L.time_note || "")}"><small>Time</small><b>${cons ? (L.load_fill_pct < 100 ? "≤ " : "") + hm(cons.minutes) : "n/a"}</b>${cons ? `<small>manual, full load</small>` : ""}</div>
        <div class="setting"><small>Detergent guide</small><b>${L.detergent_ml_guide} ml</b></div>
      </div>
      <div class="fill"><small>Drum fill: ${L.garments.length} item(s) · ~${fmt(L.weight_kg)} kg of ${fmt(L.capacity_kg)} kg · <b>${L.load_fill_pct}%</b></small>
        <div class="bar"><i style="width:${Math.max(2, L.load_fill_pct)}%"></i></div>
        ${L.load_fill_pct < 100 ? `<small class="hint">⚖ ${esc(L.load_sensing.text)} <span class="src">(${esc(L.load_sensing.source)})</span></small>` : ""}</div>
      <div class="savings">${sav ? `<span>\u{1F4A7} ${delta(sav.litres, "L", 1)}</span><span>⚡ ${delta(sav.kwh, "kWh", 2)}</span><span>\u{1F4B0} ${money >= 0 ? inr(money) + " saved" : inr(-money) + " extra"}</span><small>vs ${esc(P.baseline.label)}${L.soil === "heavy" && sav.kwh < 0 ? " - heavy soiling needs the hotter wash" : ""}</small>`
        : `<small>${L.care_class === "regular" ? esc(L.consumption_source) : "Protective programme: the value here is preventing damage, not saving water."}</small>`}</div>
      ${sav ? `<p class="hint">\u{1F4B0} How: ${fmt(sav.kwh, 2)} kWh × ₹${P.tariffs.inr_per_kwh}/kWh + ${fmt(sav.litres)} L × ₹${P.tariffs.inr_per_kl}/1000 L = ${inr(money)} per wash (stated tariffs; India avg electricity, Chennai water).</p>` : ""}
      ${L.faster ? `<p class="hint">⏱ ${esc(L.time_note)} Need it sooner? <b>${esc(L.faster.programme)} ${L.faster.temp_c}°C · ${hm(L.faster.consumption.minutes)} · ${fmt(L.faster.consumption.kwh, 2)} kWh · ${fmt(L.faster.consumption.litres)} L</b>${L.faster.needs_light_soil ? " - for lightly soiled clothes: tap <b>light</b> above" : ""}.</p>` : (cons && L.time_note ? `<p class="hint">⏱ ${esc(L.time_note)}</p>` : "")}
      <div class="row gap wrap"><button class="btn primary" data-start="${i}">▶ Start on machine</button>
        ${L.damage_prevented ? `<span class="chip bad">\u{1F6E1} protection active - LED will show red</span>` : `<span class="chip ok">eco-safe - LED green</span>`}</div>
      <details ${i === 0 ? "open" : ""}><summary>Why these settings (${L.rules.length})</summary><ul class="why">${rules}</ul></details>
      <details><summary>Before &amp; after the wash</summary>${care}<p class="hint">${esc(L.detergent_note)}</p></details>
      <p class="hint">Consumption: ${esc(L.consumption_source)}</p>
    </article>`;
  }).join("");
  $("#planOut").innerHTML = `
    <div class="summary">
      <div class="stat water"><b>${fmt(T.litres_saved)} L</b><span>water saved this wash</span></div>
      <div class="stat energy"><b>${fmt(T.kwh_saved, 2)} kWh</b><span>energy saved this wash</span></div>
      <div class="stat safe"><b>${T.garments_protected}</b><span>garments your usual programme would have overheated or over-spun</span></div>
      ${T.value_protected_inr ? `<div class="stat safe"><b>${inr(T.value_protected_inr)}</b><span>of clothing kept out of harm (your item values)</span></div>` : ""}
      <div class="stat"><b>${inr(T.money.total_inr)}</b><span>on your bill (secondary)</span></div>
    </div>
    <p class="hint" style="margin:-6px 0 12px">Compared with ${esc(P.baseline.label)} on the ${esc(P.model_id)} (${esc(P.manual)}). ${T.loads} load(s).</p>
    ${loads}`;
  $$("#planOut .soil button").forEach((b) => b.onclick = () => { S.soil[b.dataset.load] = b.dataset.soil; makePlan(true); });
  $$("#planOut [data-start]").forEach((b) => b.onclick = () => startLoad(S.plan.loads[+b.dataset.start], b));
}

/* ---------------------------------------------------------------- machine */
async function needPin() {
  if (S.pin) return S.pin;
  const p = prompt("Enter the 4-digit control PIN to operate the machine:");
  if (!p) return null;
  try { await api("/api/pin", { json: { type: "check", pin: p } }); S.pin = p; sessionStorage.setItem("oc.pin", p); return p; }
  catch (e) { toast(e.message, true); return null; }
}
async function startLoad(load, btn) {
  const pin = await needPin(); if (!pin) return;
  btn.disabled = true; btn.textContent = "Starting…";
  try {
    const r = await api("/api/device/start", { json: { load, pin } });
    const c = r.command;
    if (c.status === "confirmed") toast(`Board confirmed in ${c.confirm_ms} ms via ${c.acked_via}. Twin runs ${r.twin_seconds}s.`);
    else toast(`Sent via ${c.sent_via.join(", ") || "-"}; waiting for the board to confirm…`);
    showTab("machine");
  } catch (e) { toast(e.message, true); if (/PIN/.test(e.message)) { S.pin = ""; sessionStorage.removeItem("oc.pin"); } }
  finally { btn.disabled = false; btn.textContent = "▶ Start on machine"; }
}
$("#estop").onclick = async () => {
  try {
    const r = await api("/api/device/command", { json: { type: "stop" } });
    const c = r.command;
    toast(c.status === "confirmed" ? `STOPPED - board confirmed in ${c.confirm_ms} ms via ${c.acked_via}` : `Stop sent on: ${c.sent_via.join(", ") || "no path!"}`, c.status !== "confirmed");
  } catch (e) { toast(e.message, true); }
};
async function power(type) {
  const pin = await needPin(); if (!pin) return;
  try { const r = await api("/api/device/command", { json: { type, pin } }); toast(r.command.status === "confirmed" ? `Done (${r.command.confirm_ms} ms)` : "Sent"); }
  catch (e) { toast(e.message, true); }
}
$("#powerOn").onclick = () => power("power_on");
$("#powerOff").onclick = () => power("power_off");
$("#usbBtn").onclick = async () => {
  const pin = await needPin(); if (!pin) return;
  try { const r = await api("/api/device/usb", { json: { type: $("#comPort").value.trim(), pin } }); toast("Opening " + r.port + "…"); }
  catch (e) { toast(e.message, true); }
};

function renderDevice(d) {
  S.device = d;
  const t = d.telemetry || {}, st = d.online ? (t.state || "connected") : "offline";
  const pill = $("#machinePill"); pill.classList.toggle("on", d.online);
  pill.querySelector("span").textContent = d.online ? `Machine ${st} · ${(d.path || "").toUpperCase()}` : "Machine offline";
  $("#twinState").textContent = d.online ? st.toUpperCase() : "OFFLINE";
  const led = $("#twinLed"); led.className = "led " + (d.online ? (t.led || "") : "");
  const drum = $("#drum"), running = d.online && t.state === "running";
  drum.classList.toggle("run", running);
  if (running) drum.style.setProperty("--spin", Math.max(0.25, 1.6 - (t.rpm || 800) / 1000) + "s");
  $("#twinTimer").textContent = running && t.remaining_s ? `${t.remaining_s}s left` : "";
  const P = d.paths, names = { usb: "USB cable", wifi: "Local Wi-Fi", cloud: "Cloud" };
  $("#paths").innerHTML = ["usb", "wifi", "cloud"].map((k) => {
    const p = P[k], live = p.live;
    const detail = k === "usb" ? (p.configured ? `${esc(p.port)} ${p.open ? "open" : "closed"}${p.firmware ? " · fw " + esc(p.firmware) : ""}` : "not set")
      : k === "wifi" ? (p.configured ? esc(p.ip) : "no IP set") : (p.last_seen_s !== null ? `${esc(p.source)} seen ${p.last_seen_s}s ago` : "waiting for board");
    const err = k === "usb" ? p.error : k === "wifi" ? p.error : "";
    return `<div class="path ${live ? "live" : ""} ${d.path === k ? "active" : ""}"><b>${names[k]}</b>${live ? "\u{1F7E2} live" : "⚪ idle"}<br><small>${detail}</small>${err ? `<br><small style="color:var(--bad)">${esc(err)}</small>` : ""}</div>`;
  }).join("");
  const rows = [
    ["State", st], ["Drum", t.state === "running" ? `${t.rpm} rpm` : "stopped"], ["LED", t.led || "-"], ["Time left", t.remaining_s ? t.remaining_s + " s" : "-"],
    ["Wi-Fi signal", t.rssi ? `${t.rssi} dBm` : "-"], ["Board IP", t.ip || "-"], ["Power mode", t.power || "-"], ["Servo", t.servo || "-"],
    ["Uptime", t.uptime_s ? `${Math.floor(t.uptime_s / 60)}m ${t.uptime_s % 60}s` : "-"], ["Fail-safe trips", t.failsafe_trips ?? "-"],
    ["Last confirm", d.confirm_ms.last !== null ? d.confirm_ms.last + " ms" : "-"], ["Median confirm", d.confirm_ms.median !== null ? `${d.confirm_ms.median} ms (${d.confirm_ms.count})` : "-"],
    ["Data age", d.telemetry_age_s !== null ? d.telemetry_age_s + " s" : "-"], ["Firmware", t.fw || "-"],
  ];
  $("#tele").innerHTML = rows.map(([k, v]) => `<div><dt>${k}</dt><dd>${esc(v)}</dd></div>`).join("");
  $("#timeline").innerHTML = d.events.length ? d.events.map((e) => `<li class="${esc(e.kind)}"><time>${new Date(e.t * 1000).toLocaleTimeString([], { hour12: false })}</time><span>${esc(e.text)}</span></li>`).join("")
    : `<li><time></time><span>No events yet. Plan a wash and start it, or connect USB.</span></li>`;
}

function connectStream() {
  let es;
  try { es = new EventSource("/api/stream"); } catch { return poll(); }
  let gotAny = false;
  es.onmessage = (e) => { gotAny = true; renderDevice(JSON.parse(e.data)); };
  es.onerror = () => { es.close(); setTimeout(gotAny ? connectStream : poll, 1500); };
}
async function poll() {
  try { renderDevice(await api("/api/device")); } catch { /* offline */ }
  setTimeout(poll, 1500);
}

/* ---------------------------------------------------------------- advisor */
const QUICK = ["What should I pre-treat first?", "Can these all go in one load?", "Why not wash hotter?", "How much detergent?", "How do I dry them?", "How much am I saving?"];
function renderChatContext() {
  const sel = S.garments.filter((g) => S.selected.has(g.id));
  $("#chatCtx").textContent = sel.length ? `Knows your ${sel.length} selected item(s)${S.plan ? " and the wash plan" : ""}` : "No garments selected - general advice";
}
function renderChat() {
  const msgs = S.chat.length ? S.chat : [{ role: "assistant", text: "Hi! I know your selected clothes, your Bosch washer's manual data and the machine's live state. Ask me anything about washing them." }];
  $("#msgs").innerHTML = msgs.map((m) => `<div class="msg ${m.role === "user" ? "user" : "bot"}">${esc(m.text)}${m.meta ? `<span class="meta">${esc(m.meta)}</span>` : ""}${m.safety ? `<span class="safety">${esc(m.safety)}</span>` : ""}</div>`).join("");
  $("#msgs").scrollTop = $("#msgs").scrollHeight;
  $("#quick").innerHTML = QUICK.map((q) => `<button>${esc(q)}</button>`).join("");
  $$("#quick button").forEach((b) => b.onclick = () => sendChat(b.textContent));
}
async function sendChat(text) {
  text = text.trim(); if (!text) return;
  S.chat.push({ role: "user", text }); renderChat(); $("#chatText").value = "";
  $("#msgs").insertAdjacentHTML("beforeend", `<div class="msg bot" id="typing"><span class="spinner" style="display:inline-block;width:16px;height:16px"></span></div>`);
  $("#chatSend").disabled = true;
  try {
    const r = await api("/api/advisor", { json: { message: text, history: S.chat.slice(0, -1).slice(-10), garment_ids: [...S.selected], model_id: $("#model").value, plan: S.plan } });
    S.chat.push({ role: "assistant", text: r.reply, safety: r.safety_note, meta: r.source === "gemini" ? `Gemini · ${r.model} · ${r.seconds}s` : "Offline answer from Bosch manual data (AI unreachable)" });
  } catch (e) { S.chat.push({ role: "assistant", text: "Sorry - " + e.message }); }
  $("#chatSend").disabled = false;
  store.set("chat", S.chat.slice(-30)); renderChat();
}
$("#chatForm").addEventListener("submit", (e) => { e.preventDefault(); sendChat($("#chatText").value); });
$("#chatClear").onclick = () => { S.chat = []; store.set("chat", []); renderChat(); };

/* ----------------------------------------------------------------- impact */
function renderProjection() {
  if (!S.plan) return;
  const p = S.plan.projection;
  $("#projection").innerHTML = `<div class="big">
      <div class="stat water"><b>${fmt(p.per_year.litres, 0)} L</b><span>water / year</span></div>
      <div class="stat energy"><b>${fmt(p.per_year.kwh, 0)} kWh</b><span>energy / year</span></div>
      <div class="stat"><b>${inr(p.per_year.total_inr)}</b><span>bill / year</span></div></div>
    <p class="hint">${esc(p.basis)} Per wash: ${fmt(p.per_wash.litres)} L, ${fmt(p.per_wash.kwh, 2)} kWh.</p>`;
}
["#wpw", "#tkwh", "#tkl"].forEach((s) => $(s).addEventListener("change", () => {
  store.set(s.slice(1), $(s).value); if (S.plan) makePlan(true); loadImpact();
}));
async function loadImpact() {
  try {
    const qs = new URLSearchParams();
    if (+$("#tkwh").value) qs.set("inr_per_kwh", $("#tkwh").value);
    if (+$("#tkl").value) qs.set("inr_per_kl", $("#tkl").value);
    const r = await api("/api/impact" + (qs.toString() ? "?" + qs : ""));
    const t = r.totals;
    $("#impactTop").innerHTML = `
      <div class="stat water"><b>${fmt(t.litres_saved)} L</b><span>water saved so far</span></div>
      <div class="stat energy"><b>${fmt(t.kwh_saved, 2)} kWh</b><span>energy saved so far</span></div>
      <div class="stat safe"><b>${t.garments_protected}</b><span>garments protected</span></div>
      <div class="stat"><b>${t.washes}</b><span>confirmed washes · ${inr(t.total_inr)}</span></div>`;
    $("#washLog").innerHTML = r.washes.length ? r.washes.map((w) => `<div class="log-row"><span><b>${esc(w.load)}</b> · ${esc(w.programme)} ${w.temp_c}°C ${w.rpm} rpm · via ${esc(w.path)}</span>
      <small>${new Date(w.at * 1000).toLocaleString()} · ${w.savings ? fmt(w.savings.litres) + " L, " + fmt(w.savings.kwh, 2) + " kWh" : "protective wash"}</small></div>`).join("")
      : `<div class="empty">No confirmed washes yet. Start one from a wash plan.</div>`;
  } catch (e) { toast(e.message, true); }
}

/* --------------------------------------------------------------- settings */
let installEvt = null;
window.addEventListener("beforeinstallprompt", (e) => { e.preventDefault(); installEvt = e; $("#installBtn").hidden = false; });
$("#installBtn").onclick = async () => { if (!installEvt) return; installEvt.prompt(); await installEvt.userChoice; installEvt = null; $("#installBtn").hidden = true; };
$("#settingsBtn").onclick = () => {
  $("#pinInput").value = S.pin;
  const url = S.cfg.public_url;
  const host = (() => { try { return new URL(url).hostname; } catch { return ""; } })();
  const local = /^(localhost|127\.|0\.0\.0\.0|\[?::1|10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.)/.test(host);
  $("#shareUrl").textContent = url;
  $("#qr").innerHTML = "";
  $("#shareWarn").hidden = !local;
  $("#shareWarn").innerHTML = local ? `<b>This address only works on this laptop${host.startsWith("localhost") || host.startsWith("127.") ? "" : " / this network"}.</b>
    Phones can't open <code>${esc(url)}</code>. To share with judges, deploy the cloud copy (docs/CLOUD_SETUP.md) and open the app from its https link -
    this QR code then points there automatically.` : "";
  if (local) $("#qr").textContent = "No public link yet";
  else if (window.QRCode) new QRCode($("#qr"), { text: url, width: 120, height: 120, correctLevel: QRCode.CorrectLevel.M });
  else $("#qr").textContent = "QR unavailable offline";
  $$("#themeSeg button").forEach((b) => b.classList.toggle("on", b.dataset.theme === (document.documentElement.dataset.theme || "dark")));
  $("#aboutLine").textContent = `Fabriq AI ${S.cfg.version} · AI: ${S.cfg.ai_available ? S.cfg.ai_models.join(" → ") : "off"} · data: Bosch manuals ${S.cfg.models.map((m) => m.manual).join(", ")}`;
  $("#settingsDlg").showModal();
};
$("#settingsClose").onclick = async () => {
  const p = $("#pinInput").value.trim();
  if (p && p !== S.pin) {
    try { await api("/api/pin", { json: { type: "check", pin: p } }); S.pin = p; sessionStorage.setItem("oc.pin", p); toast("PIN accepted"); }
    catch (e) { return toast(e.message, true); }
  }
  $("#settingsDlg").close();
};
$("#resetDemo").onclick = async () => {
  if (!confirm("Replace your wardrobe with the demo garments?")) return;
  await api("/api/garments/reset-demo", { method: "POST" }); S.selected.clear(); store.set("selected", []); S.plan = null;
  $("#settingsDlg").close(); toast("Demo wardrobe loaded"); loadGarments();
};
$$("#themeSeg button").forEach((b) => b.onclick = () => {
  const t = b.dataset.theme;
  if (t === "dark") delete document.documentElement.dataset.theme; else document.documentElement.dataset.theme = t;
  store.set("theme", t === "dark" ? null : t);
  document.querySelector('meta[name="theme-color"]').content = t === "dark" ? "#0a1016" : "#f3f6f9";
  $$("#themeSeg button").forEach((x) => x.classList.toggle("on", x === b));
});
$("#machinePill").onclick = () => showTab("machine");
$("#aiPill").onclick = () => toast(S.cfg.ai_available ? `Gemini connected (${S.cfg.ai_models[0]}). If it is busy, Fabriq AI falls back to the next model, then to offline answers.` : "AI is off: scans need typing and the advisor answers from the manual data only.");

/* ------------------------------------------------------------------- boot */
async function boot() {
  try { S.cfg = await api("/api/config"); }
  catch { document.querySelector("main").innerHTML = `<div class="card empty">Can't reach the Fabriq AI server. Check your connection and reload.</div>`; return; }
  $("#aiPill").classList.add(S.cfg.ai_available ? "on" : "off");
  $("#aiPill span").textContent = S.cfg.ai_available ? "AI live" : "AI offline";
  $("#samples").innerHTML = S.cfg.samples.map((n) => `<button title="Scan ${esc(n)}" data-s="${esc(n)}"><img src="/static/samples/${esc(n)}" alt="sample ${esc(n)}"></button>`).join("");
  $$("#samples button").forEach((b) => b.onclick = () => scanSample(b.dataset.s));
  $("#tkwh").value = store.get("tkwh", S.cfg.tariffs.inr_per_kwh);
  $("#tkl").value = store.get("tkl", S.cfg.tariffs.inr_per_kl);
  $("#wpw").value = store.get("wpw", 4);
  $("#tariffSrc").textContent = "Rates: " + S.cfg.tariffs.source;
  const sb = S.cfg.standby_power_w;
  $("#standbyHint").textContent = `Real machine standby (${sb._source}): ${sb.left_on} W left on vs ${sb.switched_off} W switched off. The twin detaches its motor and dims its LED when idle.`;
  fillModelControls();
  await loadGarments();
  renderChat(); renderChatContext();
  connectStream();
  const params = new URLSearchParams(location.search);
  showTab(params.get("tab") || store.get("tab", "wardrobe"));
  if (params.get("scan")) openCamera();
  if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() => {});
}
boot();
