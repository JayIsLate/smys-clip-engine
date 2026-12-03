/* SMYS app — renders the six steps from /api/ep/<name>. No framework. */
const $ = (s, r = document) => r.querySelector(s);
const h = (s) => String(s ?? "").replace(/[&<>"]/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));
const ts = (s) => { if (s == null) return "--"; const m = Math.floor(s / 60), x = (s % 60).toFixed(1).padStart(4, "0"); return `${String(m).padStart(2, "0")}:${x}`; };
const gb = (b) => b > 9e8 ? (b / 1e9).toFixed(1) + " GB" : (b / 1e6).toFixed(0) + " MB";
let EP = null, STATE = null, POLL = null, showVer = "captioned", showFmt = "9x16", OPEN_SETS = null;

async function api(path, body) {
  const r = await fetch("/api" + path, body ? {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)} : {});
  if (!r.ok) { toast((await r.text()).slice(0, 200)); throw new Error(path); }
  return r.json();
}
function toast(msg) { const t = $("#toast"); t.textContent = msg; t.classList.add("on"); clearTimeout(t._t); t._t = setTimeout(() => t.classList.remove("on"), 2600); }
let MORE_N = 4, MORE_BRIEF = "";
// carousel: which of the two rendered versions is on screen (text = captions only, highlight = every line on a box), and the colour being picked
let CAR_VIEW = "highlight", HL_PICK = null;
try { CAR_VIEW = localStorage.getItem("smys.carview") === "text" ? "text" : "highlight"; } catch {}
function applyCarView() { ((STATE || {}).sets || []).forEach(x => { x._any = x._any || x.slides; const v = (x.versions || {})[CAR_VIEW] || []; x.slides = v.length ? v : (CAR_VIEW === "text" && ((x.versions || {}).highlight || []).length ? [] : x._any); }); }
function hlBar(s, busyNow) {
  const saved = (s.highlight || "#0000F0").toUpperCase(); const cur = (HL_PICK || saved).toUpperCase(); const dirty = cur !== saved;
  return `<div class="hlbar"><span class="kbd">Version</span><span class="seg"><button data-carview="text" aria-pressed="${CAR_VIEW === "text"}" title="captions only — no box behind the text">Text only</button><button data-carview="highlight" aria-pressed="${CAR_VIEW === "highlight"}" title="every line on a highlight box">Highlighted</button></span>
    <span class="kbd" style="margin-left:14px">Highlight colour</span><input type="color" id="hlColor" value="${h(cur.toLowerCase())}" title="pick the highlight colour"><input id="hlHex" class="fix" style="width:92px" maxlength="7" value="${h(cur)}" spellcheck="false">
    <button class="btn sm ${dirty ? "primary" : "quiet"}" id="hlApply" ${busyNow ? "disabled" : ""}>${dirty ? "Save colour &amp; re-render" : "Re-render with this colour"}</button>${saved !== (s.highlight_default || "#0000F0").toUpperCase() || dirty ? `<button class="btn sm quiet" id="hlReset" title="back to the house blue">Reset</button>` : ""}
    <span class="kbd">both versions are written on every render: carousel/text and carousel/highlight</span></div>`;
}
function wireHl(s) {
  document.querySelectorAll("[data-carview]").forEach(b => b.onclick = () => { CAR_VIEW = b.dataset.carview; try { localStorage.setItem("smys.carview", CAR_VIEW); } catch {} applyCarView(); render(STATE); if (GAL) { const st = STATE.sets.find(x => x.id === GAL.set.id); if (st && st.slides.length) { GAL.set = st; GAL.i = Math.min(GAL.i, st.slides.length - 1); drawGallery(); } else closeGallery(); } });
  const col = $("#hlColor"), hex = $("#hlHex"); if (!col) return;
  const ok = v => /^#[0-9a-f]{6}$/i.test(v);
  const mark = () => { const d = (HL_PICK || "").toUpperCase() !== (s.highlight || "#0000F0").toUpperCase() && !!HL_PICK; const b = $("#hlApply"); b.className = `btn sm ${d ? "primary" : "quiet"}`; b.innerHTML = d ? "Save colour &amp; re-render" : "Re-render with this colour"; };
  col.oninput = () => { HL_PICK = col.value.toUpperCase(); hex.value = HL_PICK; mark(); };
  hex.oninput = () => { let v = hex.value.trim(); if (v && v[0] !== "#") v = "#" + v; if (ok(v)) { HL_PICK = v.toUpperCase(); col.value = v.toLowerCase(); mark(); } };
  $("#hlApply").onclick = async () => { const v = (HL_PICK || hex.value || "").trim(); if (!ok(v)) { toast("colour must look like #RRGGBB"); return; }
    const r = await api(`/ep/${EP}/highlight`, {color: v}); HL_PICK = null; toast(`highlight ${r.highlight} — re-rendering`); await run("carousel"); await refresh(); };
  if ($("#hlReset")) $("#hlReset").onclick = async () => { const r = await api(`/ep/${EP}/highlight`, {color: ""}); HL_PICK = null; toast(`highlight back to ${r.highlight} — re-rendering`); await run("carousel"); await refresh(); };
}
async function run(step) { await api(`/ep/${EP}/run`, {step}); toast(`started ${step}`); poll(true); }

// ----------------------------------------------------------------------------- episodes
async function loadEpisodes() {
  const eps = await api("/episodes");
  $("#epcount").textContent = eps.length + " on drive";
  $("#eplist").innerHTML = eps.map(e => `<button class="ep" data-name="${h(e.name)}" aria-current="${e.name === EP}">
    <span class="row"><b>${h(e.number)}</b><span>${e.running ? "running…" : h(e.status)}</span></span><span class="t">${h(e.guest)}</span><span class="m">episodes/${h(e.name)}</span></button>`).join("");
  $("#eplist").querySelectorAll(".ep").forEach(b => b.onclick = () => select(b.dataset.name));
  if (!EP && eps.length) select(localStorage.getItem("smys.ep") && eps.some(e => e.name === localStorage.getItem("smys.ep")) ? localStorage.getItem("smys.ep") : eps[0].name);
  return eps;
}
async function select(name) { EP = name; try { localStorage.setItem("smys.ep", name); } catch {} await refresh(); loadEpisodes(); }

async function refresh() {
  if (!EP) return;
  STATE = await api(`/ep/${EP}`); applyCarView();
  const playing = [...document.querySelectorAll("video")].some(v => !v.paused && !v.ended);
  if (playing) { $("#clock").title = "paused refresh while a video plays"; }   // never redraw under a playing video
  else { render(STATE); if (MODAL) drawClipModal(); }
  const anyRun = Object.values(STATE.jobs || {}).some(x => x.running) || (STATE.job && STATE.job.running);
  const justDone = Object.values(STATE.jobs || {}).some(x => x.finished && (Date.now() / 1000 - x.finished) < 50);
  if (anyRun || justDone) poll(); else { clearTimeout(POLL); POLL = null; }
}
function poll(force) { if (POLL && !force) return; clearTimeout(POLL); POLL = setTimeout(async () => { POLL = null; await refresh(); loadEpisodes(); }, 2500); }

// ----------------------------------------------------------------------------- render
// ---- Look: per-episode grade (exposure / contrast / saturation / warmth / tint), previewed on a master frame, applied at render
const LOOK_SLIDERS = [["exposure", "Exposure", -1, 1, 0.02], ["contrast", "Contrast", 0.6, 1.4, 0.01], ["saturation", "Saturation", 0, 2, 0.02], ["temperature", "Warmth", -1, 1, 0.02], ["tint", "Tint", -1, 1, 0.02]];
let LOOK = null, LOOK_T = null, LOOK_TIMER = null;
function lookPanel(s) {
  const lk = LOOK || s.look || {};
  const neutral = !lk.lut && LOOK_SLIDERS.every(([k, , , , , d]) => Math.abs((lk[k] ?? (k === "contrast" || k === "saturation" ? 1 : 0)) - (k === "contrast" || k === "saturation" ? 1 : 0)) < 1e-3);
  return `<div class="look"><div class="lookhead"><span class="k">Look</span><span class="kbd">${neutral ? "neutral — footage as shot" : "applied to every clip and carousel frame on the next render"}</span></div>
    <div class="lookbody"><div class="sliders"><label><span>LUT</span><select data-look-lut><option value="">none</option>${(s.luts || []).map(l => `<option value="${h(l)}" ${lk.lut === l ? "selected" : ""}>${h(l)}</option>`).join("")}</select><b class="kbd" title="drop .cube files into episodes/${h(s.name)}/in/look/ or _toolkit/luts/">.cube</b></label>${LOOK_SLIDERS.map(([k, label, mn, mx, st]) => `<label><span>${label}</span><input type="range" data-look="${k}" min="${mn}" max="${mx}" step="${st}" value="${lk[k] ?? (k === "contrast" || k === "saturation" ? 1 : 0)}"><b class="mono" id="lv_${k}">${(+(lk[k] ?? (k === "contrast" || k === "saturation" ? 1 : 0))).toFixed(2)}</b></label>`).join("")}
      <div class="btns"><button class="btn sm" id="lookReset">Reset</button><button class="btn sm" id="lookFrame" title="preview a different moment">Other frame</button><button class="btn primary sm" id="lookSave">Save look</button></div></div>
      <div class="preview"><figure><img id="lookBefore" alt=""><figcaption class="kbd">before</figcaption></figure><figure><img id="lookAfter" alt=""><figcaption class="kbd">after</figcaption></figure></div></div></div>`;
}
function lookValues() { const o = {}; document.querySelectorAll("[data-look]").forEach(i => o[i.dataset.look] = +i.value); const l = $("[data-look-lut]"); if (l && l.value) o.lut = l.value; return o; }
async function lookPreview() {
  const look = lookValues(); LOOK = look;
  try {
    const r = await api(`/ep/${EP}/look/preview`, {look, t: LOOK_T});
    LOOK_T = r.t; const b = $("#lookBefore"), a = $("#lookAfter"); if (b) b.src = r.before; if (a) a.src = r.after;
  } catch (e) { toast("preview failed — run Analyze first"); }
}
function wireLook(s) {
  if (!$("[data-look]")) return;
  if ($("[data-look-lut]")) $("[data-look-lut]").onchange = lookPreview;
  document.querySelectorAll("[data-look]").forEach(i => i.oninput = () => { $("#lv_" + i.dataset.look).textContent = (+i.value).toFixed(2); clearTimeout(LOOK_TIMER); LOOK_TIMER = setTimeout(lookPreview, 250); });
  $("#lookReset").onclick = () => { if ($("[data-look-lut]")) $("[data-look-lut]").value = ""; document.querySelectorAll("[data-look]").forEach(i => { i.value = (i.dataset.look === "contrast" || i.dataset.look === "saturation") ? 1 : 0; $("#lv_" + i.dataset.look).textContent = (+i.value).toFixed(2); }); lookPreview(); };
  $("#lookFrame").onclick = () => { LOOK_T = Math.round(Math.random() * ((STATE.analyze || {}).duration || 600) * 0.9 + 5); lookPreview(); };
  $("#lookSave").onclick = async () => { const r = await api(`/ep/${EP}/look`, {look: lookValues()}); LOOK = r.look; toast(r.filter ? "look saved — re-render to apply" : "look cleared"); refresh(); };
  if (!$("#lookBefore").src) lookPreview();
}

function head(n, title, status, cls, desc) {
  return `<div class="head"><span class="n">${n}</span><h2>${title}</h2><span class="st ${cls}"><i class="dot"></i>${h(status)}</span><p>${desc}</p></div>`;
}
function running(step) {
  if (step === "clips" && STATE.job && STATE.job.step === "reclips") return !!STATE.job.running;
  if (step === "carousel" || step === "plan" || step === "replan" || step === "more" || step === "quotes" || step === "convo" || step === "render-quotes" || step.startsWith("set:")) { const k = (STATE.jobs || {}).stills; return !!(k && k.running); }
  const j = STATE.job; return j && j.running && (j.step === step || (step === "analyze" && ["intake", "proxy", "review", "write", "framing"].includes(j.step)) || (step === "clips" && (j.step.startsWith("clip:") || j.step === "apply")));
}
function logBox(lane) { const j = lane === "stills" ? (STATE.jobs || {}).stills : STATE.job; if (!j || !j.running) return ""; const lines = j.tail.filter(l => !/^\[(h264|vist|AVFilter)|Last message repeated|No frame decoded/.test(l)); return `<div class="log">${h(lines.slice(-8).join("\n"))}</div>`; }

function openNotes(target) { return (STATE.feedback || []).filter(n => (n.status === "open" || n.status === "error") && n.target === target); }
async function reopenNote(id) { await api(`/ep/${EP}/note/${id}/reopen`, {}); await refresh(); }
function noteBox(target, hint) {
  const open = openNotes(target);
  return `<div class="notes">${open.map(n => `<div class="noteline">✎ ${h(n.text)}</div>`).join("")}${hint ? `<div class="kbd">${h(hint)}</div>` : ""}
    <input class="fix" data-note="${h(target)}" placeholder="what's wrong? e.g. Maria has one r · cut the last line"></div>`;
}
function applyBar() {
  const n = (STATE.feedback || []).filter(x => x.status === "open").length;
  return n ? `<button class="btn primary" data-run="apply">Apply ${n} note${n === 1 ? "" : "s"}</button><span class="kbd">Claude edits the plan and re-renders only what changed</span>` : "";
}

// ----------------------------------------------------------------------------- carousel lines (convo.json), edited in place
let SET_EDITS = {};                                   // sid -> { n -> {text?, who?} } unsaved edits, kept across re-renders
function lineVal(x, ln) { const e = (SET_EDITS[x.id] || {})[ln.n] || {}; return {text: e.text ?? ln.text, who: e.who ?? ln.who}; }
function setDirty(sid) { return Object.keys(SET_EDITS[sid] || {}).length > 0; }
function lineRow(x, ln) {
  const v = lineVal(x, ln); const jules = v.who === "jules"; const key = `${x.id}/${ln.n}`;
  return `<div class="lrow"><span class="ln mono">${String(ln.n + 1).padStart(2, "0")}</span><input class="fix line ${jules ? "host" : ""}" data-line="${h(key)}" value="${h(v.text)}" title="${ln.at != null ? "@" + ts(ln.at) : ""}">
    <span class="seg jg"><button data-who="${h(key)}/jules" aria-pressed="${jules}" title="Jules">J</button><button data-who="${h(key)}/guest" aria-pressed="${!jules}" title="${h(x.guest_key || "guest")}">G</button></span></div>`;
}
function linesEditor(x, only) {
  const lines = x.lines || []; if (!lines.length) return "";
  const per = x.kind === "quotes" ? lines.length : 2;           // a quotes set is one slide with all its frames
  const slides = []; for (let k = 0; k * per < lines.length; k++) if (only == null || only === k) slides.push(k);
  return `<div class="lines">${slides.map(k => `<div class="lslide"><span class="kbd">${h(x.id)}·${String(k + 1).padStart(2, "0")}</span>${lines.slice(k * per, k * per + per).map(ln => lineRow(x, ln)).join("")}</div>`).join("")}
    <div class="btns" style="margin-top:8px"><button class="btn sm ${setDirty(x.id) ? "primary" : "quiet"}" data-save-set="${h(x.id)}">Save &amp; re-render set</button>${setDirty(x.id) ? `<span class="kbd">${Object.keys(SET_EDITS[x.id]).length} line${Object.keys(SET_EDITS[x.id]).length === 1 ? "" : "s"} changed</span>` : ""}</div></div>`;
}
function wireLines(root) {
  root.querySelectorAll("[data-line]").forEach(inp => inp.oninput = () => {
    const [sid, n] = inp.dataset.line.split("/"); const x = STATE.sets.find(s => s.id === sid); const ln = x && x.lines[+n]; if (!ln) return;
    const e = (SET_EDITS[sid] ||= {})[+n] ||= {};
    if (inp.value === ln.text) delete e.text; else e.text = inp.value;
    if (!Object.keys(e).length) delete SET_EDITS[sid][+n];
    root.querySelectorAll(`[data-save-set="${sid}"]`).forEach(b => b.className = `btn sm ${setDirty(sid) ? "primary" : "quiet"}`);
  });
  root.querySelectorAll("[data-who]").forEach(b => b.onclick = () => {
    const [sid, n, who] = b.dataset.who.split("/"); const x = STATE.sets.find(s => s.id === sid); const ln = x && x.lines[+n]; if (!ln) return;
    const want = who === "jules" ? "jules" : (x.guest_key || "guest");
    const e = (SET_EDITS[sid] ||= {})[+n] ||= {};
    if (want === ln.who) delete e.who; else e.who = want;
    if (!Object.keys(e).length) delete SET_EDITS[sid][+n];
    const row = b.closest(".lrow"); row.querySelector("input").classList.toggle("host", want === "jules");
    row.querySelectorAll("[data-who]").forEach(q => q.setAttribute("aria-pressed", q.dataset.who.endsWith("/jules") === (want === "jules")));
    root.querySelectorAll(`[data-save-set="${sid}"]`).forEach(q => q.className = `btn sm ${setDirty(sid) ? "primary" : "quiet"}`);
  });
  root.querySelectorAll("[data-save-set]").forEach(b => b.onclick = async () => {
    const sid = b.dataset.saveSet; const ed = SET_EDITS[sid] || {};
    const body = Object.entries(ed).map(([n, e]) => ({n: +n, ...e}));
    if (body.length) { const r = await api(`/ep/${EP}/set/${sid}/lines`, body); toast(`${r.changed} change${r.changed === 1 ? "" : "s"} saved to convo.json`); delete SET_EDITS[sid]; }
    await run("set:" + sid); await refresh(); if (GAL) { GAL.set = STATE.sets.find(x => x.id === sid) || GAL.set; drawGallery(); }
  });
}

function jobTail() { const j = STATE.job; return j && j.running ? (j.tail.filter(l => l.trim()).slice(-1)[0] || "") : ""; }
function failedClip(c) { const j = STATE.job; return j && !j.running && j.ok === false && (j.step === "clip:" + c.id || ((j.step === "clips" || j.step === "reclips" || j.step === "apply") && currentClipInLog() === c.id)); }
function jobTailAll() { const j = STATE.job; return j ? j.tail.join("\n") : ""; }
function renderingClip(c) {
  const j = STATE.job; if (!j || !j.running) return false;
  if (j.step === "clip:" + c.id) return true;
  if (j.step === "clips" || j.step === "reclips" || j.step === "apply") { const cur = currentClipInLog(); return cur ? cur === c.id : !c.rendered; }
  return false;
}
function currentClipInLog() { const j = STATE.job; const mc = j && j.cmd && j.cmd.match(/^cut (\d{2})/); if (mc) return mc[1]; const t = j ? j.tail.join("\n") : ""; const m = [...t.matchAll(/(?:^|\n)\s*clip (\d{2})\b|_(\d{2})_/g)].pop(); return m ? (m[1] || m[2]) : null; }
function renderingSet(x) {
  const j = (STATE.jobs || {}).stills || STATE.job; if (!j || !j.running) return false;
  if (j.step === "set:" + x.id) return true;
  if (j.step === "carousel" || j.step === "apply" || j.step === "plan" || j.step === "replan" || j.step === "more" || j.step === "quotes" || j.step === "convo" || j.step === "render-quotes") { const m = jobTail().match(/_(Q?\d{2})_/); return m ? m[1] === x.id : true; }
  return false;
}
function jobProgress() {
  const j = STATE.job; if (!j || !j.running) return 0.1;
  const t = j.tail.join("\n"); let p = 0.05;
  const m = [...t.matchAll(/segment (\d+)\/(\d+)/g)].pop(); if (m) p = 0.05 + 0.7 * (+m[1] / +m[2]);
  if (/encoding 9x16 final/.test(t)) p = Math.max(p, 0.8); if (/encoding 16x9 final/.test(t)) p = Math.max(p, 0.9);
  return Math.min(p, 0.97);
}
function busy(label) { return `<span class="busy"><i class="dot"></i>${h(label)}</span>`; }
function fileRole(f, ep) {
  // MASTER / JULES CAM / GUEST CAM / LAV — from episode.json's role_cams (or the file names) + the master letter
  if (f.kind === "lav") return "LAV";
  const rc = ep.role_cams || {}; const roles = [];
  if (f.master) roles.push("MASTER");
  if (f.cam && rc.jules === f.cam) roles.push("JULES CAM");
  if (f.cam && rc.guest === f.cam) roles.push("GUEST CAM");
  if (!roles.length) { const n = f.name.toLowerCase(); if (/_jules\./.test(n)) roles.push("JULES CAM"); else if (/_guest\./.test(n)) roles.push("GUEST CAM"); }
  return [f.cam ? `<b>${h(f.cam)}</b>` : "CAM", ...roles].join(" · ");
}
function editing(root) { const a = document.activeElement; return !!(a && root && root.contains(a) && /^(INPUT|TEXTAREA)$/.test(a.tagName)); }

function render(s) {
  const ep = s.ep; const a = s.analyze;
  $("#title").textContent = `${ep.guest || s.name}${ep.company ? " · " + ep.company : ""}`;
  $("#crumb").textContent = `EP ${String(ep.number ?? "").padStart(2, "0")} — ${(ep.slug || "").toUpperCase()}`;
  $("#drive").textContent = `Drive · ${s.deliver.path.replace(/\/episodes\/.*$/, "")} · connected`;
  $("#stname").textContent = `EP ${String(ep.number ?? "").padStart(2, "0")}`;
  const j = s.job;
  const sj = (s.jobs || {}).stills;
  $("#stopBtn").hidden = !((j && j.running) || (sj && sj.running));
  const recent = sj && sj.finished && (Date.now() / 1000 - sj.finished) < 45;
  $("#stills").textContent = sj && sj.running ? ` · CAROUSEL · ${(sj.tail.filter(l => l.trim()).slice(-1)[0] || "").slice(0, 50)}` : (sj && sj.ok === false ? " · CAROUSEL FAILED" : recent ? " · CAROUSEL DONE ✓" : "");
  $("#stline").textContent = j && j.running ? `${j.step.toUpperCase()} · ${j.cmd || ""} · ${(j.tail.filter(l => l.trim()).slice(-1)[0] || "").slice(0, 70)}` : (j ? `${j.step.toUpperCase()} ${j.ok ? "DONE" : "FAILED — " + (j.tail.filter(l => /error|failed|missing/i.test(l)).slice(-1)[0] || "see terminal").slice(0, 90)}` : "IDLE");

  // 01 footage
  const cams = s.footage.filter(f => f.kind === "cam"), lav = s.footage.filter(f => f.kind === "lav");
  const haveFootage = s.footage.length > 0;
  $("#s1").className = "step" + (haveFootage ? "" : " active");
  const nSel = s.footage.filter(f => f.selected).length, allSel = nSel === s.footage.length;
  $("#s1").innerHTML = head("01", "Footage", haveFootage ? `${nSel}/${s.footage.length} selected · ${cams.length} cam · ${lav.length} lav · ${s.transcripts.length} transcript` : "Drop files into in/", haveFootage ? "done" : "",
    "Files on the drive for this episode. Tick the files this run should use. Name them <span class='mono'>&lt;Guest&gt;_A.MP4</span> (master, with audio), <span class='mono'>&lt;Guest&gt;_Jules.MP4</span>, <span class='mono'>&lt;Guest&gt;_Guest.MP4</span>; the lav is the voice track." +
    (haveFootage ? ` <button class="tlink mono" id="selAll">${allSel ? "use none" : "use all"}</button>` : "")) +
    `<div class="body files">` +
    s.footage.map(f => `<div class="file ${f.selected ? "" : "off"}"><label class="sel"><input type="checkbox" data-sel="${h(f.name)}" ${f.selected ? "checked" : ""}> <span class="t">${h(f.name)}</span></label><span class="m">${fileRole(f, ep)} · ${gb(f.bytes)}${f.duration ? " · " + ts(f.duration) : ""}${f.offset != null && !f.master ? ` · ${f.offset > 0 ? "+" : ""}${f.offset} s` : ""}</span>${f.role ? `<span class="m role" title="${h(f.role)}">${h(f.role.split(" — ")[0].split(" · ")[0])}</span>` : ""}${f.conf != null && f.conf < 1.6 ? `<span class="m" style="color:var(--bug)">low sync confidence ${f.conf}</span>` : ""}</div>`).join("") +
    s.transcripts.map(t => `<div class="file"><span class="t" title="${h(t)}">${h(t.replace(/\.(pdf|txt|docx|md)$/i, ""))}</span><span class="m">TRANSCRIPT · ${h((t.split(".").pop() || "").toUpperCase())}</span></div>`).join("") +
    (s.photos ? `<div class="file"><span class="t">${s.photos} photos</span><span class="m">in/photos</span></div>` : "") +
    `<div class="file drop">drop into<br>episodes/${h(s.name)}/in/</div></div>` +
    (a.intake ? lookPanel(s) : "");

  wireLook(s);
  const setSel = async names => { await api(`/ep/${EP}/select`, {footage: names}); await refresh(); };
  document.querySelectorAll("[data-sel]").forEach(cb => cb.onchange = () => setSel(s.footage.filter(f => f.name === cb.dataset.sel ? cb.checked : f.selected).map(f => f.name)));
  if ($("#selAll")) $("#selAll").onclick = () => setSel(allSel ? [] : null);

  // 02 analyze
  const anRun = running("analyze");
  const anDone = a.intake && a.proxy && a.review;
  const bar = (done, run, pct) => `<div class="bar ${run ? "run" : ""}"><i style="width:${done ? 100 : run ? (pct || 35) : 0}%"></i></div>`;
  const curs = (j && j.running) ? (j.cmd || j.step).split(" + ").map(x => x.split(" ")[0]) : []; const cur = curs[0] || "";
  const is = step => curs.includes(step);
  const tailAll = j && j.running ? j.tail.join("\n") : "";
  const proxyPct = (() => { const m = [...tailAll.matchAll(/proxy ([A-Z]): (\d+)\/(\d+)/g)].pop(); if (!m) return 10; const ncam = Math.max(1, cams.length); const idx = Math.max(0, cams.findIndex(c => c.cam === m[1])); return Math.round(100 * (idx + (+m[2] / +m[3])) / ncam); })();
  const toS = t => { const [m, x] = t.split(":"); return +m * 60 + +x; };
  const gem = (() => {
    const total = a.duration || 1;
    const done = [...tailAll.matchAll(/watched up to (\d+:\d+\.\d+)/g)].pop();
    const now = [...tailAll.matchAll(/watching (\d+:\d+\.\d+) → (\d+:\d+\.\d+)/g)].pop();
    const up = [...tailAll.matchAll(/upload [^:]+: *([\d.]+)%/g)].pop();
    const donePct = done ? toS(done[1]) / total : 0;
    const startedAt = j && j.started ? Math.round((Date.now() / 1000 - j.started)) : 0;
    const clock = startedAt ? ` · ${String(Math.floor(startedAt / 60)).padStart(2, "0")}:${String(startedAt % 60).padStart(2, "0")} elapsed` : "";
    if (/DONE review/.test(tailAll)) return {pct: 100, label: "merging moments" + clock};
    if (!now) return {pct: 3, label: "preparing" + clock};
    const segStart = toS(now[1]), segEnd = toS(now[2]);
    const afterDone = done && toS(done[1]) >= segEnd;
    if (afterDone) return {pct: Math.round(100 * donePct), label: `watched ${done[1].slice(0, 5)} / ${ts(total).slice(0, 5)}` + clock};
    const uploading = up && +up[1] < 100 && tailAll.lastIndexOf(up[0]) > tailAll.lastIndexOf(now[0]);
    const within = uploading ? 0.4 * (+up[1] / 100) : 0.7;
    const pct = Math.round(100 * (segStart + within * (segEnd - segStart)) / total);
    return {pct: Math.max(pct, Math.round(100 * donePct)), label: (uploading ? `uploading ${now[1].slice(0, 5)}–${now[2].slice(0, 5)} · ${Math.round(+up[1])}%` : `watching ${now[1].slice(0, 5)}–${now[2].slice(0, 5)} of ${ts(total).slice(0, 5)}`) + clock};
  })();
  const gemPct = gem.pct, gemLabel = gem.label;
  $("#s2").className = "step" + (anRun || (haveFootage && !a.intake) ? " active" : a.intake ? "" : " todo");
  $("#s2").innerHTML = head("02", "Analyze", anRun ? "Running" : anDone ? "Done" : a.intake ? "Partly done" : "Not run", anRun ? "run" : anDone ? "done" : "",
    "Claude reads the transcript, Gemini watches the master (moments, who's talking, framing).") +
    `<div class="body prog">
      <span class="k">Sync cams + lav</span>${bar(a.intake, cur === "intake")}<span class="v">${a.intake ? cams.filter(c => !c.master).map(c => `${c.cam} ${c.offset} s · conf ${c.conf}`).concat(lav.map(l => `lav ${l.offset} s · conf ${l.conf}`)).join(" · ") : "—"}</span>
      <span class="k">Transcript</span>${bar(a.words > 0, cur === "intake")}<span class="v">${a.words ? `${a.words.toLocaleString()} words · ${a.markers} markers` : "—"}</span>
      <span class="k">720p proxies</span>${bar(a.proxy, cur === "proxy", proxyPct)}<span class="v">${cur === "proxy" ? h(((tailAll.match(/proxy [A-Z]: \d+\/\d+[^\n]*/g) || []).pop() || "starting…") + (j && j.started ? ` · ${Math.floor((Date.now() / 1000 - j.started) / 60)}:${String(Math.round(Date.now() / 1000 - j.started) % 60).padStart(2, "0")} elapsed` : "")) : Object.keys(a.proxies).length ? Object.entries(a.proxies).map(([L, p]) => `${L} ${gb(p.bytes)}`).join(" · ") + ` · ${a.segments} segment${a.segments === 1 ? "" : "s"}` : "—"}</span>
      <span class="k">Claude · cut sheet</span>${bar(s.clips.length > 0, is("write"))}<span class="v">${s.clips.length ? `${s.clips.length} clips in cut sheet${s.sets.length ? ` · ${s.sets.length} carousel set${s.sets.length === 1 ? "" : "s"}` : ""}` : s.has_claude_key ? "—" : "no key: put ANTHROPIC_API_KEY in SMYS/.env"}</span>
      <span class="k">Gemini · framing</span>${bar(Object.values(a.framing || {}).some(f => f.by === "gemini"), cur === "framing")}<span class="v">${Object.values(a.framing || {}).some(f => f.by === "gemini") ? Object.entries(a.framing).map(([L, f]) => `${L} crop x ${f.x}${f.by === "gemini" ? "" : " (default)"}`).join(" · ") : "—"}</span>
      <span class="k">Gemini · moments</span>${bar(a.review, is("review"), gemPct)}<span class="v">${is("review") ? h(gemLabel) : a.review ? `${a.gemini_moments} moments · ${a.gemini_model || ""}${a.upload_expires_h != null ? ` · upload expires in ${a.upload_expires_h} h` : ""}` : s.has_key ? "—" : "no key: put GEMINI_API_KEY in SMYS/.env"}</span>
    </div>` +
    (a.frames.A ? `<div class="strip" style="background-image:url(${a.frames[ep.master] || a.frames.A})">${(() => { const f = (a.framing || {})[ep.master]; const cam = (s.footage.find(x => x.cam === ep.master) || {}); if (!f || f.x == null) return ""; const W = 3840; const w = 1215; return `<i class="cropbox" style="left:${(f.x / W) * 20}%;width:${(w / W) * 20}%" title="9:16 crop (${f.by || "default"})"></i>`; })()}</div>` : "") +
    `<div class="btns">${!a.intake ? `<button class="btn primary" data-run="analyze">Analyze</button>` : ""}
      ${a.intake ? `<button class="btn ${s.clips.length ? "quiet" : "primary"}" data-run="${s.clips.length ? "rewrite" : "write"}">${s.clips.length ? "Run Claude again" : "Run Claude"}</button>` : ""}
      ${a.intake ? `<button class="btn ${a.review ? "quiet" : "primary"}" data-run="review">${a.review ? "Run Gemini again" : "Run Gemini"}</button>` : ""}
      ${a.intake ? `<button class="btn quiet" data-run="intake">Re-run intake</button>` : ""}</div>
      ${a.intake && !a.proxy ? `<p class="kbd" style="margin:10px 0 0">Run Gemini builds the 720p proxies first (a few minutes, once per episode), then watches them.</p>` : ""}` + (anRun ? logBox() : "");

  // 03 moments
  const ms = s.moments; const picked = ms.filter(m => m.picked);
  $("#s3").className = "step" + (ms.length ? "" : " todo");
  $("#s3").innerHTML = head("03", "Moments", ms.length ? `${ms.length} proposed · ${picked.length} picked` : "Waiting on 02", ms.length ? "done" : "",
    "Both editors' picks in one list, in interview order. Tick what becomes a clip; every ticked moment gets 9:16 and 16:9.") +
    `<div class="body">` + (ms.length ? ms.map(m => `<label class="mom"><input type="checkbox" data-pick="${h(m.id)}" ${m.picked ? "checked" : ""} ${m.rendered && m.picked ? "" : ""}>
      <div><div class="row"><b>#${h(m.id)}</b><span>${ts(m.start)} → ${ts(m.end)}</span><span>${m.len ? m.len + " s" : ""}</span>${(m.verdicts || []).filter(v => v.verdict).map(v => `<span class="chip ${v.verdict === "BUG" ? "b" : "f"}" style="padding:0 5px">${h(v.topic || "")} ${h(v.verdict)}</span>`).join(" ")}${m.rendered ? `<span class="chip" style="padding:0 5px">rendered</span>` : ""}${m.extra ? `<span class="chip" style="padding:0 5px">runner-up</span>` : ""}</div>
      <div class="q">${h(m.quote)}</div><div class="why">${h(m.why || "")}${m.gemini ? `${m.why ? " " : ""}${m.gemini.note ? "<span style='color:var(--accent)'>" + h(m.gemini.note) + ".</span> " : ""}${m.gemini.visual ? h(m.gemini.visual) + " " : ""}${m.gemini.energy ? "Energy " + m.gemini.energy + "/5." : ""}` : ""}</div></div>
      <span class="src">${m.sources.includes("claude") ? "<b>claude</b>" : "claude"} · ${m.sources.includes("gemini") ? "<b>gemini</b>" : "gemini"}</span></label>`).join("") : `<div class="empty">Moments appear once the cut sheet exists or Gemini has watched the proxy.</div>`) + `</div>` +
    (ms.length ? `<div class="btns"><button class="btn primary" data-run="clips">Make ${picked.length} clip${picked.length === 1 ? "" : "s"}</button><span class="kbd">ticking writes cut_sheet.json straight away</span></div>` : "");

  // 04 clips
  const cl = s.clips.filter(c => !c.skip); const rendered = cl.filter(c => c.rendered);
  const clRun = running("clips");
  $("#s4").className = "step" + (clRun ? " active" : cl.length ? "" : " todo");
  if (s.output === "source") {
    // source mode: one clean excerpt of the master per clip, finished in Edits
    const fmtDur = d => d == null ? "" : `${Math.floor(d / 60)}:${String(Math.round(d % 60)).padStart(2, "0")}`;
    const fmtMB = b => b ? `${(b / 1048576).toFixed(0)} MB` : "";
    $("#s4").innerHTML = head("04", "Clips", clRun ? "Rendering" : cl.length ? `${rendered.length} of ${cl.length} ready` : "Waiting on 03", clRun ? "run" : rendered.length && rendered.length === cl.length ? "done" : "",
      "One clean excerpt of the master per clip: full resolution, synced audio, no captions, no crops, no punch-ins, half a second of handle each side. Download and finish in Edits.") +
      `<div class="body"><div class="toolbar"><span class="kbd">${rendered.length ? `${rendered.length} excerpt${rendered.length === 1 ? "" : "s"} in clips/source` : ""}</span>
       <span style="margin-left:auto;display:flex;gap:8px;align-items:center">${cl.length ? `<button class="btn ${rendered.length === cl.length ? "quiet" : "primary"}" data-run="clips" title="cuts what changed; untouched clips are skipped">${rendered.length === cl.length ? "Re-cut changed" : "Cut all"}</button><button class="btn quiet" data-run="reclips" title="re-cut every clip from the master">Re-cut all</button>` : ""}</span></div>
       <div class="grid">` + cl.map(c => {
        const f = c.files.source; const isRun = renderingClip(c), failed = failedClip(c);
        return `<div class="rc ${isRun ? "running" : ""}">
          ${f ? `<button class="thumb w" data-play="${f.url}" data-poster="${f.poster || ""}" style="background-image:url(${f.poster || ""})" aria-label="play ${h(c.slug)}"><span class="playico">▶</span></button>`
              : `<div class="thumb w empty"><span class="kbd" style="padding:12px;text-align:center">not cut yet</span></div>`}
          <div class="row"><b>#${c.id}</b>${isRun ? busy("cutting") : failed ? `<span class="bad">FAILED</span>` : `<span>${f ? "READY" : "QUEUED"}</span>`}</div>
          ${isRun ? `<div class="bar run"><i style="width:${Math.round(jobProgress() * 100)}%"></i></div><div class="kbd clamp">${h(jobTail())}</div>` : ""}
          <div class="t" title="${h(c.hook)}">${h(c.slug)}</div>
          <div class="kbd">${f ? `${fmtDur(f.dur)} · ${fmtMB(f.bytes)}` : (c.start != null ? `master ${fmtDur(c.start)}` : "")}</div>
          <div class="btns" style="margin-top:6px">${f ? `<a class="btn sm" href="${f.url.split("?")[0]}" download="${h(f.name)}">⬇ Download</a>` : ""}<button class="btn quiet sm" data-run="clip:${c.id}">${f ? "Re-cut" : "Cut"}</button>${failed ? `<button class="chip warn" data-modal="${c.id}">why?</button>` : ""}</div></div>`;
      }).join("") + `</div>` + (clRun ? logBox("video") : "") + `</div>`;
  } else
  $("#s4").innerHTML = head("04", "Clips", clRun ? "Rendering" : cl.length ? `${rendered.length} of ${cl.length} rendered` : "Waiting on 03", clRun ? "run" : rendered.length && rendered.length === cl.length ? "done" : "",
    "Three versions of every clip: captioned, clean (no captions), clean wide (no captions, no punch-ins). Click a thumbnail to play; open QA or + note to read notes, add your own, and re-render just that one.") +
    `<div class="body"><div class="toolbar"><div class="seg"><button aria-pressed="${showVer === "captioned"}" data-ver="captioned">Captions</button><button aria-pressed="${showVer === "clean"}" data-ver="clean">Clean</button><button aria-pressed="${showVer === "wide"}" data-ver="wide" title="no captions, no punch-ins">Clean · wide</button></div>
     <div class="seg"><button aria-pressed="${showFmt === "9x16"}" data-fmt="9x16">9:16</button><button aria-pressed="${showFmt === "16x9"}" data-fmt="16x9">16:9</button></div>
     <span style="margin-left:auto;display:flex;gap:8px;align-items:center">${applyBar()}${cl.length ? `<button class="btn quiet" data-run="qa">Gemini QA all</button><button class="btn ${rendered.length === cl.length ? "quiet" : "primary"}" data-run="clips" title="renders what changed; untouched clips are skipped">${rendered.length === cl.length ? "Re-render changed" : "Render all"}</button><button class="btn quiet" data-run="reclips" title="ignore caches and re-encode every clip (after a style or framing change)">Re-render all</button>` : ""}</span></div>
     <div class="grid">` + cl.map(c => {
      const files = c.files[showFmt] || {}; const f = files[showVer]; const poster = (files.captioned || {}).poster; const q = c.qa[showFmt];
      const isRun = renderingClip(c), failed = failedClip(c), nOpen = openNotes("clip:" + c.id).length, nQa = q ? (q.notes || []).length : 0;
      return `<div class="rc ${isRun ? "running" : ""}">
        ${f ? `<button class="thumb ${showFmt === "16x9" ? "w" : ""}" data-play="${f.url}" data-poster="${poster || ""}" style="background-image:url(${poster || ""})" aria-label="play ${h(c.slug)}"><span class="playico">▶</span></button>`
            : `<div class="thumb ${showFmt === "16x9" ? "w" : ""} empty"><span class="kbd" style="padding:12px;text-align:center">${c.rendered ? (showVer === "wide" ? "no wide version yet — re-render to add it" : showVer === "clean" ? "no clean version for this format" : "not rendered in this format") : "not rendered yet"}</span></div>`}
        <div class="row"><b>#${c.id}</b>${isRun ? busy("rendering") : failed ? `<span class="bad">FAILED</span>` : `<span>${c.rendered ? "RENDERED" : "QUEUED"}</span>`}</div>
        ${isRun ? `<div class="bar run"><i style="width:${Math.round(jobProgress() * 100)}%"></i></div><div class="kbd clamp">${h(jobTail())}</div>` : ""}
        <div class="t" title="${h(c.hook)}">${h(c.slug)}</div>
        <div class="chips">
          ${q ? `<button class="chip ${q.ok ? "" : "warn"}" data-modal="${c.id}">QA · ${q.ok ? "ok" : nQa + " note" + (nQa === 1 ? "" : "s")}</button>` : ""}
          <button class="chip ${nOpen ? "on" : ""}" data-modal="${c.id}">${nOpen ? "✎ " + nOpen + " open" : "+ note"}</button>
          ${c.beats ? `<button class="chip" data-modal="${c.id}" title="Gemini-placed punch-ins">${c.beats.length} beats</button>` : ""}
          ${c.fixes ? `<button class="chip" data-modal="${c.id}" title="caption fixes">fixes</button>` : ""}
          ${failed ? `<button class="chip warn" data-modal="${c.id}">why?</button>` : ""}
        </div>
        <div class="btns" style="margin-top:4px"><button class="btn quiet sm" data-run="clip:${c.id}">${c.rendered ? "Re-render" : "Render"}</button>${f && files.srt ? `<a class="btn quiet sm" href="${files.srt}" download>.srt</a>` : ""}</div></div>`;
    }).join("") + `</div>` + (clRun ? logBox() : "") + `</div>`;

  // 05 carousel — one format: conversation sets from convo.json
  const allSets = s.sets; const caRun = running("carousel");
  const setList = (sets, kindLabel) => sets.length ? sets.map((x, i) => `<details class="set" data-set="${h(x.id)}" ${(OPEN_SETS ? OPEN_SETS.has(x.id) : i === 0) ? "open" : ""}><summary><span class="th sl mini" style="background-image:url(${x.slides[0]?.url || ""})"></span><span class="n">${h(x.id)}</span><span class="t">${h(x.slug)}</span>${x.kind === "quotes" ? `<span class="kbd" title="quotes carousel: highlight ${h(x.highlight || "#FFFFFF")}">quote</span>` : ""}${renderingSet(x) ? busy("rendering") : ""}<span class="m">${x.slides.length || x.n} slides${x.from ? " · from " + h(x.from) : ""}</span>${x.slides.length ? `<a class="btn sm quiet" href="/ep/${encodeURIComponent(EP)}/set/${encodeURIComponent(x.id)}/zip" download onclick="event.stopPropagation()" title="this set as a zip: a text/ folder and a highlight/ folder">⬇ Download set</a>` : ""}<span class="caret">▾</span></summary>
      <div class="grid slides">${x.slides.length ? x.slides.map((sl, k) => `<div class="rc"><button class="th sl" data-gal="${h(x.id)}" data-i="${k}" style="background-image:url(${sl.url});background-size:cover;padding:0;cursor:zoom-in" aria-label="open slide ${k + 1}"></button><div class="row"><b>${h(x.id)}·${String(k + 1).padStart(2, "0")}</b><span>${k === 0 ? "cover" : k === x.slides.length - 1 ? "close" : "frame"}</span></div></div>`).join("") : `<div class="empty">${x._any && x._any.length ? "this version isn't rendered yet — Re-render set writes both" : "not rendered yet"}</div>`}</div>
      <div style="padding:0 14px 14px">${linesEditor(x)}${noteBox("set:" + x.id, "")}<div class="btns" style="margin-top:8px"><button class="btn quiet sm" data-run="set:${h(x.id)}">${x.slides.length ? "Re-render set" : "Render set"}</button></div></div></details>`).join("") : `<div class="empty">${a.intake ? kindLabel === "quotes" ? "No quotes carousel yet. Plan quotes asks Claude for generic / interesting single frames + photos with one line each; they render right after." : "No carousel plan yet. Plan carousel asks Claude for conversation sets from the transcript; they render right after." : "Run Analyze first — the plan needs the transcript."}</div>`;
  // 05 conversation carousels (convo.json)
  const sets = allSets.filter(x => x.kind !== "quotes"); const nSlides = sets.reduce((n, x) => n + x.slides.length, 0);
  const cRun = caRun && !(((STATE.jobs || {}).stills || {}).step || "").match(/^(quotes|render-quotes|set:Q)/);
  $("#s5").className = "step" + (cRun ? " active" : nSlides ? "" : " todo");
  if (!editing($("#s5"))) $("#s5").innerHTML = head("05", "Conversation carousels", cRun ? "Rendering" : nSlides ? `${nSlides} slides · ${sets.length} set${sets.length === 1 ? "" : "s"}` : sets.length ? `${sets.length} sets planned` : "Waiting on a plan", cRun ? "run" : nSlides ? "done" : "",
    "Longform conversation sets, 1080 × 1350: two frames and two lines per slide, one set per exchange. Open a set to see its slides and edit the lines. Find more asks Claude for more sets.") +
    `<div class="body">` + (s.has_convo && sets.length ? hlBar(s, caRun) : "") + setList(sets, "convo") + `</div>` +
    (s.has_convo ? `<div class="btns">${applyBar()}<button class="btn ${nSlides ? "" : "primary"}" data-run="convo">${nSlides ? "Re-render carousels" : "Render carousels"}</button></div>
      <div class="more" style="margin-top:12px;display:flex;gap:8px;align-items:center;flex-wrap:wrap"><span class="kbd">Find more</span><select id="moreN" class="fix" style="width:auto">${[2,4,6,8].map(n => `<option value="${n}" ${n === (MORE_N || 4) ? "selected" : ""}>${n} sets</option>`).join("")}</select><input id="moreBrief" class="fix" style="flex:1;min-width:220px" placeholder="optional brief — e.g. funnier · more on Ghostty · Jules's hot takes" value="${h(MORE_BRIEF || "")}"><button class="btn sm" id="moreBtn" ${caRun ? "disabled" : ""}>Run Claude · find more carousels</button></div>` : a.intake ? `<div class="btns"><button class="btn primary" data-run="plan">Plan carousels</button></div>` : "") + (cRun ? logBox("stills") : "");
  // 05b quotes carousel (quotes.json)
  const qsets = allSets.filter(x => x.kind === "quotes"); const qSlides = qsets.reduce((n, x) => n + x.slides.length, 0); const qStep = ((STATE.jobs || {}).stills || {}).step || ""; const qRun = caRun && (qStep === "quotes" || qStep === "render-quotes" || qStep.startsWith("set:Q") || /_Q\d\d_/.test(jobTail()));
  $("#s5q").className = "step" + (qRun ? " active" : qSlides ? "" : " todo");
  if (!editing($("#s5q"))) $("#s5q").innerHTML = head("05b", "Quotes carousel", qRun ? "Rendering" : qSlides ? `${qSlides} slides` : qsets.length ? `${qsets.length} slides planned` : "Optional", qRun ? "run" : qSlides ? "done" : "",
    "Generic / interesting single frames and photos (in/photos), one line each — same design, white highlight by default. One slide per set; Download set gives both versions.") +
    `<div class="body">` + setList(qsets, "quotes") + `</div>` +
    (a.intake ? `<div class="btns"><button class="btn sm ${qsets.length ? "quiet" : "primary"}" data-run="quotes" ${caRun ? "disabled" : ""} title="Claude picks generic / interesting single frames and photos with one line each; they render right after">${s.has_quotes ? "Re-plan quotes" : "Plan quotes"}</button>${qsets.length ? `<button class="btn sm" data-run="render-quotes" ${caRun ? "disabled" : ""}>${qSlides ? "Re-render quotes" : "Render quotes"}</button>` : ""}</div>` : "") + (qRun ? logBox("stills") : "");
  if ($("#moreBtn")) { $("#moreN").onchange = () => { MORE_N = +$("#moreN").value; }; $("#moreBrief").oninput = () => { MORE_BRIEF = $("#moreBrief").value; };
    $("#moreBtn").onclick = async () => { await api(`/ep/${EP}/run`, {step: "more", count: +$("#moreN").value, brief: $("#moreBrief").value.trim()}); toast("asking Claude for more carousels"); MORE_BRIEF = ""; poll(true); }; }

  // 06 deliver
  const d = s.deliver; const ready = (s.output === "source" ? d.source > 0 : d["9x16"] > 0) && d.carousel > 0;
  $("#s6").className = "step" + (ready ? "" : " todo");
  $("#s6").innerHTML = head("06", "Deliver", ready ? "Ready to post" : "Waiting on 04 + 05", ready ? "done" : "", "One folder on the drive per episode, named and ready to post.") +
    `<div class="body chips">${s.output === "source" ? `<span class="chip">clips/source · ${d.source || 0} excerpts for Edits</span>` : `<span class="chip">clips/9x16 · ${d["9x16"]} captioned · ${d["9x16_clean"]} clean · ${d["9x16_wide"] || 0} clean wide</span><span class="chip">clips/16x9 · ${d["16x9"]}</span><span class="chip">.srt · ${d.srt}</span>`}<span class="chip">carousel · ${d.carousel_text || d.carousel_highlight ? `${d.carousel_text || 0} text · ${d.carousel_highlight || 0} highlighted` : `${d.carousel} png`}</span></div>
     ${d.contact.length ? `<a href="${d.contact[0]}" target="_blank"><img src="${d.contact[0]}" alt="contact sheet" style="margin-top:12px;border:1px solid var(--line);max-width:100%"></a>` : ""}
     <div class="btns"><button class="btn" data-copy="${h(d.path)}">Copy folder path</button>${s.notes ? `<details style="flex-basis:100%"><summary class="kbd" style="cursor:pointer">notes.md</summary><pre class="log">${h(s.notes)}</pre></details>` : ""}</div>`;

  wire();
}

// ----------------------------------------------------------------------------- wiring
let pickTimer = null, pending = {on: new Set(), off: new Set()};
function wire() {
  document.querySelectorAll("[data-run]").forEach(b => b.onclick = () => run(b.dataset.run));
  document.querySelectorAll("[data-pick]").forEach(cb => cb.onchange = () => {
    const id = cb.dataset.pick; (cb.checked ? pending.on : pending.off).add(id); (cb.checked ? pending.off : pending.on).delete(id);
    clearTimeout(pickTimer); pickTimer = setTimeout(async () => {
      const body = {on: [...pending.on], off: [...pending.off]}; pending = {on: new Set(), off: new Set()};
      await api(`/ep/${EP}/pick`, body); toast("cut sheet updated"); refresh();
    }, 600);
  });
  document.querySelectorAll("[data-fix]").forEach(inp => {
    const save = async () => { if (inp.value === inp.defaultValue) return; await api(`/ep/${EP}/fix`, {clip: inp.dataset.fix, fixes: inp.value}); inp.defaultValue = inp.value; toast(`fixes saved for #${inp.dataset.fix} — re-render to apply`); };
    inp.onblur = save; inp.onkeydown = e => { if (e.key === "Enter") { e.preventDefault(); inp.blur(); } };
  });
  document.querySelectorAll("[data-ver]").forEach(b => b.onclick = () => { showVer = b.dataset.ver; render(STATE); });
  document.querySelectorAll("[data-fmt]").forEach(b => b.onclick = () => { showFmt = b.dataset.fmt; render(STATE); });
  document.querySelectorAll("[data-note]").forEach(inp => {
    const save = async () => { const t = inp.value.trim(); if (!t) return; await api(`/ep/${EP}/note`, {target: inp.dataset.note, text: t}); inp.value = ""; toast("noted — press Apply when you're done"); refresh(); };
    inp.onkeydown = e => { if (e.key === "Enter") { e.preventDefault(); save(); } };
  });
  document.querySelectorAll("details.set").forEach(d => d.ontoggle = () => { OPEN_SETS = new Set([...document.querySelectorAll("details.set[open]")].map(x => x.dataset.set)); });
  document.querySelectorAll("[data-play]").forEach(b => b.onclick = () => {
    const v = document.createElement("video"); v.className = "video " + (b.classList.contains("w") ? "w" : ""); v.src = b.dataset.play; v.controls = true; v.autoplay = true; v.playsInline = true; v.poster = b.dataset.poster;
    b.replaceWith(v);
  });
  document.querySelectorAll("[data-modal]").forEach(b => b.onclick = () => openClipModal(b.dataset.modal));
  document.querySelectorAll("[data-gal]").forEach(b => b.onclick = () => openGallery(b.dataset.gal, +b.dataset.i));
  document.querySelectorAll("[data-copy]").forEach(b => b.onclick = async () => { try { await navigator.clipboard.writeText(b.dataset.copy); toast("copied"); } catch { toast(b.dataset.copy); } });
  wireLines($("#s5")); wireLines($("#s5q")); wireHl(STATE);
}

function stampLink(text) {
  const m = String(text).match(/^@(\d+):(\d+(?:\.\d+)?)\s*(.*)$/s);
  if (!m) return h(text);
  const sec = +m[1] * 60 + +m[2];
  return `<button class="mono tlink" data-seek-m="${sec}">${m[1]}:${m[2]}</button> ${h(m[3])}`;
}

// ----------------------------------------------------------------------------- clip modal (QA + notes + fixes, one place)
let MODAL = null;
let CAPS = null;                                      // {cid, key, chunks, edits: {i -> {text?, who?}}, loading, error} — captions of the open clip
function openClipModal(cid) {
  MODAL = cid; drawClipModal(); $("#modal").hidden = false; document.body.style.overflow = "hidden"; setTimeout(() => $("#mNote").focus(), 50);
}
function capsKey(c) { return c.id + "|" + ((c.rendered && c.rendered.at) || ""); }
async function loadCaps(c) {
  CAPS = {cid: c.id, key: capsKey(c), chunks: null, edits: {}, loading: true};
  try { const r = await api(`/ep/${EP}/clip/${c.id}/captions`); if (!CAPS || CAPS.cid !== c.id) return; CAPS.chunks = r.chunks; CAPS.source = r.source; }
  catch (e) { if (CAPS) CAPS.error = true; }
  if (CAPS) CAPS.loading = false;
  if (MODAL === c.id && $("#mCaps")) { $("#mCaps").outerHTML = capsSection(c); wireCaps(c); }
}
function capVal(ch) { const e = (CAPS.edits || {})[ch.i] || {}; return {text: e.text ?? ch.text, who: e.who ?? ch.who}; }
function capsDirty() { return !!(CAPS && Object.keys(CAPS.edits || {}).length); }
function capsSection(c) {
  let body;
  if (!c.rendered && !(CAPS && CAPS.chunks)) body = `<p class="empty">Captions appear after the first render.</p>`;
  else if (!CAPS || CAPS.loading) body = `<p class="empty">loading…</p>`;
  else if (CAPS.error || !CAPS.chunks) body = `<p class="empty">No captions found for this clip yet.</p>`;
  else body = `<div class="caps">${CAPS.chunks.map(ch => { const v = capVal(ch); const host = v.who === "host"; return `<div class="crow">
      <button class="mono tlink" data-seek-m="${ch.start}" title="jump to ${ts(ch.start)}${ch.master != null ? " · master " + ts(ch.master) : ""}">${ts(ch.start)}</button>
      <input class="fix line ${host ? "host" : ""}" data-cap="${ch.i}" value="${h(v.text)}">
      <span class="seg jg"><button data-cwho="${ch.i}/host" aria-pressed="${host}" title="Jules">J</button><button data-cwho="${ch.i}/guest" aria-pressed="${!host}" title="guest">G</button></span></div>`; }).join("")}</div>
    <div class="btns" style="margin-top:10px"><button class="btn sm ${capsDirty() ? "primary" : "quiet"}" id="mSaveCaps">Save captions &amp; re-render</button><span class="kbd">${capsDirty() ? Object.keys(CAPS.edits).length + " caption" + (Object.keys(CAPS.edits).length === 1 ? "" : "s") + " changed · " : ""}edits become word fixes in cut_sheet.json${CAPS.source === "srt" ? " · read from the .srt" : ""}</span></div>`;
  return `<section id="mCaps"><h3>Captions${CAPS && CAPS.chunks ? ` · ${CAPS.chunks.length}` : ""}</h3>${body}</section>`;
}
function wireCaps(c) {
  const root = $("#mCaps"); if (!root || !CAPS) return;
  const vid = $("#mVideo");
  if (vid) root.querySelectorAll("[data-seek-m]").forEach(b => b.onclick = () => { vid.currentTime = +b.dataset.seekM; vid.play(); });
  const bump = () => { const b = $("#mSaveCaps"); if (b) b.className = `btn sm ${capsDirty() ? "primary" : "quiet"}`; };
  root.querySelectorAll("[data-cap]").forEach(inp => inp.oninput = () => {
    const i = +inp.dataset.cap; const ch = CAPS.chunks[i]; const e = (CAPS.edits[i] ||= {});
    if (inp.value === ch.text) delete e.text; else e.text = inp.value;
    if (!Object.keys(e).length) delete CAPS.edits[i]; bump();
  });
  root.querySelectorAll("[data-cwho]").forEach(b => b.onclick = () => {
    const [i, who] = b.dataset.cwho.split("/"); const ch = CAPS.chunks[+i]; const e = (CAPS.edits[+i] ||= {});
    if (who === ch.who) delete e.who; else e.who = who;
    if (!Object.keys(e).length) delete CAPS.edits[+i];
    const row = b.closest(".crow"); row.querySelector("input").classList.toggle("host", who === "host");
    row.querySelectorAll("[data-cwho]").forEach(q => q.setAttribute("aria-pressed", q.dataset.cwho.endsWith("/host") === (who === "host"))); bump();
  });
  const save = $("#mSaveCaps");
  if (save) save.onclick = async () => {
    const body = Object.entries(CAPS.edits).map(([i, e]) => ({i: +i, ...e}));
    if (body.length) { const r = await api(`/ep/${EP}/clip/${c.id}/captions`, body); toast(`${r.changed} word fix${r.changed === 1 ? "" : "es"} saved — re-rendering #${c.id}`); }
    CAPS = null; closeModal(); run("clip:" + c.id);
  };
}
function drawClipModal() {
  const c = STATE.clips.find(x => x.id === MODAL); if (!c) return closeModal();
  if (!$("#modal").hidden && editing($("#mBody"))) return;            // don't wipe a caption or note mid-typing on a poll
  const q = c.qa[showFmt] || c.qa["9x16"] || c.qa["16x9"]; const open = openNotes("clip:" + c.id); const done = (STATE.feedback || []).filter(n => n.target === "clip:" + c.id && n.status !== "open" && n.status !== "error");
  const failed = failedClip(c);
  const mf = (c.files[showFmt] || c.files["9x16"] || c.files["16x9"] || {}); const mv = mf.captioned || mf.clean;
  const keepT = $("#mVideo") && $("#mVideo").dataset.src === (mv && mv.url) ? $("#mVideo").currentTime : 0;
  $("#mHead").innerHTML = `<div class="mtop">${mv ? `<video id="mVideo" class="mvid ${showFmt === "16x9" ? "w" : ""}" src="${mv.url}" data-src="${mv.url}" poster="${mf.captioned && mf.captioned.poster || ""}" controls playsinline preload="metadata"></video>` : ""}
    <div><span class="id"><b>#${c.id}</b> · ${c.kind === "featurebug" ? "FEATURE / BUG" : "INTERVIEW"}${c.rendered ? " · rendered " + h(c.rendered.at || "") : ""}</span><h2>${h(c.slug)}</h2><p class="hook">${h(c.hook || "")}</p>
    ${mv ? `<p class="kbd">play, pause where something is wrong, then ⏱ stamps that time into your note. Click any time to jump there.</p>` : ""}</div></div>`;
  if ($("#mVideo") && keepT) $("#mVideo").currentTime = keepT;
  $("#mBody").innerHTML =
    (failed ? `<section><h3>Render failed</h3><pre class="log">${h(STATE.job.tail.filter(l => /error|failed|missing|No such/i.test(l)).slice(-4).join("\n") || STATE.job.tail.slice(-6).join("\n"))}</pre></section>` : "") +
    `<section><h3>Gemini QA${q ? ` · ${q.ok ? "ok" : (q.notes || []).length + " notes"} · ${h(q.model || "")}` : ""}</h3>
      ${q ? `<p>${h(q.summary)}</p><ul class="qalist">${(q.notes || []).map(n => `<li class="sev-${n.severity}"><button class="mono tlink" data-seek-m="${n.at}">${ts(n.at)}</button><span>${h(n.issue)}</span><b>${h(n.fix)}</b></li>`).join("")}</ul>
             <div class="btns"><button class="btn sm" data-qa-adopt="${c.id}">Turn QA notes into notes</button></div>` : `<p class="empty">Not reviewed yet.</p><div class="btns"><button class="btn sm" data-run-close="qa">Run Gemini QA</button></div>`}</section>
     ${capsSection(c)}
     <section><h3>Picture notes (Gemini)</h3>
      ${open.length ? `<ul class="notelist">${open.map(n => `<li>✎ ${stampLink(n.text)} <span class="kbd">${h(n.at)}</span>${n.status === "error" ? `<br><span class="kbd err">⚠ ${h(n.result || "failed")}</span>` : ""}</li>`).join("")}</ul>` : `<p class="empty">No open notes.</p>`}
      <div class="noteadd">${mv ? `<button class="btn sm" id="mStamp" title="stamp the player's current time">⏱ <span id="mStampT">00:00.0</span></button>` : ""}<input id="mNote" placeholder="e.g. @00:12.4 he's off-centre · punch-ins stronger"><button class="btn primary sm" id="mAdd">Add</button></div>
      ${done.length ? `<details><summary class="kbd">${done.length} applied</summary><ul class="notelist done">${done.map(n => `<li>${h(n.text)} → <i>${h(n.result || "")}</i> <button class="tlink mono" data-reopen="${n.id}" title="put this note back in the open list">re-open</button></li>`).join("")}</ul></details>` : ""}</section>
     <section><h3>Punch-ins${c.beats ? " · placed by Gemini" : " · timer"}</h3>
      ${c.beats ? `<ul class="qalist">${c.beats.map(b => `<li class="${b.shot === "zoom" ? "sev-consider" : ""}"><span class="mono">${ts(b.at - (c.start || 0))}</span><span>${b.shot === "zoom" ? "→ tight" : "→ wide"} · ${h(b.kind.replace("_", " "))}</span><b>${h(b.why)}</b></li>`).join("")}</ul>` : `<p class="empty">No beats yet. Rendering asks Gemini for them first (needs the proxy).</p>`}
      <div class="btns"><button class="btn sm" data-run-close="beats">Run Gemini for beats</button></div></section>`;
  if (!CAPS || CAPS.key !== capsKey(c)) { if (c.rendered) loadCaps(c); } else wireCaps(c);
  $("#mFoot").innerHTML = `${open.length ? `<button class="btn primary" data-run-close="apply">Apply ${open.length} note${open.length === 1 ? "" : "s"} &amp; re-render</button>` : ""}<button class="btn" data-run-close="clip:${c.id}">Re-render as is</button><button class="btn quiet" id="mClose">Close</button>`;
  const add = async () => { const t = $("#mNote").value.trim(); if (!t) return; await api(`/ep/${EP}/note`, {target: "clip:" + MODAL, text: t}); await refresh(); drawClipModal(); };
  const vid = $("#mVideo");
  if (vid) {
    const fmtT = t => `${String(Math.floor(t / 60)).padStart(2, "0")}:${(t % 60).toFixed(1).padStart(4, "0")}`;
    vid.ontimeupdate = () => { if ($("#mStampT")) $("#mStampT").textContent = fmtT(vid.currentTime); };
    $("#mStamp").onclick = () => { const inp = $("#mNote"); const stamp = "@" + fmtT(vid.currentTime) + " "; inp.value = inp.value.replace(/^@\d+:\d+(\.\d+)?\s*/, ""); inp.value = stamp + inp.value; inp.focus(); vid.pause(); };
    document.querySelectorAll("[data-seek-m]").forEach(b => b.onclick = () => { vid.currentTime = +b.dataset.seekM; vid.play(); });
  }
  document.querySelectorAll("[data-reopen]").forEach(b => b.onclick = async () => { await reopenNote(b.dataset.reopen); drawClipModal(); });
  $("#mAdd").onclick = add; $("#mNote").onkeydown = e => { if (e.key === "Enter") { e.preventDefault(); add(); } };
  $("#mClose").onclick = closeModal;
  document.querySelectorAll("[data-run-close]").forEach(b => b.onclick = () => { closeModal(); run(b.dataset.runClose); });
  document.querySelectorAll("[data-qa-adopt]").forEach(b => b.onclick = async () => { for (const n of (q.notes || []).filter(n => n.severity !== "fyi")) await api(`/ep/${EP}/note`, {target: "clip:" + MODAL, text: `${ts(n.at)} ${n.issue} → ${n.fix}`}); await refresh(); drawClipModal(); });
}
function closeModal() { MODAL = null; $("#modal").hidden = true; document.body.style.overflow = ""; }
$("#modal").onclick = e => { if (e.target === $("#modal")) closeModal(); };
document.addEventListener("keydown", e => { if (MODAL && e.key === "Escape") closeModal(); });

// ----------------------------------------------------------------------------- gallery (lightbox over a set's slides)
let GAL = null;
function openGallery(setId, i) {
  const set = STATE.sets.find(x => x.id === setId); if (!set || !set.slides.length) return;
  GAL = {set, i}; $("#gal").hidden = false; drawGallery(); document.body.style.overflow = "hidden";
}
function drawGallery() {
  const {set, i} = GAL; const sl = set.slides[i];
  $("#galImg").src = sl.url; $("#galCap").textContent = `${set.id}·${String(i + 1).padStart(2, "0")} · ${set.slug} · ${i + 1} / ${set.slides.length}`;
  $("#galFile").textContent = sl.name;
  const dl = $("#galDl"); if (dl) { dl.href = sl.url.split("?")[0]; dl.download = sl.name; }
  const dz = $("#galDlSet"); if (dz) dz.href = `/ep/${encodeURIComponent(EP)}/set/${encodeURIComponent(set.id)}/zip`;
  const target = "set:" + set.id + "/" + (i + 1);
  $("#galLines").innerHTML = linesEditor(set, i); wireLines($("#galLines"));
  $("#galNote").dataset.note = target; $("#galNote").value = ""; $("#galNote").placeholder = `picture note on ${set.id}·${String(i + 1).padStart(2, "0")} — e.g. crop tighter on Jules · frame is blurry`;
  $("#galOpen").innerHTML = openNotes(target).map(n => `<div class="noteline">✎ ${h(n.text)}</div>`).join("");
  $("#galNote").onkeydown = async e => { if (e.key === "Enter" && $("#galNote").value.trim()) { e.preventDefault(); await api(`/ep/${EP}/note`, {target, text: $("#galNote").value.trim()}); toast("noted"); await refresh(); GAL.set = STATE.sets.find(x => x.id === set.id); drawGallery(); } };
  $("#galStrip").innerHTML = set.slides.map((s2, k) => `<button class="galThumb" data-k="${k}" aria-current="${k === i}" style="background-image:url(${s2.url})"></button>`).join("");
  $("#galStrip").querySelectorAll(".galThumb").forEach(b => b.onclick = () => { GAL.i = +b.dataset.k; drawGallery(); });
  $("#galStrip").querySelector('[aria-current="true"]')?.scrollIntoView({inline: "center", block: "nearest"});
}
function closeGallery() { GAL = null; $("#gal").hidden = true; document.body.style.overflow = ""; }
function galStep(d) { if (!GAL) return; GAL.i = (GAL.i + d + GAL.set.slides.length) % GAL.set.slides.length; drawGallery(); }
$("#gal").onclick = e => { if (e.target === $("#gal") || e.target.id === "galClose") closeGallery(); };
$("#galPrev").onclick = () => galStep(-1); $("#galNext").onclick = () => galStep(1);
document.addEventListener("keydown", e => { if (!GAL) return; if (editing($("#gal"))) { if (e.key === "Escape") document.activeElement.blur(); return; } if (e.key === "Escape") closeGallery(); if (e.key === "ArrowLeft") galStep(-1); if (e.key === "ArrowRight") galStep(1); });

$("#stopBtn").onclick = async () => { await api(`/ep/${EP}/stop`, {}); toast("stopping…"); poll(true); };
$("#sideToggle").onclick = () => { const open = $("#side").classList.toggle("closed") === false; $("#sideToggle").setAttribute("aria-expanded", open); };
$("#newBtn").onclick = () => { $("#newForm").hidden = !$("#newForm").hidden; };
$("#newForm").onsubmit = async e => { e.preventDefault(); const r = await api("/new", {number: $("#nNum").value, slug: $("#nSlug").value, guest: $("#nGuest").value, company: $("#nCo").value}); toast(r.out.split("\n")[0]); $("#newForm").hidden = true; await loadEpisodes(); };
setInterval(() => { $("#clock").textContent = new Date().toTimeString().slice(0, 8); }, 1000);
setInterval(loadEpisodes, 15000);                 // new folders on the drive show up on their own
loadEpisodes();
