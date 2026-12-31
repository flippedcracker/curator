// The content filter: the list of movies on its own tab, and the filter section of a movie's page (title.js).
// Mute chosen words in movies with .mcf files (read by Rivulet).
// Uses $, esc, api, toast and poll from index.html.
const wf = {rows: [], groups: [], sel: new Set(), limit: 300, openId: null, d: null, cues: null, dirty: false,
            cueQ: "", onlyFlagged: true, cueLimit: 200, words: false, jobKey: ""};

// ------------------------------------------------------------ helpers
const wfT = s => { if (s == null) return "–"; const neg = s < 0; s = Math.abs(s);
  const h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60), x = (s % 60).toFixed(3).padStart(6, "0");
  return (neg ? "-" : "") + (h ? `${h}:${String(m).padStart(2, "0")}:${x}` : `${m}:${x}`); };
const wfParseT = t => { const p = String(t).trim().replace(",", ".").split(":").map(Number);
  if (!p.length || p.some(Number.isNaN)) return NaN; return p.reduce((a, b) => a * 60 + b, 0); };
const reEsc = s => s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");

// The same matching as the server (wordfilter.word_rx / find_words).
function wfRx(words) {
  const parts = [...words].sort((a, b) => b.w.length - a.w.length).map(e => {
    const w = e.w.trim().toLowerCase(); if (!w) return null;
    const body = w.split(/\s+/).map(tok => tok.split(/(?<=[a-z])-(?=[a-z])/).map(reEsc).join("[\\s\\-]+")).join("[\\s\\-]+");
    return e.inside ? body : `(?<![a-z0-9])${body}(?:s|es|ing)?(?![a-z0-9])`;
  }).filter(Boolean);
  return parts.length ? new RegExp(parts.join("|"), "gi") : null;
}
function wfFind(text, groups) {
  const out = [];
  for (const g of groups) {
    const rx = g._rx || (g._rx = wfRx(g.words)); if (!rx) continue;
    rx.lastIndex = 0;
    for (const m of text.matchAll(rx)) {
      let a = m.index, b = a + m[0].length;
      while (a > 0 && /[\p{L}\p{N}*]/u.test(text[a - 1])) a--;
      while (b < text.length && /[\p{L}\p{N}*]/u.test(text[b])) b++;
      out.push([a, b, g.id]);
    }
  }
  out.sort((x, y) => x[0] - y[0]);
  const kept = [];
  for (const s of out) if (!kept.length || s[0] >= kept[kept.length - 1][1]) kept.push(s);
  return kept;
}
function wfMark(text, spans) {
  let h = "", at = 0;
  for (const [a, b] of spans) { h += esc(text.slice(at, a)) + `<mark>${esc(text.slice(a, b))}</mark>`; at = b; }
  return h + esc(text.slice(at));
}
// Whether each listed word in subtitle line i is muted, from its switch in the mutes list.
// Found words are matched to the line by word and by which time it occurs in the line, as when
// they were found. null: no switch for it (not found yet, or the lines changed since).
function wfSpanStates(i, text, spans) {
  const d = wf.d, seen = {};
  const hits = d && !d.stale ? (d.hits || []).filter(h => h.cue === i && h.how !== "extra") : [];
  return spans.map(sp => {
    const w = text.slice(sp[0], sp[1]).toLowerCase(), n = seen[w] = (seen[w] ?? -1) + 1;
    const h = hits.find(x => x.word.toLowerCase() === w && (x.n || 0) === n);
    return h ? !!h.mute : null;
  });
}
function wfGroupsFor(d) {
  const chosen = d?.groups;
  return wf.groups.filter(g => chosen ? chosen.includes(g.id) : g.on);
}

// ------------------------------------------------------------ list
async function wfLoadWords(again) {
  if (wf.groups.length && !again) return;
  const r = await api("/api/wf/words"); wf.groups = r.groups; wf.never = r.never;
}
async function wfShow() {
  await wfLoadWords();
  await wfLoadList();
}
async function wfLoadList() {
  const r = await api("/api/wf/movies");
  wf.rows = r.movies;
  const cats = [...new Set(wf.rows.map(x => x.category))].sort();
  const cur = $("#wfCat").value;
  $("#wfCat").innerHTML = `<option value="">All folders</option>` + cats.map(c => `<option value="${esc(c)}">${esc(c || "(top level)")}</option>`).join("");
  $("#wfCat").value = cats.includes(cur) ? cur : "";
  wfRender();
}
const WF_SUBS = {embedded: ["ok", "Embedded"], file: ["ok", "File"], image: ["part", "Image only"], none: ["no", "None"], unchecked: ["info", "Not checked yet"]};
const WF_STATE = {new: ["info", "Not processed"], queued: ["info", "Queued"], working: ["part", "Working…"],
                  ready: ["part", "Ready to publish"], published: ["ok", "Published"], error: ["no", "Error"]};
function wfMatches(r) {
  const q = $("#wfQ").value.trim().toLowerCase(), f = $("#wfFilter").value, c = $("#wfCat").value;
  if (c && r.category !== c) return false;
  if (q && !q.split(/\s+/).every(w => (r.name + " " + r.file).toLowerCase().includes(w))) return false;
  switch (f) {
    case "usable": return r.subs === "embedded" || r.subs === "file";
    case "nosubs": return r.subs === "image" || r.subs === "none";
    case "new": return r.state === "new";
    case "found": return r.hits > 0;
    case "waiting": return r.waiting;
    case "ready": return r.state === "ready";
    case "published": return r.state === "published";
    case "hasfilter": return r.has_filter;
    case "error": return r.state === "error";
  }
  return true;
}
function wfRender() {
  const rows = wf.rows.filter(wfMatches);
  $("#wfCounts").textContent = `${rows.length} of ${wf.rows.length} movies`;
  $("#wfRows").innerHTML = rows.slice(0, wf.limit).map(r => {
    const [sc, sl] = WF_SUBS[r.subs] || WF_SUBS.unchecked, [tc, tl] = WF_STATE[r.state];
    return `<tr class="row${wf.sel.has(r.id) ? " sel" : ""}" data-id="${esc(r.id)}">
      <td><input type="checkbox" class="chk" ${wf.sel.has(r.id) ? "checked" : ""}></td>
      <td><div class="name">${esc(r.name)}</div><div class="sub">${esc(r.file.split("/").pop())}</div></td>
      <td class="hide-sm sub">${esc(r.category)}</td>
      <td><span class="b ${sc}">${sl}</span></td>
      <td>${r.hits == null && !r.other_on && !r.other_off ? `<span class="sub">–</span>`
        : `${(r.hits || 0) + r.other_on} on${r.estimated ? ` <span class="sub">(${r.estimated} estimated)</span>` : ""}`}</td>
      <td><span class="b ${tc}" title="${esc(r.error || "")}">${tl}</span>${r.waiting ? `<span class="b info" title="A new movie. The words are found as soon as it has English subtitles.">Waiting for subtitles</span>` : ""}${r.has_filter && r.state !== "published" ? `<span class="b info">Has a filter</span>` : ""}${r.skips_on ? `<span class="b info">${r.skips_on} scene skip${r.skips_on === 1 ? "" : "s"}</span>` : ""}</td></tr>`;
  }).join("") || `<tr><td colspan="6" class="sub">No movies match.</td></tr>`;
  $("#wfMore").hidden = rows.length <= wf.limit;
  $("#wfSelCount").textContent = `${wf.sel.size} selected`;
  $("#wfProcess").disabled = !wf.sel.size;
  const ready = wfReady().length;
  $("#wfPublish").disabled = !ready; $("#wfPublish").textContent = ready ? `Publish ${ready} ready` : "Publish";
  $("#wfSelAll").checked = rows.length > 0 && rows.every(r => wf.sel.has(r.id));
}
const wfReady = () => wf.rows.filter(r => wf.sel.has(r.id) && r.state === "ready");
$("#wfPublish").onclick = async () => {
  const rows = wfReady(), est = rows.filter(r => r.estimated).length;
  if (!confirm(`Publish the filters of ${rows.length} movie${rows.length === 1 ? "" : "s"}?` + (est ? `\n\n${est} of them have mutes that were placed by estimate, which you may want to listen to first.` : ""))) return;
  $("#wfPublish").disabled = true;
  try {
    const r = await api("/api/wf/publish-many", {method: "POST", body: {ids: rows.map(x => x.id)}});
    toast(`${r.published} published` + (r.nothing ? `, ${r.nothing} had nothing to mute or skip` : "") + (r.failures ? `. ${r.failures} failed: ${r.failed[0]}` : ""));
    wf.sel.clear();
  } catch (e) { toast(e.message); }
  poll(); wfLoadList();
};
$("#wfRows").addEventListener("click", e => {
  const tr = e.target.closest("tr[data-id]"); if (!tr) return;
  const id = tr.dataset.id;
  if (e.target.classList.contains("chk")) { e.target.checked ? wf.sel.add(id) : wf.sel.delete(id); wfRender(); return; }
  goTitle(id, "filter");
});
$("#wfSelAll").onchange = e => { wf.rows.filter(wfMatches).forEach(r => e.target.checked ? wf.sel.add(r.id) : wf.sel.delete(r.id)); wfRender(); };
["#wfQ", "#wfFilter", "#wfCat"].forEach(s => $(s).addEventListener("input", () => { wf.limit = 300; wfRender(); }));
$("#wfMoreBtn").onclick = () => { wf.limit += 300; wfRender(); };
$("#wfProcess").onclick = async () => {
  const r = await api("/api/wf/process", {method: "POST", body: {ids: [...wf.sel]}});
  toast(`${r.queued} movie(s) queued`); wf.sel.clear(); poll(); wfLoadList();
};

// ------------------------------------------------------------ word list
$("#wfWordsBtn").onclick = () => { wf.words = !wf.words; $("#wfWords").hidden = !wf.words; if (wf.words) { wfRenderWords(); wfRenderNever(); } };
function wfRenderWords() {
  $("#wfGroups").innerHTML = wf.groups.map((g, gi) => `<div class="card2 wfg" data-g="${gi}">
    <div class="row-flex" style="margin-bottom:8px">
      <input type="text" class="gname" value="${esc(g.name)}" style="flex:1;min-width:140px">
      <label class="row-flex sub"><input type="checkbox" class="chk gon" ${g.on ? "checked" : ""}> Mute by default</label>
      <button class="link grm">Remove</button></div>
    <div>${g.words.map((w, wi) => `<span class="chip${w.inside ? " in" : ""}" data-w="${wi}" title="${w.inside ? "Also matches inside longer words. Click to match whole words only." : "Matches the whole word (and -s, -es, -ing). Click to also match inside longer words."}">${w.inside ? "…" : ""}${esc(w.w)}${w.inside ? "…" : ""}<button aria-label="Remove">×</button></span>`).join("")}</div>
    <input type="text" class="gadd" placeholder="Add a word or phrase, then Enter" style="width:100%;margin-top:4px"></div>`).join("");
  wfTry();
}
$("#wfGroups").addEventListener("click", e => {
  const card = e.target.closest(".wfg"); if (!card) return;
  const g = wf.groups[+card.dataset.g];
  const chip = e.target.closest(".chip");
  if (chip && e.target.tagName === "BUTTON") { g.words.splice(+chip.dataset.w, 1); g._rx = null; wfRenderWords(); return; }
  if (chip) { const w = g.words[+chip.dataset.w]; w.inside = !w.inside; g._rx = null; wfRenderWords(); return; }
  if (e.target.classList.contains("grm") && confirm(`Remove the group “${g.name}”?`)) { wf.groups.splice(+card.dataset.g, 1); wfRenderWords(); }
});
$("#wfGroups").addEventListener("change", e => {
  const card = e.target.closest(".wfg"); if (!card) return;
  const g = wf.groups[+card.dataset.g];
  if (e.target.classList.contains("gon")) g.on = e.target.checked;
  if (e.target.classList.contains("gname")) g.name = e.target.value;
  wfTry();
});
$("#wfGroups").addEventListener("keydown", e => {
  if (e.key !== "Enter" || !e.target.classList.contains("gadd")) return;
  const g = wf.groups[+e.target.closest(".wfg").dataset.g];
  const w = e.target.value.trim().toLowerCase();
  if (w && !g.words.some(x => x.w === w)) { g.words.push({w, inside: false}); g._rx = null; }
  wfRenderWords();
  $(`.wfg[data-g="${wf.groups.indexOf(g)}"] .gadd`).focus();
});
$("#wfAddGroup").onclick = () => { wf.groups.push({id: "", name: "New group", on: false, words: []}); wfRenderWords(); };
$("#wfSaveWords").onclick = async () => {
  try {
    const r = await api("/api/wf/words", {method: "PUT", body: {groups: wf.groups.map(({_rx, ...g}) => g)}});
    wf.groups = r.groups; wfRenderWords(); toast("Word list saved");
  } catch (e) { toast(e.message); }
};
$("#wfReloadWords").onclick = async () => { await wfLoadWords(true); wfRenderWords(); };
// Words never to mute: one movie's own, and those for every movie.
const wfNorm = w => w.trim().toLowerCase().replace(/(?<=[a-z])[\s-]+(?=[a-z])/g, " ");
const wfNeverChip = (w, all, label) => `<span class="chip">${esc(w)}${label ? ` <span class="sub">${label}</span>` : ""}<button class="wfunnever" data-w="${esc(w)}" data-all="${all ? 1 : ""}" title="Mute it again" aria-label="Mute ${esc(w)} again">×</button></span>`;
function wfRenderNever() {
  $("#wfNever").innerHTML = (wf.never || []).map(w => wfNeverChip(w, true, "")).join("") + `<input type="text" id="wfNeverAdd" placeholder="Add a word, press Enter" style="width:190px">`;
}
async function wfSetNever(word, everywhere, on) {
  const id = wf.openId;
  const r = await api("/api/wf/never", {method: "POST", body: {word, id, everywhere, on}});
  wf.never = r.never; wfRenderNever(); wfTry();
  toast((on ? `“${word}” won't be muted ${everywhere ? "in any movie" : "in this movie"}` : `“${word}” can be muted again`)
    + (r.published ? `. ${r.published} filter file${r.published === 1 ? "" : "s"} updated` : "") + (r.failed ? `. ${r.failed} couldn't be updated: publish them by hand` : ""));
  if (id) await wfOpen(id); else await wfLoadList();
}
$("#wfNever").addEventListener("keydown", async e => {
  if (e.key !== "Enter" || e.target.id !== "wfNeverAdd" || !e.target.value.trim()) return;
  try { await wfSetNever(wfNorm(e.target.value), true, true); $("#wfNeverAdd").focus(); } catch (err) { toast(err.message); }
});
$("#wfNever").addEventListener("click", async e => {
  if (!e.target.classList.contains("wfunnever")) return;
  try { await wfSetNever(e.target.dataset.w, true, false); } catch (err) { toast(err.message); }
});
function wfTry() {
  const t = $("#wfTry").value;
  const on = wf.groups.filter(g => g.on), spans = wfFind(t, on).filter(s => !(wf.never || []).includes(wfNorm(t.slice(s[0], s[1]))));
  $("#wfTryOut").innerHTML = t ? (spans.length ? wfMark(t, spans) + ` <span class="sub">· muted: ${spans.map(s => esc(t.slice(s[0], s[1]))).join(", ")}</span>`
    : `<span class="sub">Nothing in that line would be muted (groups switched on: ${on.map(g => esc(g.name)).join(", ") || "none"}).</span>`) : "";
}
$("#wfTry").addEventListener("input", wfTry);

// ------------------------------------------------------------ one movie
async function wfOpen(id, fresh = false) {
  const changing = wf.openId !== id;
  wf.openId = id;
  if (changing) {
    wf.dirty = false; wf.cues = null; wf.d = null; wf.muteFilter = "";
    for (const c of ["Subs", "Words", "Hits", "Scenes", "Pub", "Edit"]) $(`#wf${c}Card`).innerHTML = "";
    $("#wfState").innerHTML = `<span class="sub">Loading…</span>`;
  }
  let d;
  try {
    await wfLoadWords(); d = await api("/api/wf/movie?id=" + encodeURIComponent(id) + (fresh ? "&fresh=1" : "")); }
  catch (e) { if (wf.openId === id) $("#wfState").innerHTML = `<span class="state-error">${esc(e.message)}</span>`; return; }
  if (wf.openId !== id) return;
  const newSubs = !wf.d || wf.d.row.id !== id || (wf.d.working?.version !== d.working?.version);
  wf.d = d;
  wfRenderTop();
  if (!wf.dirty && (newSubs || !wf.cues)) { wf.cues = d.working ? d.working.cues.map(c => [...c]) : null; wfRenderEditor(); }
}
// The movie's page was left (title.js has asked about unsaved edits).
function wfLeave() { wf.openId = null; wf.d = null; wf.cues = null; wf.dirty = false; wf.skipEdit = null; $("#wfAudio").pause(); }

function wfRenderTop() {
  const d = wf.d, r = d.row, job = d.job, w = d.working;
  const [tc, tl] = WF_STATE[r.state];
  $("#wfState").innerHTML = `<span class="b ${tc}">${tl}</span>${r.waiting ? `<span class="b info">Waiting for subtitles</span>` : ""}`;

  // Subtitles
  const cur = w?.source;
  let s = `<h3>Subtitles</h3>`;
  if (w) s += `<p style="margin:0 0 8px">Using <b>${esc(d.sources.find(x => x.key === cur)?.label || cur)}</b> · ${w.cues.length} lines${w.edited ? ` · <span class="state-review">edited here</span>` : ""}</p>`;
  else s += `<p class="sub" style="margin:0 0 8px">Not loaded yet. “Find the words” uses the first usable source below.</p>`;
  if (d.sources.length) {
    s += `<div class="row-flex"><select id="wfSrc" style="flex:1;min-width:200px">${d.sources.map(x =>
      `<option value="${esc(x.key)}" ${x.usable ? "" : "disabled"} ${x.key === cur ? "selected" : ""}>${esc(x.label)}${x.hi ? " · SDH" : ""}${x.forced ? " · forced (only foreign lines)" : ""}${x.usable ? "" : " · image-based, can't be read"}</option>`).join("")}</select>
      <button id="wfUseSrc">${w ? "Use these instead" : "Load these"}</button></div>`;
  } else s += `<p class="state-review" style="margin:0 0 8px">No English subtitles for this file.</p>`;
  s += `<div class="row-flex" style="margin-top:8px"><button id="wfBazarr">Ask Bazarr to look for subtitles</button>
        <button class="link" id="wfRecheck">Look for new subtitle files</button></div>`;
  const reading = job && (job.action === "load" || job.step === "Reading subtitles");
  if (reading) s += `<p class="sub" style="margin-bottom:0"><span id="wfLoadProg">${wfProgText(job)}</span><br>An embedded track means reading through the whole movie file.</p>`;
  $("#wfSubsCard").innerHTML = s;

  // Words to mute
  const chosen = d.groups, eff = wfGroupsFor(d);
  let g = `<h3>Words to mute</h3>
    <label class="row-flex"><input type="radio" name="wfgm" value="list" ${chosen ? "" : "checked"}> The word list's choice
      <span class="sub">(${wf.groups.filter(x => x.on).map(x => esc(x.name)).join(", ") || "nothing switched on"})</span></label>
    <label class="row-flex"><input type="radio" name="wfgm" value="own" ${chosen ? "checked" : ""}> Just for this movie:</label>
    <div class="row-flex" style="margin:4px 0 10px 24px">${wf.groups.map(x => `<label class="row-flex"><input type="checkbox" class="chk wfgc" value="${esc(x.id)}"
      ${eff.some(y => y.id === x.id) ? "checked" : ""} ${chosen ? "" : "disabled"}> ${esc(x.name)}</label>`).join("")}</div>`;
  const busy = job && job.action === "process";
  g += `<div class="row-flex"><button class="primary" id="wfGo" ${busy || !eff.length ? "disabled" : ""}>${d.hits ? "Find the words again" : "Find the words"}</button>
        <span class="sub" id="wfProg">${busy ? wfProgText(job) : ""}</span></div>`;
  const pg = d.processed_groups;
  if (d.stale) g += `<p class="state-review">The subtitles changed since the words were found. Find them again to update the list below.</p>`;
  else if (d.hits && pg && (pg.length !== eff.length || eff.some(x => !pg.includes(x.id)))) g += `<p class="state-review">The words to mute changed since this movie was processed. Find them again.</p>`;
  if (r.error) g += `<p class="state-error">${esc(r.error)}</p>`;
  g += `<p class="sub" style="margin-bottom:0">Each line with a listed word is played to the speech recognizer${d.centre ? " (centre channel, where the dialogue is)" : ""} to find exactly when it's said.
        Words spoken without a subtitle line aren't found.${d.model ? ` Last run: ${esc(d.model)} model.` : ""}</p>`;
  $("#wfWordsCard").innerHTML = g;

  wfRenderMutes();
}

// Every mute in the filter, each with its own switch: the words found here, and the filter's other mutes
// (made by the family-filter skill, by hand, or by Curator before).
function wfMuteItems(d) {
  const out = (d.hits || []).map((x, i) => ({kind: "word", index: i, start: x.start, end: x.end, on: !!x.mute, x}));
  (d.other || []).forEach(o => out.push({kind: "other", key: o.key, start: o.start, end: o.end, on: !!o.on, o}));
  return out.sort((a, b) => a.start - b.start);
}
function wfRenderMutes() {
  const d = wf.d, r = d.row, all = wfMuteItems(d), f = wf.muteFilter || "";
  const shown = all.filter(m => !f || (f === "on" ? m.on : f === "off" ? !m.on : f === "word" ? m.kind === "word"
    : f === "other" ? m.kind === "other" : f === "estimated" ? m.x?.how === "estimated" : true));
  const on = all.filter(m => m.on).length, est = all.filter(m => m.on && m.x?.how === "estimated").length;
  let h = `<h3>Mutes · ${on} on · ${all.length - on} off</h3>`;
  if (d.never.length || d.never_all.length) h += `<div class="row-flex" style="margin-bottom:8px"><span class="sub">Never muted:</span>${d.never.map(w => wfNeverChip(w, false, "this movie")).join("")}${d.never_all.map(w => wfNeverChip(w, true, "any movie")).join("")}</div>`;
  if (!all.length) h += `<p class="sub" style="margin:0">${d.hits ? "None of the listed words are in the subtitles." : "No mutes yet. “Find the words” finds them in the subtitles."}</p>`;
  else {
    if (est) h += `<p class="state-review" style="margin-top:0">${est} word(s) weren't heard clearly, so a wider stretch around where they should be is muted. Listen to check them.</p>`;
    h += `<div class="row-flex" style="margin-bottom:8px">
      <select id="wfMuteF">${[["", "Every mute"], ["on", "On"], ["off", "Off"], ["word", "Found here"], ["other", "From the filter file"], ["estimated", "Estimated"]]
        .map(([v, l]) => `<option value="${v}" ${v === f ? "selected" : ""}>${l}</option>`).join("")}</select>
      <span class="sub">${shown.length} shown</span><span class="spacer"></span>
      <button id="wfAllOn" ${shown.some(m => !m.on) ? "" : "disabled"}>Turn on all shown</button>
      <button id="wfAllOff" ${shown.some(m => m.on) ? "" : "disabled"}>Turn off all shown</button></div>
      <table class="wfhits"><thead><tr><th>On</th><th>Time</th><th>What</th><th>From</th><th>Listen</th><th></th></tr></thead><tbody>` +
      shown.map(m => {
        let what, from;
        if (m.kind === "word") {
          const x = m.x;
          from = {heard: ["ok", "Heard"], estimated: ["part", "Estimated"], extra: ["info", "Heard, not in subtitles"], "by hand": ["info", "Set by hand"]}[x.how] || ["info", x.how];
          const at = x.how === "extra" ? -1 : x.text.toLowerCase().indexOf(x.word.toLowerCase());
          what = at >= 0 ? wfMark(x.text, [[at, at + x.word.length]]) : `<mark>${esc(x.heard || x.word)}</mark> <span class="sub">· ${esc(x.text)}</span>`;
        } else {
          from = ["info", m.o.curator ? "Filter file (Curator, earlier)" : "Filter file"];
          what = `${esc(m.o.label)} <span class="sub">· ${(m.end - m.start).toFixed(1)} s</span>`;
        }
        const time = m.kind === "word" ? `<button class="link wfedit" title="Change the time">${wfT(m.start)}</button>` : wfT(m.start);
        return `<tr class="${m.on ? "" : "kept"}" data-kind="${m.kind}" data-i="${m.index ?? ""}" data-key="${esc(m.key || "")}">
          <td><input type="checkbox" class="chk wfmute" ${m.on ? "checked" : ""}></td><td class="mono">${time}</td><td>${what}</td>
          <td><span class="b ${from[0]}">${from[1]}</span></td>
          <td class="nowrap"><button class="wfplay" data-m="0" title="Play the original">▶</button> <button class="wfplay" data-m="1" title="Play it with the mutes that are on">▶ muted</button></td>
          <td>${m.kind !== "word" ? "" : m.x.never ? `<span class="b info">Never muted</span>` : `<select class="wfnever" aria-label="Never mute ${esc(m.x.word)}"><option value="">Never mute…</option>
            <option value="movie">“${esc(m.x.word)}” in this movie</option><option value="all">“${esc(m.x.word)}” in any movie</option></select>`}</td></tr>`;
      }).join("") + `</tbody></table>`;
  }
  $("#wfHitsCard").innerHTML = h; $("#wfHitsCard").hidden = false;

  // Publishing
  const ex = d.existing;
  let p = `<h3>Filter file</h3>`;
  if (ex?.unreadable) p += `<p class="state-error">filters/${esc(ex.file)} exists but can't be read.</p>`;
  else if (ex) p += `<p style="margin:0 0 8px"><a href="/filters/${encodeURIComponent(ex.file)}" target="_blank" rel="noopener">filters/${esc(ex.file)}</a>
      has ${ex.mutes} mute(s) and ${ex.skips.length} scene skip(s).</p>`;
  else p += `<p class="sub" style="margin:0 0 8px">No filter for this movie yet.</p>`;
  const pending = d.unpublished || r.state === "ready";
  p += `<div class="row-flex"><button class="primary" id="wfPub" ${all.length || ex || d.skips?.length ? "" : "disabled"}>Publish filter</button>
        <span class="${pending ? "state-review" : "sub"}">${pending ? "Changes here aren't in the filter file until you publish."
          : d.published_at ? `Published ${new Date(d.published_at * 1000).toLocaleString()}.` : ""}</span></div>`;
  $("#wfPubCard").innerHTML = p;
  wfRenderScenes();
}

// ------------------------------------------------------------ scene skips
const wfLen = s => s < 60 ? `${s.toFixed(1)} s` : `${Math.floor(s / 60)}:${String(Math.round(s % 60)).padStart(2, "0")} min`;
function wfCatLabel(c) { return (wf.d.skip_cats.find(x => x[0] === c) || [c, c])[1]; }
function wfRenderScenes() {
  const d = wf.d, skips = d.skips || [], ed = wf.skipEdit?.movie === d.row.id ? wf.skipEdit : null;
  const on = skips.filter(x => x.on).length;
  let h = `<h3>Scene skips · ${on} on${skips.length > on ? ` · ${skips.length - on} off` : ""}</h3>`;
  if (skips.length) {
    h += `<table class="wfhits"><thead><tr><th>On</th><th>Time</th><th>Length</th><th>What</th><th></th></tr></thead><tbody>` +
      skips.map(x => { const sp = x.spans[0];
        return `<tr class="${x.on ? "" : "kept"}" data-sid="${esc(x.id)}">
          <td><input type="checkbox" class="chk wfskon" ${x.on ? "checked" : ""}></td>
          <td class="mono">${wfT(x.start)} – ${wfT(x.end)}</td><td class="mono">${wfLen(x.end - x.start)}</td>
          <td>${esc(wfCatLabel(sp[0]))}${x.spans.length > 1 ? ` <span class="sub">+ ${x.spans.slice(1).map(z => esc(wfCatLabel(z[0]))).join(", ")}</span>` : ""}
            ${sp[2] === "audio" ? ` <span class="b info">sound only</span>` : ""}${sp[3] ? `<div class="sub">${esc(sp[3])}</div>` : ""}</td>
          <td class="nowrap"><button class="wfskedit">Edit</button></td></tr>`; }).join("") + `</tbody></table>`;
  } else h += `<p class="sub">No scene skips in this movie's filter yet.</p>`;
  if (ed) h += wfSkipEditor(ed);
  else h += `<div class="row-flex" style="margin-top:8px"><button id="wfSkAdd">Add a skip…</button></div>`;

  h += `<h3 style="margin-top:20px">Possible scenes, from the subtitles</h3>`;
  if (d.hints == null) h += `<p class="sub">Load subtitles (in the Subtitles card above) to look for them.</p>`;
  else {
    const open = d.hints.filter(x => !x.dismissed && !x.covered), rest = d.hints.filter(x => x.dismissed || x.covered);
    if (!d.hint_tags) h += `<p class="state-review">These subtitles don't describe sounds, so only what's said is checked. SDH subtitles (marked SDH above) find more.</p>`;
    if (!open.length) h += `<p class="sub">${d.hints.length ? "Nothing left to check." : "Nothing in the subtitles points at a scene."}</p>`;
    h += open.map(wfHintHtml).join("");
    if (rest.length) {
      const cov = rest.filter(x => x.covered && !x.dismissed).length, dis = rest.filter(x => x.dismissed).length;
      h += `<p class="sub">${[cov ? `${cov} already inside a skip` : "", dis ? `${dis} marked not a scene` : ""].filter(Boolean).join(" · ")}
        · <button class="link" id="wfHintAll">${wf.allHints ? "Hide them" : "Show them"}</button></p>`;
      if (wf.allHints) h += rest.map(wfHintHtml).join("");
    }
    h += `<p class="sub" style="margin-bottom:0">Found from sound tags like [moaning] and words like “naked” or “in bed”: somewhere to look, not a check.
      Nudity nobody talks about isn't found this way.</p>`;
  }
  $("#wfScenesCard").innerHTML = h;
}
function wfHintHtml(x) {
  const [lc, ll] = x.score >= 6 ? ["no", "Likely"] : ["part", "Possible"];
  return `<div class="wfhint" data-key="${esc(x.key)}">
    <div class="row-flex"><b class="mono">${wfT(x.start)} – ${wfT(x.end)}</b> <span class="b ${lc}">${ll}</span>
      ${x.covered ? `<span class="b ok">Inside a skip</span>` : ""}${x.dismissed ? `<span class="b info">Not a scene</span>` : ""}
      <span class="spacer"></span><button class="wfhlook" title="Open it in the skip editor, with frames to see what's there">Look</button>
      <button class="wfhdis">${x.dismissed ? "Bring back" : "Not a scene"}</button></div>
    <div class="sub">${x.lines.map(l => `<span class="mono">${wfT(l[0])}</span> ${wfMark(l[1], l[2])}`).join("<br>")}${x.more ? `<br>…and ${x.more} more line(s)` : ""}</div></div>`;
}
// edge: "s" or "e" for the strips around the start and end, which get a link to move that edge to the frame.
function wfFrames(ts, cls, edge) {
  const set = edge === "s" ? "start here" : edge === "e" ? "show from here" : "";
  return ts.filter(t => t >= 0).map(t => `<figure class="wffr ${cls(t)}" data-t="${t.toFixed(3)}" title="Click to zoom in">
    <img loading="lazy" alt="" onerror="wfFrameErr(this)" src="${wfFrameUrl(t, 320)}"><figcaption>${wfT(t)}${set
      ? ` · <button class="link wfset" data-edge="${edge}">${set}</button>` : ""}</figcaption></figure>`).join("");
}
const wfFrameUrl = (t, w) => `/api/wf/frame?id=${encodeURIComponent(wf.d.row.id)}&t=${Math.max(0, t).toFixed(3)}&w=${w}`;

// ------------------------------------------------------------ zoomed frame
// One frame large, stepping through the movie; the skip's edges can be moved from here.
function wfZoom(t) {
  wf.zoom = {t};
  $("#wfZoom").hidden = false;
  wfZoomShow();
}
function wfZoomShow() {
  const z = wf.zoom, x = wf.skipEdit?.draft, step = wf.frameStep || 1;
  const t = z.t = Math.max(0, +z.t.toFixed(3));
  const img = $("#wfZImg");
  img.classList.toggle("bright", !!wf.zoomBright);
  $("#wfZErr").hidden = true; img.hidden = false;
  img.onerror = () => { img.hidden = true; $("#wfZErr").hidden = false; };
  img.src = wfFrameUrl(t, 1280);
  for (const n of [t + step, t - step]) if (n >= 0) new Image().src = wfFrameUrl(n, 1280);   // ready for the next step
  const inside = x && t >= x.start && t < x.end;
  $("#wfZT").innerHTML = `${wfT(t)}${x ? ` <span class="b ${inside ? "no" : "ok"}">${inside ? "skipped" : "shown"}</span>` : ""}`;
  $("#wfZStep").textContent = `← → move ${step} s · with Shift ${+(step * 5).toFixed(2)} s · Esc closes`;
  $("#wfZStart").hidden = $("#wfZEnd").hidden = !x;
}
function wfZoomStep(k) { wf.zoom.t += k * (wf.frameStep || 1); wfZoomShow(); }
function wfZoomClose() { wf.zoom = null; $("#wfZoom").hidden = true; $("#wfZImg").removeAttribute("src"); }
function wfZoomSet(edge) {
  const x = wf.skipEdit?.draft; if (!x) return;
  wfDraftFromInputs();
  x[edge === "s" ? "start" : "end"] = wf.zoom.t;
  wfRenderScenes(); wfZoomShow();
  toast(edge === "s" ? `The skip now starts at ${wfT(x.start)}` : `The movie now shows again at ${wfT(x.end)}`);
}
$("#wfZoom").addEventListener("click", e => {
  const t = e.target;
  if (t.id === "wfZClose" || t.id === "wfZoom" || t.classList.contains("stage")) wfZoomClose();
  else if (t.classList.contains("prev")) wfZoomStep(-1);
  else if (t.classList.contains("next")) wfZoomStep(1);
  else if (t.id === "wfZStart") wfZoomSet("s");
  else if (t.id === "wfZEnd") wfZoomSet("e");
});
$("#wfZB").addEventListener("change", e => { wf.zoomBright = e.target.checked; wfZoomShow(); });
document.addEventListener("keydown", e => {
  if (!wf.zoom) return;
  if (e.key === "Escape") wfZoomClose();
  else if (e.key === "ArrowLeft") wfZoomStep(e.shiftKey ? -5 : -1);
  else if (e.key === "ArrowRight") wfZoomStep(e.shiftKey ? 5 : 1);
  else return;
  e.preventDefault(); e.stopImmediatePropagation();
}, true);
// A frame that couldn't be read: say so in its place, and once per strip ask the server why.
async function wfFrameErr(img) {
  const url = img.src;
  img.outerHTML = `<div class="wffr-err">couldn't read</div>`;
  const note = $("#wfFrameNote");
  if (!note || note.dataset.asked) return;
  note.dataset.asked = "1";
  try {
    const r = await fetch(url);
    if (r.ok) return;
    const d = await r.json().catch(() => ({}));
    note.textContent = d.detail || `Couldn't read frames (error ${r.status}).`;
    note.hidden = false;
  } catch { /* offline: the placeholders say enough */ }
}
function wfSkipEditor(ed) {
  const x = ed.draft, sp = x.spans[0], step = wf.frameStep || 1, cats = [...wf.d.skip_cats];
  if (!cats.some(c => c[0] === sp[0])) cats.push([sp[0], sp[0]]);
  const around = t => [-3, -2, -1, 0, 1, 2, 3].map(k => +(t + k * step).toFixed(3));
  const len = x.end - x.start, inside = len > 0 ? [...Array(7)].map((_, k) => x.start + len * (k + 0.5) / 7) : [];
  return `<div class="wfsked" id="wfSked">
    <div class="row-flex"><b>${ed.id ? "Edit skip" : "New skip"}</b><span class="spacer"></span>
      <label>Frames every <select id="wfSkStep">${[[1, "1 s"], [0.5, "½ s"], [0.25, "¼ s"], [0.1, "0.1 s"]].map(([v, l]) => `<option value="${v}" ${v === step ? "selected" : ""}>${l}</option>`).join("")}</select></label></div>
    <div class="row-flex">
      <label>From <input type="text" id="wfSkS" class="mono" value="${wfT(x.start)}" style="width:118px"></label>
      <button id="wfSnapS" title="Move the start to the nearest shot change, so the jump looks clean">Snap to cut</button>
      <label>to <input type="text" id="wfSkE" class="mono" value="${wfT(x.end)}" style="width:118px"></label>
      <button id="wfSnapE" title="Move the end to the nearest shot change">Snap to cut</button>
      <span class="sub">${len > 0 ? wfLen(len) : "the end must be after the start"}</span></div>
    <div class="row-flex">
      <select id="wfSkCat">${cats.map(([v, l]) => `<option value="${esc(v)}" ${v === sp[0] ? "selected" : ""}>${esc(l)}</option>`).join("")}</select>
      <select id="wfSkSev" title="How strong: Rivulet can be set to act only on stronger ones">${["low", "medium", "high"].map(v => `<option ${v === sp[1] ? "selected" : ""}>${v}</option>`).join("")}</select>
      <select id="wfSkCh"><option value="both" ${sp[2] !== "audio" ? "selected" : ""}>Skip the scene</option><option value="audio" ${sp[2] === "audio" ? "selected" : ""}>Mute the sound only</option></select>
      <input type="text" id="wfSkNote" placeholder="What happens (a note for later)" value="${esc(sp[3] || "")}" style="flex:1;min-width:200px"></div>
    ${x.spans.length > 1 ? `<p class="sub" style="margin:0">Also filed as ${x.spans.slice(1).map(z => esc(wfCatLabel(z[0]))).join(", ")} (kept).</p>` : ""}
    <p class="state-review" id="wfFrameNote" style="margin:0" hidden></p>
    <div class="wfstrip-h">Start · “start here” under the first frame to skip <span id="wfCutsS"></span></div>
    <div class="wfstrip" data-edge="s">${wfFrames(around(x.start), t => t >= x.start && t < x.end ? "in" : "", "s")}</div>
    <div class="wfstrip-h">Inside the skip</div>
    <div class="wfstrip">${wfFrames(inside, () => "in")}</div>
    <div class="wfstrip-h">End · “show from here” under the first frame to show again <span id="wfCutsE"></span></div>
    <div class="wfstrip" data-edge="e">${wfFrames(around(x.end), t => t >= x.start && t < x.end ? "in" : "", "e")}</div>
    <div class="row-flex"><button class="primary" id="wfSkSave" ${len > 0 ? "" : "disabled"}>Save skip</button><button id="wfSkCancel">Cancel</button>
      ${ed.id ? `<button id="wfSkDel">Delete skip</button>` : ""}<span class="sub">Frames with a red edge are skipped. Click a frame to zoom in. Saved skips go into the filter file when you publish.</span></div></div>`;
}
function wfEditSkip(draft, id = null) {
  wf.skipEdit = {movie: wf.d.row.id, id, draft: JSON.parse(JSON.stringify(draft))};
  wfRenderScenes();
  $("#wfSked")?.scrollIntoView({block: "nearest", behavior: "smooth"});
}
async function wfSaveSkips(skips, msg) {
  const id = wf.d.row.id;
  const r = await api("/api/wf/skips", {method: "POST", body: {id, skips}});
  wf.d.skips = r.skips; wf.d.unpublished = true;
  if (msg) toast(msg);
  await wfOpen(id);
}
async function wfSnap(edge) {
  const x = wf.skipEdit.draft, t = edge === "s" ? x.start : x.end, box = $(edge === "s" ? "#wfCutsS" : "#wfCutsE");
  box.innerHTML = `<span class="sub">looking for cuts…</span>`;
  const r = await api(`/api/wf/shots?id=${encodeURIComponent(wf.d.row.id)}&start=${(t - 4).toFixed(3)}&end=${(t + 4).toFixed(3)}`);
  if (!r.cuts.length) { box.innerHTML = `<span class="sub">no cut within 4 s</span>`; return; }
  const best = r.cuts.reduce((a, b) => Math.abs(b - t) < Math.abs(a - t) ? b : a);
  x[edge === "s" ? "start" : "end"] = best;
  wfRenderScenes();
  $(edge === "s" ? "#wfCutsS" : "#wfCutsE").innerHTML = `<span class="sub">cuts near here:</span> ` +
    r.cuts.map(c => `<button class="link wfcut" data-edge="${edge}" data-t="${c}">${wfT(c)}</button>`).join(" ");
}
function wfDraftFromInputs() {
  const x = wf.skipEdit?.draft; if (!x || !$("#wfSked")) return x;
  const a = wfParseT($("#wfSkS").value), b = wfParseT($("#wfSkE").value);
  if (a >= 0) x.start = a; if (b >= 0) x.end = b;
  x.spans[0] = [$("#wfSkCat").value, $("#wfSkSev").value, $("#wfSkCh").value, $("#wfSkNote").value.trim()];
  return x;
}
$("#wfScenesCard").addEventListener("click", async e => {
  const t = e.target, d = wf.d; if (!d) return;
  const skips = d.skips || [];
  try {
    if (t.id === "wfSkAdd") {
      const at = skips.length ? skips[skips.length - 1].end + 60 : 600;
      wfEditSkip({start: at, end: at + 30, spans: [["sex", "high", "both", ""]], on: true});
    } else if (t.classList.contains("wfskedit")) {
      const x = skips.find(z => z.id === t.closest("tr").dataset.sid); wfEditSkip(x, x.id);
    } else if (t.id === "wfSkCancel") { wf.skipEdit = null; wfRenderScenes(); }
    else if (t.id === "wfSkSave") {
      const x = wfDraftFromInputs(), ed = wf.skipEdit;
      if (!(x.end > x.start)) { toast("The end must be after the start"); return; }
      const list = ed.id ? skips.map(z => z.id === ed.id ? {...x, id: ed.id} : z) : [...skips, x];
      wf.skipEdit = null;
      await wfSaveSkips(list, "Skip saved");
    } else if (t.id === "wfSkDel") {
      if (!confirm("Delete this skip? (To keep it but not use it, switch it off instead.)")) return;
      const ed = wf.skipEdit; wf.skipEdit = null;
      await wfSaveSkips(skips.filter(z => z.id !== ed.id), "Skip deleted");
    } else if (t.id === "wfSnapS" || t.id === "wfSnapE") { wfDraftFromInputs(); await wfSnap(t.id === "wfSnapS" ? "s" : "e"); }
    else if (t.classList.contains("wfcut")) {
      wfDraftFromInputs(); wf.skipEdit.draft[t.dataset.edge === "s" ? "start" : "end"] = +t.dataset.t; wfRenderScenes();
    } else if (t.classList.contains("wfset")) {
      wfDraftFromInputs(); wf.skipEdit.draft[t.dataset.edge === "s" ? "start" : "end"] = +t.closest(".wffr").dataset.t; wfRenderScenes();
    } else if (t.closest(".wffr")) {
      wfDraftFromInputs(); wfZoom(+t.closest(".wffr").dataset.t);
    } else if (t.classList.contains("wfhlook")) {
      const x = d.hints.find(z => z.key === t.closest(".wfhint").dataset.key);
      wfEditSkip({start: x.start, end: x.end, spans: [["sex", "high", "both", ""]], on: true});
    } else if (t.classList.contains("wfhdis")) {
      const x = d.hints.find(z => z.key === t.closest(".wfhint").dataset.key);
      await api("/api/wf/hint", {method: "POST", body: {id: d.row.id, key: x.key, dismissed: !x.dismissed}});
      x.dismissed = !x.dismissed; wfRenderScenes();
    } else if (t.id === "wfHintAll") { wf.allHints = !wf.allHints; wfRenderScenes(); }
  } catch (err) { toast(err.message); }
});
$("#wfScenesCard").addEventListener("change", async e => {
  const t = e.target, d = wf.d; if (!d) return;
  try {
    if (t.classList.contains("wfskon")) {
      const sid = t.closest("tr").dataset.sid;
      await wfSaveSkips(d.skips.map(z => z.id === sid ? {...z, on: t.checked} : z));
    } else if (t.id === "wfSkStep") { wfDraftFromInputs(); wf.frameStep = +t.value; wfRenderScenes(); }
    else if (t.id === "wfSkS" || t.id === "wfSkE") { wfDraftFromInputs(); wfRenderScenes(); }
    else if (["wfSkCat", "wfSkSev", "wfSkCh", "wfSkNote"].includes(t.id)) wfDraftFromInputs();
  } catch (err) { toast(err.message); }
});
$("#wfScenesCard").addEventListener("input", e => { if (e.target.id === "wfSkNote") wfDraftFromInputs(); });
async function wfSetMutes(items, on) {
  const d = wf.d, id = d.row.id;
  const changes = items.map(m => m.kind === "word" ? {kind: "word", index: m.index, on} : {kind: "other", key: m.key, on});
  for (const m of items) {                           // show it straight away, then save
    if (m.kind === "word") d.hits[m.index].mute = on; else d.other.find(o => o.key === m.key).on = on;
  }
  d.unpublished = true; wfRenderMutes(); if (wf.cues) wfRenderEditor();
  try { await api("/api/wf/mutes", {method: "POST", body: {id, changes}}); }
  catch (err) { toast(err.message); }
  wfOpen(id);
}
function wfRowItem(tr) {
  const all = wfMuteItems(wf.d);
  return tr.dataset.kind === "word" ? all.find(m => m.kind === "word" && m.index === +tr.dataset.i)
    : all.find(m => m.kind === "other" && m.key === tr.dataset.key);
}
function wfEta(s) { return s == null ? "" : s < 60 ? ` · about ${Math.max(5, Math.round(s / 5) * 5)} s left` : ` · about ${Math.round(s / 60)} min left`; }
function wfProgText(job) {
  if (job.queued) return "Queued…";
  if (job.unit === "%") return `<progress max="100" value="${job.done}"></progress> ${esc(job.step || "Working")} · ${job.done}%${wfEta(job.eta)}`;
  if (job.total) return `<progress max="${job.total}" value="${job.done}"></progress> ${esc(job.step || "Working")} · line ${job.done} of ${job.total}`;
  return `${esc(job.step || "Working")}…`;
}

// Actions in the top cards
$("#wfMovie").addEventListener("click", async e => {
  const d = wf.d; if (!d) return;
  const id = d.row.id, t = e.target;
  try {
    if (t.classList.contains("wfunnever")) await wfSetNever(t.dataset.w, !!t.dataset.all, false);
    else if (t.id === "wfUseSrc") {
      if (d.working?.edited && !confirm("Replace the subtitles you edited here with these?")) return;
      await api("/api/wf/source", {method: "POST", body: {id, source: $("#wfSrc").value}}); toast("Reading subtitles"); poll(); setTimeout(() => wfOpen(id), 400);
    } else if (t.id === "wfBazarr") {
      await api("/api/wf/bazarr-search", {method: "POST", body: {id}});
      toast("Bazarr is searching. Use “Look for new subtitle files” in a minute.");
    } else if (t.id === "wfRecheck") { await wfOpen(id, true); toast("Checked"); }
    else if (t.id === "wfGo") {
      if (wf.dirty && !confirm("Your subtitle edits aren't saved; the words will be found in the saved subtitles. Go on?")) return;
      await api("/api/wf/process", {method: "POST", body: {ids: [id]}}); poll(); setTimeout(() => wfOpen(id), 300);
    } else if (t.id === "wfPub") {
      const on = wfMuteItems(d).filter(m => m.on).length + (d.skips || []).filter(x => x.on).length;
      if (!on && !confirm("Every mute and skip is off. Publish anyway? That removes the filter file.")) return;
      const r = await api("/api/wf/publish", {method: "POST", body: {id}});
      toast(r.file ? `Published ${r.mutes} mutes and ${r.skips} scene skips` : "Nothing left in the filter, so it was removed"); wfOpen(id);
    } else if (t.id === "wfAllOn" || t.id === "wfAllOff") {
      const want = t.id === "wfAllOn", f = wf.muteFilter || "";
      const items = wfMuteItems(d).filter(m => m.on !== want).filter(m => !f || (f === "on" ? m.on : f === "off" ? !m.on
        : f === "word" ? m.kind === "word" : f === "other" ? m.kind === "other" : f === "estimated" ? m.x?.how === "estimated" : true));
      if (items.length > 20 && !confirm(`Turn ${want ? "on" : "off"} ${items.length} mutes?`)) return;
      await wfSetMutes(items, want);
    } else if (t.classList.contains("wfplay")) {
      const m = wfRowItem(t.closest("tr"));
      wfPlay(m.start - 1.5, m.end + 1.5, t.dataset.m === "1");
    } else if (t.classList.contains("wfedit")) {
      const i = +t.closest("tr").dataset.i, x = d.hits[i];
      const v = prompt("Mute from – to (for example 1:02:03.400 – 1:02:03.900):", `${wfT(x.start)} – ${wfT(x.end)}`);
      if (!v) return;
      const [a, b] = v.split(/\s+[–-]\s+|\s*–\s*/).map(wfParseT);
      if (!(a >= 0 && b > a)) { toast("Couldn't read those times"); return; }
      await api("/api/wf/hit", {method: "POST", body: {id, index: i, start: a, end: b}}); wfOpen(id);
    }
  } catch (err) { toast(err.message); }
});
$("#wfMovie").addEventListener("change", async e => {
  const d = wf.d; if (!d) return;
  const id = d.row.id, t = e.target;
  try {
    if (t.classList.contains("wfmute")) {
      await wfSetMutes([wfRowItem(t.closest("tr"))], t.checked);
    } else if (t.classList.contains("wfnever") && t.value) {
      const all = t.value === "all"; t.disabled = true;
      await wfSetNever(wfRowItem(t.closest("tr")).x.word, all, true);
    } else if (t.id === "wfMuteF") {
      wf.muteFilter = t.value; wfRenderMutes();
    } else if (t.name === "wfgm" || t.classList.contains("wfgc")) {
      const own = document.querySelector('input[name="wfgm"]:checked').value === "own";
      const groups = own ? [...document.querySelectorAll(".wfgc:checked")].map(x => x.value) : null;
      if (own && t.name === "wfgm") document.querySelectorAll(".wfgc").forEach(x => x.disabled = false);
      await api("/api/wf/groups", {method: "POST", body: {id, groups}}); await wfOpen(id); wfRenderEditor();
    }
  } catch (err) { toast(err.message); }
});
function wfPlay(start, end, muted) {
  const a = $("#wfAudio");
  a.src = `/api/wf/clip?id=${encodeURIComponent(wf.d.row.id)}&start=${Math.max(0, start).toFixed(3)}&end=${end.toFixed(3)}${muted ? "&muted=1" : ""}`;
  a.play().catch(() => toast("Couldn't play that"));
}

// ------------------------------------------------------------ subtitle editor
function wfRenderEditor() {
  const card = $("#wfEditCard");
  if (!wf.cues) { card.innerHTML = `<h3>Subtitle lines</h3><p class="sub" style="margin:0">Load subtitles to see and edit their lines here.</p>`; return; }
  const groups = wfGroupsFor(wf.d), q = wf.cueQ.toLowerCase();
  const shown = [];
  wf.cues.forEach((c, i) => {
    const f = wfFind(c[2], groups);
    if (wf.onlyFlagged && !f.length) return;
    if (q && !c[2].toLowerCase().includes(q)) return;
    shown.push([i, c, f]);
  });
  const flagged = wf.cues.filter(c => wfFind(c[2], groups).length).length;
  card.innerHTML = `<h3>Subtitle lines · ${wf.cues.length} lines · ${flagged} with listed words</h3>
    <div class="row-flex" style="margin-bottom:10px">
      <input type="search" id="wfCueQ" placeholder="Find text in the lines" value="${esc(wf.cueQ)}" style="width:240px">
      <label class="row-flex"><input type="checkbox" class="chk" id="wfOnly" ${wf.onlyFlagged ? "checked" : ""}> Only lines with listed words</label>
      <span class="spacer"></span>
      <button id="wfShift" title="Move every line earlier or later, when the subtitles are out of step with the speech">Shift times…</button>
      <button id="wfSaveCues" class="primary" ${wf.dirty ? "" : "disabled"}>Save edits</button>
      <button id="wfSrt" title="Write these subtitles next to the movie, for Plex, Rivulet and other players">Save as .srt next to the movie</button></div>
    <table class="wfcues"><thead><tr><th>#</th><th>Start</th><th>End</th><th>Text</th><th></th></tr></thead><tbody>` +
    shown.slice(0, wf.cueLimit).map(([i, c, f]) => { const on = wfSpanStates(i, c[2], f);
      const muted = f.filter((_, k) => on[k] !== false), kept = f.filter((_, k) => on[k] === false);
      return `<tr class="wfcue${muted.length ? " flag" : kept.length ? " kept" : ""}" data-i="${i}">
      <td class="sub">${i + 1}</td>
      <td><input type="text" class="t" data-k="0" value="${wfT(c[0])}"></td>
      <td><input type="text" class="t" data-k="1" value="${wfT(c[1])}"></td>
      <td><textarea rows="${Math.min(3, c[2].split("\n").length)}">${esc(c[2])}</textarea>
        ${muted.length || kept.length ? `<div class="sub">${muted.length ? `Muted: ${muted.map(s => `<mark>${esc(c[2].slice(s[0], s[1]))}</mark>`).join(" ")}` : ""}${
          muted.length && kept.length ? " · " : ""}${kept.length ? `Mute off: ${kept.map(s => `<s>${esc(c[2].slice(s[0], s[1]))}</s>`).join(" ")}` : ""}</div>` : ""}</td>
      <td><button class="wfline" title="Play this line">▶</button></td></tr>`; }).join("") +
    `</tbody></table>` + (shown.length > wf.cueLimit ? `<div class="more"><button id="wfCueMore">Show more (${shown.length - wf.cueLimit} left)</button></div>` : "")
    + (!shown.length ? `<p class="sub">No lines to show.</p>` : "");
}
$("#wfEditCard").addEventListener("input", e => {
  const t = e.target;
  if (t.id === "wfCueQ") { wf.cueQ = t.value; clearTimeout(wfRenderEditor.t); wfRenderEditor.t = setTimeout(() => { wfRenderEditor(); $("#wfCueQ").focus(); }, 250); return; }
  const tr = t.closest("tr[data-i]"); if (!tr) return;
  const c = wf.cues[+tr.dataset.i];
  if (t.tagName === "TEXTAREA") c[2] = t.value;
  else { const v = wfParseT(t.value); t.classList.toggle("bad", !(v >= 0)); if (v >= 0) c[+t.dataset.k] = v; }
  if (!wf.dirty) { wf.dirty = true; $("#wfSaveCues").disabled = false; }
});
$("#wfEditCard").addEventListener("change", e => { if (e.target.id === "wfOnly") { wf.onlyFlagged = e.target.checked; wf.cueLimit = 200; wfRenderEditor(); } });
$("#wfEditCard").addEventListener("click", async e => {
  const t = e.target, id = wf.d?.row.id; if (!id) return;
  try {
    if (t.id === "wfCueMore") { wf.cueLimit += 300; wfRenderEditor(); }
    else if (t.classList.contains("wfline")) { const c = wf.cues[+t.closest("tr").dataset.i]; wfPlay(c[0] - 0.5, c[1] + 0.5, false); }
    else if (t.id === "wfSaveCues") {
      const bad = wf.cues.findIndex(c => !(c[0] >= 0 && c[1] > c[0]));
      if (bad >= 0) { toast(`Line ${bad + 1}: the end must be after the start`); return; }
      await api("/api/wf/cues", {method: "POST", body: {id, cues: wf.cues}});
      wf.dirty = false; toast("Saved"); wfOpen(id);
    } else if (t.id === "wfShift") {
      if (wf.dirty) { toast("Save your edits first"); return; }
      const v = prompt("Move every line by how many seconds? Negative = earlier (e.g. -1.5).");
      if (v == null || v.trim() === "") return;
      const n = parseFloat(v); if (Number.isNaN(n)) { toast("Not a number"); return; }
      await api("/api/wf/shift", {method: "POST", body: {id, seconds: n}}); toast(`Moved by ${n} s`); wfOpen(id);
    } else if (t.id === "wfSrt") {
      if (wf.dirty) { toast("Save your edits first"); return; }
      let r = await api("/api/wf/save-srt", {method: "POST", body: {id}});
      if (r.exists) {
        if (!confirm(`${r.exists} already exists. Replace it? (A copy of the old file is kept in Curator's data folder.)`)) return;
        r = await api("/api/wf/save-srt", {method: "POST", body: {id, overwrite: true}});
      }
      toast(`Wrote ${r.written}`); wfOpen(id, true);
    }
  } catch (err) { toast(err.message); }
});

// ------------------------------------------------------------ status (called from poll() in index.html)
function wfPoll(s) {
  const w = s.wf; if (!w) return;
  const key = JSON.stringify([w.current?.id, w.current?.action, w.queued]);
  const changed = key !== wf.jobKey; wf.jobKey = key;
  if (wf.openId) {
    const cur = w.current?.id === wf.openId ? w.current : null;
    if (cur && $("#wfProg")) $("#wfProg").innerHTML = wfProgText(cur);
    if (cur && $("#wfLoadProg")) $("#wfLoadProg").innerHTML = wfProgText(cur);
    if (cur && !$("#wfLoadProg") && cur.step === "Reading subtitles") wfOpen(wf.openId);
    if (changed) wfOpen(wf.openId);
  } else if (!$("#wfView").hidden && (changed || (w.probe?.running && Date.now() - (wf.listAt || 0) > 15000) || (wf.probing && !w.probe?.running))) {
    wf.listAt = Date.now(); wfLoadList();
  }
  wf.probing = !!w.probe?.running;
}
function wfStatusText(s) {
  const w = s.wf; if (!w) return "";
  const c = w.current;
  if (c) return `Content filter · ${c.step || "working"}${c.unit === "%" ? ` ${c.done}%` : c.total ? ` ${c.done}/${c.total}` : ""}${w.queued ? ` · ${w.queued} queued` : ""}`;
  if (w.probe?.running) return `Checking subtitles · ${w.probe.done}/${w.probe.total}`;
  return "";
}
