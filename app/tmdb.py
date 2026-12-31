"""A small TMDB client: search, details with credits and images, and picking a match."""

import difflib
import json
import re
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

API = "https://api.themoviedb.org/3"
IMG = "https://image.tmdb.org/t/p/"
CACHE_DAYS = 7


class TMDBError(Exception):
    pass


class TMDB:
    def __init__(self, key_fn, lang_fn, cache_dir: Path):
        self.key_fn = key_fn          # -> current API key (v3 key or v4 read token)
        self.lang_fn = lang_fn        # -> e.g. "en-US"
        self.cache_dir = cache_dir
        self.lock = threading.Lock()
        self.last = 0.0

    # ------------------------------------------------------------ http
    def get(self, path: str, fresh=False, **params):
        key = (self.key_fn() or "").strip()
        if not key:
            raise TMDBError("No TMDB API key: add one in Settings.")
        params = {k: v for k, v in params.items() if v not in (None, "")}
        params.setdefault("language", self.lang_fn())
        headers = {"Accept": "application/json", "User-Agent": "Curator"}
        if len(key) > 40:  # v4 "API Read Access Token"
            headers["Authorization"] = "Bearer " + key
        else:
            params["api_key"] = key
        url = f"{API}{path}?{urllib.parse.urlencode(sorted(params.items()))}"
        cache = self.cache_dir / (re.sub(r"[^\w.-]+", "_", url.replace(key, ""))[:180] + ".json")
        try:
            if not fresh and time.time() - cache.stat().st_mtime < CACHE_DAYS * 86400:
                return json.loads(cache.read_text())
        except (OSError, ValueError):
            pass
        for attempt in range(4):
            with self.lock:  # stay well under TMDB's ~40 requests/second
                wait = self.last + 0.05 - time.time()
                if wait > 0:
                    time.sleep(wait)
                self.last = time.time()
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=20) as r:
                    data = json.loads(r.read())
                break
            except urllib.error.HTTPError as e:
                if e.code == 429 and attempt < 3:
                    time.sleep(float(e.headers.get("Retry-After") or 2))
                    continue
                if e.code == 401:
                    raise TMDBError("TMDB rejected the API key.")
                if e.code == 404:
                    raise TMDBError("Not found on TMDB.")
                raise TMDBError(f"TMDB answered {e.code}.")
            except (urllib.error.URLError, OSError, ValueError) as e:
                if attempt < 3:
                    time.sleep(1 + attempt)
                    continue
                raise TMDBError(f"Couldn't reach TMDB: {e}")
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps(data))
        except OSError:
            pass
        return data

    def lang_short(self):
        return self.lang_fn().split("-")[0]

    # ------------------------------------------------------------ lookups
    def search(self, kind: str, query: str, year=None):
        if kind == "movie":
            res = self.get("/search/movie", query=query, year=year, include_adult="false").get("results", [])
            if not res and year:
                res = self.get("/search/movie", query=query, include_adult="false").get("results", [])
        else:
            res = self.get("/search/tv", query=query, first_air_date_year=year).get("results", [])
            if not res and year:
                res = self.get("/search/tv", query=query).get("results", [])
        return [summary(kind, r) for r in res[:10]]

    def find_external(self, kind: str, ids: dict):
        """TMDB id from an IMDb or TVDB id."""
        for src, key in (("imdb", "imdb_id"), ("tvdb", "tvdb_id")):
            if ids.get(src):
                r = self.get(f"/find/{ids[src]}", external_source=key)
                hits = r.get("movie_results" if kind == "movie" else "tv_results") or []
                if hits:
                    return hits[0]["id"]
        return None

    def details(self, kind: str, tmdb_id, fresh=False):
        img_langs = f"{self.lang_short()},en,null"
        if kind == "movie":
            return self.get(f"/movie/{tmdb_id}", fresh=fresh, append_to_response="credits,images,release_dates,external_ids",
                            include_image_language=img_langs)
        return self.get(f"/tv/{tmdb_id}", fresh=fresh, append_to_response="aggregate_credits,credits,images,content_ratings,external_ids",
                        include_image_language=img_langs)

    def season(self, tmdb_id, number: int, fresh=False):
        return self.get(f"/tv/{tmdb_id}/season/{number}", fresh=fresh, append_to_response="images",
                        include_image_language=f"{self.lang_short()},en,null")

    # ------------------------------------------------------------ matching
    def match(self, kind: str, title: str, year, ids: dict):
        """(tmdb_id, candidates, sure). sure=False means a person should pick."""
        if ids.get("tmdb"):
            return int(ids["tmdb"]), [], True
        ext = self.find_external(kind, ids) if (ids.get("imdb") or ids.get("tvdb")) else None
        if ext:
            return ext, [], True
        if not title:
            return None, [], False
        cands = self.search(kind, title, year)
        for c in cands:
            c["score"] = score(title, year, c)
        cands.sort(key=lambda c: c["score"], reverse=True)
        if not cands:
            return None, [], False
        best = cands[0]
        runner = cands[1]["score"] if len(cands) > 1 else 0
        sure = best["score"] >= 0.92 and (best["score"] - runner >= 0.08 or (year and best["year"] == year))
        return (best["id"] if sure else None), cands[:6], sure


def summary(kind, r):
    date = r.get("release_date") if kind == "movie" else r.get("first_air_date")
    return {
        "id": r["id"],
        "title": r.get("title") or r.get("name") or "",
        "original_title": r.get("original_title") or r.get("original_name") or "",
        "year": int(date[:4]) if date and date[:4].isdigit() else None,
        "overview": (r.get("overview") or "")[:400],
        "poster": IMG + "w185" + r["poster_path"] if r.get("poster_path") else None,
        "popularity": r.get("popularity") or 0,
    }


def norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    s = s.replace("&", " and ")
    s = re.sub(r"^(the|a|an) ", "", re.sub(r"[^a-z0-9]+", " ", s).strip())
    return s


def score(title, year, c) -> float:
    t = norm(title)
    sim = max(difflib.SequenceMatcher(None, t, norm(c["title"])).ratio(),
              difflib.SequenceMatcher(None, t, norm(c["original_title"])).ratio())
    if year and c["year"]:
        diff = abs(year - c["year"])
        sim += 0.08 if diff == 0 else (0.02 if diff == 1 else -0.25)
    elif year and not c["year"]:
        sim -= 0.1
    sim += min(c["popularity"], 50) / 2000  # tie-break toward the better-known title
    return round(min(sim, 1.1), 3)


def pick_image(images: list, prefer_lang: str, textless: bool = False):
    """Best image from a TMDB images list: preferred language first (or no text, for fanart), then votes."""
    if not images:
        return None

    def rank(im):
        lang = im.get("iso_639_1")
        if textless:
            lr = 0 if lang is None else (1 if lang == prefer_lang else 2)
        else:
            lr = 0 if lang == prefer_lang else (1 if lang == "en" else (2 if lang is None else 3))
        return (lr, -(im.get("vote_average") or 0), -(im.get("vote_count") or 0), -(im.get("width") or 0))

    return sorted(images, key=rank)[0]


def image_url(path: str, size: str = "original"):
    return IMG + size + path if path else None
