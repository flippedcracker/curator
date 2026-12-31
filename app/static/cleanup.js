// The Cleanup tab: videos kept twice, and leftovers nothing uses any more.
// Uses $, esc, api, toast, poll, fmtSize, goTitle and TRASH from the other scripts.
const cu = {d: null, was: null, open: new Set()};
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
  cuRender();
}
function cuRender() {
  const d = cu.d, busy = d.state.running, total = CU_KEYS.reduce((a, c) => a + d.lists[c].count, 0);
  let h = `<div class="cu"><div class="card2"><div class="row-flex"><h3 style="margin:0">Leftovers${d.at ? ` · ${total}` : ""}</h3><span class="spacer"></span>
    <button id="cuLook" class="${d.at ? "" : "primary"}" ${busy ? "disabled" : ""}>${busy === "look" ? "Looking…" : busy ? "Cleaning up…" : d.at ? "Look again" : "Look for leftovers"}</button></div>
    <p class="sub" style="margin:8px 0 0">${d.at ? `Looked ${new Date(d.at * 1000).toLocaleString()}.` : "Goes through the library folders and lists what nothing uses any more. It takes a few minutes and changes nothing."}</p>
    ${d.unsure.length ? `<p class="state-review">Folders without a video weren't looked for in ${d.unsure.map(k => k === "movie" ? "movies" : "TV shows").join(" and ")}, as ${d.unsure.map(k => k === "movie" ? "Radarr" : "Sonarr").join(" and ")}'s list couldn't be read.</p>` : ""}</div>`;
  if (d.at) for (const c of CU_KEYS) {
    const x = d.lists[c]; if (!x.count) continue;
    h += `<div class="card2" data-c="${c}"><div class="row-flex"><h3 style="margin:0">${CU[c][0]} · ${x.count} · ${cuSize(x.size)}</h3><span class="spacer"></span>
      <button class="danger cuAll" ${busy ? "disabled" : ""}>Delete all ${x.count}…</button></div><p class="sub" style="margin:8px 0">${CU[c][1]}</p>
      <details ${cu.open.has(c) ? "open" : ""}><summary>Show ${x.count > x.items.length ? `the first ${x.items.length}` : x.count === 1 ? "it" : "them"}</summary><table><tbody>${x.items.map((f, k) =>
        `<tr><td>${esc(f.path)}${c === "husk" ? ` <span class="sub">· ${f.files ? `${f.files} file${f.files === 1 ? "" : "s"}` : "empty"}</span>` : ""}</td><td class="sub nowrap">${cuSize(f.size)}</td>
         <td><button class="tDel cuOne" data-k="${k}" ${busy ? "disabled" : ""} title="Delete" aria-label="Delete ${esc(f.path)}">${TRASH}</button></td></tr>`).join("")}</tbody></table></details></div>`;
  }
  if (d.at && !total) h += `<div class="card2"><p style="margin:0">No leftovers. Nothing to clean up.</p></div>`;
  const sets = [["one", "Several files in one movie's folder", "Often an older copy or something left over from cutting a video.", d.copies.filter(g => g.kind === "movie" && !g.where.endsWith("folders"))],
    ["eps", "Several files for one episode", "Some are real duplicates. Others are different halves of an episode under one number, so check before deleting.", d.copies.filter(g => g.kind === "show")],
    ["two", "Movies in two folders", "Usually on purpose, such as an HD and a 4K copy.", d.copies.filter(g => g.where.endsWith("folders"))]];
  for (const [key, title, about, groups] of sets) if (groups.length) h += `<div class="card2" data-c="${key}"><h3>${title} · ${groups.length}</h3><p class="sub" style="margin:0 0 8px">${about}</p>
    <details ${cu.open.has(key) ? "open" : ""}><summary>Show ${groups.length === 1 ? "it" : "them"}</summary>` +
    groups.map(g => `<div class="grp"><button class="link cuGo" data-id="${esc(g.id)}">${esc(g.name)}</button>${g.kind === "show" ? ` <span class="sub">· ${esc(g.where)}</span>` : ""}<table><tbody>${g.files.map((f, k) =>
      `<tr><td>${esc(key === "two" ? f.file : f.path)}${f.empty ? ` <span class="b no">${f.empty}% empty</span>` : ""}</td><td class="nowrap">${cuSize(f.size)}</td>
       <td><button class="tDel cuCopy" data-g="${d.copies.indexOf(g)}" data-k="${k}" title="Delete this file" aria-label="Delete ${esc(f.path)}">${TRASH}</button></td></tr>`).join("")}</tbody></table></div>`).join("") + `</details></div>`;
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
$("#cleanupView").addEventListener("click", async e => {
  const b = e.target.closest("button"); if (!b) return;
  const c = b.closest("[data-c]")?.dataset.c, x = c && cu.d.lists[c];
  try {
    if (b.id === "cuLook") { await api("/api/cleanup/look", {method: "POST"}); cuStarted("look"); }
    else if (b.classList.contains("cuGo")) goTitle(b.dataset.id, "files");
    else if (b.classList.contains("cuAll")) {
      if (confirm(`Delete all ${x.count} for good?\n\n${CU[c][0]}, ${cuSize(x.size)}\n\nFor example:\n${x.items.slice(0, 4).map(f => f.path).join("\n")}`)) await cuDelete(c, x.count, null);
    } else if (b.classList.contains("cuOne")) {
      const f = x.items[+b.dataset.k];
      if (confirm(`Delete this ${c === "husk" ? `folder${f.files ? ` and the ${f.files} file(s) in it` : ""}` : "file"} for good?\n\n${f.path}`)) await cuDelete(c, 1, [[f.kind, f.path]]);
    } else if (b.classList.contains("cuCopy")) {
      const g = cu.d.copies[+b.dataset.g], f = g.files[+b.dataset.k], rest = g.files.filter(y => y !== f), bad = rest.length && rest.every(y => y.empty);
      if (!confirm(`Delete this file for good?\n\n${f.file}\n${fmtSize(f.size)}\n\nThis stays:\n${rest.map(y => `${y.file} (${fmtSize(y.size)}${y.empty ? `, ${y.empty}% empty` : ""})`).join("\n")}`
        + (bad ? "\n\nWhat stays is damaged!" : "") + `\n\n${g.kind === "movie" ? "Radarr" : "Sonarr"} only notices at its next refresh. If this is the file it uses, it may download the title again.`)) return;
      b.disabled = true;
      await api("/api/title/files/delete", {method: "POST", body: {id: f.id, path: f.path, size: f.size, modified: f.modified}});
      toast("Deleted"); await loadLibrary(); poll(); cuShow();
    }
  } catch (err) { toast(err.message); cuShow(); }
});
function cuPoll(s) {
  const now = s.cleanup?.running || null;
  if (now !== cu.was && !$("#cleanupView").hidden) cuShow();
  cu.was = now;
}
