"""Radarr and Sonarr: which of their entries belongs to a title here, and what they know about it.

Any number of servers can be set up (say, one Radarr for HD and one for UHD). Each one's library is
fetched as a whole and kept as a trimmed copy, so the lists here never wait for it; opening a title
asks for that one entry again, with its download queue. Curator only reads from them, except when a
person asks for a damaged movie or episode to be replaced (replace_file, replace_episodes) or a title to be removed (remove).

They usually see the media under other paths ("/movies-uhd/Heat (1995)", "/tv/shows/24"), so entries
are matched by the last folders of the path, then by TMDB, IMDb or TVDB id.
"""

import json
import logging
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

log = logging.getLogger("uvicorn.error")

KIND = {"radarr": "movie", "sonarr": "show"}        # what each one's entries are here
LIST_PATH = {"radarr": "movie", "sonarr": "series"}
KEEP = ("id", "title", "year", "titleSlug", "path", "tmdbId", "imdbId", "tvdbId", "monitored", "hasFile")


class ArrError(Exception):
    code = None                               # the HTTP status, when the server answered with one


def clean_url(u) -> str:
    u = (u or "").strip().rstrip("/")
    if u and not re.match(r"https?://[^\s/]+", u, re.I):
        raise ArrError(f"“{u}” isn't an address: it should start with http:// or https://")
    return u


def clean_servers(new: list, old: list) -> list:
    """Servers as sent by the settings page, checked. An empty key keeps the saved one, but only for
    the same address: a key is never sent somewhere it wasn't entered for."""
    saved = {s["id"]: s for s in old}
    out = []
    for s in new:
        if s.get("type") not in KIND:
            raise ArrError("A server must be Radarr or Sonarr")
        url = clean_url(s.get("url"))
        if not url:
            raise ArrError("Give the server's address")
        was = saved.get(s.get("id")) or {}
        key = (s.get("key") or "").strip() or (was.get("key") if was.get("url") == url else "")
        if not key:
            raise ArrError(f"Give the API key for {url}")
        out.append({"id": was.get("id") or secrets.token_hex(4), "type": s["type"], "url": url, "key": key,
                    "name": (s.get("name") or "").strip() or s["type"].capitalize(), "link": clean_url(s.get("link"))})
    return out


def fetch(server: dict, path: str, timeout=60, **params):
    return call(server, "GET", path, None, timeout, **params)


def call(server: dict, method: str, path: str, body=None, timeout=30, **params):
    q = f"?{urllib.parse.urlencode(params)}" if params else ""
    req = urllib.request.Request(f"{server['url']}/api/v3/{path}{q}", method=method, data=None if body is None else json.dumps(body).encode(),
                                 headers={"X-Api-Key": server["key"], "Accept": "application/json", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            text = r.read()
            return json.loads(text) if text or method == "GET" else None
    except urllib.error.HTTPError as e:
        err = ArrError(f"{server['name']} said {e.code}" + (" (wrong API key?)" if e.code in (401, 403) else ""))
        err.code = e.code
        raise err
    except ValueError:
        raise ArrError(f"{server['name']} didn't send what Curator expected: is {server['url']} the right address?")
    except OSError as e:
        raise ArrError(f"{server['name']} didn't answer at {server['url']} ({getattr(e, 'reason', None) or e})")


def movie_file(server: dict, entry: dict, name: str, size: int) -> dict:
    """Radarr's record of a movie's file, only if it is exactly this one."""
    e = fetch(server, f"movie/{entry['id']}", 15)
    f = e.get("movieFile") or {}
    if not e.get("hasFile") or not f.get("id"):
        raise ArrError(f"{server['name']} doesn't know about this file. Use Refresh & Scan there first.")
    if tail(f.get("relativePath") or f.get("path"), 1) != name.lower() or f.get("size") != size:
        raise ArrError(f"{server['name']} has another file for this movie. Use Refresh & Scan there first.")
    return f


def episode_files(server: dict, entry: dict):
    """(is the show monitored, {file name, lower case: [(Sonarr's file record, [ids of the episodes in it])]})."""
    with ThreadPoolExecutor(3) as pool:
        show = pool.submit(fetch, server, f"series/{entry['id']}", 20)
        files = pool.submit(fetch, server, "episodefile", 30, seriesId=entry["id"])
        episodes = pool.submit(fetch, server, "episode", 30, seriesId=entry["id"]).result()
        show, files = show.result(), files.result()
    of = {}
    for e in episodes:
        if e.get("episodeFileId"):
            of.setdefault(e["episodeFileId"], []).append(e["id"])
    out = {}
    for f in files:
        out.setdefault(tail(f.get("relativePath") or f.get("path"), 1), []).append((f, of.get(f["id"], [])))
    return bool(show.get("monitored")), out


def replace_episodes(server: dict, files: list):
    """Delete these [(file id, episode ids)] and have Sonarr look for new ones. Returns (how many were deleted, what
    went wrong or None). The search is for the deleted ones, also when a later one couldn't be."""
    done, problem = 0, None
    ids = []
    for file_id, episodes in files:
        try:
            call(server, "DELETE", f"episodefile/{file_id}")
        except ArrError as e:
            problem = f"not every file was deleted: {e}"
            break
        done += 1
        ids += episodes
    if ids:
        try:
            call(server, "PUT", "episode/monitor", {"episodeIds": ids, "monitored": True})
            call(server, "POST", "command", {"name": "EpisodeSearch", "episodeIds": ids})
        except ArrError as e:
            problem = f"the search didn't start: {e}"
    return done, problem


def recycle_bin(server: dict) -> str:
    """The folder Radarr moves deleted files to; empty when it deletes them for good."""
    return fetch(server, "config/mediamanagement", 15).get("recycleBin") or ""


def replace_file(server: dict, entry: dict, file_id: int):
    """Delete the movie's file and have Radarr look for a new one. Radarr may stop monitoring a movie whose
    file is deleted, so that is switched on afterwards: it keeps looking when nothing is found right away.
    Raises ArrError with .deleted set when the file is gone but the search didn't start."""
    call(server, "DELETE", f"moviefile/{file_id}")
    try:
        call(server, "PUT", "movie/editor", {"movieIds": [entry["id"]], "monitored": True})
        call(server, "POST", "command", {"name": "MoviesSearch", "movieIds": [entry["id"]]})
    except ArrError as e:
        e.deleted = True
        raise


def removal(server: dict, entry: dict) -> dict | None:
    """A movie or show as the server has it now, with its unfinished downloads; None when it's gone there."""
    movie = server["type"] == "radarr"
    try:
        e = fetch(server, f"{LIST_PATH[server['type']]}/{entry['id']}", 15)
    except ArrError as x:
        if x.code == 404:
            return None
        raise
    downloads = {q.get("downloadId") or q["id"]: q for q in fetch(server, "queue/details", 15, **{"movieId" if movie else "seriesId": entry["id"]})}
    return {"id": e["id"], "path": e.get("path"), "size": e.get("sizeOnDisk") or (e.get("statistics") or {}).get("sizeOnDisk") or 0,
            "downloads": [{"id": q["id"], "title": q.get("title")} for q in downloads.values()]}


def remove(server: dict, now: dict, files: bool, exclude: bool):
    """Cancel the title's downloads and remove it from the server, with its folder if files."""
    def gone_is_fine(path, **params):
        try:
            call(server, "DELETE", path, None, 60, **params)
        except ArrError as e:
            if e.code != 404:
                raise
    for q in now["downloads"]:
        gone_is_fine(f"queue/{q['id']}", removeFromClient="true", blocklist="false")
    radarr = server["type"] == "radarr"
    gone_is_fine(f"{LIST_PATH[server['type']]}/{now['id']}", deleteFiles=str(files).lower(),
                 **{"addImportExclusion" if radarr else "addImportListExclusion": str(exclude).lower()})


def tail(path: str, n: int) -> str:
    return "/".join([p for p in (path or "").replace("\\", "/").split("/") if p][-n:]).lower()


def page_url(server: dict, entry: dict) -> str:
    base = server.get("link") or server["url"]
    return f"{base}/{'movie' if server['type'] == 'radarr' else 'series'}/{urllib.parse.quote(str(entry.get('titleSlug') or ''))}"


class Arrs:
    def __init__(self, cache_file: Path, servers):
        self.file = cache_file
        self.servers = servers                # -> the saved list of servers
        self.lock = threading.Lock()
        self.refreshing = False
        self.state = {}                       # server id -> {"t", "error", "entries"}
        self.maps = {}                        # server id -> lookup tables
        self.profiles = {}                    # server id -> (time, {profile id: name})
        try:
            for sid, s in json.loads(cache_file.read_text()).items():
                self._put(sid, s)
        except (OSError, ValueError, AttributeError):
            pass

    def _put(self, sid, state):
        maps = {"two": {}, "one": {}, "tmdb": {}, "imdb": {}, "tvdb": {}}
        for e in state.get("entries") or []:
            maps["two"].setdefault(tail(e.get("path"), 2), e)
            maps["one"].setdefault(tail(e.get("path"), 1), []).append(e)
            for k in ("tmdb", "imdb", "tvdb"):
                if e.get(k + "Id"):
                    maps[k].setdefault(str(e[k + "Id"]), e)
        self.state[sid], self.maps[sid] = state, maps

    # ------------------------------------------------------------ library lists
    def refresh(self):
        """Fetch every server's list. A server that fails keeps its last one."""
        with self.lock:
            if self.refreshing:
                return
            self.refreshing = True
        try:
            for s in self.servers():
                cur = self.state.get(s["id"]) or {}
                try:
                    entries = [{k: e.get(k) for k in KEEP if e.get(k) is not None} for e in fetch(s, LIST_PATH[s["type"]])]
                    self._put(s["id"], {"t": time.time(), "error": None, "entries": entries})
                except (ArrError, AttributeError, TypeError) as e:
                    self._put(s["id"], {**cur, "t": time.time(), "error": str(e)})
                    log.warning("%s: %s", s["name"], e)
            self._save()
        finally:
            self.refreshing = False

    def refresh_soon(self):
        threading.Thread(target=self.refresh, daemon=True, name="arr").start()

    def _save(self):
        ids = {s["id"] for s in self.servers()}
        try:
            tmp = self.file.with_suffix(".tmp")
            tmp.write_text(json.dumps({k: v for k, v in list(self.state.items()) if k in ids}))
            tmp.replace(self.file)
        except OSError as e:
            log.warning("Could not save the Radarr/Sonarr lists: %s", e)

    # ------------------------------------------------------------ matching
    def find(self, server, folder: str, ids: dict, shared=False):
        """(entry, same_folder) or (None, False). shared: the folder holds other video files too, so it
        only counts when it is exactly the entry's folder (a movie in two parts) and no id says otherwise."""
        m = self.maps.get(server["id"])
        if not m:
            return None, False

        def same_ids(e):
            pairs = [(str(ids[k]), str(e[k + "Id"])) for k in ("tmdb", "imdb", "tvdb") if ids.get(k) and e.get(k + "Id")]
            return all(a == b for a, b in pairs)
        e = m["two"].get(tail(folder, 2))
        if e and (not shared or same_ids(e)):
            return e, True
        if not shared:
            near = [e for e in m["one"].get(tail(folder, 1), []) if same_ids(e)]
            # The same folder name under another parent is another copy (one Radarr for HD, one for UHD).
            if len(near) == 1:
                return near[0], False
        for k in ("tmdb", "imdb", "tvdb"):
            e = m[k].get(str(ids.get(k) or ""))
            if e:
                return e, False
        return None, False

    def entries(self, kind: str, folder, ids: dict, shared=False) -> list:
        """[(server, entry, same_folder)], the ones for this very folder first."""
        out = []
        for s in self.servers():
            if KIND[s["type"]] == kind:
                e, same = self.find(s, folder, ids, shared)
                if e:
                    out.append((s, e, same))
        return sorted(out, key=lambda x: not x[2])

    def connected(self, kind: str) -> bool:
        """Is there a server for this kind whose list has been read?"""
        return any(KIND[s["type"]] == kind and (self.state.get(s["id"]) or {}).get("entries") is not None for s in self.servers())

    # ------------------------------------------------------------ one title
    def profile(self, server, pid):
        t, names = self.profiles.get(server["id"], (0, {}))
        if time.time() - t > 3600 or pid not in names:
            names = {p["id"]: p["name"] for p in fetch(server, "qualityprofile", 10)}
            self.profiles[server["id"]] = (time.time(), names)
        return names.get(pid)

    def describe(self, server, entry, same) -> dict:
        """One entry as the title page shows it, asked for anew; the saved copy when that fails."""
        out = {"server": server["name"], "type": server["type"], "url": page_url(server, entry), "same_folder": same,
               "title": entry.get("title"), "monitored": entry.get("monitored"), "has_file": entry.get("hasFile"),
               "id": server["id"], "path": entry.get("path"), "error": None, "queue": []}
        movie = server["type"] == "radarr"
        try:
            with ThreadPoolExecutor(2) as pool:
                queue = pool.submit(fetch, server, "queue/details", 10, **({"movieId": entry["id"]} if movie else {"seriesId": entry["id"]}))
                e = fetch(server, f"{LIST_PATH[server['type']]}/{entry['id']}", 10)
                queue = queue.result()
            out.update(monitored=e.get("monitored"), status=e.get("status"), added=e.get("added"), path=e.get("path"),
                       overview=e.get("overview"), ratings=ratings(e.get("ratings")), trailer=e.get("youTubeTrailerId"),
                       certification=e.get("certification"), profile=self.profile(server, e.get("qualityProfileId")))
            if movie:
                f = e.get("movieFile") or {}
                out.update(has_file=e.get("hasFile"), size=f.get("size"), file_added=f.get("dateAdded"), edition=f.get("edition") or None,
                           quality=((f.get("quality") or {}).get("quality") or {}).get("name"), group=f.get("releaseGroup"),
                           upgradable=f.get("qualityCutoffNotMet"), file=f.get("relativePath"), available=e.get("isAvailable"))
            else:
                st = e.get("statistics") or {}
                out.update(size=st.get("sizeOnDisk"), files=st.get("episodeFileCount"), wanted=st.get("episodeCount"),
                           total=st.get("totalEpisodeCount"), next_airing=e.get("nextAiring"), network=e.get("network"),
                           seasons={x["seasonNumber"]: {"monitored": x.get("monitored"), "files": (x.get("statistics") or {}).get("episodeFileCount"),
                                                        "wanted": (x.get("statistics") or {}).get("episodeCount"),
                                                        "total": (x.get("statistics") or {}).get("totalEpisodeCount")}
                                    for x in e.get("seasons") or []})
            out["queue"] = [{"title": q.get("title"), "status": q.get("trackedDownloadState") or q.get("status"),
                             "percent": round(100 * (1 - (q.get("sizeleft") or 0) / q["size"])) if q.get("size") else None,
                             "left": q.get("timeleft"),
                             "warning": next((m for x in q.get("statusMessages") or [] for m in x.get("messages") or []), None)
                             } for q in queue][:20]
        except ArrError as e:
            out["error"] = str(e)
        return out

    def episodes(self, folder, ids: dict, shared=False) -> dict | None:
        """(season, episode) -> Sonarr's episode, for the first Sonarr that has the show."""
        for s, e, _ in self.entries("show", folder, ids):
            return {(x["seasonNumber"], x["episodeNumber"]): x for x in fetch(s, "episode", 20, seriesId=e["id"])}
        return None

    def view(self) -> list:
        """The servers for the settings page: keys left out."""
        out = []
        for s in self.servers():
            st = self.state.get(s["id"]) or {}
            out.append({**{k: s.get(k) for k in ("id", "type", "name", "url", "link")}, "key_set": bool(s.get("key")),
                        "count": len(st["entries"]) if st.get("entries") is not None else None, "error": st.get("error")})
        return out


def ratings(r) -> list:
    """[[source, text]] from Radarr's ratings per site, or Sonarr's single one."""
    r = r or {}
    if "value" in r:
        return [["TVDB", f"{r['value']:.1f}"]] if r.get("value") else []
    out = []
    for k, label, show in (("imdb", "IMDb", "{:.1f}"), ("rottenTomatoes", "Rotten Tomatoes", "{:.0f}%"),
                           ("metacritic", "Metacritic", "{:.0f}"), ("trakt", "Trakt", "{:.1f}")):
        v = (r.get(k) or {}).get("value")
        if v:
            out.append([label, show.format(v)])
    return out
