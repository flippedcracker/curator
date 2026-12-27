// Word filter tab: mute chosen words in movies with .mcf files (read by Rivulet).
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
function wfGroupsFor(d) {
  const chosen = d?.groups;
  return wf.groups.filter(g => chosen ? chosen.includes(g.id) : g.on);
}

// ------------------------------------------------------------ list
async function wfShow() {
  $("#wfList").hidden = !!wf.openId; $("#wfMovie").hidden = !wf.openId;
  if (!wf.groups.length) wf.groups = (await api("/api/wf/words")).groups;
  if (wf.openId) return wfOpen(wf.openId);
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
      <td>${r.hits == null ? `<span class="sub">–</span>` : `${r.hits}${r.estimated ? ` <span class="sub">(${r.estimated} estimated)</span>` : ""}`}</td>
      <td><span class="b ${tc}" title="${esc(r.error || "")}">${tl}</span>${r.has_filter && r.state !== "published" ? `<span class="b info">Has a filter</span>` : ""}</td></tr>`;
  }).join("") || `<tr><td colspan="6" class="sub">No movies match.</td></tr>`;
  $("#wfMore").hidden = rows.length <= wf.limit;
  $("#wfSelCount").textContent = `${wf.sel.size} selected`;
  $("#wfProcess").disabled = !wf.sel.size;
  $("#wfSelAll").checked = rows.length > 0 && rows.every(r => wf.sel.has(r.id));
}
$("#wfRows").addEventListener("click", e => {
  const tr = e.target.closest("tr[data-id]"); if (!tr) return;
  const id = tr.dataset.id;
  if (e.target.classList.contains("chk")) { e.target.checked ? wf.sel.add(id) : wf.sel.delete(id); wfRender(); return; }
  wfOpen(id);
});
$("#wfSelAll").onchange = e => { wf.rows.filter(wfMatches).forEach(r => e.target.checked ? wf.sel.add(r.id) : wf.sel.delete(r.id)); wfRender(); };
["#wfQ", "#wfFilter", "#wfCat"].forEach(s => $(s).addEventListener("input", () => { wf.limit = 300; wfRender(); }));
$("#wfMoreBtn").onclick = () => { wf.limit += 300; wfRender(); };
$("#wfProcess").onclick = async () => {
  const r = await api("/api/wf/process", {method: "POST", body: {ids: [...wf.sel]}});
  toast(`${r.queued} movie(s) queued`); wf.sel.clear(); poll(); wfLoadList();
};

// ------------------------------------------------------------ word list
$("#wfWordsBtn").onclick = () => { wf.words = !wf.words; $("#wfWords").hidden = !wf.words; if (wf.words) wfRenderWords(); };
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
$("#wfReloadWords").onclick = async () => { wf.groups = (await api("/api/wf/words")).groups; wfRenderWords(); };
function wfTry() {
  const t = $("#wfTry").value;
  const on = wf.groups.filter(g => g.on), spans = wfFind(t, on);
  $("#wfTryOut").innerHTML = t ? (spans.length ? wfMark(t, spans) + ` <span class="sub">· muted: ${spans.map(s => esc(t.slice(s[0], s[1]))).join(", ")}</span>`
    : `<span class="sub">Nothing in that line would be muted (groups switched on: ${on.map(g => esc(g.name)).join(", ") || "none"}).</span>`) : "";
}
$("#wfTry").addEventListener("input", wfTry);

// ------------------------------------------------------------ one movie
async function wfOpen(id, fresh = false) {
  const changing = wf.openId !== id;
  if (changing && wf.dirty && !confirm("Leave without saving your subtitle edits?")) return;
  wf.openId = id;
  $("#wfList").hidden = true; $("#wfMovie").hidden = false;
  if (changing) { wf.dirty = false; wf.cues = null; window.scrollTo(0, 0); }
  let d;
  try { d = await api("/api/wf/movie?id=" + encodeURIComponent(id) + (fresh ? "&fresh=1" : "")); }
  catch (e) { toast(e.message); return wfBack(); }
  if (wf.openId !== id) return;
  const newSubs = !wf.d || wf.d.row.id !== id || (wf.d.working?.version !== d.working?.version);
  wf.d = d;
  wfRenderTop();
  if (!wf.dirty && (newSubs || !wf.cues)) { wf.cues = d.working ? d.working.cues.map(c => [...c]) : null; wfRenderEditor(); }
}
function wfBack() {
  if (wf.dirty && !confirm("Leave without saving your subtitle edits?")) return;
  wf.openId = null; wf.d = null; wf.cues = null; wf.dirty = false;
  $("#wfMovie").hidden = true; $("#wfList").hidden = false; wfLoadList();
}
$("#wfBack").onclick = wfBack;

function wfRenderTop() {
  const d = wf.d, r = d.row, job = d.job, w = d.working;
  const [tc, tl] = WF_STATE[r.state];
  $("#wfTitle").textContent = r.name;
  $("#wfFile").textContent = r.file;
  $("#wfState").innerHTML = `<span class="b ${tc}">${tl}</span>`;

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
  if (job?.action === "load") s += `<p class="sub">Reading subtitles… an embedded track means reading through the whole file, which can take a minute or two.</p>`;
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

  // Found words
  let h = "";
  if (d.hits) {
    const muted = d.hits.filter(x => x.mute).length, est = d.hits.filter(x => x.mute && x.how === "estimated").length;
    h += `<h3>Found · ${d.hits.length} words · ${muted} to mute · ${d.mutes.length} mutes</h3>`;
    if (est) h += `<p class="state-review" style="margin-top:0">${est} word(s) weren't heard clearly, so a wider stretch around where they should be is muted. Listen to check them.</p>`;
    if (!d.hits.length) h += `<p class="sub">None of the listed words are in the subtitles.</p>`;
    else h += `<table class="wfhits"><thead><tr><th>Time</th><th>Line</th><th>How</th><th>Listen</th><th>Mute</th></tr></thead><tbody>` +
      d.hits.map((x, i) => {
        const how = {heard: ["ok", "Heard"], estimated: ["part", "Estimated"], extra: ["info", "Heard, not in subtitles"], "by hand": ["info", "Set by hand"]}[x.how] || ["info", x.how];
        const at = x.how === "extra" ? -1 : x.text.toLowerCase().indexOf(x.word.toLowerCase());
        const line = at >= 0 ? wfMark(x.text, [[at, at + x.word.length]]) : `<mark>${esc(x.heard || x.word)}</mark> <span class="sub">· ${esc(x.text)}</span>`;
        return `<tr data-i="${i}" class="${x.mute ? "" : "kept"}"><td class="mono"><button class="link wfedit" title="Change the time">${wfT(x.start)}</button></td>
          <td>${line}</td><td><span class="b ${how[0]}">${how[1]}</span></td>
          <td class="nowrap"><button class="wfplay" data-m="0" title="Play the original">▶</button> <button class="wfplay" data-m="1" title="Play it with the mutes">▶ muted</button></td>
          <td><input type="checkbox" class="chk wfmute" ${x.mute ? "checked" : ""}></td></tr>`;
      }).join("") + `</tbody></table>`;
  }
  $("#wfHitsCard").innerHTML = h; $("#wfHitsCard").hidden = !h;

  // Publish
  const ex = d.existing;
  let p = `<h3>Filter file</h3>`;
  if (ex?.unreadable) p += `<p class="state-error">filters/${esc(ex.file)} exists but can't be read.</p>`;
  else if (ex) p += `<p style="margin:0 0 8px"><a href="/filters/${encodeURIComponent(ex.file)}" target="_blank" rel="noopener">filters/${esc(ex.file)}</a>:
      ${ex.skips} scene skip(s), ${ex.mutes_ours} mute(s) from here, ${ex.mutes_other} mute(s) made elsewhere.
      ${ex.skips ? `<span class="sub">Scene skips are always kept.</span>` : ""}</p>`;
  else p += `<p class="sub" style="margin:0 0 8px">No filter for this movie yet.</p>`;
  if (ex?.mutes_other) p += `<label class="row-flex" style="margin-bottom:8px"><input type="checkbox" class="chk" id="wfKeep" checked> Keep the ${ex.mutes_other} mute(s) made elsewhere (for example by a full listening pass)</label>`;
  p += `<div class="row-flex"><button class="primary" id="wfPub" ${d.hits && d.mutes.length ? "" : "disabled"}>${ex?.mutes_ours ? "Publish again" : "Publish filter"}</button>
        ${ex?.mutes_ours ? `<button id="wfUnpub">Remove these mutes from the filter</button>` : ""}</div>`;
  if (d.published_at) p += `<p class="sub" style="margin-bottom:0">Published ${new Date(d.published_at * 1000).toLocaleString()}${r.state === "ready" ? ` · <span class="state-review">changed since</span>` : ""}.</p>`;
  $("#wfPubCard").innerHTML = p;
}
function wfProgText(job) {
  return job.queued ? "Queued…" : `${esc(job.step || "Working")}${job.total ? ` · line ${job.done} of ${job.total}` : ""}…`;
}

// Actions in the top cards
$("#wfMovie").addEventListener("click", async e => {
  const d = wf.d; if (!d) return;
  const id = d.row.id, t = e.target;
  try {
    if (t.id === "wfUseSrc") {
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
      const r = await api("/api/wf/publish", {method: "POST", body: {id, keep_other: $("#wfKeep") ? $("#wfKeep").checked : true}});
      toast(`Published ${r.mutes} mutes`); wfOpen(id);
    } else if (t.id === "wfUnpub") {
      if (!confirm("Remove this tool's mutes from the filter file? Scene skips and mutes made elsewhere stay.")) return;
      await api("/api/wf/unpublish", {method: "POST", body: {id}}); toast("Removed"); wfOpen(id);
    } else if (t.classList.contains("wfplay")) {
      const x = d.hits[+t.closest("tr").dataset.i];
      wfPlay(x.start - 1.5, x.end + 1.5, t.dataset.m === "1");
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
      await api("/api/wf/hit", {method: "POST", body: {id, index: +t.closest("tr").dataset.i, mute: t.checked}}); wfOpen(id);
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
    shown.slice(0, wf.cueLimit).map(([i, c, f]) => `<tr class="wfcue${f.length ? " flag" : ""}" data-i="${i}">
      <td class="sub">${i + 1}</td>
      <td><input type="text" class="t" data-k="0" value="${wfT(c[0])}"></td>
      <td><input type="text" class="t" data-k="1" value="${wfT(c[1])}"></td>
      <td><textarea rows="${Math.min(3, c[2].split("\n").length)}">${esc(c[2])}</textarea>
        ${f.length ? `<div class="sub">Muted: ${f.map(s => `<mark>${esc(c[2].slice(s[0], s[1]))}</mark>`).join(" ")}</div>` : ""}</td>
      <td><button class="wfline" title="Play this line">▶</button></td></tr>`).join("") +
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
  if ($("#wfView").hidden) return;
  if (wf.openId) {
    const cur = w.current?.id === wf.openId ? w.current : null;
    if (cur && $("#wfProg")) $("#wfProg").innerHTML = wfProgText(cur);
    if (changed) wfOpen(wf.openId);
  } else if (changed || (w.probe?.running && Date.now() - (wf.listAt || 0) > 15000) || (wf.probing && !w.probe?.running)) {
    wf.listAt = Date.now(); wfLoadList();
  }
  wf.probing = !!w.probe?.running;
}
function wfStatusText(s) {
  const w = s.wf; if (!w) return "";
  if (w.current) return `Word filter · ${w.current.step || "working"}${w.current.total ? ` ${w.current.done}/${w.current.total}` : ""}${w.queued ? ` · ${w.queued} queued` : ""}`;
  if (w.probe?.running) return `Checking subtitles · ${w.probe.done}/${w.probe.total}`;
  return "";
}
