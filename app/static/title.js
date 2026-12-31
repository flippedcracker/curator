// The page of one movie, show or artist: everything Curator knows about it, in sections.
// Uses $, esc, api, toast, fmtT, poll, lib, loadLibrary, openViewer from index.html and wfOpen from wordfilter.js.
const SECTIONS = {
  movie: [["overview", "Overview"], ["filter", "Content filter"], ["art", "Artwork"], ["files", "Files & checks"], ["match", "Match"]],
  show: [["overview", "Overview"], ["episodes", "Episodes"], ["art", "Artwork"], ["files", "Files & checks"], ["match", "Match"]],
  artist: [["art", "Artwork"], ["files", "Files & checks"], ["match", "Match"]],
};
let tp = null;   // {id, section, item, facts, arr, file, seasons: {n: rows}, open: Set}
const titleHash = (id, section) => `#title/${encodeURIComponent(id)}${section ? "/" + section : ""}`;
const goTitle = (id, section) => { location.hash = titleHash(id, section); };

const fmtSize = b => b == null ? "" : b >= 1e12 ? `${(b / 1e12).toFixed(2)} TB` : b >= 1e9 ? `${(b / 1e9).toFixed(1)} GB` : b >= 1e6 ? `${Math.round(b / 1e6)} MB` : `${Math.ceil(b / 1000)} KB`;
const fmtDate = d => { if (!d) return ""; const x = new Date(d.length === 10 ? d + "T12:00" : d); return Number.isNaN(+x) ? "" : x.toLocaleDateString(undefined, {year: "numeric", month: "short", day: "numeric"}); };
const fmtMin = m => m >= 60 ? `${Math.floor(m / 60)} h${m % 60 ? ` ${m % 60} min` : ""}` : `${m} min`;
const langName = c => { if (!c || c === "und") return ""; try { return new Intl.DisplayNames(undefined, {type: "language"}).of(c) || c; } catch { return c; } };
const ext = (url, label, title = "") => /^https?:\/\//i.test(url || "") ? `<a class="btn" href="${esc(url)}" target="_blank" rel="noopener" title="${esc(title)}">${esc(label)} ↗</a>` : "";
const dl = rows => { const r = rows.filter(x => x[1]); return r.length ? `<dl class="facts">${r.map(([k, v]) => `<dt>${k}</dt><dd>${v}</dd>`).join("")}</dl>` : ""; };
const CODEC = {hevc: "HEVC", h264: "H.264", av1: "AV1", vc1: "VC-1", mpeg2video: "MPEG-2", mpeg4: "MPEG-4", truehd: "TrueHD", dts: "DTS", eac3: "Dolby Digital Plus",
  ac3: "Dolby Digital", aac: "AAC", flac: "FLAC", opus: "Opus", mp3: "MP3", hdmv_pgs_subtitle: "PGS", subrip: "SRT", ass: "ASS", mov_text: "Text", dvd_subtitle: "VobSub"};
const codec = c => CODEC[c] || String(c || "?").toUpperCase();

// ------------------------------------------------------------ opening
async function showTitle(id, section) {
  const kind = id.split(":")[0], secs = SECTIONS[kind] || SECTIONS.movie;
  if (!secs.some(s => s[0] === section)) section = secs[0][0];
  const changing = tp?.id !== id;
  if (changing) {
    if (wf.openId) wfLeave();
    tp = {id, section, seasons: {}, open: new Set()};
    for (const p of ["Overview", "Episodes", "Art", "Files", "Match"]) $("#p" + p).innerHTML = "";
    $("#tHero").innerHTML = ""; $("#tTabs").innerHTML = "";
    window.scrollTo(0, 0);
  }
  tp.section = section;
  openId = id;
  showSection();
  if (changing) {
    await openItem(id, true);
    if (tp?.id === id && kind !== "artist") loadParts(id);
  }
}
function leaveTitle() { tp = null; openId = null; wfLeave(); }
function showSection() {
  const s = tp.section;
  document.querySelectorAll("#tPanes > div").forEach(p => p.hidden = p.dataset.s !== s);
  document.querySelectorAll("#tTabs a").forEach(a => a.classList.toggle("on", a.dataset.s === s));
  if (s === "files" && tp.item && !tp.files) loadFiles();
  if (s === "filter" && tp.item && wf.openId !== tp.id) wfOpen(tp.id);
}
// (Re)load the item itself; fresh re-reads its folder first.
async function openItem(id, fresh = false) {
  let i;
  try { i = await api("/api/item?id=" + encodeURIComponent(id) + (fresh ? "&fresh=1" : "")); }
  catch (e) { if (tp?.id === id) $("#tHero").innerHTML = `<p class="state-error" style="padding:20px">${esc(e.message)}</p>`; return; }
  if (fresh) {  // the re-read may have changed this row's badges
    const at = lib.items.findIndex(x => x.id === id);
    if (at >= 0) lib.items[at] = {...lib.items[at], has: i.has, missing: i.missing, broken_count: i.broken_count, empty: i.empty, empty_episodes: i.empty_episodes};
  }
  if (tp?.id !== id) return;
  tp.item = i;
  renderTitle();
  showSection();
}
// The slower parts, each shown as it arrives.
function loadParts(id) {
  const part = (key, path) => api(`/api/title/${path}?id=${encodeURIComponent(id)}`).catch(e => ({error: e.message}))
    .then(r => { if (tp?.id === id) { tp[key] = r; renderHero(); renderOverview(); if (key === "file" || key === "arr") renderFiles(); if (key === "arr") renderEpisodes(); } });
  part("facts", "facts"); part("arr", "arr");
  if (tp.item?.kind === "movie") part("file", "file");
}
// Replace a damaged movie: the server checks the file again first, then this asks, then Radarr deletes and searches.
async function replaceTitle(server) {
  const t = tp, body = {id: t.id, server};
  const busy = on => { t.replacing = on; if (tp === t) renderHero(); };
  busy(true);
  try {
    const c = await api("/api/title/replace/check", {method: "POST", body});
    if (tp !== t) return;
    if (!confirm(`Replace this movie?\n\n${c.file}\n${fmtSize(c.size)}, about ${c.empty}% empty\n\n${c.server} will ${c.recycle_bin ? `move the file to its recycle bin (${c.recycle_bin})` : "delete the file for good (it has no recycle bin)"}, `
      + `then search for a new one and download the best it finds. If it finds nothing now, it keeps looking, and until then you won't have this movie.`)) { busy(false); return; }
    const r = await api("/api/title/replace", {method: "POST", body});
    t.replacing = false;
    await loadLibrary(); poll();
    toast(r.warning || `Deleted. ${r.server} is looking for a new file.`);
    if (tp === t) location.hash = "activity";
  } catch (e) { toast(e.message); busy(false); }
}
// Remove a title from everywhere: the server says what would go, this asks, and only what was shown is removed.
async function removeTitle() {
  const t = tp, i = t.item, name = $("#tHero h2").textContent, dlg = $("#rmDialog"), app = i.kind === "movie" ? "Radarr" : "Sonarr";
  const busy = on => { t.removing = on; if (tp === t) renderHero(); };
  busy(true);
  let c; try { c = await api("/api/title/remove?id=" + encodeURIComponent(t.id)); } catch (e) { toast(e.message); busy(false); return; }
  if (tp !== t) return;
  const mine = c.entries.filter(e => e.same), others = c.entries.filter(e => !e.same), dl = mine.flatMap(e => e.downloads);
  const bin = c.whole && mine.find(e => e.recycle_bin);
  $("#rmTitle").textContent = `Remove “${name}” completely?`;
  $("#rmBody").innerHTML = `<ul>
    <li>${c.whole ? `The folder <b>${esc(c.folder)}</b> with everything in it` : `Only the files named after this one, as other files share <b>${esc(c.folder)}</b>`}: ${c.count} file${c.count === 1 ? "" : "s"}, ${fmtSize(c.size)}${
      c.videos.length > 1 ? `<br><span class="sub">${c.videos.length} videos: ${c.videos.slice(0, 4).map(esc).join(", ")}${c.videos.length > 4 ? "…" : ""}</span>` : ""}</li>
    ${mine.map(e => `<li>Its entry in <b>${esc(e.server)}</b></li>`).join("") || `<li class="sub">It has no entry for this folder in ${app}</li>`}
    ${dl.length ? `<li>${dl.length} unfinished download${dl.length === 1 ? "" : "s"}: ${dl.slice(0, 3).map(esc).join(", ")}${dl.length > 3 ? "…" : ""}</li>` : ""}
    <li>What Curator knows about it${c.filters.length ? `, and its content filter${c.skips ? ` with ${c.skips} scene skip${c.skips === 1 ? "" : "s"}` : ""}` : ""}</li></ul>
    ${others.map(e => `<label><input type="checkbox" class="chk rmOther" value="${esc(e.id)}"><span>Also the other copy in <b>${esc(e.server)}</b>, with its files: ${esc(e.path)}${e.size ? `, ${fmtSize(e.size)}` : ""}</span></label>`).join("")}
    ${c.entries.length ? `<label><input type="checkbox" class="chk" id="rmExclude"><span>Keep ${app}'s import lists from adding it again</span></label>` : ""}
    ${c.unread.length ? `<p class="state-review">${c.unread.map(esc).join(" and ")} couldn't be read, so check there yourself.</p>` : ""}
    <p class="state-error">${bin ? `${esc(bin.server)} moves the folder to its recycle bin.` : "This can't be undone."}</p>`;
  $("#rmGo").textContent = `Delete ${c.count} file${c.count === 1 ? "" : "s"} and remove`;
  dlg.returnValue = "";
  $("#rmGo").onclick = () => dlg.close("go");
  dlg.showModal();
  await new Promise(r => dlg.addEventListener("close", r, {once: true}));
  if (dlg.returnValue !== "go" || tp !== t) { busy(false); return; }
  try {
    const r = await api("/api/title/remove", {method: "POST", body: {id: t.id, count: c.count, size: c.size,
      others: [...dlg.querySelectorAll(".rmOther:checked")].map(x => x.value), exclude: !!$("#rmExclude")?.checked}});
    t.removing = false;
    wf.dirty = false;                          // its subtitle edits went with it
    if (tp === t) location.hash = i.kind;
    toast(r.problems.length ? `Removed, but ${r.problems[0]}` : `“${name}” is gone${r.removed_from.length ? `, from ${r.removed_from.join(" and ")} too` : ""}`);
    await loadLibrary(); poll();
  } catch (e) { toast(e.message); busy(false); }
}
// The same for episodes: one, or all of a show's damaged ones.
const sonarrs = () => (tp.arr?.entries || []).filter(e => e.type === "sonarr" && e.same_folder);
const epReplace = path => sonarrs().map(e => `<button class="tEpReplace" data-server="${esc(e.id)}" data-path="${esc(path)}" ${tp.replacing ? "disabled" : ""}>Replace…</button>`).join(" ");
async function replaceEpisodes(server, paths) {
  const t = tp, one = paths.length === 1;
  const busy = on => { t.replacing = on; if (tp === t) { renderHero(); renderFiles(); for (const n in t.seasons) { const b = $(`#pEpisodes details[data-n="${n}"] .sbody`); if (b?.innerHTML) b.innerHTML = seasonTable(+n); } } };
  busy(true);
  try {
    const c = await api("/api/title/replace-episodes/check", {method: "POST", body: {id: t.id, server, paths}});
    if (tp !== t) return;
    const n = c.files.length, list = c.files.slice(0, 8).map(f => `${f.path.split("/").pop()} (${fmtSize(f.size)}, ${f.empty}% empty)`).join("\n") + (n > 8 ? `\n…and ${n - 8} more` : "");
    if (!confirm(`Replace ${n === 1 ? "this episode" : `these ${n} episodes`}?\n\n${list}\n\n${c.server} will ${c.recycle_bin ? `move ${n === 1 ? "the file" : "the files"} to its recycle bin (${c.recycle_bin})` : `delete ${n === 1 ? "the file" : "the files"} for good (it has no recycle bin)`}, then search for ${n === 1 ? "a new one" : "new ones"}. `
      + (c.monitored ? "If it finds nothing now, it keeps looking" : "This show isn't monitored there, so if it finds nothing now, it won't keep looking") + `, and until then you won't have ${n === 1 ? "this episode" : "these episodes"}.`
      + (c.skipped.length ? `\n\nLeft alone: ${c.skipped.slice(0, 3).map(([f, why]) => `${f}: ${why}`).join("\n")}${c.skipped.length > 3 ? `\n…and ${c.skipped.length - 3} more` : ""}` : ""))) { busy(false); return; }
    const r = await api("/api/title/replace-episodes", {method: "POST", body: {id: t.id, server, paths: c.files.map(f => f.path)}});
    toast(`${r.deleted} deleted` + (r.warning ? `, but ${r.warning}` : `. ${r.server} is looking for ${r.deleted === 1 ? "a new file" : "new files"}.`));
    t.replacing = false; t.seasons = {}; t.files = null;
    await loadLibrary(); poll();
    if (tp === t) location.hash = "activity";
  } catch (e) { toast(e.message); busy(false); }
}
async function scanTitle() {
  const t = tp, id = t.id, kind = t.item.kind;
  t.scanning = true; renderHero();
  let r;
  try { r = await api("/api/title/scan", {method: "POST", body: {id}}); }
  catch (e) { toast(e.message); t.scanning = false; if (tp === t) renderHero(); return; }
  t.scanning = false;
  await loadLibrary();
  if (tp !== t) return;                        // moved on meanwhile
  if (!r.id) { toast("This title is no longer in the library"); location.hash = kind; return; }
  if (r.id !== id) { toast("The file was replaced: showing the new one"); goTitle(r.id, t.section); return; }
  t.seasons = {}; t.files = null;
  await openItem(id);
  if (tp === t && kind !== "artist") loadParts(id);
  if (tp === t && wf.openId === id && !wf.dirty) wfOpen(id);
  toast("Scanned");
}
function renderTitle() {
  const i = tp.item;
  $("#tTabs").innerHTML = SECTIONS[i.kind].map(([s, l]) => `<a href="${titleHash(tp.id, s)}" data-s="${s}">${l}${tabMark(i, s)}</a>`).join("");
  renderHero(); renderOverview(); renderEpisodes(); renderArt(); renderFiles();
  // Someone may be searching for a match: leave that alone while the page refreshes itself.
  if (!$("#pMatch").contains(document.activeElement) && !$("#sres")?.children.length) renderMatch();
}
function tabMark(i, s) {
  if (s === "files" && (i.empty || i.empty_episodes || i.length_issues || i.broken_count)) return ` <span class="dot no" title="Something is wrong with a file"></span>`;
  if (s === "match" && !i.match?.ref) return ` <span class="dot part" title="Not matched yet"></span>`;
  if (s === "art" && i.missing.some(m => /poster|fanart|logo|cover/.test(m))) return ` <span class="dot part" title="Some artwork is missing"></span>`;
  return "";
}

// ------------------------------------------------------------ header
const artUrl = (i, kind, w) => `/api/art?id=${encodeURIComponent(i.id)}&kind=${kind}&w=${w}&v=${i.match?.written_at || 0}`;
function mainArr() { return tp.arr?.entries?.[0]; }
function renderHero() {
  const i = tp.item; if (!i) return;
  const f = tp.facts?.facts, a = mainArr(), m = i.match, music = i.kind === "artist";
  const title = f?.title || m?.title || i.guess_title || i.name, year = f?.date?.slice(0, 4) || m?.year || i.guess_year;
  const last = f?.last_date?.slice(0, 4), ended = /ended|cancell?ed/i.test(f?.status || "");
  const meta = music ? [] : [i.kind === "show" && year ? (ended && last && last !== String(year) ? `${year}–${last}` : ended ? year : `${year}–`) : year,
    f?.certification || a?.certification, f?.runtime ? fmtMin(f.runtime) : "", (f?.genres || []).join(", "), i.kind === "show" ? f?.status : ""];
  const rates = [...(a?.ratings || []), ...(f?.rating ? [["TMDB", f.rating.toFixed(1)]] : [])];
  const ids = {...i.ids, ...(f?.ids || {})}, tmdb = m?.tmdb_id || ids.tmdb;
  const links = music ? [m?.mbid && ext(`https://musicbrainz.org/artist/${m.mbid}`, "MusicBrainz")] : [
    ...(tp.arr?.entries || []).map(e => ext(e.url, e.server, e.same_folder ? "" : `Its folder there: ${e.path}`)),
    tmdb && ext(`https://www.themoviedb.org/${i.kind === "movie" ? "movie" : "tv"}/${encodeURIComponent(tmdb)}`, "TMDB"),
    ids.imdb && ext(`https://www.imdb.com/title/${encodeURIComponent(ids.imdb)}/`, "IMDb"),
    i.kind === "show" && ids.tvdb && ext(`https://www.thetvdb.com/?tab=series&id=${encodeURIComponent(ids.tvdb)}`, "TVDB"),
    a?.trailer && ext(`https://www.youtube.com/watch?v=${encodeURIComponent(a.trailer)}`, "Trailer")];
  const owners = (tp.arr?.entries || []).filter(e => e.type === "radarr" && e.same_folder && e.has_file);
  $("#tHero").innerHTML = `${i.has.fanart ? `<div class="back" style="background-image:url('${artUrl(i, "fanart", 1280).replace(/'/g, "%27")}')"></div>` : ""}
    <div class="in">
      ${i.has.poster ? `<img class="poster${music ? " sq" : ""}" src="${artUrl(i, "poster", 400)}" alt="">` : `<div class="poster none${music ? " sq" : ""}">no ${music ? "photo" : "poster"}</div>`}
      <div class="txt">
        <button class="link" id="tBack">← ${{movie: "Movies", show: "TV shows", artist: "Music"}[i.kind]}</button>
        <h2>${esc(title)}</h2>
        ${f?.original_title && f.original_title !== f.title ? `<div class="sub">${esc(f.original_title)}</div>` : ""}
        <div class="meta">${meta.filter(Boolean).map(x => `<span>${esc(x)}</span>`).join("")}</div>
        ${rates.length ? `<div class="rates">${rates.map(([k, v]) => `<span><b>${esc(v)}</b> ${esc(k)}</span>`).join("")}</div>` : ""}
        <div class="row-flex links">${links.filter(Boolean).join("")}<button id="tScan" title="Look at this title again: its folder and file, TMDB${music ? "" : i.kind === "movie" ? ", Radarr" : ", Sonarr"}" ${tp.scanning ? "disabled" : ""}>${tp.scanning ? "Scanning…" : "Scan again"}</button>${music ? "" : `<button id="tRemove" title="Delete all its files and take it out of ${i.kind === "movie" ? "Radarr" : "Sonarr"}" ${tp.removing ? "disabled" : ""}>${TRASH} ${tp.removing ? "Removing…" : "Remove…"}</button>`}</div>
        <div class="sub path">${esc(i.file)}</div>
      </div>
    </div>
    ${i.empty ? `<div class="alert">About ${i.empty}% of this movie file is empty: the data was never written, so playback stops and skipping hangs.
      It can't be repaired. ${owners.length ? `<div class="row-flex">${owners.map(e => `<button class="tReplace" data-server="${esc(e.id)}" ${tp.replacing ? "disabled" : ""}>${tp.replacing ? "Working…" : `Replace with ${esc(e.server)}…`}</button>`).join("")}
        <span>Deletes this file and searches for a new one. You'll be asked first.</span></div>` : tp.arr ? "Delete it and download it again." : ""}</div>` : ""}
    ${i.empty_episodes ? `<div class="alert">${i.empty_episodes} episode${i.empty_episodes === 1 ? " has" : "s have"} parts missing: the data was never written, so playback stops there. ${i.empty_episodes === 1 ? "It" : "They"} can't be repaired and need${i.empty_episodes === 1 ? "s" : ""} downloading again.
      <div class="row-flex">${sonarrs().map(e => `<button class="tEpReplace" data-server="${esc(e.id)}" ${tp.replacing ? "disabled" : ""}>${tp.replacing ? "Working…" : `Replace ${i.empty_episodes === 1 ? "it" : `all ${i.empty_episodes}`} with ${esc(e.server)}…`}</button>`).join("")}<button id="tDamaged">Show ${i.empty_episodes === 1 ? "it" : "them"}</button></div></div>` : ""}`;
  if (i.empty_episodes) $("#tDamaged").onclick = () => goTitle(i.id, "files");
  $("#tScan").onclick = scanTitle;
  if (!music) $("#tRemove").onclick = removeTitle;
  $("#tHero").querySelectorAll(".tReplace").forEach(b => b.onclick = () => replaceTitle(b.dataset.server));
  $("#tBack").onclick = () => { location.hash = i.kind; };
  document.title = `${title} · Curator`;
}

// ------------------------------------------------------------ overview
function arrCard(e) {
  const movie = e.type === "radarr";
  const st = movie
    ? (e.has_file ? ["ok", e.upgradable ? "Has a file, upgrade wanted" : "Has a file"] : e.monitored ? ["part", "Wanted"] : ["no", "No file"])
    : e.wanted == null ? null : e.files >= e.wanted ? ["ok", "Up to date"] : ["part", `${e.wanted - e.files} missing`];
  return `<div class="card2"><h3>${esc(e.server)}</h3>
    <p class="badges">${st ? `<span class="b ${st[0]}">${esc(st[1])}</span>` : ""}<span class="b ${e.monitored ? "ok" : "info"}">${e.monitored ? "Monitored" : "Not monitored"}</span></p>
    ${e.same_folder ? "" : `<p class="state-review">This is another copy: its folder there is ${esc(e.path)}.</p>`}
    ${dl([["Quality", esc([e.quality, e.edition].filter(Boolean).join(" · "))], ["Profile", esc(e.profile)], ["Release", esc(e.group)],
      ["Episodes", !movie && e.files != null ? `${e.files} of ${e.wanted}${e.total > e.wanted ? ` <span class="sub">(${e.total} with unmonitored and unaired)</span>` : ""}` : ""],
      ["Size", fmtSize(e.size)], ["Next", fmtDate(e.next_airing)], ["File added", fmtDate(e.file_added)], ["Added", fmtDate(e.added)]])}
    ${e.queue.map(q => `<p class="dlq"><span class="b info">${esc(q.status || "queued")}</span> ${q.percent != null ? `<progress max="100" value="${q.percent}"></progress> ${q.percent}%` : ""}
      ${q.left ? `<span class="sub">${esc(q.left)} left</span>` : ""}<br><span class="sub">${esc(q.title)}</span>${q.warning ? `<br><span class="state-review">${esc(q.warning)}</span>` : ""}</p>`).join("")}
    ${e.error ? `<p class="state-error">${esc(e.error)}</p>` : ""}
    <div class="row-flex">${ext(e.url, `Open in ${e.server}`)}</div></div>`;
}
function audioText(a) {
  const ch = {1: "mono", 2: "stereo", 6: "5.1", 8: "7.1"}[a.channels] || (a.channels ? `${a.channels} ch` : "");
  const name = /atmos/i.test(`${a.profile} ${a.title}`) ? `${codec(a.codec)} Atmos` : a.codec === "dts" && a.profile ? a.profile : codec(a.codec);
  return [langName(a.lang), `${name} ${ch}`.trim()].filter(Boolean).join(" · ");
}
function videoText(v) { return v ? [v.name, v.hdr, codec(v.codec), `${v.width}×${v.height}`].filter(Boolean).join(" · ") : ""; }
function fileFacts(x, all) {
  const md = x?.media; if (!x || x.error) return x?.error ? `<p class="state-error">${esc(x.error)}</p>` : `<p class="sub">Reading the file…</p>`;
  if (!md) return dl([["Size", fmtSize(x.size)]]) + `<p class="state-error">What's inside this file can't be read.</p>`;
  const subs = [...new Set(md.subs.map(s => langName(s.lang) || "Unknown"))];
  return dl([["Video", esc(videoText(md.video))], ["Audio", (all ? md.audio : md.audio.slice(0, 1)).map(a => esc(audioText(a)) + (all && a.title ? ` <span class="sub">${esc(a.title)}</span>` : "")).join("<br>")
      + (!all && md.audio.length > 1 ? ` <span class="sub">+ ${md.audio.length - 1} more</span>` : "")],
    ["Subtitles", all ? md.subs.map(s => esc([langName(s.lang) || "Unknown", codec(s.codec), s.title, s.forced ? "forced" : ""].filter(Boolean).join(" · "))).join("<br>") || "None in the file"
      : subs.length ? esc(subs.slice(0, 4).join(", ")) + (subs.length > 4 ? ` <span class="sub">+ ${subs.length - 4} more</span>` : "") : "None in the file"],
    ["Length", md.duration ? fmtT(md.duration) : ""], ["Size", fmtSize(x.size)], ["Bit rate", md.bitrate ? `${(md.bitrate / 1e6).toFixed(1)} Mb/s` : ""],
    ["Container", all ? esc(md.container.toUpperCase()) : ""], ["Changed", all ? new Date(x.modified * 1000).toLocaleString() : ""]]);
}
function filterCard(i) {
  const r = lib.items.find(x => x.id === i.id)?.filter; if (!r) return "";
  const [c, l] = WF_STATE[r.state] || WF_STATE.new;
  return `<div class="card2"><h3>Content filter</h3><p class="badges">${r.has_filter ? `<span class="b ok">Has a filter file</span>` : ""}
    ${r.state === "new" && r.has_filter ? "" : `<span class="b ${c}">${l}</span>`}</p>
    <p class="sub">${r.subs === "none" || r.subs === "image" ? "No subtitles Curator can read, so words can't be found yet."
      : r.has_filter ? "Rivulet mutes words and skips scenes with it." : "Mute chosen words and skip scenes in Rivulet."}</p>
    <div class="row-flex"><a class="btn" href="${titleHash(i.id, "filter")}">${r.has_filter || r.state !== "new" ? "Edit the filter" : "Set it up"}</a></div></div>`;
}
function renderOverview() {
  const i = tp.item; if (!i || i.kind === "artist") return;
  const F = tp.facts, f = F?.facts, A = tp.arr, a = mainArr(), movie = i.kind === "movie", app = movie ? "Radarr" : "Sonarr";
  let h = "";
  if (f?.tagline) h += `<p class="tagline">${esc(f.tagline)}</p>`;
  const plot = f?.overview || a?.overview;
  if (plot) h += `<p class="plot">${esc(plot)}</p>`;
  else if (!F) h += `<p class="sub">Loading…</p>`;
  if (F && !f) h += `<p class="state-review">${F.error ? esc(F.error) : `Curator doesn't know which ${movie ? "movie" : "show"} this is yet.`} ${F.error ? "" : `<a href="${titleHash(i.id, "match")}">Pick a match</a> to see more about it.`}</p>`;
  if (f) {
    const n = f.next_episode;
    h += dl([["Directed by", esc((f.directors || []).join(", "))], ["Written by", esc((f.writers || []).join(", "))], ["Created by", esc((f.creators || []).join(", "))],
      [movie ? "Released" : "First aired", fmtDate(f.date)], ["Last aired", movie ? "" : fmtDate(f.last_date)],
      ["Next episode", n ? `${fmtDate(n.date)} · S${n.season}E${n.episode} ${esc(n.name || "")}` : ""],
      ["Network", esc((f.networks || []).join(", "))], ["Collection", esc(f.collection)], ["Studio", esc(movie ? f.studios.join(", ") : "")],
      ["Language", esc(langName(f.language))], ["Budget", f.budget ? `$${f.budget.toLocaleString()}` : ""], ["Box office", f.revenue ? `$${f.revenue.toLocaleString()}` : ""]]);
    if (f.cast.length) h += `<h3>Cast</h3><div class="cast">${f.cast.map(p => `<a href="https://www.themoviedb.org/person/${+p.id || ""}" target="_blank" rel="noopener">
      ${p.photo ? `<img loading="lazy" src="${esc(p.photo)}" alt="">` : `<div class="none">no photo</div>`}<b>${esc(p.name)}</b><span class="sub">${esc(p.role)}</span></a>`).join("")}</div>`;
  }
  let side = "";
  if (!A) side += `<div class="card2"><h3>${app}</h3><p class="sub">Asking…</p></div>`;
  else if (A.error) side += `<div class="card2"><h3>${app}</h3><p class="state-error">${esc(A.error)}</p></div>`;
  else if (A.entries.length) side += A.entries.map(arrCard).join("");
  else side += `<div class="card2"><h3>${app}</h3><p class="sub">${A.connected ? `Not in ${app}.` : `Add ${app}'s address in <a href="#settings">Settings</a> to see this title's status and open it from here.`}</p></div>`;
  if (movie) side += `<div class="card2"><h3>File</h3>${fileFacts(tp.file, false)}<div class="row-flex"><a class="btn" href="${titleHash(i.id, "files")}">Every track and check</a></div></div>` + filterCard(i);
  side += `<div class="card2"><h3>Metadata files</h3><p>${i.missing.length ? `<span class="state-error">Missing: ${esc(i.missing.join(", "))}</span>` : "Complete"}</p>
    ${i.missing.length ? `<div class="row-flex"><button class="tWrite">Write missing files</button></div>` : ""}</div>`;
  $("#pOverview").innerHTML = `<div class="cols"><div>${h}</div><aside>${side}</aside></div>`;
}

// ------------------------------------------------------------ episodes
const markText = (r, pending) => r?.start != null ? `${fmtT(r.start)}–${fmtT(r.end)}` : pending ? `<span class="sub">working…</span>` : r ? `<span class="sub">none</span>` : "–";
function renderEpisodes() {
  const i = tp.item; if (!i || i.kind !== "show") return;
  const a = mainArr(), f = tp.facts?.facts;
  const nums = [...new Set([...i.seasons, ...Object.entries(a?.seasons || {}).filter(([n, s]) => s.monitored && s.wanted > 0).map(([n]) => +n)])].sort((x, y) => (x || 999) - (y || 999));
  $("#pEpisodes").innerHTML = `<div class="row-flex" style="margin-bottom:12px"><span class="sub">${i.episodes.length} files · ${i.intro_count} with an intro · ${i.credits_count} with credits</span>
      <span class="spacer"></span><button id="dIntros">${i.intro_count || i.credits_count ? "Detect intros & credits again" : "Detect intros & credits"}</button></div>` +
    nums.map(n => { const s = a?.seasons?.[n], t = f?.seasons?.[n], have = i.episodes.filter(e => e.season === n).length, miss = s ? Math.max(0, s.wanted - s.files) : 0;
      return `<details class="season" data-n="${n}" ${tp.open.has(n) ? "open" : ""}><summary>
        ${i.has.season_posters ? `<img loading="lazy" src="${artUrl(i, "season" + n, 100)}" alt="" onerror="this.style.visibility='hidden'">` : ""}
        <b>${n ? `Season ${n}` : "Specials"}</b><span class="sub">${t?.date ? t.date.slice(0, 4) + " · " : ""}${have} episode file${have === 1 ? "" : "s"}</span>
        ${miss ? `<span class="b part">${miss} missing</span>` : ""}${s && !s.monitored ? `<span class="b info">Not monitored</span>` : ""}</summary><div class="sbody"></div></details>`; }).join("");
  $("#pEpisodes").querySelectorAll("details").forEach(d => { d.ontoggle = () => { const n = +d.dataset.n; d.open ? tp.open.add(n) : tp.open.delete(n); if (d.open) loadSeason(n); };
    if (d.open) loadSeason(+d.dataset.n); });
  $("#dIntros").onclick = async () => { const id = tp.id; const r = await api("/api/intros", {method: "POST", body: {ids: [id], force: i.intro_count > 0}}); toast(`${r.seasons} season(s) queued`); poll(); setTimeout(() => refreshTitle(id), 500); };
}
async function loadSeason(n) {
  const id = tp.id, box = () => $(`#pEpisodes details[data-n="${n}"] .sbody`);
  if (tp.seasons[n]) box().innerHTML = seasonTable(n); else box().innerHTML = `<p class="sub">Loading…</p>`;
  try { const r = await api(`/api/title/season?id=${encodeURIComponent(id)}&n=${n}`); if (tp?.id !== id) return; tp.seasons[n] = r; }
  catch (e) { if (tp?.id === id && box()) box().innerHTML = `<p class="state-error">${esc(e.message)}</p>`; return; }
  if (box()) box().innerHTML = seasonTable(n);
}
function seasonTable(n) {
  const r = tp.seasons[n], bad = new Map((tp.item.lengths?.issues || []).map(x => [x.path, x]));
  return (r.error ? `<p class="state-review">${esc(r.error)}</p>` : "") + `<table class="eps"><thead><tr><th>Ep</th><th>Title</th><th>Aired</th><th>Intro</th><th>Credits</th><th>.nfo</th></tr></thead><tbody>` +
    r.episodes.map(e => { const x = bad.get(e.path);
      return `<tr class="${e.path ? "" : "gone"}"><td>${e.episode}${e.episode_end ? "–" + e.episode_end : ""}</td>
      <td title="${esc(e.overview || "")}">${esc(e.title || (e.path ? "" : "Untitled"))}${e.path ? `<div class="sub">${esc(e.path.split("/").pop())}</div>` : ` <span class="b ${e.aired && e.monitored ? "part" : "info"}">${!e.aired ? "Not aired yet" : e.monitored ? "Missing" : "No file"}</span>`}
        ${x ? `<span class="b part">${{short: "too short", long: "too long", unreadable: "can't be read"}[x.problem]}${x.actual ? ` · ${fmtT(x.actual)}` : ""}</span>` : ""}${tp.item.damaged?.[e.path] ? ` <span class="b no" title="Parts of this file were never written">${tp.item.damaged[e.path]}% empty</span> ${epReplace(e.path)}` : ""}</td>
      <td class="sub">${fmtDate(e.date)}</td>${e.path ? `<td>${markText(e.intro, e.intro_pending)}</td><td>${markText(e.intro?.credits, e.intro_pending)}</td><td>${e.has_nfo ? "✓" : "–"}</td>` : "<td></td><td></td><td></td>"}</tr>`; }).join("") + `</tbody></table>`;
}

// ------------------------------------------------------------ artwork
function artFig(id, kind, cls, label, has, v) {
  const img = has ? `<img loading="lazy" src="/api/art?id=${encodeURIComponent(id)}&kind=${kind}&w=${cls === "f" ? 520 : 300}&v=${v}" alt="" onerror="this.outerHTML='<div class=none>none</div>'">` : `<div class="none">none</div>`;
  return `<figure class="${cls}" data-kind="${kind}" title="Click to view or replace">${img}${esc(label)}</figure>`;
}
function renderArt() {
  const i = tp.item, id = i.id, music = i.kind === "artist", v = i.match?.written_at || 0;
  let h = music && i.various ? `<p class="sub">Albums by various artists: only album covers apply here.</p>`
    : `<div class="art">${music ? artFig(id, "poster", "sq", "Artist photo", i.has.poster, v) : artFig(id, "poster", "p", "Poster", i.has.poster, v)}${artFig(id, "fanart", "f", "Fanart", i.has.fanart, v)}${artFig(id, "logo", "l", music ? "Logo" : "Clear logo", i.has.logo, v)}</div>`;
  if (music && i.albums.length) {
    h += `<h3>Albums · ${i.has.covers} of ${i.albums.length} with a cover</h3><div class="art">` + i.albums.map((a, n) => artFig(id, "album" + n, "a", a.name, a.has_cover, v)).join("") + `</div>`;
    if (i.loose_tracks) h += `<p class="sub">${i.loose_tracks} track(s) sit directly in the artist folder, outside any album.</p>`;
  }
  if (i.kind === "show" && i.seasons.length) h += `<h3>Season posters</h3><div class="art">` + i.seasons.map(s => artFig(id, "season" + s, "s", s === 0 ? "Specials" : "Season " + s, true, v)).join("") + `</div>`;
  $("#pArt").innerHTML = h + `<p class="sub">Click an image to see it full size or replace it.</p>`;
  $("#pArt").querySelectorAll(".art figure").forEach(f => f.onclick = () => openViewer(tp.item, f.dataset.kind));
}

// ------------------------------------------------------------ files and checks
function renderFiles() {
  const i = tp.item; if (!i) return;
  const m = i.match; let h = "";
  if (i.kind === "movie") h += `<div class="card2"><h3>Movie file</h3><p class="path">${esc(i.file.split("/").pop())}</p>${fileFacts(tp.file, true)}</div>`;
  if (i.kind !== "artist") {
    h += `<div class="card2"><h3>Checks</h3>`;
    if (i.kind === "movie") h += i.empty ? `<p class="state-error">Empty parts: about ${i.empty}% of the file was never written.</p>`
      : `<p>Empty parts: ${i.empty === 0 ? "none found" : `<span class="sub">not checked yet (it runs after each library scan)</span>`}</p>`;
    else if (i.empty_episodes) h += `<p class="state-error" style="margin-bottom:4px">Empty parts: ${i.empty_episodes} episode(s) have data that was never written:</p><table class="dmg"><tbody>${
      Object.entries(i.damaged).map(([p, n]) => `<tr><td>${esc(p.split("/").pop())}</td><td class="nowrap">${n}% empty</td><td>${epReplace(p)}</td></tr>`).join("")}</tbody></table>`;
    else h += `<p>Empty parts: none found${i.episodes_unchecked ? ` <span class="sub">(${i.episodes_unchecked} of ${i.episodes.length} files not checked yet)</span>` : ""}</p>`;
    const L = i.lengths, what = {short: "too short", long: "too long", unreadable: "can't be read"};
    if (!L.checked) h += `<p>Length: <span class="sub">${m?.tmdb_id ? "not checked yet (it runs after each library scan)" : "needs a TMDB match"}</span></p>`;
    else if (!L.issues.length) h += `<p>Length: ${i.kind === "movie" ? "about what TMDB says" : "every file is about as long as TMDB says"}</p>`;
    else h += `<p class="state-review" style="margin-bottom:4px">Length: ${L.issues.length} file(s) don't match TMDB's runtime:</p><div class="log">` +
      L.issues.map(x => `${esc(x.path.split("/").pop())}\n  ${what[x.problem]}: ${x.actual ? fmtT(x.actual) : "?"}` + (x.expected ? ` (TMDB: ${fmtT(x.expected)})` : "")).join("\n") + `</div>`;
    h += `</div>`;
  }
  h += `<div class="card2"><h3>${i.kind === "artist" ? "Artwork files" : "Metadata files"}</h3><p>Missing: ${i.missing.length ? esc(i.missing.join(", ")) : "nothing"}</p>`;
  if (i.broken?.length) h += `<p class="state-error" style="margin-bottom:4px">${i.broken.length} file(s) here aren't valid: empty, or not image data. “Write missing files” replaces them.</p>
    <div class="log">${i.broken.map(b => esc(b.split("/").slice(-2).join("/"))).join("\n")}</div>`;
  h += `<div class="row-flex" style="margin-top:10px"><button class="primary tWrite">Write missing files</button><button id="dReplace">Replace all files</button>
    ${i.queued ? `<span class="sub">${i.queued === "working" ? "Working on it now…" : "Queued"}</span>` : ""}</div>`;
  if (i.log?.length) h += `<h3 style="margin-top:18px">What Curator did here</h3><div class="log">${i.log.map(l => `${new Date(l.t * 1000).toLocaleString()}\n  ${l.lines.map(esc).join("\n  ")}`).join("\n\n")}</div>`;
  $("#pFiles").innerHTML = h + `</div><div class="card2" id="tFiles"></div>`;
  renderFileList();
  $("#dReplace").onclick = async () => {
    if (!confirm("Replace this item's .nfo files and artwork?")) return;
    const id = tp.id;
    await api("/api/write", {method: "POST", body: {ids: [id], replace: true}}); toast("Queued"); poll(); setTimeout(() => refreshTitle(id), 300);
  };
}
// ------------------------------------------------------------ every file in the folder, each can be deleted
const TRASH = `<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 6h18M8 6V4a1 1 0 0 1 1-1h6a1 1 0 0 1 1 1v2M19 6l-1 14a1 1 0 0 1-1 1H7a1 1 0 0 1-1-1L5 6M10 11v6M14 11v6"/></svg>`;
const FILE_KIND = {main: "The movie", video: "Video", audio: "Audio", subtitles: "Subtitles", image: "Image", metadata: "Metadata", other: "Other"};
async function loadFiles() {
  const t = tp;
  t.files = {loading: true}; renderFileList();
  let r; try { r = await api("/api/title/files?id=" + encodeURIComponent(t.id)); } catch (e) { r = {error: e.message}; }
  t.files = r; if (tp === t) renderFileList();
}
function renderFileList() {
  const x = tp.files, box = $("#tFiles"); if (!box) return;
  if (!x || x.loading) { box.innerHTML = `<h3>In the folder</h3><p class="sub">Looking…</p>`; return; }
  if (x.error) { box.innerHTML = `<h3>In the folder</h3><p class="state-error">${esc(x.error)}</p>`; return; }
  const n = tp.allFiles ? x.files.length : 100;
  box.innerHTML = `<h3>In the folder · ${x.files.length} file${x.files.length === 1 ? "" : "s"} · ${fmtSize(x.files.reduce((a, f) => a + f.size, 0))}</h3>
    ${x.whole ? "" : `<p class="sub">Other titles share this folder, so only the files named after this one are listed.</p>`}
    <table class="tfiles"><thead><tr><th>File</th><th class="hide-sm">What</th><th>Size</th><th class="hide-sm">Changed</th><th></th></tr></thead><tbody>${x.files.slice(0, n).map((f, k) =>
      `<tr><td>${esc(f.path)}</td><td class="hide-sm"><span class="b ${f.kind === "main" ? "ok" : "info"}">${FILE_KIND[f.kind]}</span></td><td class="nowrap">${fmtSize(f.size)}</td>
        <td class="sub nowrap hide-sm">${new Date(f.modified * 1000).toLocaleDateString()}</td><td><button class="tDel" data-k="${k}" title="Delete this file" aria-label="Delete ${esc(f.path)}">${TRASH}</button></td></tr>`).join("")}</tbody></table>
    ${x.files.length > n ? `<div class="more"><button id="tAllFiles">Show all ${x.files.length}</button></div>` : ""}`;
}
async function deleteFile(f) {
  const t = tp, i = t.item, arr = i.kind === "movie" ? "Radarr" : "Sonarr";
  const extra = f.kind === "main" ? `\n\nThis is the movie itself. It will leave Curator's library, and nothing downloads it again. ${t.arr?.entries?.length ? "Radarr will only notice at its next refresh." : ""}`
    : f.kind === "video" && i.kind === "show" ? `\n\nThis is a video file${t.arr?.entries?.length ? `. ${arr} will only notice at its next refresh, and may then download it again if the episode is monitored` : ""}.` : "";
  if (!confirm(`Delete this file for good?\n\n${f.path}\n${fmtSize(f.size)}${extra}`)) return;
  let r;
  try { r = await api("/api/title/files/delete", {method: "POST", body: {id: t.id, path: f.path, size: f.size, modified: f.modified}}); }
  catch (e) { toast(e.message); if (tp === t) loadFiles(); return; }
  toast("Deleted"); await loadLibrary(); poll();
  if (tp !== t) return;
  if (!r.id) { location.hash = i.kind; return; }
  t.seasons = {}; loadFiles(); await openItem(t.id);
  if (tp === t && wf.openId === t.id && !wf.dirty) wfOpen(t.id);
}
$("#pFiles").addEventListener("click", e => {
  const del = e.target.closest(".tDel");       // the click may land on the icon inside
  if (del) deleteFile(tp.files.files[+del.dataset.k]);
  else if (e.target.id === "tAllFiles") { tp.allFiles = true; renderFileList(); }
});
$("#titleView").addEventListener("click", e => {
  const b = e.target.closest(".tEpReplace");
  if (b) replaceEpisodes(b.dataset.server, b.dataset.path ? [b.dataset.path] : Object.keys(tp.item.damaged));
});
$("#titleView").addEventListener("click", async e => {
  if (!e.target.classList.contains("tWrite")) return;
  const id = tp.id;
  try { await api("/api/write", {method: "POST", body: {ids: [id]}}); toast("Queued"); poll(); setTimeout(() => refreshTitle(id), 300); }
  catch (err) { toast(err.message); }
});

// ------------------------------------------------------------ match
function renderMatch() {
  const i = tp.item, id = i.id, m = i.match, music = i.kind === "artist";
  let h = "";
  if (m?.mbid) h += `<p>Matched to <b>${esc(m.title)}</b> on MusicBrainz <span class="sub">${m.state === "picked" ? "· picked by hand" : ""}</span></p>`;
  else if (m?.tmdb_id) h += `<p>Matched to <b>${esc(m.title)}${m.year ? ` (${m.year})` : ""}</b> · TMDB ${m.tmdb_id} <span class="sub">${m.state === "picked" ? "· picked by hand" : ""}</span></p>`;
  else if (m?.state === "review") h += `<p class="state-review">${music ? "MusicBrainz" : "TMDB"} had more than one likely answer. Pick the right one:</p>`;
  else h += `<p class="sub">Not matched yet. Curator guesses “${esc(i.guess_title)}${i.guess_year ? ` (${i.guess_year})` : ""}”${Object.keys(i.ids).length ? ` and found ids: ${esc(Object.entries(i.ids).map(([k, x]) => k + " " + x).join(", "))}` : ""}.</p>`;
  if (m?.error) h += `<p class="state-error">${esc(m.error)}</p>`;
  const cands = i.candidates || [];
  if (cands.length && !(m?.ref && m.state !== "review")) h += `<div class="cands">${cands.map(c => candHtml(c, m)).join("")}</div>`;
  h += `<h3>Wrong or missing? Search</h3><div class="row-flex">
      <input type="search" id="sq" placeholder="Search ${music ? "MusicBrainz" : "TMDB"}" value="${esc(i.guess_title)}" style="flex:1;min-width:180px">
      <input type="text" id="sy" placeholder="Year" value="${i.guess_year || ""}" style="width:72px" ${music ? "hidden" : ""}>
      <button id="sgo">Search</button></div><div class="cands" id="sres" style="margin-top:8px"></div>
    ${m ? `<p><button class="link" id="dUnmatch">Forget this match</button></p>` : ""}`;
  $("#pMatch").innerHTML = h;
  const doSearch = async () => {
    $("#sres").innerHTML = `<span class="sub">Searching…</span>`;
    try {
      const yr = $("#sy").value.trim();
      const r = await api(`/api/search?kind=${i.kind}&q=${encodeURIComponent($("#sq").value)}${yr ? "&year=" + yr : ""}`);
      $("#sres").innerHTML = r.results.map(c => candHtml(c, m)).join("") || `<span class="sub">No results.</span>`;
    } catch (err) { $("#sres").innerHTML = `<span class="state-error">${esc(err.message)}</span>`; }
  };
  $("#sgo").onclick = doSearch;
  $("#sq").onkeydown = e => { if (e.key === "Enter") doSearch(); };
  const rematched = async () => { $("#pMatch").innerHTML = ""; await loadLibrary(); if (tp?.id !== id) return; tp.facts = tp.arr = null; tp.seasons = {}; await openItem(id); if (tp?.id === id && !music) loadParts(id); };
  $("#pMatch").querySelectorAll(".cands").forEach(el => el.onclick = async e => {
    const b = e.target.closest("button[data-pick]"); if (!b) return;
    try { await api("/api/pick", {method: "POST", body: music ? {id, ref: b.dataset.pick} : {id, tmdb_id: +b.dataset.pick}}); }
    catch (err) { toast(err.message); return; }
    toast("Match saved"); rematched();
  });
  if ($("#dUnmatch")) $("#dUnmatch").onclick = async () => { await api("/api/unmatch", {method: "POST", body: {ids: [id]}}); rematched(); };
}
function candHtml(c, m) {
  const cur = m?.ref === c.id;
  return `<div class="cand ${cur ? "cur" : ""}">${c.poster ? `<img src="${esc(c.poster)}" alt="" loading="lazy">` : `<img alt="">`}
    <div style="flex:1"><div class="name">${esc(c.title)}${c.year ? ` (${c.year})` : ""}${c.score != null ? ` <span class="sub">· score ${c.score}</span>` : ""}</div>
    ${c.original_title && c.original_title !== c.title ? `<div class="sub">${esc(c.original_title)}</div>` : ""}<div class="ov">${esc(c.overview)}</div></div>
    <button data-pick="${esc(c.id)}" ${cur ? "disabled" : ""}>${cur ? "Current" : "Use this"}</button></div>`;
}
const refreshTitle = id => { if (tp?.id === id) openItem(id); };

// ------------------------------------------------------------ addresses
// #movie, #show, #settings…: a tab. #title/<id>/<section>: one title. Back, reload and bookmarks all work.
let shownHash = null;
const TABS = ["movie", "show", "artist", "wf", "cleanup", "activity", "settings"], listScroll = {};
function route() {
  const h = location.hash || "#movie";
  if (h === shownHash) return;
  const [head, enc, section] = h.slice(1).split("/");
  let id = null;
  if (head === "title") try { id = decodeURIComponent(enc); } catch { /* a broken link: show the list */ }
  if (wf.dirty && id !== wf.openId && !confirm("Leave without saving your subtitle edits?")) { history.replaceState(null, "", shownHash); return; }
  if (!tp && shownHash) listScroll[shownHash] = window.scrollY;
  shownHash = h;
  if (id) {
    setTab(null, {movie: "movie", show: "show", artist: "artist"}[id.split(":")[0]]);
    showTitle(id, section);
  } else {
    if (tp) leaveTitle();
    const t = TABS.includes(head) ? head : "movie";
    document.title = "Curator";
    setTab(t);
    window.scrollTo(0, listScroll[h] || 0);
  }
}
window.addEventListener("hashchange", route);
window.addEventListener("beforeunload", e => { if (wf.dirty) e.preventDefault(); });
loadLibrary().catch(e => toast(e.message)).then(() => { route(); poll(); });
