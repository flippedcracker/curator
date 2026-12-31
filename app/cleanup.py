"""Leftovers: files and folders in the library that nothing uses any more, and videos kept twice.

A look around walks the library folders and only makes lists. Deleting takes nothing but what is on a list,
and checks each file again first: the same size and date, still in the library, and still that kind of file.
"""

import logging
import os
import re
import stat
import threading
import time
from pathlib import Path

from . import library

log = logging.getLogger("uvicorn.error")

SYSTEM = {".ds_store", "thumbs.db", "desktop.ini"}
APPLE = b"\x00\x05\x16\x07"                        # how every "._name" file macOS leaves on network drives begins
PARTIAL = (".part", ".partial~", ".!qb", ".crdownload", ".tmp")
EXTRAS = {".txt", ".url", ".website", ".lnk", ".htm", ".html", ".nzb", ".sfv", ".md5", ".srr", ".par2"}
AROUND = EXTRAS | {".nfo", ".nfo-orig", ".jpg", ".jpeg", ".png", ".tbn", ".webp", ".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx"}
DAY = 86400
CATEGORIES = ("system", "nfo", "husk", "partial", "extra")
PART = re.compile(r"[\s._-]*\b(?:part|pt|cd|disc|disk)[\s._-]*\d{1,2}$", re.I)


def is_system(name: str) -> bool:
    return name.lower() in SYSTEM or name.startswith("._")


def classify(kind: str, rel: str) -> str | None:
    """What sort of leftover a file is, by its name and place alone; None for everything that isn't one."""
    name = rel.rsplit("/", 1)[-1]
    low = name.lower()
    if is_system(name):
        return "system"
    if low.endswith(PARTIAL):
        return "partial"
    if kind in ("movie", "show") and rel.count("/") >= 2:      # in a title's folder, not notes someone keeps above
        if low.endswith(".nfo-orig"):
            return "nfo"
        if os.path.splitext(low)[1] in EXTRAS:
            return "extra"
    return None


def around(name: str) -> bool:
    """Something that only ever accompanies a video."""
    return is_system(name) or os.path.splitext(name.lower())[1] in AROUND


def husk_files(folder: Path):
    """The files of a folder that has no video or anything else of value in it; None when it isn't such a folder."""
    out = []

    def fail(e):
        raise e
    try:
        for d, dirs, names in os.walk(folder, onerror=fail):
            if any((Path(d) / x).is_symlink() for x in dirs) or not all(around(n) for n in names):
                return None
            out += [Path(d) / n for n in names]
    except OSError:
        return None
    return out


def sets_of_parts(paths: list) -> bool:
    """Are these simply the parts of one video ("…-part1", "…-part2")?"""
    stems = [Path(p).stem.strip().lower() for p in paths]
    return all(PART.search(s) for s in stems) and len({PART.sub("", s) for s in stems}) == 1


def copies(items: list, tmdb_of) -> list:
    """Videos there is more than one of: [{"kind", "id", "name", "where", "files": [(item id, path from the title's
    folder, path from the library)]}]. For a person to judge: nothing here is known to be unwanted."""
    out, folders, ids = [], {}, {}
    for it in items:
        if it["kind"] == "movie":
            f = Path(it["file"])
            folders.setdefault(f.parent.as_posix(), []).append(it)
            if t := tmdb_of(it):
                ids.setdefault(t, set()).add(f.parent.as_posix())
        elif it["kind"] == "show":
            eps = {}
            for e in it["episodes"]:
                if e.get("season") is not None and e.get("episode") is not None:
                    for n in range(e["episode"], (e.get("episode_end") or e["episode"]) + 1):
                        eps.setdefault((e["season"], n), set()).add(e["path"])
            seen = set()
            for (s, n), paths in sorted(eps.items()):
                key = frozenset(paths)
                if len(paths) > 1 and key not in seen and not sets_of_parts(sorted(paths)):
                    seen.add(key)
                    out.append({"kind": "show", "id": it["id"], "name": it["name"], "where": f"S{s:02d}E{n:02d}",
                                "files": [(it["id"], p[len(it["file"]) + 1:], p) for p in sorted(paths)]})
    files = lambda xs: [(x["id"], Path(x["file"]).name, x["file"]) for x in sorted(xs, key=lambda x: x["file"])]
    done = set()
    for places in ids.values():
        if len(places) > 1:
            xs = [x for p in places for x in folders[p]]
            done |= places
            out.append({"kind": "movie", "id": xs[0]["id"], "name": xs[0]["name"], "where": f"{len(places)} folders", "files": files(xs)})
    for folder, xs in folders.items():
        if len(xs) > 1 and folder not in done and re.search(r"\(\d{4}\)$", folder) and not sets_of_parts([x["file"] for x in xs]):
            out.append({"kind": "movie", "id": xs[0]["id"], "name": Path(folder).name, "where": "one folder", "files": files(xs)})
    return sorted(out, key=lambda g: (g["kind"], g["name"].lower(), g["where"]))


def unlink(f: Path) -> bool:
    """Delete a file, including identical copies of it on other disks. Unraid shows a file that is on several disks as
    one, and deleting it takes only the first away: the next then appears in its place. False when what appeared is a
    different file (another size or date), which is left alone."""
    st = f.lstat()
    f.unlink()
    for _ in range(40):                           # more than there are disks
        try:
            now = f.lstat()
        except FileNotFoundError:
            return True
        if (now.st_size, int(now.st_mtime)) != (st.st_size, int(st.st_mtime)):
            return False
        f.unlink()
    return not os.path.lexists(f)


class Cleanup:
    def __init__(self, roots, skip, wanted, note):
        self.roots = roots                # () -> {kind: Path}
        self.skip = skip                  # () -> folders to leave out
        self.wanted = wanted              # kind -> folder names Radarr or Sonarr know, None when that can't be told
        self.note = note
        self.lock = threading.Lock()
        self.found = {c: {} for c in CATEGORIES}       # category -> {(kind, path): [size, mtime, files]}
        self.at = None
        self.unsure = []                  # kinds whose folders without a video weren't judged
        self.state = {"running": None, "done": 0, "total": 0, "stop": False}

    def _begin(self, what, total=0):
        with self.lock:
            if self.state["running"]:
                return False
            self.state.update(running=what, done=0, total=total, stop=False)
            return True

    # ---------------------------------------------------------- looking
    def look(self):
        """Start a look around, in the background."""
        if not self._begin("look"):
            return False
        threading.Thread(target=self._run, args=(self._look,), daemon=True, name="cleanup").start()
        return True

    def _run(self, fn, *a):
        try:
            fn(*a)
        except Exception:
            log.exception("Cleanup failed")
            self.note("Cleanup failed; see the container log")
        finally:
            self.state["running"] = None

    def _look(self):
        found, unsure, now = {c: {} for c in CATEGORIES}, [], time.time()
        skip = {Path(p) for p in self.skip()}
        for kind, root in self.roots().items():
            videos, titles = set(), []            # title folders with a video somewhere below; all of them
            for d, dirs, names in os.walk(root):
                if self.state["stop"]:
                    self.note("Cleanup: stopped looking")
                    return
                at = Path(d)
                dirs[:] = [x for x in dirs if not x.startswith(".") and at / x not in skip]
                rel = "" if at == root else at.relative_to(root).as_posix() + "/"
                depth = rel.count("/")
                if depth == 2:
                    titles.append(rel[:-1])
                top = "/".join(rel.split("/")[:2])
                has_nfo = any(n.lower().endswith(".nfo") for n in names)
                for n in names:
                    self.state["done"] += 1
                    if depth >= 2 and top not in videos and library.is_video(Path(n)):
                        videos.add(top)
                    c = classify(kind, rel + n)
                    if not c or (c == "nfo" and not has_nfo):      # the only .nfo there is stays
                        continue
                    try:
                        st = (at / n).lstat()
                    except OSError:
                        continue
                    if stat.S_ISREG(st.st_mode) and not (c == "partial" and now - max(st.st_mtime, st.st_ctime) < DAY):
                        found[c][(kind, rel + n)] = [st.st_size, int(st.st_mtime), 1]
            if kind not in ("movie", "show"):
                continue
            wanted = self.wanted(kind)
            if wanted is None:
                unsure.append(kind)
                continue
            for t in titles:
                name = t.rsplit("/", 1)[-1]
                if t in videos or name.lower() in wanted or (kind == "movie" and not re.search(r"\(\d{4}\)$", name)):
                    continue
                files = husk_files(root / t)
                try:
                    st = (root / t).lstat()
                    size = sum(f.lstat().st_size for f in files or [])
                except OSError:
                    continue
                if files is not None and now - st.st_mtime > DAY:       # a new one may be about to get its video
                    found["husk"][(kind, t)] = [size, int(st.st_mtime), len(files)]
        with self.lock:
            self.found, self.at, self.unsure = found, time.time(), unsure
        self.note(f"Cleanup: found {sum(len(x) for x in found.values())} leftovers")

    # ---------------------------------------------------------- deleting
    def delete(self, category, keys=None):
        """Delete these (kind, path) of a list, or all of it, in the background. Returns how many, None when busy."""
        with self.lock:
            todo = {k: v for k, v in self.found[category].items() if keys is None or k in keys}
        if not self._begin("delete", len(todo)):
            return None
        threading.Thread(target=self._run, args=(self._delete, category, todo), daemon=True, name="cleanup").start()
        return len(todo)

    def _delete(self, category, todo):
        roots, gone, size, kept = self.roots(), 0, 0, 0
        for (kind, rel), was in todo.items():
            if self.state["stop"]:
                break
            try:
                ok = kind in roots and self._delete_one(category, kind, roots[kind], rel, was)
            except OSError as e:
                log.warning("Cleanup: %s: %s", rel, e)
                ok = False
            if ok:
                gone, size = gone + 1, size + was[0]
                with self.lock:
                    self.found[category].pop((kind, rel), None)
            else:
                kept += 1
            self.state["done"] += 1
        what = {"system": "macOS and Windows file(s)", "nfo": "old .nfo copies", "husk": "folder(s) without a video",
                "partial": "unfinished download(s)", "extra": "download extra(s)"}[category]
        self.note(f"Cleanup: deleted {gone} {what}" + (f", {size / 1e6:.0f} MB" if size >= 1e6 else "")
                  + (f"; {kept} left alone, as they changed or couldn't be deleted" if kept else "")
                  + ("; stopped" if self.state["stop"] else ""))

    def _delete_one(self, category, kind, root, rel, was) -> bool:
        p = root / rel
        if not p.parent.resolve().is_relative_to(root.resolve()):
            return False
        st = p.lstat()
        if category == "husk":
            wanted = self.wanted(kind)
            files = husk_files(p) if stat.S_ISDIR(st.st_mode) and wanted is not None and p.name.lower() not in wanted else None
            if files is None or len(files) != was[2] or int(st.st_mtime) != was[1]:
                return False
            for f in files:
                unlink(f)
            for d, _, _ in os.walk(p, topdown=False):
                os.rmdir(d)                       # only ever removes an empty folder
            return True
        if not stat.S_ISREG(st.st_mode) or [st.st_size, int(st.st_mtime)] != was[:2] or classify(kind, rel) != category:
            return False
        if p.name.startswith("._") and p.name.lower() != "._.ds_store":
            with open(p, "rb") as f:
                if f.read(4) != APPLE:            # someone's own file with an odd name
                    return False
        unlink(p)
        return True

    def view(self, limit=300):
        with self.lock:
            return {"at": self.at, "state": dict(self.state), "unsure": list(self.unsure), "lists": {
                c: {"count": len(x), "size": sum(v[0] for v in x.values()),
                    "items": [{"kind": k, "path": p, "size": v[0], "files": v[2]} for (k, p), v in list(x.items())[:limit]]}
                for c, x in self.found.items()}}
