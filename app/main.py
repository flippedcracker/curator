"""Curator: a web-based media manager. Matches movies and TV shows against TMDB,
writes Kodi-style .nfo files and artwork next to them, and finds TV intros.
Music: artist images and album covers (MusicBrainz, Cover Art Archive, fanart.tv)."""

import hashlib
import re
import json
import logging
import os
import queue
import secrets
import shutil
import threading
import time
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from PIL import Image, ImageOps
from pydantic import BaseModel

from . import arr, auth, cleanup, holes, info, library, music, runtime, wordfilter, writer
from .music import MusicError
from .intros import IntroFinder
from .tmdb import TMDB, TMDBError
from .tmdb import image_url as tmdb_image

log = logging.getLogger("uvicorn.error")

MOVIES_DIR = Path(os.environ.get("MOVIES_DIR", "/movies")).resolve()
TV_DIR = Path(os.environ.get("TV_DIR", "/tv")).resolve()
MUSIC_DIR = Path(os.environ.get("MUSIC_DIR", "/music")).resolve()
DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
CACHE_DIR = Path(os.environ.get("CACHE_DIR", "/cache"))
STATIC = Path(__file__).parent / "static"
STATE_FILE = DATA_DIR / "curator.json"
INDEX_FILE = CACHE_DIR / "library.json"
THUMB_CACHE = CACHE_DIR / "thumbs"

DEFAULT_SETTINGS = {
    "tmdb_key": "",
    "language": "en-US",
    "marker_api_key": "",
    "auto_intros": True,   # look for intros after writing a show's files
    "rescan_hours": 0,     # also scan the whole library every N hours (0 = only at startup and by hand)
    "auto_write": False,   # after each scan, write missing files for titles matched with confidence
    "fanart_key": "",      # fanart.tv personal API key: artist photos, backgrounds, logos
    "lidarr_url": "",      # e.g. http://192.168.1.10:8686: Lidarr's MusicBrainz ids for each folder
    "lidarr_key": "",
    "wf_model": "base.en",  # whisper model for the word filter: tiny.en, base.en or small.en
    "wf_auto": "find",     # new movies: "find" the words, find them and "publish" the filter, or "off"
    "wf_threads": 0,       # whisper threads (0 = up to 12)
    "bazarr_url": "",      # e.g. http://192.168.1.65:6767: ask Bazarr to find missing subtitles
    "bazarr_key": "",
    "hook_key": "",        # what Radarr and Sonarr send along with their messages
    "arrs": [],            # Radarr and Sonarr servers: {"id", "type", "name", "url", "key", "link"}
}

lock = threading.RLock()
store = {"settings": dict(DEFAULT_SETTINGS), "matches": {}, "replacing": {}}   # saved to STATE_FILE
index = {"items": {}, "scanned_at": 0, "scanning": False}     # saved to INDEX_FILE
jobs = queue.Queue()
job_state = {"queued": {}, "current": None, "done": 0}        # id -> action
activity = deque(maxlen=300)                                 # recent log lines for the page


def setting(k):
    v = store["settings"].get(k)
    if k == "tmdb_key" and not v:
        return os.environ.get("TMDB_API_KEY", "")
    return v


tmdb = TMDB(lambda: setting("tmdb_key"), lambda: setting("language") or "en-US", CACHE_DIR / "tmdb")
# MusicBrainz asks every client to name itself; MUSICBRAINZ_CONTACT can add a way to reach you.
_contact = os.environ.get("MUSICBRAINZ_CONTACT", "").strip()
sources = music.MusicSources(CACHE_DIR, setting, f"Curator/1.0 ( {_contact or 'self-hosted media manager'} )")
intros = None
wf = None                                                     # the word filter (wordfilter.WordFilter)
durations = runtime.Durations(CACHE_DIR / "durations.json")
LENGTHS_FILE = CACHE_DIR / "lengths.json"
lengths = {}                                                  # item id -> {"checked_at", "issues": [...]}
length_state = {"running": False, "done": 0, "total": 0, "stop": False}
empties = holes.EmptyShares(CACHE_DIR / "empty.json")         # video file -> how much of it is only zeros
arrs = arr.Arrs(CACHE_DIR / "arr.json", lambda: store["settings"].get("arrs") or [])
file_info = info.FileInfo(CACHE_DIR / "fileinfo.json")        # movie file -> its tracks
empty_state = {"running": False, "done": 0, "total": 0, "stop": False}


# ------------------------------------------------------------------ persistence
def save_store():
    with lock:
        data = json.dumps(store, indent=1)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(data)
    tmp.replace(STATE_FILE)


def save_index():
    with lock:
        data = json.dumps({"items": index["items"], "scanned_at": index["scanned_at"]})
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = INDEX_FILE.with_suffix(".tmp")
    tmp.write_text(data)
    tmp.replace(INDEX_FILE)


def note(msg: str, item_id: str | None = None):
    activity.appendleft({"t": time.time(), "msg": msg, "id": item_id})
    log.info("%s", msg)


# ------------------------------------------------------------------ scanning
def run_scan():
    with lock:
        if index["scanning"]:
            return
        index["scanning"] = True
    try:
        t0 = time.time()
        items = {}
        if MOVIES_DIR.is_dir():
            for it in library.scan_movies(MOVIES_DIR):
                items[it["id"]] = it
        if TV_DIR.is_dir():
            for it in library.scan_tv(TV_DIR):
                items[it["id"]] = it
        if MUSIC_DIR.is_dir():
            for it in music.scan_music(MUSIC_DIR):
                items[it["id"]] = it
        with lock:
            before = index["items"] if index["scanned_at"] else None
            index["items"] = items
            index["scanned_at"] = time.time()
        settle_replacements()
        if before is not None:
            new_movies(before, items)
        save_index()
        if wf:
            movies = [it for it in items.values() if it["kind"] == "movie"]
            threading.Thread(target=wf.probe_all, args=(movies,), daemon=True, name="wf-probe").start()
        arrs.refresh_soon()
        sync_all_markers()
        if setting("auto_write"):
            auto_fill()
        threading.Thread(target=check_files, daemon=True, name="file-checks").start()
        n = {k: sum(i["kind"] == k for i in items.values()) for k in ("movie", "show", "artist")}
        note(f"Library scan: {n['movie']} movies, {n['show']} shows, {n['artist']} artists ({time.time() - t0:.0f}s)")
    except Exception:
        log.exception("Library scan failed")
        note("Library scan failed; see the container log")
    finally:
        index["scanning"] = False


def new_movies(before: dict, items: dict):
    """After a full scan: movies that weren't there before get their content filter started."""
    if not wf:
        return
    new = [it for i, it in items.items() if it["kind"] == "movie" and i not in before]
    gone = {}
    for i, it in before.items():
        if it["kind"] == "movie" and i not in items:
            gone.setdefault(Path(it["file"]).parent.as_posix(), []).append(i)
    for it in new:
        old = gone.get(Path(it["file"]).parent.as_posix(), [])
        if len(old) == 1 and it["own_folder"]:
            wf.carry(old[0], it["id"])
    threading.Thread(target=auto_filter, args=(new,), daemon=True, name="wf-new").start()


AUTO_FILTER_MAX = 50      # more new movies than this at once is a library that was moved, not downloads


def auto_filter(movies: list):
    """Find the words to mute in these new movies, unless that's switched off."""
    if not wf or not movies or setting("wf_auto") == "off":
        return
    if len(movies) > AUTO_FILTER_MAX:
        note(f"Word filter: {len(movies)} new movies at once, so none were started. Pick them on the Content filter tab")
        return
    n = 0
    for it in movies:
        try:
            share, _ = empties.get(MOVIES_DIR / it["file"])
            if not holes.percent(share or 0):         # a damaged file gets replaced anyway
                n += wf.auto(it)
        except Exception:
            log.exception("Word filter: couldn't start on %s", it["name"])
    if n:
        log.info("Word filter: %d new movie(s) to look at", n)


# ------------------------------------------------------------------ empty-file check
def check_files():
    """After a scan. One check after the other, so they don't compete for the disks."""
    if check_all_empty("movie"):
        check_all_lengths()
        if not length_state["stop"]:
            check_all_empty("show")           # last: the first time, it takes hours


def empty_percent(it):
    """How much of a movie's file is empty, in percent (0 = sound, None = not checked)."""
    return holes.percent(empties.known(MOVIES_DIR / it["file"])) if it["kind"] == "movie" else None


def damaged_episodes(it) -> dict:
    """{episode path: percent empty} for a show's damaged episodes."""
    top = f"{TV_DIR / it['file']}/"
    bad = [p for p in empties.flagged() if p.startswith(top)]
    if not bad:
        return {}
    now = {str(TV_DIR / e["path"]): e["path"] for e in it["episodes"]}     # not the ones deleted since
    return {now[p]: holes.percent(empties.known(Path(p))) for p in bad if p in now}


def check_all_empty(kind: str) -> bool:
    """Look for movies or episodes whose file is partly or mostly zeros. False when stopped or already running."""
    what = {"movie": "movies", "show": "episodes"}[kind]
    with lock:
        if empty_state["running"]:
            return False
        shows = [it for it in index["items"].values() if it["kind"] == kind]
        files = ([(it, MOVIES_DIR / it["file"], it["name"]) for it in shows] if kind == "movie" else
                 [(it, TV_DIR / e["path"], f"{it['name']} {Path(e['path']).name}") for it in shows for e in it["episodes"]])
        empty_state.update(running=True, done=0, total=len(files), stop=False)
    try:
        flagged = 0
        for n, (it, f, name) in enumerate(files):
            if empty_state["stop"]:
                note(f"Empty-file check stopped after {n} of {len(files)} {what}")
                return False
            before = holes.percent(empties.known(f))
            empties.check(f)
            now = holes.percent(empties.known(f)) if f.exists() else 0
            flagged += bool(now)
            if now and now != before:
                note(f"{name}: about {now}% of the file is empty; it needs downloading again", it["id"])
            empty_state["done"] = n + 1
        if flagged:
            note(f"Empty-file check: {flagged} {'movie(s) have a file' if kind == 'movie' else 'episode(s) have a file'} with parts missing")
    except Exception:
        log.exception("Empty-file check failed")
    finally:
        empties.save()
        empty_state["running"] = False
    return True


# ------------------------------------------------------------------ length check
def check_length(it) -> bool:
    """Compare the item's files with TMDB's runtimes. False when it can't be checked (not matched)."""
    if it["kind"] not in ("movie", "show") or not setting("tmdb_key"):
        return False
    tid = match_of(it["id"]).get("tmdb_id")
    if not tid:
        return False
    try:
        if it["kind"] == "movie":
            issues = runtime.check_movie(durations, MOVIES_DIR / it["file"], it["file"], tmdb.details("movie", tid))
        else:
            seasons = {}
            for n in it["seasons"]:
                try:
                    seasons[n] = tmdb.season(tid, n)
                except TMDBError:
                    pass
            issues = runtime.check_show(durations, TV_DIR, it["episodes"], seasons, writer.tmdb_episodes_for)
    except TMDBError:
        return False
    with lock:
        lengths[it["id"]] = {"checked_at": time.time(), "issues": issues}
    return True


def check_all_lengths():
    with lock:
        if length_state["running"]:
            return
        length_state.update(running=True, done=0, stop=False)
        items = [it for it in index["items"].values() if it["kind"] in ("movie", "show") and match_of(it["id"]).get("tmdb_id")]
        length_state["total"] = len(items)
    try:
        flagged = 0
        for n, it in enumerate(items):
            if length_state["stop"]:
                note(f"Length check stopped after {n} of {len(items)} titles")
                break
            check_length(it)
            flagged += bool(lengths.get(it["id"], {}).get("issues"))
            length_state["done"] = n + 1
            if n % 100 == 99:
                save_lengths()
        save_lengths()
        if flagged:
            note(f"Length check: {flagged} title(s) have files much shorter or longer than TMDB's runtime")
    except Exception:
        log.exception("Length check failed")
    finally:
        length_state["running"] = False


def save_lengths():
    durations.save()
    with lock:
        text = json.dumps(lengths)
    try:
        tmp = LENGTHS_FILE.with_suffix(".tmp")
        tmp.write_text(text)
        tmp.replace(LENGTHS_FILE)
    except OSError as e:
        log.warning("Could not save length results: %s", e)


def rescan_item(item_id: str):
    with lock:
        it = index["items"].get(item_id)
    if not it:
        return
    if it["kind"] == "show":
        new = library.make_show(TV_DIR / it["file"], TV_DIR)
    elif it["kind"] == "artist":
        d = MUSIC_DIR / it["file"]
        new = music.make_artist(d, MUSIC_DIR) if d.is_dir() else None
    else:
        f = MOVIES_DIR / it["file"]
        new = next((x for x in library.scan_movies_in(f.parent, MOVIES_DIR) if x["id"] == item_id), None)
    if new:
        with lock:
            index["items"][item_id] = new
        save_index()


def library_root(kind: str) -> Path:
    root = {"movie": MOVIES_DIR, "show": TV_DIR, "artist": MUSIC_DIR}[kind]
    if not root.is_dir() or not any(root.iterdir()):   # unmounted: nothing was removed
        raise HTTPException(503, "The library folder isn't there right now")
    return root


def sync_folder(kind: str, rel: str):
    """Bring the index in line with one folder: a movie's, a show's or an artist's.
    Returns (ids in it now, ids that went, {old id: new id} for a file replaced under a new name)."""
    root = library_root(kind)
    d = root / rel
    found, moved = {}, {}
    if d.is_dir():
        if kind == "movie":
            found = {x["id"]: x for x in library.scan_movies_in(d, root)}
        else:
            x = library.make_show(d, root) if kind == "show" else music.make_artist(d, root)
            found = {x["id"]: x} if x else {}
    with lock:
        here = [i for i, x in index["items"].items() if x["kind"] == kind
                and (Path(x["file"]).parent.as_posix() if kind == "movie" else x["file"]) == rel]
        gone, new = [i for i in here if i not in found], [i for i in found if i not in here]
        if kind == "movie" and len(gone) == len(new) == 1 and found[new[0]]["own_folder"]:
            moved = {gone[0]: new[0]}
            if new[0] not in store["matches"] and gone[0] in store["matches"]:
                store["matches"][new[0]] = store["matches"].pop(gone[0])   # the same movie in a new file
        names = {i: index["items"].pop(i)["name"] for i in gone}
        index["items"].update(found)
    settle_replacements()
    save_index()
    if moved:
        save_store()
        if wf:
            for a, b in moved.items():
                wf.carry(a, b)
    for i, name in names.items():
        if i in store["replacing"]:
            continue                          # said when it was deleted
        if i in moved:
            note(f"{name}: the file was replaced by {Path(found[moved[i]]['file']).name}", moved[i])
        else:
            note(f"{name}: no longer in the library")
    return list(found), gone, moved


# ------------------------------------------------------------------ replacing a damaged movie
def settle_replacements():
    """Movies waiting for a new file that now have one: hand the match on and stop waiting."""
    done = []
    with lock:
        for old, w in list(store["replacing"].items()):
            if w.get("kind") == "show":
                if new_episode(w):
                    del store["replacing"][old]
                    done.append((f"show:{w['folder']}", w["name"], f"show:{w['folder']}"))
                continue
            for i, x in index["items"].items():
                if x["kind"] != "movie" or Path(x["file"]).parent.as_posix() != w["folder"]:
                    continue
                try:
                    st = (MOVIES_DIR / x["file"]).stat()
                except OSError:
                    continue                  # listed by a scan that began before the file was deleted
                if i == old and [st.st_size, int(st.st_mtime)] == w["stamp"]:
                    continue
                if i != old and i not in store["matches"] and old in store["matches"]:
                    store["matches"][i] = store["matches"].pop(old)
                del store["replacing"][old]
                done.append((i, x["name"], old))
                break
    for i, name, old in done:
        note(f"{name}: the new file is here", i)
        if wf and i != old:
            wf.carry(old, i)
    if done:
        save_store()


def episode_numbers(e) -> set:
    return {(e["season"], n) for n in range(e["episode"], (e.get("episode_end") or e["episode"]) + 1)}


def new_episode(w) -> bool:
    """Is there a new file for this replaced episode? Not one that was already there beside the damaged one."""
    show = index["items"].get(f"show:{w['folder']}")
    for e in show["episodes"] if show else []:
        if e["path"] in w["others"] or not episode_numbers(e) & {tuple(x) for x in w["episodes"]}:
            continue
        try:
            st = (TV_DIR / e["path"]).stat()
        except OSError:
            continue                          # listed by a scan that began before it was deleted
        if e["path"] != w["path"] or [st.st_size, int(st.st_mtime)] != w["stamp"]:
            return True
    return False


def replaceable_episodes(item_id: str, server_id: str, paths: list):
    """(show, server, is it monitored, files, skipped), all looked up anew. Each of files is damaged right now and is
    exactly the file Sonarr has: {"episode", "percent", "id", "ids", "stat"}. skipped: [[file name, why not]]."""
    it = get_item(item_id)
    if it["kind"] != "show":
        raise HTTPException(400, "Only shows have episodes")
    found = next(((s, e) for s, e, same in arrs.entries("show", *arr_key(it)) if same and s["id"] == server_id), None)
    if not found:
        raise HTTPException(400, "That Sonarr doesn't have this show's folder")
    try:
        monitored, records = arr.episode_files(*found)
    except arr.ArrError as e:
        raise HTTPException(502, str(e))
    server, episodes = found[0], {e["path"]: e for e in it["episodes"]}
    files, skipped = [], []
    for path in dict.fromkeys(paths):
        name, why = Path(path).name, None
        if path not in episodes:
            skipped.append([name, "it isn't in this show's folder any more"])
            continue
        f = TV_DIR / path
        pct = holes.percent(empties.get(f, fresh=True)[0])
        try:
            st = f.stat()
        except OSError:
            pct = None
        hit = []
        if pct is None:
            why = "it can't be read right now"
        elif not pct:
            why = "it has no empty parts any more"
        else:
            hit = [(r, ids) for r, ids in records.get(name.lower(), []) if r.get("size") == st.st_size
                   and arr.tail(r.get("relativePath"), 9) == path[len(it["file"]) + 1:].lower()]
            if len(hit) != 1 or not hit[0][1]:
                why = f"{server['name']} doesn't know this file. Use Refresh & Scan there first"
        if why:
            skipped.append([name, why])
        else:
            files.append({"episode": episodes[path], "percent": pct, "id": hit[0][0]["id"], "ids": hit[0][1], "stat": st})
    empties.save()
    if not files:
        raise HTTPException(409, f"Nothing was deleted. {skipped[0][0]}: {skipped[0][1]}" if skipped else "No episodes were given")
    return it, found, monitored, files, skipped


def replace_show_files(item_id: str, server_id: str, paths: list) -> dict:
    with replace_lock:
        it, (server, entry), _, files, skipped = replaceable_episodes(item_id, server_id, paths)
        done, problem = arr.replace_episodes(server, [(f["id"], f["ids"]) for f in files])
        if not done:
            raise HTTPException(502, f"Nothing was deleted: {problem}")
        with lock:
            for f in files[:done]:
                e = f["episode"]
                mine = episode_numbers(e)
                code = f"S{e['season']:02d}E{e['episode']:02d}" + (f"-E{e['episode_end']:02d}" if e.get("episode_end") else "")
                store["replacing"][f"{it['id']}#{e['path']}"] = {
                    "kind": "show", "name": f"{it['name']} {code}", "folder": it["file"], "path": e["path"], "episodes": sorted(mine),
                    "others": [x["path"] for x in it["episodes"] if x["path"] != e["path"] and episode_numbers(x) & mine],
                    "server": server["name"], "url": arr.page_url(server, entry), "t": time.time(), "stamp": [f["stat"].st_size, int(f["stat"].st_mtime)],
                    "warning": f"The search didn't start{problem[len(START):]}" if problem and problem.startswith(START) else None}
        save_store()
        note(f"{it['name']}: {done} damaged episode file(s) deleted by {server['name']}, "
             + (f"but {problem}" if problem else "which is now looking for new ones"), it["id"])
    try:
        sync_folder("show", it["file"])
    except HTTPException:
        pass
    return {"deleted": done, "warning": problem, "skipped": skipped, "server": server["name"]}


START = "the search didn't start"             # how arr.replace_episodes says that the files are gone all the same


def replaceable(item_id: str, server_id: str):
    """(item, server, Radarr's entry, Radarr's file record, percent empty), checked anew: the file is
    damaged right now, and it is the very file this Radarr has for the movie."""
    it = get_item(item_id)
    if it["kind"] != "movie":
        raise HTTPException(400, "Only movies can be replaced")
    if item_id in store["replacing"]:
        raise HTTPException(409, "This movie is already being replaced")
    found = next(((s, e) for s, e, same in arrs.entries("movie", *arr_key(it)) if same and s["id"] == server_id), None)
    if not found:
        raise HTTPException(400, "That Radarr doesn't have this movie's folder")
    if not it["own_folder"]:
        raise HTTPException(400, "This folder holds several video files, so Curator can't tell which one Radarr would delete")
    f = MOVIES_DIR / it["file"]
    share, _ = empties.get(f, fresh=True)
    empties.save()
    if share is None:
        raise HTTPException(503, "The file can't be read right now, so nothing was deleted")
    if not holes.percent(share):
        raise HTTPException(409, "This file has no empty parts any more, so nothing was deleted")
    try:
        record = arr.movie_file(*found, f.name, f.stat().st_size)
    except (arr.ArrError, OSError) as e:
        raise HTTPException(400, str(e))
    return it, *found, record, holes.percent(share)


def replace_movie(item_id: str, server_id: str) -> dict:
    with replace_lock:                        # one at a time: a double click must not search twice
        it, server, entry, record, pct = replaceable(item_id, server_id)
        st = (MOVIES_DIR / it["file"]).stat()
        warning = None
        try:
            arr.replace_file(server, entry, record["id"])
        except arr.ArrError as e:
            if not getattr(e, "deleted", False):
                raise HTTPException(502, f"Nothing was deleted: {e}")
            warning = f"The damaged file was deleted, but the search didn't start: {e}"
        with lock:
            store["replacing"][item_id] = {"name": it["name"], "folder": Path(it["file"]).parent.as_posix(), "server": server["name"],
                                           "url": arr.page_url(server, entry), "t": time.time(), "warning": warning,
                                           "stamp": [st.st_size, int(st.st_mtime)]}
        save_store()
        note(f"{it['name']}: damaged file ({pct}% empty) deleted by {server['name']}, " + (warning or "which is now looking for a new one"))
    try:
        sync_folder("movie", Path(it["file"]).parent.as_posix())
    except HTTPException:
        pass
    return {"ok": True, "warning": warning, "server": server["name"]}


def rescan_title(item_id: str) -> str | None:
    """Look at one title again, as if new: its folder, its file, TMDB, and Radarr or Sonarr.
    Returns its id, which is another one when its file was replaced under a new name, or None when it's gone."""
    it = get_item(item_id)
    ids, _, moved = sync_folder(it["kind"], Path(it["file"]).parent.as_posix() if it["kind"] == "movie" else it["file"])
    item_id = moved.get(item_id, item_id)
    if item_id not in ids:
        return None
    check_title(item_id)
    return item_id


def check_title(item_id: str):
    """Everything about a title apart from its folder, asked for or measured anew."""
    it = get_item(item_id)
    if it["kind"] == "artist":
        return
    tid = known_ids(it).get("tmdb")
    try:
        if tid and tid.isdigit():
            tmdb.details("movie" if it["kind"] == "movie" else "tv", tid, fresh=True)
            for n in it.get("seasons", []):
                try:
                    tmdb.season(tid, n, fresh=True)
                except TMDBError:
                    pass                      # TMDB doesn't have every season Sonarr does
    except TMDBError:
        pass                                  # the page says so itself when it asks
    if it["kind"] == "movie":
        f = MOVIES_DIR / it["file"]
        for cache in (empties, durations, file_info):
            cache.get(f, fresh=True)
        empties.save()
        file_info.save()
        if wf:
            wf.sources(it, fresh=True)
    if it["kind"] == "show":
        for e in it["episodes"]:
            empties.get(TV_DIR / e["path"])   # at once for files that didn't change
        empties.save()
    check_length(it)
    save_lengths()
    if arrs.connected(it["kind"]) and not arrs.entries(it["kind"], *arr_key(it)):
        arrs.refresh()                        # maybe added there since the last scan


# ------------------------------------------------------------------ messages from Radarr and Sonarr
HOOK_WAIT = 20                                # seconds of quiet before a folder is scanned: a season pack sends many
hook_due = {}                                 # (kind, folder) -> when to scan it
hook_imports = set()                          # those of them that got a new file
hook_wake = threading.Event()
replace_lock = threading.Lock()


def library_folder(kind: str, path) -> str | None:
    """The folder here that Radarr or Sonarr calls "path" (they see the media under other paths):
    the longest end of it that exists here, or is known from before it was deleted."""
    parts = [p for p in str(path or "").replace("\\", "/").split("/") if p]
    if not parts or any(p in (".", "..") or "\0" in p for p in parts):
        return None
    root = library_root(kind)
    with lock:
        known = {(Path(x["file"]).parent.as_posix() if kind == "movie" else x["file"]) for x in index["items"].values() if x["kind"] == kind}
    ends = ["/".join(parts[n:]) for n in range(len(parts))]
    for end in ends:
        # One level down is a category folder ("movies-kids"), never a title.
        if (end in known or (root / end).is_dir()) and ("/" in end or end in known):
            return end
    return None


def hook_event(body: dict) -> str:
    """One message from Radarr or Sonarr's webhook. Returns what was made of it."""
    event = str(body.get("eventType") or "")
    if event == "Test":
        note(f"{body.get('instanceName') or 'Radarr or Sonarr'}: the connection to Curator works")
        return "test"
    for key, kind in (("movie", "movie"), ("series", "show")):
        x = body.get(key)
        if not isinstance(x, dict):
            continue
        rel = library_folder(kind, x.get("folderPath") or x.get("path"))
        if not rel:
            return "no such folder here"      # nothing downloaded yet, or not in Curator's folders
        with lock:
            hook_due[(kind, rel)] = time.time() + HOOK_WAIT
            if event == "Download":
                hook_imports.add((kind, rel))
        hook_wake.set()
        log.info("%s: %s, will scan %s", body.get("instanceName") or key, event, rel)
        return "queued"
    return "ignored"


def scan_due() -> float | None:
    """Scan the folders whose time has come. Returns how long until the next one, None when there is none."""
    with lock:
        due = [] if index["scanning"] else [k for k, t in hook_due.items() if t <= time.time()]   # a full scan would undo it
        imported = {k for k in due if k in hook_imports}
        hook_imports.difference_update(imported)
        for k in due:
            del hook_due[k]
    for kind, rel in due:
        try:
            ids, _, moved = sync_folder(kind, rel)
            for i in ids:
                check_title(i)
                it = get_item(i)
                pct = empty_percent(it)
                bad = len(damaged_episodes(it)) if kind == "show" else 0
                note(f"{it['name']}: scanned after a change in {'Radarr' if kind == 'movie' else 'Sonarr'}"
                     + (f". About {pct}% of the file is empty; it needs downloading again" if pct else "")
                     + (f". {bad} episode(s) have parts missing" if bad else ""), i)
                if setting("auto_write"):
                    auto_fill([it])
                if kind == "movie" and (kind, rel) in imported:
                    auto_filter([it])
        except Exception as e:
            log.exception("Scanning %s failed", rel)
            note(f"{rel}: scan failed ({getattr(e, 'detail', None) or e})")
    with lock:
        return max(1.0, min(hook_due.values()) - time.time()) if hook_due else None


def hook_worker():
    while True:
        hook_wake.wait(scan_due())
        hook_wake.clear()


# ------------------------------------------------------------------ item views
def match_of(item_id):
    return store["matches"].get(item_id) or {}


def missing(it) -> list:
    if it["kind"] == "artist":
        return music.missing(it)
    h = it["has"]
    out = [k for k in ("nfo", "poster", "fanart", "logo") if not h.get(k)]
    if it["kind"] == "show":
        if h.get("season_posters", 0) < len(it["seasons"]):
            out.append("season posters")
        if h.get("episode_nfos", 0) < len(it["episodes"]):
            out.append("episode nfos")
    if it.get("broken"):
        out.append("broken files")
    return out


def view(it, full=False):
    m = match_of(it["id"])
    v = {k: it[k] for k in ("id", "kind", "category", "name", "file", "guess_title", "guess_year", "ids", "has")}
    v["broken_count"] = len(it.get("broken", []))
    v["length_issues"] = len((lengths.get(it["id"]) or {}).get("issues") or [])
    v["empty"] = empty_percent(it)
    v["missing"] = missing(it)
    v["arr"] = bool(arrs.entries(it["kind"], *arr_key(it))) if arrs.connected(it["kind"]) else None
    v["match"] = {k: m.get(k) for k in ("tmdb_id", "mbid", "title", "year", "state", "error", "written_at")} if m else None
    if v["match"]:
        v["match"]["ref"] = m.get("tmdb_id") or m.get("mbid")   # whatever this item is matched by
    v["queued"] = job_state["queued"].get(it["id"])
    if job_state["current"] and job_state["current"][1] == it["id"]:
        v["queued"] = "working"
    if it["kind"] == "show":
        v["seasons"] = it["seasons"]
        bad = damaged_episodes(it)
        v["empty_episodes"] = len(bad)
        v["episode_count"] = len(it["episodes"])
        if full:
            res = intros.results if intros else {}
            v["damaged"] = bad
            v["episodes_unchecked"] = sum(empties.known(TV_DIR / e["path"]) is None for e in it["episodes"])
            v["episodes"] = [{**e, "intro": res.get(e["path"]), "intro_pending": bool(intros and intros.is_pending(e["path"]))}
                             for e in it["episodes"]]
            v["intro_count"] = sum(1 for e in it["episodes"] if (res.get(e["path"]) or {}).get("start") is not None)
            v["credits_count"] = sum(1 for e in it["episodes"]
                                     if ((res.get(e["path"]) or {}).get("credits") or {}).get("start") is not None)
    if it["kind"] == "artist":
        v["album_count"] = len(it["albums"])
        v["various"] = bool(it.get("various"))
        # List thumbnail: the artist photo, or else the first album cover
        v["thumb"] = "poster" if it["has"]["poster"] else next(
            (f"album{n}" for n, a in enumerate(it["albums"]) if a["has_cover"]), None)
        if full:
            v["albums"] = it["albums"]
            v["loose_tracks"] = it["loose_tracks"]
    if full and it["kind"] in ("movie", "show"):
        lc = lengths.get(it["id"])
        v["lengths"] = {"checked": bool(lc), "issues": (lc or {}).get("issues") or []}
    if full:
        kinds = (["poster", "fanart", "logo"] + [f"season{n}" for n in it.get("seasons", [])]
                 + [f"album{n}" for n in range(len(it.get("albums", [])))])
        v["art_files"] = {k: f.name for k in kinds if (f := art_file(it, k))}
        v["broken"] = it.get("broken", [])
        v["candidates"] = m.get("candidates") or []
        v["log"] = m.get("log") or []
    return v


def known_ids(it) -> dict:
    """The title's ids: the match's TMDB id, and what the folder name or .nfo says. Ids that belong
    to another title than the one picked are left out."""
    ids = {k: str(v) for k, v in (it.get("ids") or {}).items() if v}
    tid = match_of(it["id"]).get("tmdb_id")
    if tid and ids.get("tmdb") != str(tid):
        ids = {"tmdb": str(tid)} if ids.get("tmdb") else {**ids, "tmdb": str(tid)}
    return ids


def arr_key(it):
    """(folder, ids, shares its folder with other videos) for finding a title in Radarr or Sonarr."""
    if it["kind"] == "movie":
        return str(Path(it["file"]).parent), known_ids(it), not it["own_folder"]
    return it["file"], known_ids(it), False


def art_file(it, kind):
    if it["kind"] == "artist":
        return music.art_path(MUSIC_DIR, it, kind)
    if it["kind"] == "show":
        return library.show_art_path(TV_DIR, it, kind)
    return library.movie_art_path(MOVIES_DIR, it, kind) if not kind.startswith("season") else None


def get_item(item_id):
    with lock:
        it = index["items"].get(item_id)
    if not it:
        raise HTTPException(404, "Not in the library (try scanning it again)")
    return it


# ------------------------------------------------------------------ jobs
def enqueue(action: str, item_id: str, **opts):
    with lock:
        if item_id in job_state["queued"]:
            return False
        job_state["queued"][item_id] = action
    jobs.put((action, item_id, opts))
    return True


def worker():
    while True:
        action, item_id, opts = jobs.get()
        with lock:
            job_state["queued"].pop(item_id, None)
            job_state["current"] = (action, item_id)
        try:
            if action == "match":
                ensure_match(item_id, force=opts.get("force", False))
            elif action == "write":
                do_write(item_id, opts.get("replace", False))
                if opts.get("auto"):  # remember what was still missing, so the next scan doesn't retry it
                    set_match(item_id, auto_missing=sorted(missing(get_item(item_id))))
        except (TMDBError, MusicError) as e:
            set_match(item_id, error=str(e))
            note(f"{item_id.split(':', 1)[1]}: {e}", item_id)
        except Exception as e:
            log.exception("Job %s %s failed", action, item_id)
            set_match(item_id, error=f"Failed: {e}")
            note(f"{item_id.split(':', 1)[1]}: failed ({e})", item_id)
        finally:
            with lock:
                job_state["current"] = None
                job_state["done"] += 1
            save_store()


def set_match(item_id, **fields):
    with lock:
        m = store["matches"].setdefault(item_id, {})
        m.update(fields)
        return m


def ensure_match(item_id, force=False):
    """Make sure the item has a TMDB id. Returns it, or None if a person has to pick."""
    it = get_item(item_id)
    m = match_of(item_id)
    if it["kind"] == "artist":
        return ensure_artist(it, m, force)
    if m.get("tmdb_id") and not force:
        return m["tmdb_id"]
    kind = "movie" if it["kind"] == "movie" else "tv"
    tid, cands, sure = tmdb.match(kind, it["guess_title"], it["guess_year"], it["ids"])
    if tid:
        d = tmdb.details(kind, tid)
        title = d.get("title") or d.get("name")
        date = d.get("release_date") or d.get("first_air_date") or ""
        set_match(item_id, tmdb_id=tid, title=title, year=int(date[:4]) if date[:4].isdigit() else None,
                  state="matched", candidates=cands, error=None)
        return tid
    set_match(item_id, tmdb_id=None, state="review", candidates=cands,
              error=None if cands else "Nothing found on TMDB: search for it by hand.")
    note(f"{it['name']}: needs a person to pick the right match", item_id)
    return None


def ensure_artist(it, m, force=False):
    """The artist's MusicBrainz id: Lidarr's for this folder, or a confident MusicBrainz search."""
    if m.get("mbid") and not force:
        return m["mbid"]
    if it.get("various"):
        set_match(it["id"], mbid=music.VARIOUS_ARTISTS, title="Various Artists", year=None, state="matched",
                  source="folder name", candidates=[], error=None)
        return music.VARIOUS_ARTISTS
    la = sources.lidarr_artist(it["name"])
    if la and la.get("foreignArtistId"):
        set_match(it["id"], mbid=la["foreignArtistId"], title=la.get("artistName"), year=None, state="matched",
                  source="Lidarr", candidates=[], error=None)
        return la["foreignArtistId"]
    mbid, name, cands, sure = sources.match_artist(it["name"])
    if sure:
        set_match(it["id"], mbid=mbid, title=name, year=None, state="matched", source="MusicBrainz",
                  candidates=cands, error=None)
        return mbid
    set_match(it["id"], mbid=None, state="review", candidates=cands,
              error=None if cands else "Nothing found on MusicBrainz: search for it by hand.")
    note(f"{it['name']}: needs a person to pick the right artist", it["id"])
    return None


def write_artist(it, replace):
    mbid = ensure_artist(it, match_of(it["id"]))
    if not mbid:
        return None
    out = []
    m = match_of(it["id"])
    la = sources.lidarr_artist(it["name"]) if m.get("source") == "Lidarr" else None
    need = [a for a in it["albums"] if replace or not a["has_cover"]]
    rg = music.album_rgids(sources, {**it, "albums": need}, mbid,
                           {k: v for k, v in (m.get("albums") or {}).items() if v}, la, out)
    set_match(it["id"], albums={**(m.get("albums") or {}), **rg})
    music.write_artist(sources, MUSIC_DIR, it, mbid, rg, replace, writer.put_image, out)
    return out


def do_write(item_id, replace):
    it = get_item(item_id)
    if it["kind"] == "artist":
        out = write_artist(it, replace)
        if out is None:
            return
        finish_write(it, out)
        return
    tid = ensure_match(item_id)
    if not tid:
        return
    lang = (setting("language") or "en-US").split("-")[0]
    if it["kind"] == "movie":
        d = tmdb.details("movie", tid)
        out = writer.write_movie(MOVIES_DIR / it["file"], it["own_folder"], d, lang, replace)
    else:
        d = tmdb.details("tv", tid)
        seasons = {}
        for n in it["seasons"]:
            try:
                seasons[n] = tmdb.season(tid, n)
            except TMDBError as e:
                note(f"{it['name']} season {n}: {e}", item_id)
        out = writer.write_show(TV_DIR / it["file"], TV_DIR, d, seasons, it["episodes"], lang, replace)
    finish_write(it, out)
    if it["kind"] == "show" and sync_markers(get_item(item_id)):  # NFOs Curator just rewrote lost their markers
        save_index()
    if it["kind"] == "show" and setting("auto_intros"):
        queue_intros(get_item(item_id))
    if check_length(get_item(item_id)):
        save_lengths()


def finish_write(it, out):
    item_id = it["id"]
    m = match_of(item_id)
    set_match(item_id, written_at=time.time(), error=None,
              log=([{"t": time.time(), "lines": out or ["Nothing to write: every file already exists"]}] + (m.get("log") or []))[:10])
    written = len([x for x in out if x.split(": ")[-1].startswith(("Wrote", "Replaced"))])
    note(f"{it['name']}: {written} files written", item_id)
    rescan_item(item_id)


def _marker(r):
    return {"start": r["start"], "end": r["end"], "source": r.get("source")} if r and r.get("start") is not None else None


def _agree(want, have) -> bool:
    return _same(want, have) if want else not have


def _same(a, b) -> bool:
    return bool(a) and bool(b) and abs(a["start"] - b["start"]) < 0.11 and abs(a["end"] - b["end"]) < 0.11


def sync_markers(it) -> int:
    """Make the show's episode .nfo files carry Curator's intro and credits markers.
    Curator's own results (markers.json) win; a marker found only in an .nfo (say the
    data folder was lost) is adopted instead. Returns the number of .nfo files changed."""
    if not intros or it["kind"] != "show":
        return 0
    changed = 0
    for e in it["episodes"]:
        rec = intros.results.get(e["path"])
        have_i, have_c = e.get("nfo_intro"), e.get("nfo_credits")
        if rec is None:
            if have_i or have_c:  # known only from the .nfo
                none = {"source": "none"}
                intros.results[e["path"]] = {**(have_i or none), "mtime": intros._mtime(e["path"]),
                                             **({"credits": have_c} if have_c else {})}
            continue
        want_i = _marker(rec)
        want_c = _marker(rec.get("credits"))
        if have_c and "credits" not in rec:   # credits not looked for yet: keep what the .nfo has
            want_c = have_c
        if not e.get("has_nfo") or (_agree(want_i, have_i) and _agree(want_c, have_c)):
            continue
        if writer.set_nfo_markers(TV_DIR / Path(e["path"]).with_suffix(".nfo"), want_i, want_c):
            e["nfo_intro"], e["nfo_credits"] = want_i, want_c
            changed += 1
    if changed:
        note(f"{it['name']}: markers saved in {changed} .nfo file(s)", it["id"])
    return changed


def auto_fill(items=None):
    """After a scan (of everything, or of these items): write the missing files of every title that can be matched with confidence.
    Skipped: titles waiting for a person to pick a match, and titles whose gaps are exactly the
    ones left after the last automatic try (e.g. TMDB has no clear logo for it)."""
    if items is None:
        with lock:
            items = list(index["items"].values())
    queued = 0
    for it in items:
        gaps = missing(it)
        m = match_of(it["id"])
        if not gaps or m.get("state") == "review" or m.get("auto_missing") == sorted(gaps):
            continue
        queued += enqueue("write", it["id"], replace=False, auto=True)
    # New episodes of shows that already have intros get theirs found too.
    shows = [it for it in items if it["kind"] == "show" and intros
             and any(e["path"] in intros.results for e in it["episodes"])]
    for it in shows:
        queue_intros(it)
    if queued:
        note(f"Automatic fill: {queued} title(s) queued")


def sync_all_markers():
    with lock:
        shows = [it for it in index["items"].values() if it["kind"] == "show"]
    n = sum(sync_markers(it) for it in shows)
    if n:
        save_index()
        intros._save()


def after_intro_season(paths):
    """IntroFinder finished a season: write its markers into the episodes' .nfo files."""
    with lock:
        show = next((it for it in index["items"].values() if it["kind"] == "show"
                     and paths and paths[0].startswith(it["file"] + "/")), None)
    if show:
        if sync_markers(show):
            save_index()


def queue_intros(it, force=False):
    if not intros:
        return 0
    by_season = {}
    for e in it["episodes"]:
        if e["season"] > 0:
            by_season.setdefault(e["season"], []).append(e["path"])
    if force:
        for paths in by_season.values():
            for p in paths:
                intros.results.pop(p, None)
    for paths in by_season.values():
        if len(paths) >= 2:
            intros.queue_season(paths)
    return len(by_season)


def rescan_timer():
    """Other tools (Sonarr, Radarr, tinyMediaManager) change the folders too: rescan now and then."""
    while True:
        time.sleep(60)
        hours = float(setting("rescan_hours") or 0)
        if hours > 0 and not index["scanning"] and time.time() - index["scanned_at"] > hours * 3600:
            run_scan()


# ------------------------------------------------------------------ app
@asynccontextmanager
async def lifespan(_app):
    global intros, wf
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    try:
        saved = json.loads(STATE_FILE.read_text())
        store["settings"].update(saved.get("settings", {}))
        store["matches"] = saved.get("matches", {})
        store["replacing"] = saved.get("replacing", {})
    except (OSError, ValueError):
        pass
    if not store["settings"].get("marker_api_key"):
        store["settings"]["marker_api_key"] = secrets.token_urlsafe(24)
        save_store()
    if not store["settings"].get("hook_key"):
        store["settings"]["hook_key"] = secrets.token_urlsafe(24)
        save_store()
    auth.init()
    wf = wordfilter.WordFilter(MOVIES_DIR, DATA_DIR, CACHE_DIR, setting, note,
                               lambda: [it for it in index["items"].values() if it["kind"] == "movie"], movie_meta)
    intros = IntroFinder(DATA_DIR / "markers.json", lambda p: TV_DIR / p, on_done=after_intro_season)
    try:
        lengths.update(json.loads(LENGTHS_FILE.read_text()))
    except (OSError, ValueError):
        pass
    try:
        saved = json.loads(INDEX_FILE.read_text())
        index["items"], index["scanned_at"] = saved["items"], saved["scanned_at"]
    except (OSError, ValueError, KeyError):
        pass
    threading.Thread(target=worker, daemon=True, name="jobs").start()
    threading.Thread(target=run_scan, daemon=True, name="scan").start()
    threading.Thread(target=rescan_timer, daemon=True, name="rescan-timer").start()
    threading.Thread(target=hook_worker, daemon=True, name="arr-hooks").start()
    yield


app = FastAPI(title="Curator", lifespan=lifespan)
app.include_router(auth.router)
OPEN_PATHS = {"/login", "/api/me", "/api/logout", "/manifest.webmanifest", "/favicon.svg", "/tmdb.svg",
              *(f"/{n}" for n in ("apple-touch-icon.png", "icon-192.png", "icon-512.png", "icon-maskable-512.png"))}


def marker_key_ok(request: Request) -> bool:
    key = request.headers.get("x-api-key") or request.query_params.get("api_key") or ""
    want = store["settings"].get("marker_api_key") or ""
    return bool(want) and secrets.compare_digest(key, want)


@app.middleware("http")
async def require_sign_in(request: Request, call_next):
    path = request.url.path
    # /filters/ is open: Rivulet fetches .mcf files there and can't sign in.
    # /api/arr-hook checks its own key: Radarr and Sonarr can't sign in.
    if (not auth.enabled() or path in OPEN_PATHS or path == "/api/arr-hook" or path.startswith("/filters/") or auth.current_user(request)
            or (path.startswith("/api/markers") and marker_key_ok(request))):
        return await call_next(request)
    if path.startswith("/api/"):
        return JSONResponse({"detail": "Not signed in"}, status_code=401)
    return RedirectResponse(auth.login_url(path), 303)


@app.get("/")
def page():
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/{name}.js", include_in_schema=False)
def script(name: str):
    if name not in ("title", "wordfilter", "cleanup"):
        raise HTTPException(404)
    return FileResponse(STATIC / f"{name}.js", media_type="text/javascript", headers={"Cache-Control": "no-cache"})


@app.get("/favicon.svg")
def favicon():
    return FileResponse(STATIC / "favicon.svg", media_type="image/svg+xml")


# App icons for home screens (iOS and Android want PNGs; the browser tab uses favicon.svg).
@app.get("/{name}.png", include_in_schema=False)
def app_icon(name: str):
    if name not in ("apple-touch-icon", "icon-192", "icon-512", "icon-maskable-512"):
        raise HTTPException(404)
    return FileResponse(STATIC / f"{name}.png", media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})


@app.get("/tmdb.svg")
def tmdb_logo():
    """TMDB's approved logo, shown with the attribution notice TMDB's API terms require."""
    return FileResponse(STATIC / "tmdb.svg", media_type="image/svg+xml",
                        headers={"Cache-Control": "public, max-age=604800"})


@app.get("/api/library")
def get_library():
    with lock:
        items = [view(it) for it in index["items"].values()]
        movies = [it for it in index["items"].values() if it["kind"] == "movie"]
    if wf:   # where each movie's content filter stands
        rows = {r["id"]: r for r in wf.rows(movies)}
        for v in items:
            if r := rows.get(v["id"]):
                v["filter"] = {k: r[k] for k in ("state", "has_filter", "subs")}
    items.sort(key=lambda x: (x["kind"], x["category"].lower(), x["name"].lower()))
    return {"items": items, "scanned_at": index["scanned_at"], "scanning": index["scanning"],
            "has_key": bool(setting("tmdb_key")), "has_fanart_key": bool(setting("fanart_key")),
            "roots": {"movies": MOVIES_DIR.is_dir(), "tv": TV_DIR.is_dir(), "music": MUSIC_DIR.is_dir()}}


@app.get("/api/find")
def find(q: str, kind: str = "", limit: int = 500):
    """Search file paths (movie files, show folders and every episode file).
    All words must appear, in any order, ignoring case. Returns item id -> matching paths."""
    words = [w for w in q.lower().split() if w]
    if not words:
        return {"hits": {}}
    hits, total = {}, 0
    with lock:
        items = list(index["items"].values())
    for it in items:
        if kind and it["kind"] != kind:
            continue
        m = match_of(it["id"])
        base = f"{it['file']} {m.get('title') or ''} {' '.join(str(v) for v in it['ids'].values())} {m.get('tmdb_id') or ''}".lower()
        paths = [it["file"]] if all(w in base for w in words) else []
        for e in it.get("episodes", []) + it.get("albums", []):
            if all(w in e["path"].lower() for w in words):
                paths.append(e["path"])
        if paths:
            hits[it["id"]] = paths[:6] + ([f"…and {len(paths) - 6} more"] if len(paths) > 6 else [])
            total += 1
            if total >= limit:
                break
    return {"hits": hits, "truncated": total >= limit}


@app.get("/api/item")
def item(id: str, fresh: bool = False):
    """fresh=1 (when a person opens the details) re-reads this title's folder first, so
    files other tools added or changed since the last full scan show up in the list too."""
    it = get_item(id)
    if fresh and id not in job_state["queued"] and not (job_state["current"] and job_state["current"][1] == id):
        rescan_item(id)
        it = get_item(id)
        if it["kind"] == "movie":
            empties.check(MOVIES_DIR / it["file"])   # instant unless the file is new or was replaced
    return view(it, full=True)


# ------------------------------------------------------------------ the title page
# In parts, so the page shows what it has while slower answers (TMDB, Radarr, the file itself) come in.
@app.get("/api/title/facts")
def title_facts(id: str):
    """What TMDB says about a movie or show; {"facts": None} when it isn't known which one it is."""
    it = get_item(id)
    if it["kind"] not in ("movie", "show"):
        raise HTTPException(400, "Only movies and shows have this")
    tid = known_ids(it).get("tmdb")
    if not tid or not tid.isdigit():
        return {"facts": None}
    try:
        return {"facts": info.facts(it["kind"], tmdb.details("movie" if it["kind"] == "movie" else "tv", tid))}
    except TMDBError as e:
        return {"facts": None, "error": str(e)}


@app.get("/api/title/arr")
def title_arr(id: str):
    """The title's entries in Radarr or Sonarr, as they are right now."""
    it = get_item(id)
    if it["kind"] not in ("movie", "show"):
        raise HTTPException(400, "Only movies and shows have this")
    return {"connected": arrs.connected(it["kind"]), "entries": [arrs.describe(*e) for e in arrs.entries(it["kind"], *arr_key(it))]}


@app.get("/api/title/file")
def title_file(id: str):
    """What is inside a movie's file."""
    it = get_item(id)
    if it["kind"] != "movie":
        raise HTTPException(400, "Only movies have this")
    f = MOVIES_DIR / it["file"]
    try:
        st = f.stat()
    except OSError:
        raise HTTPException(404, "The file isn't there any more. Use “Scan again”.")
    known, _ = file_info.get(f)
    file_info.save()
    return {"size": st.st_size, "modified": st.st_mtime, "media": known}


@app.get("/api/title/season")
def title_season(id: str, n: int):
    """One season's episodes: the files here with their titles, and the aired ones Sonarr has no file for."""
    it = get_item(id)
    if it["kind"] != "show":
        raise HTTPException(400, "Only shows have seasons")
    mine = [e for e in view(it, full=True)["episodes"] if e["season"] == n]
    sonarr, error = None, None
    try:
        sonarr = arrs.episodes(*arr_key(it))
    except arr.ArrError as e:
        error = str(e)
    seasons, tid = {}, known_ids(it).get("tmdb")
    if tid and tid.isdigit():
        try:
            seasons = {n: tmdb.season(tid, n)}
        except TMDBError:
            pass
    out, have = [], set()
    for e in mine:
        nums = range(e["episode"], (e.get("episode_end") or e["episode"]) + 1)
        have.update(nums)
        found, how = writer.tmdb_episodes_for(e, seasons)
        found = found if how in ("number", "moved") else []
        son = [sonarr[(n, x)] for x in nums if (n, x) in (sonarr or {})]
        out.append({**e, "title": " / ".join(dict.fromkeys(x.get("title") or "" for x in son)) or " / ".join(x.get("name") or "" for x in found),
                    "date": next((x.get("airDate") for x in son), None) or next((x.get("air_date") for x in found), None),
                    "overview": next((x.get("overview") for x in found if x.get("overview")), None) or next((x.get("overview") for x in son if x.get("overview")), None)})
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    for (s, num), x in (sonarr or {}).items():
        if s == n and num not in have:
            out.append({"season": s, "episode": num, "path": None, "title": x.get("title"), "date": x.get("airDate"), "overview": x.get("overview"),
                        "monitored": x.get("monitored"), "aired": bool(x.get("airDateUtc")) and x["airDateUtc"] <= now})
    out.sort(key=lambda e: e["episode"])
    return {"episodes": out, "sonarr": sonarr is not None, "error": error}


@app.post("/api/scan")
def scan():
    threading.Thread(target=run_scan, daemon=True).start()
    return {"ok": True}


@app.post("/api/arr-hook")
def arr_hook(request: Request, body: dict):
    """Radarr's and Sonarr's Webhook connection: they say when a file was imported, replaced, renamed or deleted."""
    key, want = request.headers.get("x-api-key") or "", store["settings"].get("hook_key") or ""
    if not want or not secrets.compare_digest(key.encode(), want.encode()):
        raise HTTPException(401, "Wrong or missing X-Api-Key")
    return {"result": hook_event(body)}


# ------------------------------------------------------------------ the files in a title's folder
def title_files(it, alone=None):
    """(folder, whole, [{"path", "size", "modified", "kind"}]): every file in the title's own folder and below. When other
    titles live in or under that folder, whole is False and only the files named after this one's video are listed.
    alone: decided by the caller instead."""
    root = library_root(it["kind"])
    video = Path(it["file"]).name if it["kind"] == "movie" else None
    rel = Path(it["file"]).parent.as_posix() if video else it["file"]
    folder = root / rel
    with lock:
        alone = alone if alone is not None else rel != "." and not any(x["id"] != it["id"] and x["kind"] == it["kind"] and x["file"].startswith(rel + "/")
                                       for x in index["items"].values())
    out = []
    for d, dirs, names in os.walk(folder):        # doesn't go into linked folders
        if not alone:
            dirs.clear()
            stem = Path(it["file"]).stem
            names = [n for n in names if n == video or n.startswith((stem + ".", stem + "-"))]
        for n in names:
            f = Path(d) / n
            try:
                st = f.lstat()
            except OSError:
                continue
            ext = f.suffix.lower()
            kind = ("main" if video and n == video and Path(d) == folder else "video" if library.is_video(f) else "audio" if ext in (".flac", ".mp3", ".m4a", ".ogg", ".opus", ".wav", ".wma", ".ape")
                    else "subtitles" if ext in (".srt", ".ass", ".ssa", ".sub", ".idx", ".vtt", ".sup") else "image" if ext in (".jpg", ".jpeg", ".png", ".webp", ".gif", ".tbn")
                    else "metadata" if ext in (".nfo", ".xml") else "other")
            out.append({"path": f.relative_to(folder).as_posix(), "size": st.st_size, "modified": int(st.st_mtime), "kind": kind})
    out.sort(key=lambda x: (x["path"].count("/") > 0, x["path"].lower()))
    return folder, alone, out


@app.get("/api/title/files")
def get_title_files(id: str):
    folder, whole, files = title_files(get_item(id))
    return {"folder": folder.name, "whole": whole, "files": files}


# ------------------------------------------------------------------ removing a title altogether
PART = cleanup.PART


def one_movie(items: list) -> bool:
    """Are these videos of one folder surely the same movie, in parts or in several qualities? Either all are known
    to be, or nothing says otherwise and the folder is "Title (Year)" with the files named after it, or alike but
    for "part 1", "cd2"."""
    ids = {known_ids(x).get("tmdb") for x in items}
    if len(ids - {None}) > 1:
        return False
    if None not in ids:
        return True
    folder = Path(items[0]["file"]).parent.name.lower()
    title = re.fullmatch(r"(.+?) \(\d{4}\)", folder)
    if not title:
        return False
    stems = [Path(x["file"]).stem.strip().lower() for x in items]
    return (len({PART.sub("", s) for s in stems}) == 1
            or all(PART.sub("", s) == title[1] or s == folder or s.startswith(folder + " ") for s in stems))


def removal_plan(item_id: str) -> dict:
    """What removing a movie or show means, looked up anew. The whole folder goes only when it is surely this
    title's own; otherwise just the files named after its video."""
    it = get_item(item_id)
    if it["kind"] == "artist":
        raise HTTPException(400, "Only movies and shows can be removed")
    movie = it["kind"] == "movie"
    rel = Path(it["file"]).parent.as_posix() if movie else it["file"]
    with lock:
        inside = [x for x in index["items"].values() if x["kind"] == it["kind"] and x["id"] != it["id"] and x["file"].startswith(rel + "/")]
    whole = not inside or (movie and all(Path(x["file"]).parent.as_posix() == rel for x in inside) and one_movie([it, *inside]))
    if movie and "/" not in rel:
        whole = False                         # a loose movie: its folder is a category, or the whole library
    if not movie and not whole:
        raise HTTPException(400, "Another show's folder is inside this one, so it can't be removed from here")
    items = [it, *(inside if whole else [])]
    for x in items:
        cur = job_state["current"]
        if (x["id"] in job_state["queued"] or (cur and cur[1] == x["id"]) or (wf and wf.job_of(x["id"]))
                or (intros and any(intros.is_pending(e["path"]) for e in x.get("episodes") or []))):
            raise HTTPException(409, "Curator is working on this title. Wait until it's done, or press Stop, then try again")
    folder, _, files = title_files(it, whole)
    if folder.is_symlink():
        raise HTTPException(400, "This title's folder is a link to somewhere else, so it can't be removed from here")
    entries = []
    try:
        for s, e, same in arrs.entries(it["kind"], *arr_key(it)):
            now = arr.removal(s, e)
            if now is None:
                continue
            if arr.tail(now["path"], 2) != arr.tail(e.get("path"), 2):
                raise HTTPException(409, f"{s['name']} moved this title since the last scan. Scan the library first")
            entries.append({**now, "server": s, "same": same, "bin": arr.recycle_bin(s)})
    except arr.ArrError as e:
        raise HTTPException(502, f"{e}. Nothing was removed, as it would come back from there")
    kind = "radarr" if movie else "sonarr"
    return {"it": it, "items": items, "rel": rel, "folder": folder, "whole": whole, "files": files, "size": sum(f["size"] for f in files),
            "entries": entries, "unread": [v["name"] for v in arrs.view() if v["type"] == kind and (v["error"] or v["count"] is None)]}


def forget_titles(items: list):
    """Drop everything Curator keeps about titles that are gone."""
    ids = [x["id"] for x in items]
    if wf and items[0]["kind"] == "movie":
        wf.forget(items)
    with lock:
        for x in items:
            for d in (index["items"], store["matches"], store["replacing"], lengths):
                d.pop(x["id"], None)
            for e in x.get("episodes") or []:
                if intros:
                    intros.results.pop(e["path"], None)
            for k in [k for k in store["replacing"] if k.startswith(x["id"] + "#")]:
                del store["replacing"][k]
    if intros and items[0]["kind"] == "show":
        intros._save()
    save_index()
    save_store()
    save_lengths()
    return ids


REMOVE_WAIT = 30          # seconds Radarr or Sonarr get to delete the folder, before Curator does the rest


def remove_title(item_id: str, count: int, size: int, others: list, exclude: bool) -> dict:
    with replace_lock:
        p = removal_plan(item_id)
        it, folder = p["it"], p["folder"]
        if (len(p["files"]), p["size"]) != (count, size):
            raise HTTPException(409, "The files changed since you were asked, so nothing was removed. Look again")
        done, waits, bins = [], False, []
        for e in p["entries"]:
            if not e["same"] and e["server"]["id"] not in others:
                continue
            files = p["whole"] or not e["same"]
            try:
                arr.remove(e["server"], e, files, exclude)
            except arr.ArrError as x:
                arrs.refresh_soon()
                raise HTTPException(502, (f"Removed from {' and '.join(done)}, but then " if done else "Removing it failed: ")
                                    + f"{x}. Curator deleted no files itself; try again")
            done.append(e["server"]["name"])
            if e["same"] and files:
                waits = True
                bins += [e["server"]["name"]] if e["bin"] else []
        problems = []
        if p["whole"]:
            end = time.time() + REMOVE_WAIT
            while waits and folder.exists() and time.time() < end:
                time.sleep(0.25)
            if folder.exists() and bins:      # deleting now would take the files from under it
                problems.append(f"{bins[0]} is still moving the folder to its recycle bin")
            elif folder.exists():
                for _ in range(40):           # again for copies on other disks, see cleanup.unlink
                    before = sum(len(n) for _, _, n in os.walk(folder))
                    shutil.rmtree(folder, ignore_errors=True)
                    if not folder.exists() or not before:
                        break
                if folder.exists():
                    problems.append("some files couldn't be deleted")
        else:
            for f in p["files"]:
                try:
                    if not cleanup.unlink(folder / f["path"]):
                        problems.append(f"another disk has a different {f['path']}, which was kept")
                except FileNotFoundError:
                    pass
                except OSError as e:
                    problems.append(f"{f['path']} couldn't be deleted ({e.strerror or e})")
        arrs.refresh_soon()
        if problems:
            sync_folder(it["kind"], p["rel"])
        else:
            forget_titles(p["items"])
        with lock:
            if index["scanning"]:             # the running scan may have seen it before it went
                hook_due[(it["kind"], p["rel"])] = time.time() + HOOK_WAIT
                hook_wake.set()
        text = f"{len(p['files'])} file(s) deleted" + (f", removed from {' and '.join(done)}" if done else "")
        note(f"{it['name']}: removed ({text})" + (f". But {'; '.join(problems[:3])}" if problems else ""))
        return {"ok": True, "removed_from": done, "problems": problems[:10]}


@app.get("/api/title/remove")
def remove_check(id: str):
    """What would go, for the question before it."""
    p = removal_plan(id)
    movies = p["it"]["kind"] == "movie"
    filters = [x for x in (wf.existing(i) for i in p["items"]) if x] if wf and movies else []
    return {"folder": p["rel"], "whole": p["whole"], "count": len(p["files"]), "size": p["size"],
            "videos": [f["path"] for f in p["files"] if f["kind"] in ("main", "video")],
            "filters": [f["file"] for f in filters], "skips": sum(len(f.get("skips") or []) for f in filters), "unread": p["unread"],
            "entries": [{"id": e["server"]["id"], "server": e["server"]["name"], "same": e["same"], "path": e["path"], "size": e["size"],
                         "recycle_bin": e["bin"], "downloads": [q["title"] for q in e["downloads"]]} for e in p["entries"]]}


class RemoveTitle(BaseModel):
    id: str
    count: int                    # as the question showed them
    size: int
    others: list[str] = []        # servers with another copy that should go too
    exclude: bool = False         # keep import lists from adding it again


@app.post("/api/title/remove")
def remove(body: RemoveTitle):
    return remove_title(body.id, body.count, body.size, body.others, body.exclude)


# ------------------------------------------------------------------ cleanup
def wanted_folders(kind: str):
    """Folder names Radarr or Sonarr have a title for (it may be waiting for its video), None when a list is missing."""
    servers = [v for v in arrs.view() if v["type"] == {"movie": "radarr", "show": "sonarr"}[kind]]
    if any(v["count"] is None or v["error"] for v in servers):
        return None
    ids = {v["id"] for v in servers}
    return {arr.tail(e.get("path"), 1) for sid in ids for e in arrs.state[sid]["entries"]}


tidy = cleanup.Cleanup(lambda: {k: d for k, d in (("movie", MOVIES_DIR), ("show", TV_DIR), ("artist", MUSIC_DIR)) if d.is_dir()},
                       lambda: [wf.filters_dir] if wf else [], wanted_folders, note)


@app.get("/api/cleanup")
def get_cleanup():
    """The leftovers found, and videos there are several of (straight from the library list)."""
    with lock:
        items = [x for x in index["items"].values() if x["kind"] != "artist"]
    groups = []
    for g in cleanup.copies(items, lambda x: known_ids(x).get("tmdb")):
        root, files = library_root(g["kind"]), []
        for i, path, rel in g["files"]:
            try:
                st = (root / rel).stat()
            except OSError:
                continue
            files.append({"id": i, "path": path, "file": rel, "size": st.st_size, "modified": int(st.st_mtime),
                          "empty": holes.percent(empties.known(root / rel))})
        if len(files) > 1:
            groups.append({**g, "files": files})
    return {**tidy.view(), "copies": groups}


@app.post("/api/cleanup/look")
def cleanup_look():
    if index["scanning"]:
        raise HTTPException(409, "The library is being scanned. Try again when that's done")
    return {"started": tidy.look()}


class CleanupDelete(BaseModel):
    category: str
    count: int                    # how many the question said
    items: list[list[str]] | None = None      # [[kind, path]]; None: the whole list


@app.post("/api/cleanup/delete")
def cleanup_delete(body: CleanupDelete):
    if body.category not in cleanup.CATEGORIES:
        raise HTTPException(400, "No such list")
    keys = None if body.items is None else {tuple(x) for x in body.items}
    listed = tidy.found[body.category]
    n = len(listed) if keys is None else sum(k in listed for k in keys)
    if not n or n != body.count:
        raise HTTPException(409, "The list changed since you were asked, so nothing was deleted. Look again")
    if tidy.delete(body.category, keys) is None:
        raise HTTPException(409, "Cleanup is busy. Try again in a moment")
    return {"deleting": n}


class DeleteFile(BaseModel):
    id: str
    path: str             # as listed, with the size and date it was listed with
    size: int
    modified: int


@app.post("/api/title/files/delete")
def delete_title_file(body: DeleteFile):
    """Delete one listed file for good. Only what a fresh listing shows can be deleted, and only if it hasn't changed since."""
    it = get_item(body.id)
    folder, _, files = title_files(it)
    f = next((x for x in files if x["path"] == body.path), None)
    if not f:
        raise HTTPException(404, "That file isn't in this title's folder any more")
    if (f["size"], f["modified"]) != (body.size, body.modified):
        raise HTTPException(409, "That file changed since it was listed, so it wasn't deleted")
    try:
        whole = cleanup.unlink(folder / f["path"])
    except OSError as e:
        raise HTTPException(500, f"Couldn't delete it: {e.strerror or e}")
    note(f"{it['name']}: {f['path']} deleted by hand", it["id"])
    ids, _, _ = sync_folder(it["kind"], Path(it["file"]).parent.as_posix() if it["kind"] == "movie" else it["file"])
    if it["id"] in ids and wf and it["kind"] == "movie":
        wf.sources(get_item(it["id"]), fresh=True)     # it may have been its subtitles
    if not whole:
        raise HTTPException(409, "It was deleted, but another disk has a different file with the same name, which now shows in its place")
    return {"ok": True, "id": it["id"] if it["id"] in ids else None}


class Replace(BaseModel):
    id: str
    server: str           # the id of the Radarr to do it


@app.post("/api/title/replace/check")
def replace_check(body: Replace):
    """What replacing would do, for the question before it."""
    it, server, _, record, pct = replaceable(body.id, body.server)
    try:
        bin_ = arr.recycle_bin(server)
    except arr.ArrError as e:
        raise HTTPException(502, str(e))
    return {"file": Path(it["file"]).name, "size": record["size"], "empty": pct, "server": server["name"], "recycle_bin": bin_}


@app.post("/api/title/replace")
def replace_title(body: Replace):
    return replace_movie(body.id, body.server)


class ReplaceEpisodes(BaseModel):
    id: str
    server: str           # the id of the Sonarr to do it
    paths: list[str]


@app.post("/api/title/replace-episodes/check")
def replace_episodes_check(body: ReplaceEpisodes):
    """What replacing these episodes would do, for the question before it."""
    _, (server, _), monitored, files, skipped = replaceable_episodes(body.id, body.server, body.paths)
    try:
        bin_ = arr.recycle_bin(server)
    except arr.ArrError as e:
        raise HTTPException(502, str(e))
    return {"files": [{"path": f["episode"]["path"], "size": f["stat"].st_size, "empty": f["percent"]} for f in files], "skipped": skipped,
            "server": server["name"], "monitored": monitored, "recycle_bin": bin_}


@app.post("/api/title/replace-episodes")
def replace_episodes(body: ReplaceEpisodes):
    return replace_show_files(body.id, body.server, body.paths)


class Forget(BaseModel):
    id: str


@app.post("/api/replacing/forget")
def replacing_forget(body: Forget):
    """Stop listing a movie as waiting for its new file. Radarr goes on as before."""
    with lock:
        store["replacing"].pop(body.id, None)
    save_store()
    return {"ok": True}


class ScanTitle(BaseModel):
    id: str


@app.post("/api/title/scan")
def scan_title(body: ScanTitle):
    return {"id": rescan_title(body.id)}


class Ids(BaseModel):
    ids: list[str]
    replace: bool = False
    force: bool = False


@app.post("/api/match")
def match_many(body: Ids):
    n = sum(enqueue("match", i, force=body.force) for i in body.ids if i in index["items"])
    return {"queued": n}


@app.post("/api/write")
def write_many(body: Ids):
    n = sum(enqueue("write", i, replace=body.replace) for i in body.ids if i in index["items"])
    return {"queued": n}


class Pick(BaseModel):
    id: str
    tmdb_id: int | None = None
    ref: str | None = None      # a MusicBrainz artist id, for music


@app.post("/api/pick")
def pick(body: Pick):
    it = get_item(body.id)
    if it["kind"] == "artist":
        ref = (body.ref or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", ref):
            raise HTTPException(400, "Not a MusicBrainz id")
        try:
            a = sources.artist(ref)
        except MusicError as e:
            raise HTTPException(400, str(e))
        if not a:
            raise HTTPException(400, "Not found on MusicBrainz")
        set_match(body.id, mbid=ref, title=a.get("name"), year=None, state="picked", source="picked",
                  albums={}, error=None)
        save_store()
        return view(it, full=True)
    if body.tmdb_id is None:
        raise HTTPException(400, "No TMDB id")
    kind = "movie" if it["kind"] == "movie" else "tv"
    try:
        d = tmdb.details(kind, body.tmdb_id)
    except TMDBError as e:
        raise HTTPException(400, str(e))
    date = d.get("release_date") or d.get("first_air_date") or ""
    set_match(body.id, tmdb_id=body.tmdb_id, title=d.get("title") or d.get("name"),
              year=int(date[:4]) if date[:4].isdigit() else None, state="picked", error=None)
    save_store()
    return view(it, full=True)


@app.post("/api/unmatch")
def unmatch(body: Ids):
    with lock:
        for i in body.ids:
            store["matches"].pop(i, None)
    save_store()
    return {"ok": True}


@app.get("/api/search")
def search(kind: str, q: str, year: int | None = None):
    if kind == "artist":
        try:
            return {"results": sources.search_artists(q)}
        except MusicError as e:
            raise HTTPException(400, str(e))
    try:
        res = tmdb.search("movie" if kind == "movie" else "tv", q, year)
    except TMDBError as e:
        raise HTTPException(400, str(e))
    return {"results": res}


@app.get("/api/jobs")
def jobs_status():
    with lock:
        cur = job_state["current"]
        return {"queued": len(job_state["queued"]), "current": cur[1] if cur else None,
                "current_action": cur[0] if cur else None, "done": job_state["done"],
                "intro_pending": len(intros.pending) if intros else 0,
                "lengths": dict(length_state), "empty": dict(empty_state), "wf": wf.status() if wf else None, "cleanup": dict(tidy.state),
                "replacing": sorted(({"id": i, **{k: w.get(k) for k in ("name", "server", "url", "t", "warning")}} for i, w in store["replacing"].items()), key=lambda w: -w["t"]),
                "scanning": index["scanning"], "activity": list(activity)[:60]}


@app.post("/api/stop")
def stop_all():
    """Stop Curator's background work: queues are emptied, and what is running stops at its next step
    (the title being matched or written finishes first, as that takes seconds)."""
    with lock:
        dropped = len(job_state["queued"])
        while True:
            try:
                jobs.get_nowait()
            except queue.Empty:
                break
        job_state["queued"].clear()
        if length_state["running"]:
            length_state["stop"] = True
        if empty_state["running"]:
            empty_state["stop"] = True
    parts = []
    if tidy.state["running"]:
        tidy.state["stop"] = True
        parts.append("cleanup stopping")
    if empty_state["running"]:
        parts.append("empty-file check stopping")
    if dropped:
        parts.append(f"{dropped} queued title(s) dropped")
    if intros:
        n = intros.stop()
        if n:
            parts.append(f"intro & credits detection stopped ({n} episodes)")
    if wf:
        if wf.probe_state["running"]:
            parts.append("subtitle check stopping")
        n = wf.stop()
        if n:
            parts.append(f"word filter stopped ({n} movie(s))")
    if length_state["stop"]:
        parts.append("length check stopping")
    note("Stopped: " + ", ".join(parts) if parts else "Stop: nothing was running")
    return {"stopped": parts}


@app.post("/api/intros")
def detect_intros(body: Ids):
    n = 0
    for i in body.ids:
        it = index["items"].get(i)
        if it and it["kind"] == "show":
            n += queue_intros(it, force=body.force)
    return {"seasons": n}


# ------------------------------------------------------------------ artwork
@app.get("/api/art")
def art(id: str, kind: str = "poster", w: int = 300):
    it = get_item(id)
    if not valid_kind(it, kind):
        raise HTTPException(400, "Unknown artwork")
    src = art_file(it, kind)
    if not src:
        raise HTTPException(404, "No artwork")
    if w == 0:  # the original file, for the full-size viewer
        return FileResponse(src, headers={"Cache-Control": "private, max-age=60"})
    w = max(80, min(w, 1280))
    st = src.stat()
    key = hashlib.sha1(f"{src}|{st.st_mtime_ns}|{st.st_size}|{w}".encode()).hexdigest()
    fmt = "png" if kind == "logo" else "webp"
    out = THUMB_CACHE / f"{key}.{fmt}"
    if not out.exists():
        THUMB_CACHE.mkdir(parents=True, exist_ok=True)
        try:
            with Image.open(src) as im:
                im = ImageOps.exif_transpose(im)
                if im.width > w:
                    im = im.resize((w, round(im.height * w / im.width)), Image.LANCZOS)
                if fmt == "webp" and im.mode not in ("RGB", "L"):
                    im = im.convert("RGB")
                tmp = out.with_suffix(".tmp")
                im.save(tmp, "PNG" if fmt == "png" else "WEBP", quality=82)
                tmp.replace(out)
        except OSError:
            return FileResponse(src)
    return FileResponse(out, headers={"Cache-Control": "private, max-age=86400"})


# ------------------------------------------------------------------ choosing artwork by hand
def valid_kind(it, kind):
    if kind in ("poster", "fanart", "logo"):
        return True
    if it["kind"] == "artist":
        return kind.startswith("album") and kind[5:].isdigit() and int(kind[5:]) < len(it["albums"])
    return it["kind"] == "show" and kind.startswith("season") and kind[6:].isdigit()


def music_options(it, kind) -> list:
    """Every image that could fill an artist's artwork slot: fanart.tv, and the Cover Art Archive for covers."""
    mbid = ensure_artist(it, match_of(it["id"]))
    save_store()
    if not mbid:
        raise HTTPException(400, "Pick the right artist first.")
    fa = sources.fanart(mbid)
    if not kind.startswith("album"):
        if not setting("fanart_key"):
            raise HTTPException(400, "Artist images come from fanart.tv: add its API key in Settings.")
        return sources.fanart_list(fa, kind)
    a = it["albums"][int(kind[5:])]
    m = match_of(it["id"])
    known = {k: v for k, v in (m.get("albums") or {}).items() if v}
    la = sources.lidarr_artist(it["name"]) if m.get("source") == "Lidarr" else None
    rg = music.album_rgids(sources, {**it, "albums": [a]}, mbid, known, la, []).get(a["path"])
    if not rg:
        raise HTTPException(400, f"Couldn't identify “{a['name']}” on MusicBrainz.")
    set_match(it["id"], albums={**(m.get("albums") or {}), a["path"]: rg})
    return sources.caa_covers(rg) + sources.fanart_list(fa, "cover", rg)


@app.get("/api/images")
def images(id: str, kind: str):
    """Every TMDB image that could fill this artwork slot, best first."""
    it = get_item(id)
    if not valid_kind(it, kind):
        raise HTTPException(400, "Unknown artwork")
    if it["kind"] == "artist":
        try:
            opts = music_options(it, kind)
        except MusicError as e:
            raise HTTPException(400, str(e))
        return {"images": [{"path": o["url"], "thumb": o["thumb"], "full": o["full"], "lang": None, "source": o["source"],
                            "likes": o["likes"], "width": None, "height": None, "best": n == 0}
                           for n, o in enumerate(opts[:80])]}
    try:
        tid = ensure_match(id)
        save_store()
        if not tid:
            raise HTTPException(400, "Pick the right TMDB match first.")
        tk = "movie" if it["kind"] == "movie" else "tv"
        if kind.startswith("season"):
            imgs = tmdb.season(tid, int(kind[6:])).get("images", {}).get("posters", [])
        else:
            all_imgs = tmdb.details(tk, tid).get("images") or {}
            imgs = (writer.png_logos(all_imgs) if kind == "logo"
                    else all_imgs.get("backdrops" if kind == "fanart" else "posters", []))
    except TMDBError as e:
        raise HTTPException(400, str(e))
    lang = (setting("language") or "en-US").split("-")[0]
    best = writer.pick_image(imgs, lang, textless=kind == "fanart")
    rest = sorted((i for i in imgs if i is not best), key=lambda i: (-(i.get("vote_average") or 0), -(i.get("width") or 0)))
    size = "w300" if kind == "logo" else ("w780" if kind == "fanart" else "w342")
    return {"images": [{"path": i["file_path"], "thumb": tmdb_image(i["file_path"], size),
                        "full": tmdb_image(i["file_path"]), "lang": i.get("iso_639_1"),
                        "width": i.get("width"), "height": i.get("height"),
                        "votes": i.get("vote_count") or 0, "best": i is best}
                       for i in ([best] if best else []) + rest][:80]}


class SetImage(BaseModel):
    id: str
    kind: str
    path: str   # a TMDB file_path, e.g. /abc.jpg; for music, one of the URLs /api/images offered


@app.post("/api/set-image")
def set_image(body: SetImage):
    it = get_item(body.id)
    if it["kind"] == "artist":
        return set_music_image(it, body)
    if not valid_kind(it, body.kind) or not body.path.startswith("/") or "/" in body.path[1:] or ".." in body.path:
        raise HTTPException(400, "Bad request")
    folder, names, default = art_target(it, body.kind)
    out = []
    if not writer.put_image(tmdb_image(body.path), folder, names, default, True, out):
        raise HTTPException(502, "; ".join(out) or "Couldn't save the image")
    return image_saved(it, out)


def art_target(it, kind):
    """Where one artwork slot lives: (folder, every file name that counts as it, the name to save a new one as)."""
    if it["kind"] == "artist":
        if kind.startswith("album"):
            return MUSIC_DIR / it["albums"][int(kind[5:])]["path"], music.COVER_NAMES, music.COVER_DEFAULT
        return MUSIC_DIR / it["file"], music.ARTIST_ART[kind], music.ARTIST_DEFAULT[kind]
    if it["kind"] == "show":
        folder = TV_DIR / it["file"]
        if kind.startswith("season"):
            names = library.season_poster_names(int(kind[6:]))
            return folder, names, names[0]
        return folder, library.show_art_names()[kind], {"poster": "poster", "fanart": "fanart", "logo": "clearlogo"}[kind]
    video = MOVIES_DIR / it["file"]
    base = {"poster": "poster", "fanart": "fanart", "logo": "clearlogo"}[kind]
    return (video.parent, library.movie_art_names(video.stem, it["own_folder"])[kind],
            base if it["own_folder"] else f"{video.stem}-{base}")


def image_saved(it, out):
    m = match_of(it["id"])
    set_match(it["id"], written_at=time.time(), log=([{"t": time.time(), "lines": out}] + (m.get("log") or []))[:10])
    save_store()
    note(f"{it['name']}: {out[0]}", it["id"])
    rescan_item(it["id"])
    return view(get_item(it["id"]), full=True)


def save_own_image(it, kind, data: bytes, how: str):
    """Save an image someone uploaded or linked as this artwork, replacing what is there."""
    if not valid_kind(it, kind):
        raise HTTPException(400, "Unknown artwork")
    folder, names, default = art_target(it, kind)
    out = []
    try:
        writer.put_image_data(data, folder, names, default, kind == "logo", out)
    except ValueError as e:
        raise HTTPException(400, str(e))
    out[0] += f" ({how})"
    return image_saved(it, out)


@app.post("/api/upload-image")
async def upload_image(request: Request, id: str, kind: str):
    """The image file itself is the request body. Its Content-Type must be image/*: a cross-site
    form can't send that without the browser asking first, so other sites can't post here."""
    if not request.headers.get("content-type", "").startswith("image/"):
        raise HTTPException(415, "Send an image file")
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > writer.MAX_IMAGE_BYTES:
            raise HTTPException(413, f"The image is bigger than {writer.MAX_IMAGE_BYTES // 2**20} MB")
    if not data:
        raise HTTPException(400, "The file is empty")
    return await run_in_threadpool(save_own_image, get_item(id), kind, bytes(data), "uploaded")


class ImageUrl(BaseModel):
    id: str
    kind: str
    url: str


@app.post("/api/image-from-url")
def image_from_url(body: ImageUrl):
    url = body.url.strip()
    if not re.match(r"https?://[^\s/]+", url, re.I):
        raise HTTPException(400, "Give a web address starting with http:// or https://")
    it = get_item(body.id)
    if not valid_kind(it, body.kind):
        raise HTTPException(400, "Unknown artwork")
    out = []
    data = writer.fetch(url, "the image", out)
    if data is None:
        raise HTTPException(400, out[0] if out else "Couldn't download the image")
    return save_own_image(it, body.kind, data, "from " + url.split("/")[2])


def set_music_image(it, body):
    if not valid_kind(it, body.kind):
        raise HTTPException(400, "Bad request")
    try:
        offered = {o["url"] for o in music_options(it, body.kind)}
    except MusicError as e:
        raise HTTPException(400, str(e))
    if body.path not in offered:   # only download what the picker showed
        raise HTTPException(400, "That image isn't one of the options")
    folder, names, default = art_target(it, body.kind)
    out = []
    if not writer.put_image(body.path, folder, names, default, True, out):
        raise HTTPException(502, "; ".join(out) or "Couldn't save the image")
    return image_saved(it, out)


# ------------------------------------------------------------------ settings
class SettingsIn(BaseModel):
    tmdb_key: str | None = None
    language: str | None = None
    auto_intros: bool | None = None
    rescan_hours: float | None = None
    auto_write: bool | None = None
    fanart_key: str | None = None
    lidarr_url: str | None = None
    lidarr_key: str | None = None
    wf_model: str | None = None
    wf_auto: str | None = None
    wf_threads: int | None = None
    bazarr_url: str | None = None
    bazarr_key: str | None = None
    arrs: list[dict] | None = None
    new_marker_key: bool = False


def settings_view():
    s = store["settings"]
    key = setting("tmdb_key")
    return {"tmdb_key_set": bool(key), "tmdb_key_hint": (key[:4] + "…" + key[-4:]) if len(key) > 10 else "",
            "tmdb_key_from_env": not s.get("tmdb_key") and bool(os.environ.get("TMDB_API_KEY")),
            "language": s.get("language"), "auto_intros": s.get("auto_intros"),
            "rescan_hours": s.get("rescan_hours", 0), "auto_write": bool(s.get("auto_write")),
            "marker_api_key": s.get("marker_api_key"),
            "fanart_key_set": bool(s.get("fanart_key")), "lidarr_url": s.get("lidarr_url") or "",
            "lidarr_key_set": bool(s.get("lidarr_key")),
            "wf_model": s.get("wf_model") or "base.en", "wf_threads": s.get("wf_threads") or 0, "wf_auto": setting("wf_auto"),
            "wf_models": list(wordfilter.MODELS), "bazarr_url": s.get("bazarr_url") or "",
            "bazarr_key_set": bool(s.get("bazarr_key")), "filters_dir": str(wf.filters_dir) if wf else "",
            "arrs": arrs.view(), "hook_key": s.get("hook_key"), "movies_dir": str(MOVIES_DIR), "tv_dir": str(TV_DIR), "music_dir": str(MUSIC_DIR)}


@app.get("/api/settings")
def get_settings():
    return settings_view()


@app.post("/api/settings")
def post_settings(body: SettingsIn):
    changed = []
    with lock:
        s = store["settings"]
        if body.arrs is not None:
            before = s.get("arrs") or []
            try:
                s["arrs"] = arr.clean_servers(body.arrs, before)
            except arr.ArrError as e:
                raise HTTPException(400, str(e))
            changed = [x for x in s["arrs"] if x not in before]
        if body.tmdb_key is not None:
            s["tmdb_key"] = body.tmdb_key.strip()
        if body.language:
            s["language"] = body.language.strip()
        if body.auto_write is not None:
            s["auto_write"] = body.auto_write
        if body.rescan_hours is not None:
            s["rescan_hours"] = max(0.0, body.rescan_hours)
        if body.auto_intros is not None:
            s["auto_intros"] = body.auto_intros
        if body.fanart_key is not None:
            s["fanart_key"] = body.fanart_key.strip()
        if body.lidarr_url is not None:
            s["lidarr_url"] = body.lidarr_url.strip().rstrip("/")
        if body.lidarr_key is not None:
            s["lidarr_key"] = body.lidarr_key.strip()
        if body.wf_model in wordfilter.MODELS:
            s["wf_model"] = body.wf_model
        if body.wf_auto in ("off", "find", "publish"):
            s["wf_auto"] = body.wf_auto
        if body.wf_threads is not None:
            s["wf_threads"] = max(0, min(64, body.wf_threads))
        if body.bazarr_url is not None:
            s["bazarr_url"] = body.bazarr_url.strip().rstrip("/")
        if body.bazarr_key is not None:
            s["bazarr_key"] = body.bazarr_key.strip()
        if body.new_marker_key:
            s["marker_api_key"] = secrets.token_urlsafe(24)
    save_store()
    if changed:
        try:
            for x in changed:
                app_name = (arr.fetch(x, "system/status", 10) or {}).get("appName") or ""
                if app_name and app_name.lower() != x["type"]:
                    raise arr.ArrError(f"{x['url']} is {app_name}, not {x['type'].capitalize()}")
        except (arr.ArrError, AttributeError) as e:
            raise HTTPException(400, f"Saved, but {e}")
        finally:
            arrs.refresh_soon()
    if body.tmdb_key:
        try:
            tmdb.get("/configuration")
        except TMDBError as e:
            raise HTTPException(400, str(e))
    if body.bazarr_key or (body.bazarr_url and setting("bazarr_key")):
        try:
            wf.bazarr("GET", "system/status")
        except ValueError as e:
            raise HTTPException(400, f"Saved, but {e}")
    if body.lidarr_url is not None or body.lidarr_key:
        sources._lidarr["artists"] = None
        if setting("lidarr_url") and setting("lidarr_key"):
            try:
                if sources.lidarr("system/status") is None:
                    raise MusicError("Lidarr wasn't found at that address")
            except MusicError as e:
                raise HTTPException(400, f"Saved, but {e}")
    return settings_view()


# ------------------------------------------------------------------ markers API (for BackScore and others)
def marker_of(path: str):
    r = (intros.results.get(path) if intros else None) or {}
    return {"path": path, "intro": _marker(r), "recap": None, "credits": _marker(r.get("credits")),
            "analysed": bool(r), "pending": bool(intros and intros.is_pending(path))}


@app.get("/api/markers")
def markers(path: str):
    """Markers for one episode. path is relative to the TV root, e.g. 'shows/Chucky/Season 01/x.mkv'."""
    return marker_of(path.lstrip("/"))


@app.get("/api/markers/all")
def markers_all():
    res = intros.results if intros else {}
    # Each entry keeps the intro at its top level (the format this endpoint always had) and adds "credits".
    out = {}
    for p, r in list(res.items()):
        i, c = _marker(r), _marker(r.get("credits"))
        if i or c:
            out[p] = {**(i or {"start": None, "end": None, "source": None}), "credits": c}
    return {"markers": out}


# ------------------------------------------------------------------ word filter
def movie_meta(it):
    """Title, year and IMDb id for a movie's .mcf file."""
    m = match_of(it["id"])
    return {"title": m.get("title") or it.get("guess_title"), "year": m.get("year") or it.get("guess_year"),
            "imdb": (it.get("ids") or {}).get("imdb")}


def wf_movie(item_id):
    it = get_item(item_id)
    if it["kind"] != "movie":
        raise HTTPException(400, "The word filter is for movies")
    return it


def wf_call(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.get("/api/wf/movies")
def wf_movies():
    with lock:
        movies = [it for it in index["items"].values() if it["kind"] == "movie"]
    rows = wf.rows(movies)
    rows.sort(key=lambda r: (r["category"].lower(), r["name"].lower()))
    return {"movies": rows, "status": wf.status()}


@app.get("/api/wf/movie")
def wf_detail(id: str, fresh: bool = False):
    return wf.detail(wf_movie(id), fresh)


@app.get("/api/wf/words")
def wf_words():
    return {"groups": wf.word_groups(), "never": list(wf.never)}


class WordGroups(BaseModel):
    groups: list[dict]


@app.put("/api/wf/words")
def wf_set_words(body: WordGroups):
    return {"groups": wf.set_groups(body.groups)}


class WfNever(BaseModel):
    word: str
    id: str | None = None         # the movie it was asked on; needed unless everywhere
    everywhere: bool = False
    on: bool = True               # False: may be muted again


@app.post("/api/wf/never")
def wf_never(body: WfNever):
    if body.id or not body.everywhere:
        wf_movie(body.id or "")
    r = wf_call(wf.set_never, body.id, body.word, body.everywhere, body.on)
    return {**r, "never": list(wf.never)}


class WfSource(BaseModel):
    id: str
    source: str


@app.post("/api/wf/source")
def wf_source(body: WfSource):
    it = wf_movie(body.id)
    if not any(s["key"] == body.source and s["usable"] for s in wf.sources(it)):
        raise HTTPException(400, "That subtitle source can't be used")
    wf.enqueue("load", it["id"], item=it, source=body.source)
    return {"ok": True}


class WfGroups(BaseModel):
    id: str
    groups: list[str] | None = None     # None: use the groups switched on in the word list


@app.post("/api/wf/groups")
def wf_movie_groups(body: WfGroups):
    wf_movie(body.id)
    wf.update(body.id, groups=body.groups)
    return {"ok": True}


class WfIds(BaseModel):
    ids: list[str]


@app.post("/api/wf/process")
def wf_process(body: WfIds):
    n = 0
    for i in body.ids:
        it = index["items"].get(i)
        if it and it["kind"] == "movie":
            n += wf.enqueue("process", i, item=it)
    return {"queued": n}


class WfCues(BaseModel):
    id: str
    cues: list[list]


@app.post("/api/wf/cues")
def wf_cues(body: WfCues):
    wf_movie(body.id)
    w = wf_call(wf.save_cues, body.id, body.cues)
    return {"version": w["version"], "count": len(w["cues"])}


class WfShift(BaseModel):
    id: str
    seconds: float
    from_index: int = 0


@app.post("/api/wf/shift")
def wf_shift(body: WfShift):
    wf_movie(body.id)
    wf_call(wf.shift, body.id, body.seconds, body.from_index)
    return {"ok": True}


class WfHit(BaseModel):
    id: str
    index: int
    mute: bool | None = None
    start: float | None = None
    end: float | None = None


@app.post("/api/wf/hit")
def wf_hit(body: WfHit):
    wf_movie(body.id)
    return wf_call(wf.set_hit, body.id, body.index, body.mute, body.start, body.end)


@app.post("/api/wf/publish-many")
def wf_publish_many(body: WfIds):
    with lock:
        movies = [it for i in body.ids if (it := index["items"].get(i)) and it["kind"] == "movie"]
    r = wf.publish_many(movies)
    return {**r, "failed": r["failed"][:20], "failures": len(r["failed"])}


class WfPublish(BaseModel):
    id: str
    keep_other: bool = True


@app.post("/api/wf/publish")
def wf_publish(body: WfPublish):
    return wf_call(wf.publish, wf_movie(body.id), body.keep_other)


class WfId(BaseModel):
    id: str
    overwrite: bool = False


class WfMutes(BaseModel):
    id: str
    changes: list[dict]


@app.post("/api/wf/mutes")
def wf_mutes(body: WfMutes):
    wf_movie(body.id)
    wf_call(wf.set_mutes, body.id, body.changes)
    return {"ok": True}


@app.post("/api/wf/save-srt")
def wf_save_srt(body: WfId):
    return wf_call(wf.save_srt, wf_movie(body.id), body.overwrite)


@app.post("/api/wf/bazarr-search")
def wf_bazarr_search(body: WfId):
    it = wf_movie(body.id)
    wf_call(wf.bazarr_search, it)
    note(f"Word filter: asked Bazarr to look for subtitles for {it['name']}", it["id"])
    return {"ok": True}


@app.get("/api/wf/clip")
def wf_clip(id: str, start: float, end: float, muted: bool = False):
    data = wf_call(wf.clip, wf_movie(id), start, end, muted)
    return Response(data, media_type="audio/mpeg", headers={"Cache-Control": "no-store"})


class WfSkips(BaseModel):
    id: str
    skips: list[dict]


@app.post("/api/wf/skips")
def wf_skips(body: WfSkips):
    it = wf_movie(body.id)
    dur = (wf.probe(it) or {}).get("duration")
    return {"skips": wf_call(wf.set_skips, it, body.skips, dur)}


class WfHint(BaseModel):
    id: str
    key: str
    dismissed: bool = True


@app.post("/api/wf/hint")
def wf_hint(body: WfHint):
    wf_movie(body.id)
    wf.dismiss_hint(body.id, body.key, body.dismissed)
    return {"ok": True}


@app.get("/api/wf/frame")
def wf_frame(id: str, t: float, w: int = 240):
    data = wf_call(wf.frame, wf_movie(id), t, w)
    return Response(data, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})


@app.get("/api/wf/shots")
def wf_shots(id: str, start: float, end: float):
    return {"cuts": wf_call(wf.shots, wf_movie(id), start, end)}


@app.get("/filters/{name}")
def filter_file(name: str):
    """The .mcf files, for Rivulet's Content Filtering "list source" (http://<curator>/filters/)."""
    f = (wf.filters_dir / name) if wf else None
    if not f or "/" in name or name.startswith(".") or not f.is_file():
        raise HTTPException(404)
    return FileResponse(f, media_type="text/plain; charset=utf-8", headers={"Cache-Control": "no-cache"})


@app.get("/manifest.webmanifest")
def manifest():
    return Response(json.dumps({"name": "Curator", "short_name": "Curator", "start_url": "/", "display": "standalone",
                                "background_color": "#14161a", "theme_color": "#14161a",
                                "icons": [{"src": "/favicon.svg", "sizes": "any", "type": "image/svg+xml"},
                                          {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png"},
                                          {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png"},
                                          {"src": "/icon-maskable-512.png", "sizes": "512x512", "type": "image/png",
                                           "purpose": "maskable"}]}),
                    media_type="application/manifest+json")
