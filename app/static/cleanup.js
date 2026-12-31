// The Cleanup tab: videos kept twice, and leftovers nothing uses any more.
// Uses $, esc, api, toast, poll, fmtSize, goTitle and TRASH from the other scripts.
const cu = {d: null, was: null, open: new Set(), sel: new Set(), deleting: null};   // sel: cuKey of the ticked rows
const CU = {
  system: ["macOS and Windows files", "Files like <code>._name</code>, <code>.DS_Store</code> and <code>Thumbs.db</code>, left behind when folders are opened over the network. They come back when a Mac copies files here."],
  nfo: ["Old .nfo copies", "<code>.nfo-orig</code> files: the previous version of an .nfo, kept when another program replaced it. Listed only where a current .nfo exists."],
  husk: ["Folders without a video", "Only artwork, subtitles or nothing at all is left in them. Folders Radarr or Sonarr know aren't listed: those may be waiting for a download."],
  partial: ["Unfinished downloads", "Partly written files that haven't changed for a day."],
  extra: ["Download extras", "Text files, links and checksums that came along with a download."],
};
const cuSize = b => b >= 1e6 ? fmtSize(b) : `${Math.ceil(b / 1000)} KB`;
async function cuShow() {
  if (!cu.d) $("#cleanupView").innerHTML = `<p class="sub">Loading…</p>`;
  try { cu.d = await api("/api/cleanup"); } catch (e) { $("#cleanupView").innerHTML = `<p class="state-error">${esc(e.message)}</p>`; return; }
  const there = new Set(cuRows().map(r => r.key));
  cu.sel = new Set([...cu.sel].filter(k => there.has(k)));
  cuRender();
}
// Which card a set of copies belongs to, and every row on the page as {list, key, f}.
const cuCard = g => g.kind === "show" ? "eps" : g.where.endsWith("folders") ? "two" : "one";
const cuKey = (list, f) => JSON.stringify([list, f.id || f.kind, f.path]);
const cuRows = () => [...CU_KEYS.flatMap(c => cu.d.lists[c].items.map(f => ({list: c, f}))), ...cu.d.copies.flatMap(g => g.files.map(f => ({list: cuCard(g), f})))]
  .map(r => ({...r, key: cuKey(r.list, r.f)}));
// The ticked files of a list, each once: a file with two episodes can be in two sets.
const cuPicked = list => [...new Map(cuRows().filter(r => r.list === list && cu.sel.has(r.key)).map(r => [r.key, r.f])).values()];
const cuTick = (list, f, off) => `<td><input type="checkbox" class="cuPick" data-key="${esc(cuKey(list, f))}" ${cu.sel.has(cuKey(list, f)) ? "checked" : ""} ${off ? "disabled" : ""} aria-label="Select ${esc(f.path)}"></td>`;
const cuSelButton = (list, off) => { const n = cuPicked(list).length; return `<button class="danger cuSel" ${n ? "" : "hidden"} ${off ? "disabled" : ""}>Delete ${n} selected…</button>`; };
function cuRender() {
  const d = cu.d, busy = d.state.running || cu.deleting, total = CU_KEYS.reduce((a, c) => a + d.lists[c].count, 0);
  let h = `<div class="cu"><div class="card2"><div class="row-flex"><h3 style="margin:0">Leftovers${d.at ? ` · ${total}` : ""}</h3><span class="spacer"></span>
    <button id="cuLook" class="${d.at ? "" : "primary"}" ${busy ? "disabled" : ""}>${busy === "look" ? "Looking…" : busy ? "Cleaning up…" : d.at ? "Look again" : "Look for leftovers"}</button></div>
    <p class="sub" style="margin:8px 0 0">${d.at ? `Looked ${new Date(d.at * 1000).toLocaleString()}.` : "Goes through the library folders and lists what nothing uses any more. It takes a few minutes and changes nothing."}</p>
    ${d.unsure.length ? `<p class="state-review">Folders without a video weren't looked for in ${d.unsure.map(k => k === "movie" ? "movies" : "TV shows").join(" and ")}, as ${d.unsure.map(k => k === "movie" ? "Radarr" : "Sonarr").join(" and ")}'s list couldn't be read.</p>` : ""}</div>`;
  if (d.at) for (const c of CU_KEYS) {
    const x = d.lists[c]; if (!x.count) continue;
    h += `<div class="card2" data-c="${c}"><div class="row-flex"><h3 style="margin:0">${CU[c][0]} · ${x.count} · ${cuSize(x.size)}</h3><span class="spacer"></span>
      ${cuSelButton(c, busy)}<button class="danger cuAll" ${busy ? "disabled" : ""}>Delete all ${x.count}…</button></div><p class="sub" style="margin:8px 0">${CU[c][1]}</p>
      <details ${cu.open.has(c) ? "open" : ""}><summary>Show ${x.count > x.items.length ? `the first ${x.items.length}` : x.count === 1 ? "it" : "them"}</summary><table><tbody>${x.items.map((f, k) =>
        `<tr>${cuTick(c, f, busy)}<td>${esc(f.path)}${c === "husk" ? ` <span class="sub">· ${f.files ? `${f.files} file${f.files === 1 ? "" : "s"}` : "empty"}</span>` : ""}</td><td class="nowrap">${cuSize(f.size)}</td>
         <td><button class="tDel cuOne" data-k="${k}" ${busy ? "disabled" : ""} title="Delete" aria-label="Delete ${esc(f.path)}">${TRASH}</button></td></tr>`).join("")}</tbody></table></details></div>`;
  }
  if (d.at && !total) h += `<div class="card2"><p style="margin:0">No leftovers. Nothing to clean up.</p></div>`;
  const sets = [["one", "Several files in one movie's folder", "Often an older copy or something left over from cutting a video.", d.copies.filter(g => cuCard(g) === "one")],
    ["eps", "Several files for one episode", "Some are real duplicates. Others are different halves of an episode under one number, so check before deleting.", d.copies.filter(g => cuCard(g) === "eps")],
    ["two", "Movies in two folders", "Usually on purpose, such as an HD and a 4K copy.", d.copies.filter(g => cuCard(g) === "two")]];
  for (const [key, title, about, groups] of sets) if (groups.length) h += `<div class="card2" data-c="${key}"><div class="row-flex"><h3 style="margin:0">${title} · ${groups.length}</h3><span class="spacer"></span>${cu.deleting ? `<span class="sub">${cu.deleting}</span>` : ""}${cuSelButton(key, busy)}</div><p class="sub" style="margin:8px 0">${about}</p>
    <details ${cu.open.has(key) ? "open" : ""}><summary>Show ${groups.length === 1 ? "it" : "them"}</summary>` +
    groups.map(g => `<div class="grp"><button class="link cuGo" data-id="${esc(g.id)}">${esc(g.name)}</button>${g.kind === "show" ? ` <span class="sub">· ${esc(g.where)}</span>` : ""}<table><tbody>${g.files.map((f, k) =>
      `<tr>${cuTick(key, f, busy)}<td>${esc(key === "two" ? f.file : f.path)}${f.empty ? ` <span class="b no">${f.empty}% empty</span>` : ""}</td><td class="nowrap">${cuSize(f.size)}</td>
       <td><button class="tDel cuCopy" data-g="${d.copies.indexOf(g)}" data-k="${k}" ${busy ? "disabled" : ""} title="Delete this file" aria-label="Delete ${esc(f.path)}">${TRASH}</button></td></tr>`).join("")}</tbody></table></div>`).join("") + `</details></div>`;
  $("#cleanupView").innerHTML = h + `</div>`;
  $("#cleanupView").querySelectorAll("details").forEach(x => x.ontoggle = () => { const c = x.closest("[data-c]").dataset.c; x.open ? cu.open.add(c) : cu.open.delete(c); });
}
const CU_KEYS = Object.keys(CU);
// Remembered as running even if it is over before the next status arrives, so the page is loaded again then.
function cuStarted(what) { cu.was = cu.d.state.running = what; cuRender(); poll(); }
async function cuDelete(category, count, items) {
  await api("/api/cleanup/delete", {method: "POST", body: {category, count, items}});
  cuStarted("delete");
}
// Videos there are several of: one after the other, each only if it is still the file that was listed.
async function cuDeleteCopies(files) {
  if (!files.length) return;
  const gone = new Set(files.map(f => f.id + "|" + f.path)), left = g => g.files.filter(f => !gone.has(f.id + "|" + f.path));
  const hit = cu.d.copies.filter(g => left(g).length < g.files.length), names = gs => [...new Set(gs.map(g => g.name))].slice(0, 3).join(", ") + (new Set(gs.map(g => g.name)).size > 3 ? "…" : "");
  const none = hit.filter(g => !left(g).length), bad = hit.filter(g => left(g).length && left(g).every(f => f.empty));
  if (!confirm((files.length === 1 ? `Delete this file for good? (${cuSize(files[0].size)})\n\n${files[0].path.split("/").pop()}` : `Delete ${files.length} selected files for good? (${cuSize(files.reduce((a, f) => a + f.size, 0))})`)
    + (none.length ? `\n\nNo copy will be left of: ${names(none)}` : "") + (bad.length ? `\n\nOnly a damaged copy will be left of: ${names(bad)}` : ""))) return;
  const failed = [];
  try {
    for (const [k, f] of files.entries()) {
      cu.deleting = `Deleting ${k + 1} of ${files.length}…`; cuRender();
      try { await api("/api/title/files/delete", {method: "POST", body: {id: f.id, path: f.path, size: f.size, modified: f.modified}}); }
      catch (e) { failed.push(`${f.path.split("/").pop()}: ${e.message}`); }
    }
  } finally { cu.deleting = null; }
  toast(failed.length ? `${files.length - failed.length} deleted, ${failed.length} not. ${failed[0]}` : files.length === 1 ? "Deleted" : `${files.length} deleted`);
  await loadLibrary(); poll(); await cuShow();
}
$("#cleanupView").addEventListener("change", e => {
  const key = e.target.dataset.key; if (!key) return;
  e.target.checked ? cu.sel.add(key) : cu.sel.delete(key);
  const card = e.target.closest("[data-c]"), n = cuPicked(card.dataset.c).length, b = card.querySelector(".cuSel");
  card.querySelectorAll(".cuPick").forEach(x => x.checked = cu.sel.has(x.dataset.key));
  b.hidden = !n; b.textContent = `Delete ${n} selected…`;
});
$("#cleanupView").addEventListener("click", async e => {
  const b = e.target.closest("button"); if (!b) return;
  const c = b.closest("[data-c]")?.dataset.c, x = c && cu.d.lists[c];
  try {
    if (b.id === "cuLook") { await api("/api/cleanup/look", {method: "POST"}); cuStarted("look"); }
    else if (b.classList.contains("cuGo")) goTitle(b.dataset.id, "files");
    else if (b.classList.contains("cuAll")) {
      if (confirm(`Delete all ${x.count} for good? (${cuSize(x.size)})`)) await cuDelete(c, x.count, null);
    } else if (b.classList.contains("cuOne")) {
      const f = x.items[+b.dataset.k];
      if (confirm(`Delete this ${c === "husk" ? `folder${f.files ? ` and the ${f.files} file(s) in it` : ""}` : "file"} for good?\n\n${f.path}`)) await cuDelete(c, 1, [[f.kind, f.path]]);
    } else if (b.classList.contains("cuCopy")) await cuDeleteCopies([cu.d.copies[+b.dataset.g].files[+b.dataset.k]]);
    else if (b.classList.contains("cuSel")) {
      const files = cuPicked(c), size = files.reduce((a, f) => a + f.size, 0);
      if (!x) await cuDeleteCopies(files);
      else if (files.length && confirm(`Delete ${files.length} selected ${c === "husk" ? "folder" : "file"}${files.length === 1 ? "" : "s"} for good? (${cuSize(size)})`)) await cuDelete(c, files.length, files.map(f => [f.kind, f.path]));
    }
  } catch (err) { toast(err.message); cuShow(); }
});
function cuPoll(s) {
  const now = s.cleanup?.running || null;
  if (now !== cu.was && !$("#cleanupView").hidden) cuShow();
  cu.was = now;
}
