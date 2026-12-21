"""Music: artist folders, album covers and artist images.

Layout (what Lidarr makes, and what Plex, Jellyfin and Kodi read):

  <artist>/                  folder.jpg (artist photo)  fanart.jpg  logo.png
  <artist>/<album (year)>/   cover.jpg  (or albumart.jpg, folder.jpg, front.jpg: any of them counts)

Curator doesn't write music .nfo files or touch the audio files' tags.

Where things come from:
  - Which artist / album a folder is: Lidarr's MusicBrainz ids when Lidarr is set up,
    otherwise a MusicBrainz search (https://musicbrainz.org, at most one request a second).
  - Album covers: the Cover Art Archive (https://coverartarchive.org), then fanart.tv.
  - Artist photo, background and logo: fanart.tv (needs a free personal API key).
"""

import json
import logging
import re
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .library import first, images_in, is_image, list_dir

log = logging.getLogger("uvicorn.error")

AUDIO_EXTS = {".mp3", ".flac", ".m4a", ".m4p", ".m4b", ".aac", ".ogg", ".oga", ".opus", ".wav", ".wma",
              ".aiff", ".aif", ".ape", ".wv", ".mka", ".alac", ".dsf"}
DISC_DIR_RE = re.compile(r"^(?:cd|disc|disk|dvd|side)[\s._-]*\w{1,3}$", re.I)
ALBUM_YEAR_RE = re.compile(r"\s*[\(\[]((?:19|20)\d{2})[\)\]]\s*$")

ARTIST_ART = {
    "poster": ["folder", "artist", "poster", "thumb"],     # the artist photo (Plex/Jellyfin/Kodi: folder.jpg)
    "fanart": ["fanart", "backdrop", "background"],
    "logo": ["logo", "clearlogo"],
}
ARTIST_DEFAULT = {"poster": "folder", "fanart": "fanart", "logo": "logo"}
COVER_NAMES = ["cover", "folder", "albumart", "front", "album"]
COVER_DEFAULT = "cover"
# Folders that hold albums by many artists (Lidarr's "Various Artists", soundtracks…): MusicBrainz's special
# "Various Artists" artist, which has no photo or logo of its own, so only album covers apply.
VARIOUS_ARTISTS = "89ad4ac3-39f7-470e-963a-56509c546377"
VARIOUS_RE = re.compile(r"^(?:various(?: artists)?|va|compilations?|soundtracks?|ost|mixed)$", re.I)


class MusicError(Exception):
    pass


# ------------------------------------------------------------------ scanning
def is_audio(p: Path) -> bool:
    return p.suffix.lower() in AUDIO_EXTS and not p.name.startswith("._")


def _audio_count(d: Path, depth=0) -> int:
    n = 0
    for e in list_dir(d):
        if e.is_file() and is_audio(e):
            n += 1
        elif e.is_dir() and depth == 0 and DISC_DIR_RE.match(e.name):   # CD1/, Disc 2/
            n += _audio_count(e, 1)
    return n


def album_guess(name: str):
    m = ALBUM_YEAR_RE.search(name)
    if m:
        return name[:m.start()].strip(), int(m.group(1))
    return name.strip(), None


def scan_music(root: Path) -> list:
    """One item per artist folder directly under root."""
    out = []
    for d in sorted(list_dir(root), key=lambda e: e.name.lower()):
        if d.is_dir() and not d.name.startswith("."):
            it = make_artist(d, root)
            if it["albums"] or it["loose_tracks"]:
                out.append(it)
    return out


def make_artist(d: Path, root: Path) -> dict:
    rel = d.relative_to(root).as_posix()
    broken = []
    imgs = images_in(d)
    albums = []
    loose = 0
    for e in sorted(list_dir(d), key=lambda e: e.name.lower()):
        if e.is_file() and is_audio(e):
            loose += 1
        elif e.is_dir() and not e.name.startswith("."):
            n = _audio_count(e)
            if not n:
                continue
            title, year = album_guess(e.name)
            albums.append({"path": e.relative_to(root).as_posix(), "name": e.name, "title": title, "year": year,
                           "tracks": n, "has_cover": bool(first(images_in(e), COVER_NAMES, broken, root))})
    return {
        "id": "artist:" + rel,
        "kind": "artist",
        "category": "",
        "name": d.name,
        "file": rel,
        "guess_title": d.name,
        "guess_year": None,
        "ids": {},
        "albums": albums,
        "loose_tracks": loose,
        "various": bool(VARIOUS_RE.match(d.name.strip())),
        "has": {
            "poster": bool(first(imgs, ARTIST_ART["poster"], broken, root)),
            "fanart": bool(first(imgs, ARTIST_ART["fanart"], broken, root)),
            "logo": bool(first(imgs, ARTIST_ART["logo"], broken, root)),
            "covers": sum(a["has_cover"] for a in albums),
        },
        "broken": broken,
    }


def art_path(root: Path, item: dict, kind: str):
    if kind.startswith("album"):
        i = int(kind[5:])
        if i >= len(item["albums"]):
            return None
        return first(images_in(root / item["albums"][i]["path"]), COVER_NAMES)
    return first(images_in(root / item["file"]), ARTIST_ART[kind])


def missing(it) -> list:
    h = it["has"]
    out = [] if it.get("various") else [{"poster": "artist photo", "fanart": "fanart", "logo": "logo"}[k]
                                         for k in ("poster", "fanart", "logo") if not h[k]]
    if h["covers"] < len(it["albums"]):
        out.append("album covers")
    if it.get("broken"):
        out.append("broken files")
    return out


# ------------------------------------------------------------------ names
def norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    s = s.replace("&", " and ").replace("+", " and ")
    s = re.sub(r"[^a-z0-9]+", " ", s).strip()
    return re.sub(r"^the ", "", s)


def same_name(folder: str, name: str) -> bool:
    """Folder names lose characters a file system can't hold: "AC_DC" and "AC+DC" are both AC/DC."""
    a, b = norm(folder), norm(name)
    return a == b or a.replace(" ", "") == b.replace(" ", "") or a.replace(" and ", " ").replace(" ", "") == b.replace(" and ", " ").replace(" ", "")


# ------------------------------------------------------------------ http with a file cache
class Http:
    def __init__(self, cache_dir: Path, min_gap: float, user_agent: str, cache_days: float = 7):
        self.cache_dir = cache_dir
        self.min_gap = min_gap
        self.ua = user_agent
        self.cache_days = cache_days
        self.lock = threading.Lock()
        self.last = 0.0

    def get_json(self, url: str, headers=None, cache=True, secret: str = ""):
        cf = self.cache_dir / (re.sub(r"[^\w.-]+", "_", url.replace(secret, "") if secret else url)[:180] + ".json")
        if cache:
            try:
                if time.time() - cf.stat().st_mtime < self.cache_days * 86400:
                    return json.loads(cf.read_text())
            except (OSError, ValueError):
                pass
        h = {"Accept": "application/json", "User-Agent": self.ua, **(headers or {})}
        tries = 6
        for attempt in range(tries):
            with self.lock:
                wait = self.last + self.min_gap - time.time()
                if wait > 0:
                    time.sleep(wait)
                self.last = time.time()
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=30) as r:
                    data = json.loads(r.read())
                break
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    data = None
                    break
                if e.code in (429, 502, 503) and attempt < tries - 1:
                    # MusicBrainz answers 503 when its per-address limit is exceeded: back off and keep everyone waiting
                    pause = float(e.headers.get("Retry-After") or 0) or min(2 ** attempt * 1.5, 30)
                    with self.lock:
                        self.last = time.time() + pause - self.min_gap
                    time.sleep(pause)
                    continue
                if e.code in (401, 403):
                    raise MusicError("the API key was rejected")
                raise MusicError(f"answered {e.code}")
            except (urllib.error.URLError, OSError, ValueError) as e:
                if attempt < tries - 1:
                    time.sleep(1 + attempt)
                    continue
                raise MusicError(f"couldn't be reached: {e}")
        if cache:
            try:
                self.cache_dir.mkdir(parents=True, exist_ok=True)
                cf.write_text(json.dumps(data))
            except OSError:
                pass
        return data


# ------------------------------------------------------------------ the services
class MusicSources:
    def __init__(self, cache_dir: Path, setting, user_agent: str):
        self.setting = setting
        self.mb = Http(cache_dir / "musicbrainz", 1.1, user_agent, cache_days=30)   # MusicBrainz: 1 request/s
        self.web = Http(cache_dir / "music", 0.1, user_agent, cache_days=7)
        self.lidarr_http = Http(cache_dir / "lidarr", 0.0, user_agent, cache_days=0)
        self._lidarr = {"t": 0, "artists": None}

    # ---- MusicBrainz
    def mb_get(self, path: str, **q):
        q["fmt"] = "json"
        try:
            return self.mb.get_json(f"https://musicbrainz.org/ws/2/{path}?{urllib.parse.urlencode(q)}") or {}
        except MusicError as e:
            raise MusicError(f"MusicBrainz {e}")

    def search_artists(self, name: str) -> list:
        q = name.replace("_", " ")
        r = self.mb_get("artist", query=f'artist:"{q}" OR alias:"{q}"', limit=8)
        out = []
        for a in r.get("artists", []):
            life = a.get("life-span") or {}
            bits = [a.get("type"), a.get("country"), a.get("disambiguation")]
            out.append({"id": a["id"], "title": a.get("name"), "year": int(life["begin"][:4]) if (life.get("begin") or "")[:4].isdigit() else None,
                        "original_title": a.get("sort-name"), "overview": " · ".join(b for b in bits if b),
                        "score": round((a.get("score") or 0) / 100, 2), "poster": None})
        return out

    def artist(self, mbid: str) -> dict:
        return self.mb_get(f"artist/{mbid}")

    def match_artist(self, folder: str):
        """(mbid, name, candidates, sure)."""
        cands = self.search_artists(folder)
        exact = [c for c in cands if same_name(folder, c["title"]) or same_name(folder, c.get("original_title") or "")]
        if exact and (len(exact) == 1 or (exact[0]["score"] >= 1 and exact[1]["score"] <= 0.85)):
            return exact[0]["id"], exact[0]["title"], cands[:6], True
        return None, None, cands[:6], False

    def find_release_group(self, artist_mbid: str, title: str, year=None):
        t = re.sub(r"\s*\[\d+\]$", "", title).replace('"', "")      # Lidarr's duplicate marker: "Title [2426]"
        title = t
        r = self.mb_get("release-group", query=f'releasegroup:"{t}" AND arid:{artist_mbid}', limit=10)
        hits = [g for g in r.get("release-groups", []) if norm(g.get("title")) == norm(title)]
        if year:
            same_year = [g for g in hits if (g.get("first-release-date") or "")[:4] == str(year)]
            hits = same_year or hits
        # Prefer albums over singles of the same name, then MusicBrainz's own ranking.
        hits.sort(key=lambda g: (g.get("primary-type") != "Album", -(g.get("score") or 0)))
        return hits[0]["id"] if hits else None

    # ---- Cover Art Archive
    def caa_covers(self, rgid: str) -> list:
        try:
            r = self.web.get_json(f"https://coverartarchive.org/release-group/{rgid}") or {}
        except MusicError as e:
            raise MusicError(f"Cover Art Archive {e}")
        out = []
        for im in r.get("images", []):
            if not im.get("front") and "Front" not in (im.get("types") or []):
                continue
            th = im.get("thumbnails") or {}
            out.append({"url": th.get("1200") or th.get("large") or im.get("image"), "full": im.get("image"),
                        "thumb": th.get("500") or th.get("small") or im.get("image"), "source": "Cover Art Archive",
                        "likes": 0})
        return [x for x in out if x["url"]]

    # ---- fanart.tv
    def fanart(self, mbid: str) -> dict:
        key = (self.setting("fanart_key") or "").strip()
        if not key:
            return {}
        try:
            return self.web.get_json(f"https://webservice.fanart.tv/v3/music/{mbid}?api_key={key}", secret=key) or {}
        except MusicError as e:
            raise MusicError(f"fanart.tv {e}")

    @staticmethod
    def fanart_list(fa: dict, kind: str, rgid: str | None = None) -> list:
        if kind == "cover":
            imgs = ((fa.get("albums") or {}).get(rgid) or {}).get("albumcover") or []
        else:
            keys = {"poster": ["artistthumb"], "fanart": ["artistbackground"], "logo": ["hdmusiclogo", "musiclogo"]}[kind]
            imgs = [dict(i, _rank=n) for n, k in enumerate(keys) for i in (fa.get(k) or [])]
        imgs = sorted(imgs, key=lambda i: (i.get("_rank", 0), -int(i.get("likes") or 0)))
        return [{"url": i["url"], "full": i["url"], "thumb": i["url"].replace("/fanart/", "/preview/"),
                 "source": "fanart.tv", "likes": int(i.get("likes") or 0)} for i in imgs if i.get("url")]

    # ---- Lidarr
    def lidarr(self, path: str, **q):
        url = (self.setting("lidarr_url") or "").strip().rstrip("/")
        key = (self.setting("lidarr_key") or "").strip()
        if not url or not key:
            return None
        try:
            return self.lidarr_http.get_json(f"{url}/api/v1/{path}" + (f"?{urllib.parse.urlencode(q)}" if q else ""),
                                             headers={"X-Api-Key": key}, cache=False)
        except MusicError as e:
            raise MusicError(f"Lidarr {e}")

    def lidarr_artist(self, folder: str):
        """Lidarr's artist record whose folder has this name, or None."""
        if time.time() - self._lidarr["t"] > 600 or self._lidarr["artists"] is None:
            arts = self.lidarr("artist")
            if arts is None:
                return None
            self._lidarr = {"t": time.time(), "artists": {Path(a.get("path") or "").name: a for a in arts}}
        return self._lidarr["artists"].get(folder)

    def lidarr_albums(self, la: dict) -> dict:
        """album folder name -> release group MBID, from the files Lidarr has imported."""
        files = self.lidarr("trackfile", artistId=la["id"]) or []
        albums = {a["id"]: a.get("foreignAlbumId") for a in (self.lidarr("album", artistId=la["id"]) or [])}
        base = (la.get("path") or "").rstrip("/") + "/"
        out = {}
        for f in files:
            p = f.get("path") or ""
            if p.startswith(base) and f.get("albumId") in albums:
                folder = p[len(base):].split("/")[0]
                if "/" in p[len(base):]:
                    out.setdefault(folder, albums[f["albumId"]])
        return out


# ------------------------------------------------------------------ writing
def album_rgids(src: MusicSources, it: dict, mbid: str, known: dict, la: dict | None, log_lines: list) -> dict:
    """album path -> release group MBID (or None). known: what earlier runs found."""
    out = dict(known)
    try:
        from_lidarr = src.lidarr_albums(la) if la else {}
    except MusicError as e:
        log_lines.append(str(e))
        from_lidarr = {}
    failures = 0
    for a in it["albums"]:
        if out.get(a["path"]):
            continue
        rg = from_lidarr.get(a["name"])
        if not rg and failures < 3:   # MusicBrainz down or overloaded: don't spend minutes per album
            try:
                rg = src.find_release_group(mbid, a["title"], a["year"])
            except MusicError as e:
                failures += 1
                log_lines.append(f"{a['name']}: {e}; will try again next time")
                continue
            if not rg:
                log_lines.append(f"Couldn't identify the album “{a['name']}” on MusicBrainz")
        out[a["path"]] = rg
    return out


def write_artist(src: MusicSources, root: Path, it: dict, mbid: str, rgids: dict, replace: bool, put_image, log_lines: list):
    """Artist images from fanart.tv, then a cover for every album that needs one."""
    folder = root / it["file"]
    fa = {}
    try:
        fa = src.fanart(mbid)
    except MusicError as e:
        log_lines.append(str(e))
    if not (src.setting("fanart_key") or "").strip() and not it.get("various"):
        log_lines.append("No artist images: add a fanart.tv API key in Settings")
    for kind in (() if it.get("various") else ("poster", "fanart", "logo")):
        opts = src.fanart_list(fa, kind)
        if opts:
            put_image(opts[0]["url"], folder, ARTIST_ART[kind], ARTIST_DEFAULT[kind], replace, log_lines)
    for a in it["albums"]:
        if a["has_cover"] and not replace:
            continue
        rg = rgids.get(a["path"])
        if not rg:
            continue
        opts = []
        try:
            opts = src.caa_covers(rg)
        except MusicError as e:
            log_lines.append(f"{a['name']}: {e}")
        opts = opts or src.fanart_list(fa, "cover", rg)
        if not opts:
            log_lines.append(f"No cover found for “{a['name']}”")
            continue
        before = len(log_lines)
        if put_image(opts[0]["url"], root / a["path"], COVER_NAMES, COVER_DEFAULT, replace, log_lines):
            log_lines[-1] = f"{a['name']}: {log_lines[-1]}"
        elif len(log_lines) > before:
            log_lines[-1] = f"{a['name']}: {log_lines[-1]}"
