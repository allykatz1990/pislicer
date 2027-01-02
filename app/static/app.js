// app.js: the whole phone page. Plain JavaScript, no build step.
//
// Tabs: Slice (pick a model, copies, profile, spool, options -> G-code),
// Jobs (recent slices), Profiles (upload and manage presets), Settings
// (add-on addresses). Optional add-ons (Spoolman, printer) only appear when
// /api/features says they answer, so a plain setup never shows errors.

"use strict";

// ---------- small helpers ----------
const $ = (sel, el = document) => el.querySelector(sel);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) =>
  ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

async function api(path, opts = {}) {
  // JSON in, JSON out. Errors become exceptions with the server's message.
  const init = { ...opts };
  if (opts.json !== undefined) {
    init.method = init.method || "POST";
    init.headers = { "Content-Type": "application/json" };
    init.body = JSON.stringify(opts.json);
  }
  const r = await fetch("/api" + path, init);
  if (r.status === 401) { location.href = "/login"; throw new Error("Log in first"); }
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.detail || `Request failed (${r.status})`);
  return data;
}

function toast(msg, isErr = false) {
  const t = $("#toast");
  t.textContent = msg;
  t.className = "toast" + (isErr ? " err" : "");
  t.hidden = false;
  clearTimeout(toast._t);
  toast._t = setTimeout(() => (t.hidden = true), isErr ? 6000 : 3000);
}

const fmtG = (g) => (g == null ? "–" : `${Math.round(g * 10) / 10} g`);
const fmtMoney = (v) => (v == null ? "–" : `$${v.toFixed(2)}`);

// ---------- app state ----------
const S = {
  features: { spoolman: {}, printer: {} },
  profiles: { machine: [], process: [], filament: [], defaults: {} },
  spools: [],
  upload: null,          // {upload_id, name, size}
  copies: 1,
  machine: null, process: null, filament: null, spoolId: null,
  opts: {},              // current slice options (see options.py for names)
  presets: [],           // saved presets from /api/presets
  presetName: null,      // the preset last loaded or saved, highlighted
  pollTimer: null,
};

// ---------- room for the phone's status bar ----------
// The Android app draws under the status bar (Android 15 makes apps do that).
// style.css pads the top bar by env(safe-area-inset-top), which browsers and
// newer Android WebViews report. Older WebViews report 0 there, so inside the
// Android app on Android 15 or later we fall back to a fixed gap that clears
// a typical status bar. A later app version can pad the view itself and tell
// the page so through PiSlicerNative.handlesInsets(), which turns this off.
(function statusBarGap() {
  const nat = window.PiSlicerNative;
  if (!nat || (typeof nat.handlesInsets === "function" && nat.handlesInsets())) return;
  const m = /Android (\d+)/.exec(navigator.userAgent);
  if (!m || Number(m[1]) < 15) return;
  const probe = document.createElement("div");
  probe.style.cssText = "position:fixed;top:0;height:0;padding-top:env(safe-area-inset-top)";
  document.body.appendChild(probe);
  const inset = parseFloat(getComputedStyle(probe).paddingTop) || 0;
  probe.remove();
  if (inset === 0) document.documentElement.style.setProperty("--top-gap", "40px");
})();

// ---------- tabs ----------
document.querySelectorAll(".bottom button").forEach((b) => {
  b.onclick = () => showTab(b.dataset.tab);
});
function showTab(name) {
  document.querySelectorAll(".bottom button").forEach((b) => b.classList.toggle("on", b.dataset.tab === name));
  document.querySelectorAll(".tab").forEach((t) => (t.hidden = t.id !== "tab-" + name));
  ({ slice: renderSlice, jobs: renderJobs, profiles: renderProfiles, settings: renderSettings })[name]();
}

// ---------- start-up ----------
async function boot() {
  if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() => {});
  await refreshFeatures();
  await Promise.all([loadProfiles(), loadPresets()]);
  // Opened from Android's Share sheet: /?upload=<id>
  const shared = new URLSearchParams(location.search).get("upload");
  if (shared) {
    try { S.upload = await api("/upload/" + shared); } catch (e) { toast(e.message, true); }
    history.replaceState(null, "", "/");
  }
  renderSlice();
}

async function refreshFeatures() {
  try { S.features = await api("/features"); } catch { /* keep defaults */ }
  const dots = [];
  if (S.features.spoolman.configured) dots.push(`<span class="dot ${S.features.spoolman.ok ? "ok" : "bad"}">Spoolman</span>`);
  if (S.features.printer.configured) dots.push(`<span class="dot ${S.features.printer.ok ? "ok" : "bad"}">Printer</span>`);
  $("#dots").innerHTML = dots.join("");
  if (S.features.spoolman.ok) {
    try { S.spools = await api("/spools"); } catch { S.spools = []; }
  } else S.spools = [];
}

async function loadProfiles() {
  S.profiles = await api("/profiles");
  const d = S.profiles.defaults || {};
  const has = (kind, n) => S.profiles[kind].some((p) => p.name === n);
  if (!has("machine", S.machine)) S.machine = d.machine || S.profiles.machine[0]?.name || null;
  if (!has("process", S.process)) { S.process = d.process || S.profiles.process[0]?.name || null; await loadRemembered(); }
  if (!has("filament", S.filament)) S.filament = d.filament || S.profiles.filament[0]?.name || null;
  // A loaded spool (from SpoolTag/the ACE) is the natural default.
  if (S.spoolId == null && S.spools.length && S.spools[0].ace_slot) S.spoolId = S.spools[0].id;
}

async function loadRemembered() {
  S.opts = {};
  if (!S.process) return;
  try { S.opts = await api("/profiles/options/" + encodeURIComponent(S.process)); } catch { S.opts = {}; }
}

// =====================================================================
// Slice tab
// =====================================================================
function renderSlice() {
  const el = $("#tab-slice");
  const P = S.profiles;
  if (!P.machine.length || !P.process.length || !(P.filament.length || S.spools.length)) {
    el.innerHTML = `
      <div class="card">
        <b>Let's set up your printer first</b>
        <p class="muted">You need a printer, a print profile and a filament profile. Add them on the Profiles tab:
        upload presets exported from OrcaSlicer or Anycubic Slicer Next, or pick your printer from OrcaSlicer's list.</p>
        <button class="btn primary big" id="goProfiles">Open Profiles</button>
      </div>`;
    $("#goProfiles").onclick = () => showTab("profiles");
    return;
  }

  // Only the print and filament profiles that suit the chosen printer (its
  // nozzle size and model), as the profiles themselves say. If none say they
  // suit it, all are shown rather than an empty list.
  const suits = (p) => !S.machine || !p.machines || p.machines.includes(S.machine);
  const onlyFitting = (list) => { const f = list.filter(suits); return f.length ? f : list; };
  const processes = onlyFitting(P.process), filaments = onlyFitting(P.filament);
  const hidden = (P.process.length - processes.length) + (P.filament.length - filaments.length);
  if (!processes.some((p) => p.name === S.process)) {
    // The chosen print profile doesn't suit this printer: switch to your
    // default if it suits, otherwise the first one that does.
    const d = processes.find((p) => p.name === P.defaults.process) || processes[0];
    S.process = d.name;
    loadRemembered().then(renderSlice);
    return;
  }
  if (!filaments.some((f) => f.name === S.filament)) {
    S.filament = (filaments.find((f) => f.name === P.defaults.filament) || filaments[0] || {}).name;
  }

  const o = S.opts;
  const tri = (key, label) => `
    <label>${label}
      <select data-opt="${key}" data-kind="tri">
        <option value="">Profile's setting</option>
        <option value="1" ${o[key] === true ? "selected" : ""}>On</option>
        <option value="0" ${o[key] === false ? "selected" : ""}>Off</option>
      </select></label>`;
  const num = (key, label, step, ph) => `
    <label>${label}<input type="number" inputmode="decimal" step="${step}" data-opt="${key}"
      value="${o[key] ?? ""}" placeholder="${ph}"></label>`;

  el.innerHTML = `
    <label class="pick" id="pickLabel">
      <input type="file" id="file" accept=".stl,.3mf,.obj,.step,.stp,.amf,.txt">
      ${S.upload ? `<b>${esc(S.upload.name)}</b><span>${S.upload.parts ? "Several parts on one plate. Tap" : "Tap"} to choose a different file</span>`
                 : `<b>Choose a model</b><span>STL, 3MF, OBJ or STEP</span>`}
    </label>

    ${S.upload && S.upload.parts ? `<div class="card" id="parts"><b>Parts on this plate</b>
      <table class="parts"><tr><th></th><th>As is</th><th>Mirrored</th></tr>${S.upload.parts.map((p, i) => `<tr><td>${esc(p.name)}</td>${["as_is", "mirrored"].map((k) => `
        <td><input type="number" inputmode="numeric" min="0" max="50" value="${p[k]}" data-part="${i}" data-k="${k}" aria-label="${esc(p.name)}, ${k === "as_is" ? "as is" : "mirrored"}"></td>`).join("")}</tr>`).join("")}</table>
      <div class="muted small" id="partsNote"></div></div>` : ""}

    <div class="card">
      <div class="row between"><b>Presets</b>
        <button class="btn sm" id="savePreset">Save current settings</button></div>
      ${S.presets.length ? `<div class="chips" id="presets" style="margin-top:8px">${S.presets.map((p) => `
        <span class="chip preset ${p.name === S.presetName ? "on" : ""}">
          <button class="preset-load" data-name="${esc(p.name)}">${esc(p.name)}</button>
          <button class="preset-del" data-name="${esc(p.name)}" aria-label="Delete preset ${esc(p.name)}">✕</button>
        </span>`).join("")}</div>`
        : `<div class="muted small">Save the printer, profiles and every option below under a name, then load them again with one tap.</div>`}
    </div>

    <div class="card">
      <div class="row between">
        <div><b>Copies</b><div class="muted small">${S.upload && S.upload.parts ? "of the whole set, on one plate" : "on one plate"}</div></div>
        <div class="stepper">
          <button class="btn" id="minus">−</button><output id="copies">${S.copies}</output><button class="btn" id="plus">+</button>
        </div>
      </div>
      <div class="row" style="margin-top:10px" ${S.upload && S.upload.parts ? "hidden" : ""}>
        <label class="row" style="margin:0;flex:1;color:var(--text)"><input type="checkbox" id="o_mirror" data-opt="mirror"
          ${o.mirror ? "checked" : ""}> Mirrored copies</label>
        <select id="o_mirror_axis" data-opt="mirror_axis" data-kind="plate" style="flex:1" ${o.mirror ? "" : "hidden"}>
          <option value="x" ${(o.mirror_axis || "x") === "x" ? "selected" : ""}>Left/right (X)</option>
          <option value="y" ${o.mirror_axis === "y" ? "selected" : ""}>Front/back (Y)</option>
          <option value="z" ${o.mirror_axis === "z" ? "selected" : ""}>Upside down (Z)</option>
        </select>
      </div>
      <div class="muted small" id="mirrorNote"></div>
    </div>

    ${P.machine.length > 1 ? `<h2>Printer</h2><div class="chips" id="machines">${P.machine.map((m) =>
      `<button class="chip ${m.name === S.machine ? "on" : ""}" data-name="${esc(m.name)}">${esc(m.label)}</button>`).join("")}</div>` : ""}

    <h2>Print profile</h2>
    ${hidden ? `<div class="muted small" style="margin:-4px 0 8px">Showing the profiles for this printer's nozzle; ${hidden} other${hidden > 1 ? "s" : ""} hidden.</div>` : ""}
    <div class="chips" id="processes">${processes.map((p) =>
      `<button class="chip ${p.name === S.process ? "on" : ""}" data-name="${esc(p.name)}">${esc(p.label)}
        ${p.note ? `<small>${esc(p.note)}</small>` : p.layer_height ? `<small>${esc(p.layer_height)} mm layers</small>` : ""}</button>`).join("")}</div>

    ${S.spools.length ? `
      <h2>Spool</h2>
      <div class="chips" id="spools">
        ${S.spools.slice(0, 40).map((s) => `
          <button class="chip ${s.id === S.spoolId ? "on" : ""}" data-id="${s.id}">
            <span class="swatch" style="background:#${esc(s.color || "888")}"></span>${esc(s.vendor)} ${esc(s.material)} ${esc(s.name)}
            ${s.ace_slot ? `<span class="pill">${S.features.kobra_s1 ? "ACE" : "Slot"} ${s.ace_slot}</span>` : ""}
            <small>${s.left_g} g left${s.orca_profile ? "" : " · uses your " + esc(s.material) + " profile"}</small>
          </button>`).join("")}
        <button class="chip ${S.spoolId == null ? "on" : ""}" data-id="">No spool<small>pick a filament profile</small></button>
      </div>` : ""}

    ${!S.spools.length || S.spoolId == null ? `
      <h2>Filament</h2>
      <div class="chips" id="filaments">${filaments.map((f) =>
        `<button class="chip ${f.name === S.filament ? "on" : ""}" data-name="${esc(f.name)}">${esc(f.label)}</button>`).join("")}</div>` : ""}

    <div class="card">
      <b>Options</b> <a href="#" id="resetOpts" class="small">Reset to profile</a>
      <div class="grid2">
        ${tri("auto_orient", "Auto-orient")}
        ${tri("supports", "Supports")}
        ${num("rotate_z", "Rotate (°)", "1", "0")}
        ${num("scale_pct", "Scale (%)", "1", "100")}
        ${num("layer_height", "Layer height (mm)", "0.02", "profile")}
        ${num("infill_pct", "Infill (%)", "1", "profile")}
        ${num("walls", "Walls", "1", "profile")}
        ${tri("brim", "Brim")}
        ${num("brim_mm", "Brim width (mm)", "0.5", "5")}
        <label>First layer height (mm)<input type="number" inputmode="decimal" step="0.02" id="o_flh"
          data-opt="first_layer_height" data-remember="ps_flh" value="${esc(remembered("ps_flh", "0.3"))}"></label>
        <label class="span2"><input type="checkbox" id="o_fuzzy" data-opt="fuzzy_skin" data-kind="bool"
          data-remember="ps_fuzzy" ${remembered("ps_fuzzy", "1") === "1" ? "checked" : ""}> Fuzzy skin (outer walls)</label>
        <div class="span2 grid2" id="fuzzyBox">
          <label>Fuzzy thickness (mm)<input type="number" inputmode="decimal" step="0.05" id="o_fz_t"
            data-opt="fuzzy_thickness" data-remember="ps_fz_t" value="${esc(remembered("ps_fz_t", "0.3"))}"></label>
          <label>Point distance (mm)<input type="number" inputmode="decimal" step="0.05" id="o_fz_d"
            data-opt="fuzzy_point_distance" data-remember="ps_fz_d" value="${esc(remembered("ps_fz_d", "0.8"))}"></label>
        </div>
        <label>Bed plate<select id="t_plate" data-opt="bed_type" data-kind="plate">
          <option value="Textured PEI Plate">Textured PEI</option>
          <option value="High Temp Plate">Smooth PEI</option>
          <option value="Cool Plate">Cool plate</option>
          <option value="Textured Cool Plate">Textured cool plate</option>
          <option value="Engineering Plate">Engineering plate</option>
          <option value="Supertack Plate">SuperTack plate</option></select></label>
        <label>Nozzle (°C)<input type="number" inputmode="numeric" step="1" id="t_nozzle" data-opt="nozzle_temp"></label>
        <label>Bed (°C)<input type="number" inputmode="numeric" step="1" id="t_bed" data-opt="bed_temp"></label>
      </div>
      <div class="muted small" id="tempNote">Loading the filament's temperatures…</div>
      <details>
        <summary>Advanced</summary>
        <label><input type="checkbox" data-opt="repair" ${o.repair ? "checked" : ""}> Repair the mesh</label>
        <label><input type="checkbox" data-opt="ensure_on_bed" ${o.ensure_on_bed ? "checked" : ""}> Keep the model on the bed</label>
        <label><input type="checkbox" data-opt="strict" ${o.strict ? "checked" : ""}> Strict mode (hold the G-code if the slicer warns)</label>
        <label><input type="checkbox" data-opt="allow_mix_temp" ${o.allow_mix_temp ? "checked" : ""}> Allow mixed temperatures</label>
        <label>Any other setting (Orca name and value)</label>
        <div class="muted small">Untick a setting to keep it without using it.</div>
        <div id="free">${Object.entries(o.free_form || {}).map(([k, v]) => freeRow(k, v, true)).join("")}${
          Object.entries(o.free_form_off || {}).map(([k, v]) => freeRow(k, v, false)).join("")}</div>
        <div class="row"><button class="btn sm" id="addFree">Add a setting</button>
          <button class="btn sm danger" id="clearFree">Delete all custom settings</button></div>
      </details>
    </div>

    <button class="btn primary big" id="go" ${S.upload ? "" : "disabled"}>Slice</button>
    <div id="result"></div>`;

  // --- wire up ---
  $("#file").onchange = async (e) => {
    const f = e.target.files[0];
    if (!f) return;
    $("#pickLabel").innerHTML = `<b>Uploading ${esc(f.name)}…</b>`;
    const fd = new FormData();
    fd.append("file", f);
    try {
      const r = await fetch("/api/upload", { method: "POST", body: fd });
      const data = await r.json();
      if (!r.ok) throw new Error(data.detail || "Upload failed");
      S.upload = data;
    } catch (err) { toast(err.message, true); }
    renderSlice();
  };
  // Mirrored copies: each copy is on top of the original (1 copy = the part
  // and its mirror image; 15 copies = 16 parts, 8 of each). An odd total puts
  // the extra one as is. The Pi does the same split (mirror.split).
  // A plate of several parts has its own mirrored counts, so that tick box is out of the way then.
  const partsNote = () => {
    const one = S.upload.parts.reduce((n, p) => n + p.as_is + p.mirrored, 0);
    $("#partsNote").textContent = one ? `${one * S.copies} part${one * S.copies === 1 ? "" : "s"} on the plate. The result says if fewer fit.` : "Set at least one part to 1 or more.";
  };
  el.querySelectorAll("[data-part]").forEach((i) => { i.oninput = () => {
    S.upload.parts[i.dataset.part][i.dataset.k] = Math.max(0, Math.min(50, parseInt(i.value, 10) || 0)); partsNote();
  }; });
  const mirrorNote = () => {
    if (S.upload && S.upload.parts) return partsNote();
    const on = $("#o_mirror").checked;
    $("#o_mirror_axis").hidden = !on;
    if (!on) { $("#mirrorNote").textContent = ""; return; }
    const total = S.copies + 1, mirrored = Math.floor(total / 2);
    $("#mirrorNote").textContent = `${total} parts on the plate: ${total - mirrored} as is, ${mirrored} mirrored.`
      + (total % 2 ? " The extra one is as is." : "");
  };
  $("#minus").onclick = () => { S.copies = Math.max(1, S.copies - 1); $("#copies").textContent = S.copies; mirrorNote(); };
  $("#plus").onclick = () => { S.copies = Math.min(50, S.copies + 1); $("#copies").textContent = S.copies; mirrorNote(); };
  $("#o_mirror").onchange = mirrorNote;
  mirrorNote();
  el.querySelectorAll("#machines .chip").forEach((b) => b.onclick = () => {
    S.machine = b.dataset.name; S.tempEdit = {}; S.plate = null; renderSlice();
  });
  el.querySelectorAll("#processes .chip").forEach((b) => b.onclick = async () => {
    S.process = b.dataset.name; await loadRemembered(); renderSlice();
  });
  el.querySelectorAll("#spools .chip").forEach((b) => b.onclick = () => {
    S.spoolId = b.dataset.id ? +b.dataset.id : null; S.tempEdit = {}; renderSlice();
  });
  el.querySelectorAll("#filaments .chip").forEach((b) => b.onclick = () => {
    S.filament = b.dataset.name; S.tempEdit = {}; renderSlice();
  });
  $("#resetOpts").onclick = async (e) => {
    e.preventDefault();
    // Custom settings are kept unless you say otherwise.
    const custom = { free_form: S.opts.free_form, free_form_off: S.opts.free_form_off };
    const hasCustom = Object.keys(custom.free_form || {}).length + Object.keys(custom.free_form_off || {}).length;
    const dropCustom = hasCustom && confirm("Also delete your custom settings? Cancel keeps them.");
    S.tempEdit = {};
    await api("/profiles/forget-options", { json: { name: S.process } });
    S.opts = dropCustom || !hasCustom ? {} : custom;
    if (!dropCustom && hasCustom) await saveCustom();
    renderSlice(); toast(dropCustom ? "Options and custom settings reset" : "Options reset to the profile; custom settings kept");
  };
  $("#addFree").onclick = (e) => {
    e.preventDefault();
    $("#free").insertAdjacentHTML("beforeend", freeRow("", "", true));
    wireFreeRows();
  };
  $("#clearFree").onclick = async (e) => {
    e.preventDefault();
    if (!$("#free .free")) return toast("There are no custom settings");
    if (!confirm("Delete all your custom settings for this print profile?")) return;
    $("#free").innerHTML = "";
    await saveCustom();
    toast("Custom settings deleted");
  };
  wireFreeRows();
  wirePresets();
  $("#go").onclick = startSlice;
  // Fuzzy skin and first layer height are remembered on this phone, across
  // print profiles (fuzzy for the boat parts, smooth for the lanterns).
  // The fuzzy thickness and point distance boxes only show while Fuzzy skin
  // is ticked. Hiding them keeps what you typed; disabled boxes aren't sent.
  const fuzzyFields = () => {
    const on = $("#o_fuzzy").checked;
    $("#fuzzyBox").hidden = !on;
    ["#o_fz_t", "#o_fz_d"].forEach((q) => { $(q).disabled = !on; });
  };
  el.querySelectorAll("[data-remember]").forEach((inp) => inp.addEventListener("change", () => {
    localStorage.setItem(inp.dataset.remember, inp.type === "checkbox" ? (inp.checked ? "1" : "0") : inp.value);
    fuzzyFields();
  }));
  fuzzyFields();
  ["nozzle", "bed"].forEach((k) => { $("#t_" + k).oninput = (e) => { S.tempEdit[k] = e.target.value; }; });
  // A different plate has its own bed temperature: show that one.
  $("#t_plate").onchange = (e) => { S.plate = e.target.value; delete S.tempEdit.bed; loadTemps(); };
  loadTemps();
}

// Temperatures: the boxes start with the filament profile's own values, so you
// see what will be used. Only a changed value is sent as an override, and a
// different filament or spool starts again from that filament's values.
S.tempEdit = {};
async function loadTemps() {
  const q = new URLSearchParams({ machine: S.machine || "", plate: S.plate || "" });
  if (S.spoolId != null) q.set("spool", S.spoolId); else if (S.filament) q.set("filament", S.filament);
  let t = {};
  try { t = await api("/temperatures?" + q); } catch { t = {}; }
  const sel = $("#t_plate");
  if (!sel) return;                         // the page moved on meanwhile
  if (t.bed_type) sel.value = t.bed_type;   // the plate the Pi will use (last used on this printer)
  for (const k of ["nozzle", "bed"]) {
    const inp = $("#t_" + k);
    if (!inp) return;
    inp.dataset.profile = t[k] ?? "";
    inp.value = S.tempEdit[k] ?? t[k] ?? "";
    inp.placeholder = t[k] == null ? "profile" : "";
  }
  const hint = t.spool_nozzle || t.spool_bed
    ? ` Spoolman suggests ${t.spool_nozzle ?? "–"}° nozzle and ${t.spool_bed ?? "–"}° bed for this spool.` : "";
  $("#tempNote").textContent = t.filament
    ? `Temperatures from the "${t.filament}" profile. If you change one, the first layer keeps the profile's difference.${hint}`
    : "Pick a filament to see its temperatures.";
}

// =====================================================================
// Presets: named sets of Slice-page settings, kept on the Pi (presets.py)
// =====================================================================
// A preset holds the printer, print profile, filament or spool, copies and
// every option (custom settings with their on/off state, the bed plate,
// changed temperatures, fuzzy skin, first layer height).
async function loadPresets() {
  try { S.presets = await api("/presets"); } catch { S.presets = []; }
}

function wirePresets() {
  $("#savePreset").onclick = async () => {
    const name = (prompt("Name this preset", S.presetName || "") || "").trim();
    if (!name) return;
    if (S.presets.some((p) => p.name === name) && !confirm(`Replace the preset "${name}"?`)) return;
    const opts = readOptions();
    // Fields that are hidden or match the profile aren't in readOptions;
    // keep the fuzzy values anyway so they come back when fuzzy is ticked.
    ["ps_fz_t:fuzzy_thickness", "ps_fz_d:fuzzy_point_distance"].forEach((pair) => {
      const [k, o] = pair.split(":");
      if (opts[o] === undefined && localStorage.getItem(k) !== null) opts[o] = Number(localStorage.getItem(k));
    });
    try {
      await api("/presets", { json: { name, machine: S.machine, process: S.process,
        filament: S.filament, spool: S.spoolId, copies: S.copies, options: opts } });
      S.presetName = name;
      await loadPresets(); renderSlice(); toast(`Saved "${name}"`);
    } catch (e) { toast(e.message, true); }
  };
  document.querySelectorAll(".preset-load").forEach((b) => b.onclick = () => applyPreset(b.dataset.name));
  document.querySelectorAll(".preset-del").forEach((b) => b.onclick = async () => {
    const name = b.dataset.name;
    if (!confirm(`Delete the preset "${name}"?`)) return;
    try {
      await api("/presets/" + encodeURIComponent(name), { method: "DELETE" });
      if (S.presetName === name) S.presetName = null;
      await loadPresets(); renderSlice(); toast(`Deleted "${name}"`);
    } catch (e) { toast(e.message, true); }
  });
}

async function applyPreset(name) {
  const p = S.presets.find((x) => x.name === name);
  if (!p) return;
  const P = S.profiles, missing = [];
  const has = (kind, n) => n && P[kind].some((x) => x.name === n);
  if (has("machine", p.machine)) S.machine = p.machine; else if (p.machine) missing.push("printer");
  if (has("process", p.process)) S.process = p.process; else if (p.process) missing.push("print profile");
  if (p.spool != null && S.spools.some((x) => x.id === p.spool)) { S.spoolId = p.spool; }
  else {
    S.spoolId = null;
    if (has("filament", p.filament)) S.filament = p.filament; else if (p.filament) missing.push("filament");
  }
  if (!(S.upload && S.upload.parts)) S.copies = p.copies || 1;      // a plate of several parts has its own counts
  const o = { ...(p.options || {}) };
  // These four are remembered on the phone rather than per profile.
  const mem = { first_layer_height: "ps_flh", fuzzy_thickness: "ps_fz_t", fuzzy_point_distance: "ps_fz_d" };
  for (const [k, key] of Object.entries(mem)) if (o[k] !== undefined) localStorage.setItem(key, String(o[k]));
  if (o.fuzzy_skin !== undefined) localStorage.setItem("ps_fuzzy", o.fuzzy_skin ? "1" : "0");
  // Temperatures and plate: a preset's changed temperature shows in its box.
  S.tempEdit = {};
  if (o.nozzle_temp !== undefined) S.tempEdit.nozzle = String(o.nozzle_temp);
  if (o.bed_temp !== undefined) S.tempEdit.bed = String(o.bed_temp);
  S.plate = o.bed_type || null;
  S.opts = o;
  S.presetName = name;
  // The custom settings belong to the print profile on the Pi: save them there
  // too, so they're still on the page after the next profile switch.
  if (S.process) await saveCustomFor(S.process, o.free_form || {}, o.free_form_off || {});
  renderSlice();
  toast(missing.length ? `Loaded "${name}", but its ${missing.join(", ")} isn't on the Pi any more`
                       : `Loaded "${name}"`, missing.length > 0);
}

async function saveCustomFor(process, on, off) {
  try { await api("/profiles/options/" + encodeURIComponent(process), { json: { free_form: on, free_form_off: off } }); }
  catch { /* the page still has them; they're saved again on the next slice */ }
}

function remembered(key, fallback) {
  const v = localStorage.getItem(key);
  return v === null ? fallback : v;
}

// One custom setting: on/off box, Orca setting name, value, delete. A
// setting that one of the fields above also sets is replaced by that field
// (the Pi drops it too), and the row says so.
function freeRow(k, v, on) {
  return `<div class="free">
      <div class="row"><input type="checkbox" class="free-on" ${on ? "checked" : ""} aria-label="Use this setting">
        <input class="free-k" placeholder="setting, e.g. seam_position" value="${esc(k)}" style="flex:1">
        <input class="free-v" placeholder="value" value="${esc(v)}" style="flex:1">
        <button class="btn sm danger free-del" aria-label="Delete this setting">✕</button></div>
      <div class="muted small free-note"></div></div>`;
}

// Orca setting names that a field on this page sets, for the notes on rows.
function fieldKeys() {
  const o = readFieldOptions();
  const keys = { curr_bed_type: "Bed plate" };
  if (o.first_layer_height) keys.initial_layer_print_height = "First layer height";
  if ("fuzzy_skin" in o) {
    keys.fuzzy_skin = "Fuzzy skin";
    if (o.fuzzy_skin) { keys.fuzzy_skin_thickness = "Fuzzy thickness"; keys.fuzzy_skin_point_distance = "Fuzzy point distance"; }
  }
  if (o.layer_height) keys.layer_height = "Layer height";
  if ("infill_pct" in o) keys.sparse_infill_density = "Infill";
  if (o.walls) keys.wall_loops = "Walls";
  if ("supports" in o) keys.enable_support = "Supports";
  if ("brim" in o) { keys.brim_type = "Brim"; keys.brim_width = "Brim"; }
  return keys;
}

function wireFreeRows() {
  const update = () => {
    const keys = fieldKeys();
    document.querySelectorAll("#free .free").forEach((row) => {
      const k = row.querySelector(".free-k").value.trim().replace(/-/g, "_");
      const by = keys[k];
      row.querySelector(".free-note").textContent = by ? `Not used: the ${by} field above sets this.` : "";
      row.classList.toggle("off", !row.querySelector(".free-on").checked);
    });
  };
  document.querySelectorAll("#free .free").forEach((row) => {
    if (row.dataset.wired) return;
    row.dataset.wired = "1";
    row.querySelector(".free-del").onclick = async (e) => { e.preventDefault(); row.remove(); await saveCustom(); };
    row.querySelector(".free-on").onchange = async () => { update(); await saveCustom(); };
    row.querySelectorAll("input:not([type=checkbox])").forEach((i) => i.addEventListener("change", async () => { update(); await saveCustom(); }));
  });
  document.querySelectorAll("[data-opt]").forEach((i) => i.addEventListener("change", update));
  update();
}

function readCustom() {
  const on = {}, off = {};
  document.querySelectorAll("#free .free").forEach((row) => {
    const k = row.querySelector(".free-k").value.trim(), v = row.querySelector(".free-v").value.trim();
    if (k) (row.querySelector(".free-on").checked ? on : off)[k] = v;
  });
  return { free_form: on, free_form_off: off };
}

// Custom settings are saved with the print profile right away, so a delete
// or an untick sticks without slicing first.
async function saveCustom() {
  const c = readCustom();
  S.opts = { ...S.opts, ...c };
  try { await api("/profiles/options/" + encodeURIComponent(S.process), { json: c }); }
  catch (e) { toast(e.message, true); }
}

function readFieldOptions() {
  // Collect the options the user set; blank means "use the profile".
  const o = {};
  document.querySelectorAll("[data-opt]").forEach((inp) => {
    const key = inp.dataset.opt;
    if (inp.dataset.kind === "bool") { o[key] = inp.checked; return; }   // on and off are both sent
    if (inp.type === "checkbox") { if (inp.checked) o[key] = true; return; }
    if (inp.dataset.kind === "tri") { if (inp.value !== "") o[key] = inp.value === "1"; return; }
    if (inp.dataset.kind === "plate") { o[key] = inp.value; return; }   // always sent, never left to Orca
    if (inp.disabled) return;
    // A temperature box still showing the profile's own value isn't an override.
    if (inp.dataset.profile !== undefined && inp.value !== "" && Number(inp.value) === Number(inp.dataset.profile)) return;
    if (inp.value !== "") o[key] = Number(inp.value);
  });
  return o;
}

function readOptions() {
  // Ticked custom settings go to the slicer; unticked ones are only kept.
  const o = readFieldOptions();
  const c = readCustom();
  if (Object.keys(c.free_form).length) o.free_form = c.free_form;
  if (Object.keys(c.free_form_off).length) o.free_form_off = c.free_form_off;
  return o;
}

async function startSlice() {
  const btn = $("#go");
  btn.disabled = true;
  S.opts = readOptions();
  try {
    const { job } = await api("/slice", { json: {
      upload_id: S.upload.upload_id, copies: S.copies, parts: S.upload.parts,
      machine: S.machine, process: S.process,
      filament: S.spoolId == null ? S.filament : null, spool_id: S.spoolId,
      options: S.opts,
    }});
    watchJob(job, $("#result"));
  } catch (e) { toast(e.message, true); btn.disabled = false; }
}

// =====================================================================
// A job's progress and result card (used by Slice and Jobs tabs)
// =====================================================================
function watchJob(id, box) {
  clearInterval(S.pollTimer);
  const tick = async () => {
    let job;
    try { job = await api("/jobs/" + id); } catch (e) { box.innerHTML = `<div class="card err">${esc(e.message)}</div>`; return; }
    box.innerHTML = jobCard(job);
    wireJobCard(job, box);
    if (!["queued", "slicing"].includes(job.status)) {
      clearInterval(S.pollTimer);
      const go = $("#go"); if (go) go.disabled = false;
    }
  };
  tick();
  S.pollTimer = setInterval(tick, 2000);   // asks the Pi, never the printer
  box.scrollIntoView({ behavior: "smooth" });
}

function jobCard(job) {
  if (job.status === "queued" || job.status === "slicing") {
    const secs = job.started ? Math.round(Date.now() / 1000 - job.started) : 0;
    return `<div class="card"><b>${job.status === "queued" ? "Waiting for the slicer…" : "Slicing…"}</b>
      <div class="progress"><div></div></div>
      <div class="muted small">${esc(job.model_name)} · ${job.copies} cop${job.copies > 1 ? "ies" : "y"}${secs ? ` · ${secs}s` : ""}</div></div>`;
  }
  if (job.status === "failed") {
    const bad = job.rejected || [];
    return `<div class="card"><b class="err">Slicing failed</b>
      ${bad.length ? `
        <p class="small">OrcaSlicer refused ${bad.length === 1 ? "this setting" : "these settings"} from your profiles
          (usually a value from another slicer that OrcaSlicer doesn't allow):</p>
        <ul class="small">${bad.map((b) => `<li><b>${esc(b.key)}</b>${b.reason ? ` <span class="muted">${esc(b.reason)}</span>` : ""}</li>`).join("")}</ul>
        <button class="btn primary big" data-act="fix">Use OrcaSlicer's default for ${bad.length === 1 ? "it" : "them"} and slice again</button>
        <p class="muted small">This changes the stored profile; the old copy is kept in the Pi's trash folder.</p>`
      : `<p class="err small">${esc(job.error)}</p>`}
      <a class="small" href="/api/jobs/${job.id}/log" target="_blank">Show the slicer's log</a></div>`;
  }
  const st = job.stats || {};
  const asked = job.parts || job.copies;
  const fitNote = st.objects && st.objects < asked
    ? `<p class="warn">${asked} asked, ${st.objects} fit on the plate.</p>` : "";
  const mirrorInfo = job.mirror
    ? `<p class="muted small">${job.mirror.as_is} as is and ${job.mirror.mirrored} mirrored (${
        { x: "left/right", y: "front/back", z: "upside down" }[job.mirror.axis] || job.mirror.axis}).</p>` : "";
  const spoolNote = job.spool_enough === false
    ? `<p class="warn">That spool has ${job.spool.left_g} g left, and this needs ${fmtG(st.grams)}.</p>` : "";
  const warnBox = (job.warnings || []).length
    ? `<details ${job.status === "held" ? "open" : ""}><summary>${job.warnings.length} slicer warning(s)</summary>
         <pre class="small muted">${esc(job.warnings.join("\n"))}</pre></details>` : "";
  const canShare = !!(navigator.canShare && window.File);
  const actions = job.status === "held"
    ? `<p class="warn">Strict mode held this G-code because the slicer warned.</p>
       <button class="btn primary big" data-act="release">Keep it anyway</button>`
    : `<a class="btn primary big" style="display:block;text-align:center;text-decoration:none" href="/api/jobs/${job.id}/download" download="${esc(job.gcode)}">Download G-code</a>
       ${canShare ? `<button class="btn big" data-act="share">Save to…</button>` : ""}
       ${monsterMate() ? `<a class="btn big" style="display:block;text-align:center;text-decoration:none" target="_blank" rel="noopener"
         href="${esc(monsterMate())}/#slicer=${job.id}">Put in a MonsterMate project</a>` : ""}
       ${S.features.printer.ok ? `${S.features.kobra_s1 ? `
         <div data-slots class="small muted">Reading the ACE slots…</div>
         <label class="small"><input type="checkbox" data-level ${localStorage.getItem("ps_level") === "1" ? "checked" : ""}>
           Level the bed first (for Send and print)</label>
         <label class="small"><input type="checkbox" data-flow ${localStorage.getItem("ps_flow") === "1" ? "checked" : ""}>
           Flow calibration first (the printer's own, before the print)</label>
         <label class="small"><input type="checkbox" data-dry ${localStorage.getItem("ps_dry") === "1" ? "checked" : ""}>
           Dry the filament while it prints (ACE dryer, for the print's length)</label>` : ""}
         <div class="row"><button class="btn" style="flex:1" data-act="send">Send to printer</button>
         <button class="btn" style="flex:1" data-act="print">Send and print</button></div>` : ""}`;
  const fixedNote = (job.auto_fixed || []).length
    ? `<p class="muted small">OrcaSlicer refused ${esc([...new Set(job.auto_fixed.map((f) => f.key))].join(", "))} from your profile,
         so it now uses OrcaSlicer's default for ${job.auto_fixed.length === 1 ? "it" : "them"}.</p>` : "";
  // The plate picture (the same drawing the printer's screen shows), and the
  // 3D layer viewer, which runs on the phone (viewer.js).
  const pic = job.preview
    ? `<img class="plate" src="/api/jobs/${job.id}/preview.png" alt="Picture of the sliced plate">` : "";
  return `<div class="card">
      <b class="okc">Sliced</b> <span class="muted small">${esc(job.gcode || "")}</span>
      ${pic}
      <button class="btn big" data-act="view">3D preview, layer by layer</button>
      <div class="stats">
        <div class="stat"><b>${esc(st.time || "–")}</b><span>print time</span></div>
        <div class="stat"><b>${fmtG(st.grams)}</b><span>filament</span></div>
        <div class="stat"><b>${st.objects ?? job.copies}</b><span>on the plate</span></div>
        <div class="stat"><b>${fmtMoney(job.cost)}</b><span>cost</span></div>
      </div>
      ${fixedNote}${mirrorInfo}${fitNote}${spoolNote}${warnBox}${actions}
    </div>`;
}

// MonsterMate's page, which asks for the project and the plate to replace, and
// then fetches the file from here itself. "" when this Pi Slicer knows none.
function monsterMate() {
  const at = S.features.monstermate || "";
  return /^\d+$/.test(at) ? `http://${location.hostname}:${at}` : at;
}

// ACE slot picker for Send and print. The print is fed from the chosen slot
// (the printer's LAN Mode start takes it). It starts on the spool you picked if
// SpoolTag knows its slot, else the first slot holding the print's material.
async function loadSlots(job, box) {
  const el = box.querySelector("[data-slots]");
  if (!el) return;
  let r;
  try { r = await api("/ace"); } catch (e) { r = { ok: false, error: e.message }; }
  const slots = [];
  (r.boxes || []).forEach((b) => (b.slots || []).forEach((sl) => { if (!sl.empty) slots.push({ ...sl, box: b.id }); }));
  if (!r.ok || !slots.length) {
    el.textContent = r.ok ? "The ACE reports no loaded slots, so Send and print uses whatever is in the printer."
                          : `Couldn't read the ACE (${r.error}), so Send and print uses whatever is in the printer.`;
    return;
  }
  const want = ((S.profiles.filament.find((f) => f.name === job.filament) || {}).material || "").toUpperCase();
  const fromSpool = job.spool && job.spool.ace_slot ? slots.find((sl) => sl.index === job.spool.ace_slot - 1) : null;
  const pick = fromSpool || slots.find((sl) => (sl.type || "").toUpperCase() === want) || slots[0];
  el.className = "";
  el.innerHTML = `<label class="small">Feed from ACE slot
    <select data-slot>${slots.map((sl) => `<option value="${sl.index}" data-type="${esc(sl.type)}" data-color="${esc(sl.color)}"
      ${sl === pick ? "selected" : ""}>Slot ${sl.index + 1}: ${esc(sl.type || "unknown")} (#${esc(sl.color)})${sl.loaded ? ", loaded now" : ""}</option>`).join("")}
    </select></label>
    ${want && (pick.type || "").toUpperCase() !== want ? `<div class="warn small">This print was sliced for ${esc(want)}, and no slot holds ${esc(want)}.</div>` : ""}`;
}

function chosenSlot(box) {
  const sel = box.querySelector("[data-slot]");
  if (!sel) return null;
  const o = sel.selectedOptions[0];
  return { index: +o.value, type: o.dataset.type, color: o.dataset.color };
}

function wireJobCard(job, box) {
  // The ACE slot picker is a Kobra S1 part (Settings > Kobra S1 compatibility).
  if (job.status === "done" && S.features.printer.ok && S.features.kobra_s1) loadSlots(job, box);
  box.querySelectorAll("[data-act]").forEach((b) => b.onclick = async () => {
    const act = b.dataset.act;
    try {
      if (act === "view") {
        GcodeViewer.open({ url: `/api/jobs/${job.id}/download`, title: job.model_name, bed: job.bed });
      }
      if (act === "release") { await api(`/jobs/${job.id}/release`, { json: {} }); watchJob(job.id, box); }
      if (act === "fix") {
        const r = await api(`/jobs/${job.id}/fix`, { json: {} });
        toast(`Reset ${r.fixed.map((f) => f.key).join(", ")} to OrcaSlicer's default. Slicing again…`);
        watchJob(r.job, box);
      }
      if (act === "share") {
        // Android's share sheet with the file attached: hand it to Files, a USB drive app, etc.
        const blob = await (await fetch(`/api/jobs/${job.id}/download`)).blob();
        const file = new File([blob], job.gcode, { type: "application/octet-stream" });
        if (navigator.canShare({ files: [file] })) await navigator.share({ files: [file], title: job.gcode });
        else location.href = `/api/jobs/${job.id}/download`;
      }
      if (act === "send") { await api(`/jobs/${job.id}/send`, { json: { start: false } }); toast("Sent to the printer"); }
      if (act === "print") {
        // The leveling box is remembered on this phone for next time.
        const level = !!(box.querySelector("[data-level]") || {}).checked;
        const dry = !!(box.querySelector("[data-dry]") || {}).checked;
        const flow = !!(box.querySelector("[data-flow]") || {}).checked;
        localStorage.setItem("ps_flow", flow ? "1" : "0");
        localStorage.setItem("ps_level", level ? "1" : "0");
        localStorage.setItem("ps_dry", dry ? "1" : "0");
        const extras = [level ? "leveling the bed first" : "without leveling", flow ? "running flow calibration" : "",
                        dry ? "drying the filament as it prints" : ""]
          .filter(Boolean).join(", ");
        const q = S.features.kobra_s1 ? `Send this to the printer and start printing now, ${extras}?`
                                      : "Send this to the printer and start printing now?";
        if (!confirm(q)) return;
        b.disabled = true;
        try {
          const slot = chosenSlot(box);
          const r = await api(`/jobs/${job.id}/send`, { json: S.features.kobra_s1
            ? { start: true, level, flow, dry, slot } : { start: true } });
          let msg = level && S.features.kobra_s1 ? "Sent. The printer levels the bed, then prints" : "Sent. The print is starting";
          msg += r.lan && slot ? ` from ACE slot ${slot.index + 1}.` : ".";
          if (r.dry) msg += ` The ACE is drying at ${r.dry.temp}°C for ${Math.floor(r.dry.minutes / 60)}h ${r.dry.minutes % 60}m.`;
          if (r.dry_error) toast(`${msg} The dryer didn't start: ${r.dry_error}`, true);
          else toast(msg);
        } finally { b.disabled = false; }
      }
    } catch (e) { if (e.name !== "AbortError") toast(e.message, true); }
  });
}

// =====================================================================
// Jobs tab
// =====================================================================
async function renderJobs() {
  const el = $("#tab-jobs");
  el.innerHTML = `<div class="muted">Loading…</div>`;
  let rows = [];
  try { rows = (await api("/jobs")).filter((j) => !j.test_for); } catch (e) { el.innerHTML = `<p class="err">${esc(e.message)}</p>`; return; }
  if (!rows.length) { el.innerHTML = `<div id="dryer"></div><div class="card muted">No slices yet.</div>`; renderDryer(); return; }
  el.innerHTML = `<div id="dryer"></div><div class="card list">${rows.map((j) => `
      <div class="item" data-id="${j.id}">
        <div class="row between"><b>${esc(j.model_name)}</b><span class="small ${j.status === "failed" ? "err" : "muted"}">${esc(j.status)}</span></div>
        <div class="muted small">${j.copies} cop${j.copies > 1 ? "ies" : "y"} · ${esc(j.process)} · ${esc((j.created || "").replace("T", " "))}</div>
      </div>`).join("")}</div><div id="jobDetail"></div>`;
  el.querySelectorAll(".item").forEach((it) => it.onclick = () => watchJob(it.dataset.id, $("#jobDetail")));
  renderDryer();
}

// ACE dryer card (top of the Jobs tab). Talks to the printer's LAN Mode
// through the Pi (app/ace.py). Shown only when a printer address is set.
async function renderDryer() {
  const box = $("#dryer");
  if (!box || !S.features.printer.configured || !S.features.kobra_s1) return;
  box.innerHTML = `<div class="card"><b>ACE dryer</b> <span class="muted small">checking…</span></div>`;
  let r;
  try { r = await api("/ace"); } catch (e) { r = { ok: false, error: e.message, boxes: [] }; }
  if (!r.ok) {
    box.innerHTML = `<div class="card"><b>ACE dryer</b><p class="muted small">${esc(r.error)}</p>
      <button class="btn sm" id="dryRetry">Try again</button></div>`;
    $("#dryRetry").onclick = renderDryer;
    return;
  }
  const hm = (m) => m == null ? "" : `${Math.floor(m / 60)}h ${m % 60}m`;
  const presets = r.presets || {};
  box.innerHTML = r.boxes.map((b) => {
    const name = r.boxes.length > 1 ? `ACE ${b.id + 1}` : "ACE dryer";
    if (b.drying) {
      return `<div class="card"><b>${name}</b> <span class="okc small">drying</span>
        <p class="small">${b.target_temp}°C, ${hm(b.remain_time)} left of ${hm(b.duration)}. Now ${b.temp ?? "–"}°C inside.</p>
        <button class="btn danger" data-dry-stop="${b.id}">Stop drying</button></div>`;
    }
    // Start with the preset for the first material loaded in this unit.
    const mat = (b.materials || []).find((m) => presets[m]) || "PLA";
    const [t, mins] = presets[mat] || [45, 240];
    return `<div class="card"><b>${name}</b> <span class="muted small">idle · ${b.temp ?? "–"}°C inside</span>
      <div class="chips" style="margin:8px 0">${Object.keys(presets).map((m) =>
        `<button class="chip ${m === mat ? "on" : ""}" data-dry-mat="${m}" data-box="${b.id}">${m}</button>`).join("")}</div>
      <div class="grid2">
        <label>Temperature (°C, up to ${b.max_temp})<input type="number" id="dryT${b.id}" min="35" max="${b.max_temp}"
          value="${Math.min(t, b.max_temp)}"></label>
        <label>Hours<input type="number" id="dryH${b.id}" min="0.5" max="24" step="0.5" value="${mins / 60}"></label>
      </div>
      <button class="btn primary" data-dry-start="${b.id}" data-model="${b.model_id ?? ""}">Start drying</button></div>`;
  }).join("") || `<div class="card muted">No ACE unit reported by the printer.</div>`;

  box.querySelectorAll("[data-dry-mat]").forEach((c) => c.onclick = () => {
    const id = c.dataset.box, [t, mins] = presets[c.dataset.dryMat];
    const tIn = $("#dryT" + id);
    tIn.value = Math.min(t, +tIn.max); $("#dryH" + id).value = mins / 60;
    box.querySelectorAll(`[data-dry-mat][data-box="${id}"]`).forEach((x) => x.classList.toggle("on", x === c));
  });
  box.querySelectorAll("[data-dry-start]").forEach((b) => b.onclick = async () => {
    const id = +b.dataset.dryStart;
    const temp = +$("#dryT" + id).value, minutes = Math.round(+$("#dryH" + id).value * 60);
    b.disabled = true;
    try {
      const res = await api("/ace/dry", { json: { box: id, temp, minutes, model_id: b.dataset.model || null } });
      toast(`Drying at ${res.temp}°C for ${hm(res.minutes)}`);
    } catch (e) { toast(e.message, true); }
    setTimeout(renderDryer, 2500);
  });
  box.querySelectorAll("[data-dry-stop]").forEach((b) => b.onclick = async () => {
    b.disabled = true;
    try { await api("/ace/dry", { json: { box: +b.dataset.dryStop, stop: true } }); toast("Drying stopped"); }
    catch (e) { toast(e.message, true); }
    setTimeout(renderDryer, 2500);
  });
}

// =====================================================================
// Profiles tab
// =====================================================================
async function renderProfiles() {
  const el = $("#tab-profiles");
  await loadProfiles();
  const P = S.profiles;
  const section = (kind, title) => `
    <h2>${title}</h2>
    <div class="card list">${P[kind].length ? P[kind].map((p) => `
      <div class="item">
        <div class="row between">
          <b>${esc(p.label)}${P.defaults[kind] === p.name ? ' <span class="pill">default</span>' : ""}</b>
          <span class="small">${p.tested ? (p.tested.ok ? '<span class="okc">tested</span>'
            : p.tested.ok === null ? '<span class="muted">testing…</span>' : '<span class="err">test failed</span>') : ""}</span>
        </div>
        ${p.note ? `<div class="muted small">${esc(p.note)}</div>` : ""}
        ${p.tested && p.tested.ok === false ? `<div class="err small">${esc(p.tested.message)}</div>
          <div class="row" style="margin-top:6px">
          ${(p.tested.rejected || []).length && p.tested.job ? `
            <button class="btn sm" data-fixjob="${esc(p.tested.job)}">Use OrcaSlicer's default for ${esc(p.tested.rejected.join(", "))}</button>` : ""}
            <button class="btn sm" data-retest="${kind}" data-n="${esc(p.name)}">Test again</button>
            ${p.tested.job ? `<a class="small" href="/api/jobs/${esc(p.tested.job)}/log" target="_blank">Slicer log</a>` : ""}</div>` : ""}
        ${(p.reset_to_default || []).length ? `<div class="muted small">Using OrcaSlicer's default for: ${esc(p.reset_to_default.join(", "))}</div>` : ""}
        <div class="row" style="margin-top:8px">
          <button class="btn sm" data-a="rename" data-k="${kind}" data-n="${esc(p.name)}">Rename</button>
          <button class="btn sm" data-a="note" data-k="${kind}" data-n="${esc(p.name)}">Note</button>
          ${P.defaults[kind] !== p.name ? `<button class="btn sm" data-a="default" data-k="${kind}" data-n="${esc(p.name)}">Make default</button>` : ""}
          <button class="btn sm danger" data-a="delete" data-k="${kind}" data-n="${esc(p.name)}">Delete</button>
        </div>
      </div>`).join("") : `<div class="muted">None yet.</div>`}</div>`;

  el.innerHTML = `
    <div class="card">
      <b>Add profiles</b>
      <p class="muted small">Export presets from OrcaSlicer or Anycubic Slicer Next (a preset .json, or a bundle .zip),
        then upload them here. Each new profile gets a quick test slice.</p>
      <label class="pick"><input type="file" id="presetFile">
        <b>Upload presets</b><span>.json, .zip, .orca_printer, .anycubic_printer, .anycubic_filament …</span></label>
      <label><input type="checkbox" id="replace"> Replace profiles with the same name</label>
      <label><input type="checkbox" id="asBase"> Keep everything in this file as parents only (show none of it)</label>
      <p class="muted small">A file with presets for many printers (like a slicer's zipped built-in Anycubic folder)
        asks which printer you have. Order doesn't matter: presets waiting on a parent finish when it arrives.</p>
      <div id="report"></div>
    </div>
    <div class="card"><details ${P.machine.length ? "" : "open"}>
      <summary><b>${P.machine.length ? "Add a printer from OrcaSlicer's list" : "Or pick your printer from OrcaSlicer's list"}</b></summary>
      <p class="muted small">Adds the printer with OrcaSlicer's own print profiles for it and generic filaments.
        The first time, the Pi downloads them from OrcaSlicer on GitHub, so it needs internet.</p>
      <input id="printerSearch" placeholder="Search a brand, e.g. Voron, Qidi, Sovol">
      <div id="printerList" class="list small"></div></details></div>
    ${P.machine.length > 1 ? `
      <div class="card"><b>Tidy up</b>
        <p class="muted small">Tick the printer(s) you have. Built-in printers you don't tick, and built-in print and
          filament profiles that aren't for the ticked ones, move to the trash on the Pi. Presets you made yourself always stay.</p>
        <div id="tidyList" class="list small" style="max-height:40vh;overflow:auto">${P.machine.map((m) =>
          `<label class="item" style="display:flex;gap:10px;align-items:center;color:var(--text)">
             <input type="checkbox" value="${esc(m.name)}" ${P.defaults.machine === m.name ? "checked" : ""}>${esc(m.label)}</label>`).join("")}</div>
        <button class="btn big" id="tidy">Keep only these printers' profiles</button>
      </div>` : ""}
    ${section("process", "Print profiles")}
    ${section("filament", "Filament profiles")}
    ${section("machine", "Printers")}`;

  // Upload, step 1: look inside the file. If it holds presets for several
  // printers (a slicer's built-in folder, a big bundle), ask which printers you
  // have, so only presets for those become choices. Everything else is kept
  // quietly as parents for your own presets.
  $("#presetFile").onchange = async (e) => {
    const f = e.target.files[0];
    if (!f) return;
    $("#report").innerHTML = `<p class="muted">Reading ${esc(f.name)}…</p>`;
    let info;
    try {
      const fd = new FormData();
      fd.append("file", f);
      const r = await fetch("/api/profiles/inspect", { method: "POST", body: fd });
      info = await r.json();
      if (!r.ok) throw new Error(info.detail || "Couldn't read that file");
    } catch (err) { $("#report").innerHTML = `<p class="err">${esc(err.message)}</p>`; return; }
    if (info.printers.length >= 2 && !$("#asBase").checked) showPrinterPicker(f, info);
    else uploadPresets(f, null);
  };

  // Tidy up presets that were imported for printers you don't have.
  if ($("#tidy")) $("#tidy").onclick = async () => {
    const keep = [...document.querySelectorAll("#tidyList input:checked")].map((c) => c.value);
    if (!keep.length) { toast("Tick the printer(s) you have", true); return; }
    try {
      const dry = await api("/profiles/prune", { json: { printers: keep, dry_run: true } });
      const w = dry.would_remove;
      if (!w.machine && !w.process && !w.filament) { toast("Nothing to tidy: everything fits those printers"); return; }
      if (!confirm(`Move ${w.machine} printer, ${w.process} print and ${w.filament} filament profiles to the trash on the Pi? ` +
                   `They stay available as parents, and the trash can be restored by hand.`)) return;
      const done = await api("/profiles/prune", { json: { printers: keep, dry_run: false } });
      toast(`Tidied: ${done.removed.machine + done.removed.process + done.removed.filament} profiles moved to the trash`);
      renderProfiles();
    } catch (err) { toast(err.message, true); }
  };

  // Fix a profile whose test slice hit settings OrcaSlicer refuses.
  el.querySelectorAll("[data-fixjob]").forEach((b) => b.onclick = async () => {
    try {
      const r = await api(`/jobs/${b.dataset.fixjob}/fix`, { json: {} });
      toast(`Reset ${r.fixed.map((f) => f.key).join(", ")}. Testing again…`);
      setTimeout(renderProfiles, 4000);
    } catch (e) { toast(e.message, true); }
  });

  el.querySelectorAll("[data-retest]").forEach((b) => b.onclick = async () => {
    try {
      await api("/profiles/retest", { json: { kind: b.dataset.retest, name: b.dataset.n } });
      toast("Testing again…");
      setTimeout(renderProfiles, 5000);
    } catch (e) { toast(e.message, true); }
  });

  el.querySelectorAll("[data-a]").forEach((b) => b.onclick = async () => {
    const kind = b.dataset.k, name = b.dataset.n, a = b.dataset.a;
    try {
      if (a === "rename") {
        const label = prompt("Button name for this profile", name);
        if (label == null) return;
        await api("/profiles/update", { json: { kind, name, label } });
      } else if (a === "note") {
        const note = prompt("Short note (e.g. 0.12 layers, 5 walls)", "");
        if (note == null) return;
        await api("/profiles/update", { json: { kind, name, note } });
      } else if (a === "default") {
        await api("/profiles/update", { json: { kind, name, make_default: true } });
      } else if (a === "delete") {
        if (!confirm(`Delete "${name}"? It moves to the trash folder on the Pi.`)) return;
        await api("/profiles/delete", { json: { kind, name } });
      }
      renderProfiles();
    } catch (e) { toast(e.message, true); }
  });

  if ($("#printerSearch")) {
    // OrcaSlicer 2.5+: pick a brand, then its printer. Older Orca: one list.
    let all = [], vendor = "";
    try { all = await api("/printers/bundled"); } catch (e) { all = { error: e.message }; }
    const add = async (name, v, el) => {
      el.textContent = `Adding ${name}… (downloading OrcaSlicer's profiles the first time)`;
      try {
        const r = await api("/printers/bundled", { json: { name, vendor: v || "" } });
        const kinds = (k) => r.added.filter((a) => a.kind === k).length;
        toast(`Added ${name}: ${kinds("process")} print and ${kinds("filament")} filament profiles`);
        await loadProfiles(); renderProfiles();
      } catch (e) { toast(e.message, true); draw(); }
    };
    const draw = async () => {
      const q = $("#printerSearch").value.toLowerCase();
      const list = $("#printerList");
      if (all.error) { list.innerHTML = `<p class="err">${esc(all.error)}</p>`; return; }
      if (Array.isArray(all)) {                       // older OrcaSlicer: all printers at once
        const hits = all.filter((p) => (p.vendor + " " + p.name).toLowerCase().includes(q)).slice(0, 30);
        list.innerHTML = hits.length ? hits.map((p) =>
          `<div class="item" data-n="${esc(p.name)}">${esc(p.name)} <span class="muted">${esc(p.vendor)}</span></div>`).join("")
          : `<p class="muted">${all.length ? "No match" : "OrcaSlicer's printer list isn't available"}</p>`;
        list.querySelectorAll(".item").forEach((it) => it.onclick = () => add(it.dataset.n, "", it));
        return;
      }
      if (!vendor) {                                  // step 1: the brand
        const hits = all.vendors.filter((v) => v.toLowerCase().includes(q));
        list.innerHTML = hits.length ? hits.map((v) => `<div class="item" data-v="${esc(v)}">${esc(v)}</div>`).join("")
          : `<p class="muted">${all.vendors.length ? "No match" : "OrcaSlicer's printer list isn't available"}</p>`;
        list.querySelectorAll(".item").forEach((it) => it.onclick = () => {
          vendor = it.dataset.v; $("#printerSearch").value = ""; $("#printerSearch").placeholder = `Search ${vendor} printers`; draw();
        });
        return;
      }
      list.innerHTML = `<p class="muted">Loading ${esc(vendor)}'s printers…</p>`;
      let printers = [];
      try { printers = await api("/printers/bundled?vendor=" + encodeURIComponent(vendor)); }
      catch (e) { list.innerHTML = `<p class="err">${esc(e.message)}</p>`; return; }
      const hits = printers.filter((p) => p.name.toLowerCase().includes($("#printerSearch").value.toLowerCase()));
      list.innerHTML = `<div class="item muted" data-back>← All brands</div>` + (hits.length
        ? hits.map((p) => `<div class="item" data-n="${esc(p.name)}">${esc(p.name)}</div>`).join("") : `<p class="muted">No match</p>`);
      list.querySelector("[data-back]").onclick = () => {
        vendor = ""; $("#printerSearch").value = ""; $("#printerSearch").placeholder = "Search a brand, e.g. Voron, Qidi, Sovol"; draw();
      };
      list.querySelectorAll("[data-n]").forEach((it) => it.onclick = () => add(it.dataset.n, vendor, it));
    };
    $("#printerSearch").oninput = draw;
    draw();
  }
}

// Upload, step 2 (only for files with several printers): pick yours.
function showPrinterPicker(file, info) {
  const yours = new Set(info.yours || []);
  const c = info.counts;
  $("#report").innerHTML = `
    <div class="card">
      <b>Which printer(s) do you have?</b>
      <p class="muted small">This file has ${c.machine} printer, ${c.process} print and ${c.filament} filament presets.
        Only the ones for the printers you tick will show up. The rest are kept out of sight as parents.</p>
      <input id="pickSearch" placeholder="Search, e.g. Kobra S1 0.4">
      <div id="pickList" class="list small" style="max-height:45vh;overflow:auto"></div>
      <button class="btn primary big" id="pickGo">Import for the ticked printers</button>
      <button class="btn big" id="pickAll">Import everything</button>
    </div>`;
  const ticked = new Set(info.printers.filter((p) => yours.has(p.name)).map((p) => p.name));
  const draw = () => {
    const q = $("#pickSearch").value.toLowerCase();
    $("#pickList").innerHTML = info.printers
      .filter((p) => (p.name + " " + p.model).toLowerCase().includes(q))
      .map((p) => `<label class="item" style="display:flex;gap:10px;align-items:center;color:var(--text)">
          <input type="checkbox" value="${esc(p.name)}" ${ticked.has(p.name) ? "checked" : ""}>
          <span>${esc(p.name)}${p.nozzle ? ` <span class="muted">· ${esc(p.nozzle)} mm nozzle</span>` : ""}</span></label>`).join("")
      || `<p class="muted">No match</p>`;
    $("#pickList").querySelectorAll("input").forEach((cb) => cb.onchange = () => {
      cb.checked ? ticked.add(cb.value) : ticked.delete(cb.value);
    });
  };
  $("#pickSearch").oninput = draw;
  draw();
  $("#pickGo").onclick = () => {
    if (!ticked.size) { toast("Tick at least one printer", true); return; }
    uploadPresets(file, [...ticked]);
  };
  $("#pickAll").onclick = () => uploadPresets(file, null);
}

async function uploadPresets(file, printers) {
  const fd = new FormData();
  fd.append("file", file);
  fd.append("replace", $("#replace").checked ? "true" : "false");
  fd.append("as_base", $("#asBase").checked ? "true" : "false");
  if (printers) fd.append("printers", JSON.stringify(printers));
  $("#report").innerHTML = `<p class="muted">Uploading…</p>`;
  try {
    const r = await fetch("/api/profiles/upload", { method: "POST", body: fd });
    const rep = await r.json();
    if (!r.ok) throw new Error(rep.detail || "Upload failed");
    $("#report").innerHTML = uploadReport(rep);
    setTimeout(renderProfiles, 4000);     // test slices finish in the background
  } catch (err) { $("#report").innerHTML = `<p class="err">${esc(err.message)}</p>`; }
}

function uploadReport(r) {
  const parts = [];
  if (r.added.length) parts.push(`<p class="okc">Added: ${r.added.map((a) => esc(a.name)).join(", ")}</p>`);
  if (r.bases.length) parts.push(`<p class="muted small">Kept as base profiles: ${r.bases.length}</p>`);
  if (r.hidden) parts.push(`<p class="muted small">Kept out of sight (other printers): ${r.hidden}</p>`);
  if (r.exists.length) parts.push(`<p class="warn">Already in the library (tick Replace to update): ${r.exists.map((a) => esc(a.name)).join(", ")}</p>`);
  r.skipped.forEach((s) => parts.push(`<p class="err small">${esc(s.name)}: ${esc(s.reason)}</p>`));
  (r.tests || []).filter((t) => t.note).forEach((t) => parts.push(`<p class="muted small">${esc(t.name)}: ${esc(t.note)}</p>`));
  if ((r.tests || []).some((t) => t.job)) parts.push(`<p class="muted small">Test slices are running; results show here in a moment.</p>`);
  return parts.join("") || `<p class="muted">Nothing new in that file.</p>`;
}

// =====================================================================
// Settings tab
// =====================================================================
async function renderSettings() {
  const el = $("#tab-settings");
  el.innerHTML = `<div class="muted">Loading…</div>`;
  let s;
  try { s = await api("/settings"); } catch (e) { el.innerHTML = `<p class="err">${esc(e.message)}</p>`; return; }
  const f = s.features;
  const status = (x) => !x.configured ? `<span class="muted">off</span>` : x.ok ? `<span class="okc">connected</span>` : `<span class="err">not reachable</span>`;
  el.innerHTML = `
    <div class="card">
      <b>Spoolman</b> <span class="small">${status(f.spoolman)}</span>
      <p class="muted small">Optional. Lets you pick a spool for each slice. Leave empty if you don't use Spoolman.</p>
      <div class="row"><input id="sm" placeholder="http://192.168.1.10:7912" value="${esc(s.settings.spoolman_url)}" style="flex:1">
        <button class="btn sm" data-test="spoolman">Test</button></div>
    </div>
    <div class="card">
      <b>Printer (Moonraker)</b> <span class="small">${status(f.printer)}</span>
      <p class="muted small">Optional. For Send to printer on any printer with Moonraker (Klipper printers such as
        Qidi, Sovol, Voron and InfiMech, or Rinkhals on an Anycubic). Moonraker usually uses port 7125.
        Leave empty to just download the G-code.</p>
      <div class="row"><input id="mr" placeholder="http://192.168.1.20:7125" value="${esc(s.settings.moonraker_url)}" style="flex:1">
        <button class="btn sm" data-test="moonraker">Test</button></div>
      <label>Moonraker API key <span class="small muted">${s.settings.moonraker_api_key ? "set" : "none"}</span></label>
      <input id="mrkey" type="password" placeholder="Only if your Moonraker asks for one">
      <p class="muted small">Leave empty to keep it. Type a single space to remove it.</p>
    </div>
    <div class="card">
      <label class="row" style="margin:0;color:var(--text)"><input type="checkbox" id="kobra" ${s.settings.kobra_s1 ? "checked" : ""}>
        <b>Anycubic Kobra S1 compatibility</b></label>
      <p class="muted small">For a Kobra S1 with Rinkhals: the ACE slot picker and dryer (Anycubic LAN Mode), and
        "Level the bed first" and flow calibration for Send and print. Leave it off for any other printer.</p>
      ${s.settings.kobra_s1 ? `
        <label>Printer SSH password <span class="small muted">${s.settings.printer_ssh_password ? "set" : "Rinkhals standard"}</span></label>
        <input id="sshpw" type="password" placeholder="Printer SSH password">
        <p class="muted small">Only for leveling and flow calibration. Leave empty to use Rinkhals' standard login.
          Type a single space to go back to it.</p>` : ""}
    </div>
    <div class="card">
      <b>MonsterMate</b> <span class="small">${f.monstermate ? `<span class="okc">${s.settings.monstermate_url ? "set" : "found"}</span>` : `<span class="muted">off</span>`}</span>
      <p class="muted small">Optional. Adds "Put in a MonsterMate project" to every finished slice. On the same machine
        it's found by itself. Otherwise enter the address of its page here.</p>
      <input id="mm" placeholder="${f.monstermate && !s.settings.monstermate_url ? esc(monsterMate()) : "http://192.168.1.10:8095"}" value="${esc(s.settings.monstermate_url)}">
    </div>
    <div class="card">
      <b>Password</b> <span class="small muted">${s.settings.app_password ? "set" : "off"}</span>
      <p class="muted small">Optional. Leave empty to keep the current setting. Type a single space to remove it.</p>
      <input id="pw" type="password" placeholder="New password">
    </div>
    <button class="btn primary big" id="save">Save</button>
    ${window.PiSlicerNative ? `<button class="btn big" id="appSetup">App setup (Pi address)</button>` : ""}
    <p class="muted small" style="margin-top:16px">Pi Slicer ${esc(s.version)} · OrcaSlicer ${esc(s.orca || "not found")}${
      window.PiSlicerNative ? ` · Android app ${esc(window.PiSlicerNative.version())}` : ""}</p>`;
  // Inside the Android app: reopen its setup screen (to change the Pi's address).
  if ($("#appSetup")) $("#appSetup").onclick = () => window.PiSlicerNative.openSetup();

  el.querySelectorAll("[data-test]").forEach((b) => b.onclick = async () => {
    const url = b.dataset.test === "spoolman" ? $("#sm").value : $("#mr").value;
    b.textContent = "…";
    try {
      const r = await api("/settings/test", { json: { kind: b.dataset.test, url } });
      b.textContent = r.ok ? "✓" : "✗";
      toast(r.ok ? "It answered" : "No answer from that address", !r.ok);
    } catch (e) { b.textContent = "Test"; toast(e.message, true); }
  });
  $("#save").onclick = async () => {
    const body = { spoolman_url: $("#sm").value, moonraker_url: $("#mr").value, monstermate_url: $("#mm").value };
    const pw = $("#pw").value;
    if (pw) body.app_password_new = pw.trim();
    const sshpw = $("#sshpw") ? $("#sshpw").value : "";
    if (sshpw) body.printer_ssh_password_new = sshpw.trim();
    const key = $("#mrkey").value;
    if (key) body.moonraker_api_key_new = key.trim();
    body.kobra_s1 = $("#kobra").checked;
    try { await api("/settings", { json: body }); toast("Saved"); await refreshFeatures(); renderSettings(); }
    catch (e) { toast(e.message, true); }
  };
}

boot();
