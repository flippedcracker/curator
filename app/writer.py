"""Write Kodi-style .nfo files and artwork next to the media.

File names (what Kodi, Jellyfin, Plex's local-media agent, Emby and BackScore read):

  Movie in its own folder:  <stem>.nfo  poster.jpg  fanart.jpg  clearlogo.png
  Movies sharing a folder:  <stem>.nfo  <stem>-poster.jpg  <stem>-fanart.jpg  <stem>-clearlogo.png
  Show folder:              tvshow.nfo  poster.jpg  fanart.jpg  clearlogo.png
                            season01-poster.jpg ... season-specials-poster.jpg
  Episode:                  <stem>.nfo  <stem>-thumb.jpg

Existing files are left alone unless replace=True. Every write goes to a
temporary file first and is then renamed, so a half-written file never appears.
"""

import logging
import os
import time
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

from .library import is_image, nfo_ok
from .tmdb import image_url, pick_image

log = logging.getLogger("uvicorn.error")
PUID = os.environ.get("PUID")
PGID = os.environ.get("PGID")
EXISTING_IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp")


def _own(p: Path):
    if PUID and PGID:
        try:
            os.chown(p, int(PUID), int(PGID))
        except OSError:
            pass


def _atomic_write(dest: Path, data: bytes):
    tmp = dest.with_name(f".{dest.name}.curator-tmp")
    tmp.write_bytes(data)
    os.chmod(tmp, 0o664)
    _own(tmp)
    tmp.replace(dest)


def _exists_any_ext(dest: Path) -> bool:
    """A real image is already there under this name (any extension). Broken files don't count."""
    return any(dest.with_suffix(x).exists() and is_image(dest.with_suffix(x)) for x in EXISTING_IMAGE_EXTS)


def is_image_bytes(b: bytes) -> bool:
    return (b[:3] == b"\xff\xd8\xff" or b[:8] == b"\x89PNG\r\n\x1a\n"
            or (b[:4] == b"RIFF" and b[8:12] == b"WEBP") or b[:4] == b"GIF8")


def download(url: str, dest: Path, replace: bool, log_list: list) -> bool:
    if not url:
        return False
    if not replace and _exists_any_ext(dest):
        return False
    req = urllib.request.Request(url, headers={"User-Agent": "Curator"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                data = r.read()
            break
        except OSError as e:
            if attempt == 2:
                log_list.append(f"Couldn't download {dest.name}: {e}")
                return False
            time.sleep(1 + attempt)
    if len(data) < 1000:
        log_list.append(f"Skipped {dest.name}: the download was empty")
        return False
    if not is_image_bytes(data):
        log_list.append(f"Skipped {dest.name}: the download wasn't an image")
        return False
    fixed = dest.exists() and not is_image(dest)
    for x in EXISTING_IMAGE_EXTS:  # don't leave poster.png (old, or broken) beside a new poster.jpg
        other = dest.with_suffix(x)
        if other != dest and other.exists() and (replace or not is_image(other)):
            other.unlink()
            fixed = fixed or not replace
    _atomic_write(dest, data)
    log_list.append(f"{'Replaced broken' if fixed else 'Wrote'} {dest.name}")
    return True


def write_xml(dest: Path, root: ET.Element, replace: bool, log_list: list) -> bool:
    if nfo_ok(dest) and not replace:
        return False
    ET.indent(root, "  ")
    body = ET.tostring(root, encoding="unicode")
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    text = (f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            f"<!--created on {stamp} by Curator-->\n{body}\n")
    _atomic_write(dest, text.encode("utf-8"))
    log_list.append(f"Wrote {dest.name}")
    return True


# ------------------------------------------------------------------ xml helpers
def sub(parent, tag, text=None, **attrs):
    el = ET.SubElement(parent, tag, {k: str(v) for k, v in attrs.items() if v is not None})
    if text not in (None, ""):
        el.text = str(text)
    return el


def add_ratings(root, d):
    if d.get("vote_count"):
        rs = sub(root, "ratings")
        r = sub(rs, "rating", name="themoviedb", max="10", default="true")
        sub(r, "value", round(d.get("vote_average") or 0, 1))
        sub(r, "votes", d.get("vote_count"))


def add_ids(root, ids: dict):
    first = True
    for t in ("tmdb", "imdb", "tvdb"):
        if ids.get(t):
            sub(root, "uniqueid", ids[t], type=t, default="true" if first else "false")
            first = False


def add_actors(root, cast, limit=30):
    for i, a in enumerate(cast[:limit]):
        el = sub(root, "actor")
        sub(el, "name", a.get("name"))
        role = a.get("character") or ", ".join(r.get("character", "") for r in a.get("roles", [])[:2] if r.get("character"))
        sub(el, "role", role)
        sub(el, "order", i)
        if a.get("profile_path"):
            sub(el, "thumb", image_url(a["profile_path"], "h632"))
        sub(el, "tmdbid", a.get("id"))


def crew(credits, jobs):
    return [c["name"] for c in (credits or {}).get("crew", []) if c.get("job") in jobs]


def movie_certification(d, country="US"):
    for r in (d.get("release_dates") or {}).get("results", []):
        if r.get("iso_3166_1") == country:
            for x in r.get("release_dates", []):
                if x.get("certification"):
                    return x["certification"]
    return None


def tv_certification(d, country="US"):
    for r in (d.get("content_ratings") or {}).get("results", []):
        if r.get("iso_3166_1") == country and r.get("rating"):
            return r["rating"]
    return None


def png_logos(imgs):
    """Clear logos must be PNG (TMDB also has SVGs, which players don't read)."""
    return [x for x in imgs.get("logos", []) if x.get("file_path", "").lower().endswith(".png")]


# ------------------------------------------------------------------ movies
def movie_nfo(d: dict, lang: str) -> ET.Element:
    root = ET.Element("movie")
    sub(root, "title", d.get("title"))
    sub(root, "originaltitle", d.get("original_title"))
    year = (d.get("release_date") or "")[:4]
    sub(root, "year", year)
    add_ratings(root, d)
    sub(root, "plot", d.get("overview"))
    sub(root, "outline", d.get("overview"))
    sub(root, "tagline", d.get("tagline"))
    sub(root, "runtime", d.get("runtime"))
    imgs = d.get("images") or {}
    p = pick_image(imgs.get("posters"), lang)
    if p:
        sub(root, "thumb", image_url(p["file_path"]), aspect="poster")
    lg = pick_image(png_logos(imgs), lang)
    if lg:
        sub(root, "thumb", image_url(lg["file_path"]), aspect="clearlogo")
    f = pick_image(imgs.get("backdrops"), lang, textless=True)
    if f:
        fa = sub(root, "fanart")
        sub(fa, "thumb", image_url(f["file_path"]))
    sub(root, "mpaa", movie_certification(d))
    ext = d.get("external_ids") or {}
    add_ids(root, {"tmdb": d.get("id"), "imdb": d.get("imdb_id") or ext.get("imdb_id")})
    for g in d.get("genres", []):
        sub(root, "genre", g["name"])
    for c in d.get("production_countries", []):
        sub(root, "country", c["name"])
    if d.get("belongs_to_collection"):
        s = sub(root, "set")
        sub(s, "name", d["belongs_to_collection"].get("name"))
    for w in crew(d.get("credits"), {"Screenplay", "Writer", "Story", "Novel"}):
        sub(root, "credits", w)
    for x in crew(d.get("credits"), {"Director"}):
        sub(root, "director", x)
    sub(root, "premiered", d.get("release_date"))
    for s in d.get("production_companies", [])[:3]:
        sub(root, "studio", s["name"])
    add_actors(root, (d.get("credits") or {}).get("cast", []))
    return root


def write_movie(video: Path, own_folder: bool, d: dict, lang: str, replace: bool) -> list:
    out = []
    stem, folder = video.stem, video.parent
    write_xml(folder / f"{stem}.nfo", movie_nfo(d, lang), replace, out)
    imgs = d.get("images") or {}
    names = ({"poster": "poster", "fanart": "fanart", "logo": "clearlogo"} if own_folder else
             {"poster": f"{stem}-poster", "fanart": f"{stem}-fanart", "logo": f"{stem}-clearlogo"})
    p = pick_image(imgs.get("posters"), lang)
    if p:
        download(image_url(p["file_path"]), folder / f"{names['poster']}.jpg", replace, out)
    f = pick_image(imgs.get("backdrops"), lang, textless=True)
    if f:
        download(image_url(f["file_path"]), folder / f"{names['fanart']}.jpg", replace, out)
    lg = pick_image(png_logos(imgs), lang)
    if lg:
        download(image_url(lg["file_path"]), folder / f"{names['logo']}.png", replace, out)
    return out


# ------------------------------------------------------------------ TV
def tvshow_nfo(d: dict, lang: str) -> ET.Element:
    root = ET.Element("tvshow")
    sub(root, "title", d.get("name"))
    sub(root, "originaltitle", d.get("original_name"))
    sub(root, "showtitle", d.get("name"))
    sub(root, "year", (d.get("first_air_date") or "")[:4])
    add_ratings(root, d)
    sub(root, "plot", d.get("overview"))
    sub(root, "outline", d.get("overview"))
    sub(root, "tagline", d.get("tagline"))
    imgs = d.get("images") or {}
    p = pick_image(imgs.get("posters"), lang)
    if p:
        sub(root, "thumb", image_url(p["file_path"]), aspect="poster")
    lg = pick_image(png_logos(imgs), lang)
    if lg:
        sub(root, "thumb", image_url(lg["file_path"]), aspect="clearlogo")
    for s in d.get("seasons", []):
        if s.get("poster_path"):
            sub(root, "thumb", image_url(s["poster_path"]), aspect="poster", type="season", season=s["season_number"])
    f = pick_image(imgs.get("backdrops"), lang, textless=True)
    if f:
        fa = sub(root, "fanart")
        sub(fa, "thumb", image_url(f["file_path"]))
    sub(root, "mpaa", tv_certification(d))
    ext = d.get("external_ids") or {}
    add_ids(root, {"tmdb": d.get("id"), "imdb": ext.get("imdb_id"), "tvdb": ext.get("tvdb_id")})
    for g in d.get("genres", []):
        sub(root, "genre", g["name"])
    sub(root, "premiered", d.get("first_air_date"))
    sub(root, "status", d.get("status"))
    for n in d.get("networks", [])[:3]:
        sub(root, "studio", n["name"])
    for s in d.get("seasons", []):
        if s.get("name"):
            sub(root, "namedseason", s["name"], number=s["season_number"])
    cast = (d.get("aggregate_credits") or {}).get("cast") or (d.get("credits") or {}).get("cast", [])
    add_actors(root, cast)
    return root


def episode_nfo(show: dict, ep: dict, ep_end: dict | None) -> ET.Element:
    root = ET.Element("episodedetails")
    title = ep.get("name")
    if ep_end:
        title = f"{title} / {ep_end.get('name')}"
    sub(root, "title", title)
    sub(root, "showtitle", show.get("name"))
    sub(root, "season", ep.get("season_number"))
    sub(root, "episode", ep.get("episode_number"))
    add_ratings(root, ep)
    sub(root, "plot", ep.get("overview"))
    sub(root, "runtime", ep.get("runtime"))
    if ep.get("still_path"):
        sub(root, "thumb", image_url(ep["still_path"]))
    add_ids(root, {"tmdb": ep.get("id")})
    sub(root, "premiered", ep.get("air_date"))
    sub(root, "aired", ep.get("air_date"))
    for w in crew(ep, {"Writer", "Screenplay", "Story", "Teleplay"}):
        sub(root, "credits", w)
    for x in crew(ep, {"Director"}):
        sub(root, "director", x)
    add_actors(root, ep.get("guest_stars", []), limit=15)
    return root


def season_poster_file(n: int) -> str:
    return "season-specials-poster.jpg" if n == 0 else f"season{n:02d}-poster.jpg"


def write_show(show_dir: Path, tv_root: Path, d: dict, seasons: dict, episodes: list, lang: str,
               replace: bool) -> list:
    """seasons: number -> TMDB season details. episodes: Curator episode dicts."""
    out = []
    write_xml(show_dir / "tvshow.nfo", tvshow_nfo(d, lang), replace, out)
    imgs = d.get("images") or {}
    p = pick_image(imgs.get("posters"), lang)
    if p:
        download(image_url(p["file_path"]), show_dir / "poster.jpg", replace, out)
    f = pick_image(imgs.get("backdrops"), lang, textless=True)
    if f:
        download(image_url(f["file_path"]), show_dir / "fanart.jpg", replace, out)
    lg = pick_image(png_logos(imgs), lang)
    if lg:
        download(image_url(lg["file_path"]), show_dir / "clearlogo.png", replace, out)
    for n, sd in seasons.items():
        sp = pick_image((sd.get("images") or {}).get("posters"), lang)
        path = sp["file_path"] if sp else sd.get("poster_path")
        if path:
            download(image_url(path), show_dir / season_poster_file(n), replace, out)
    missing = 0
    for e in episodes:
        sd = seasons.get(e["season"]) or {}
        by_num = {x["episode_number"]: x for x in sd.get("episodes", [])}
        ep = by_num.get(e["episode"])
        if not ep:
            missing += 1
            continue
        video = tv_root / e["path"]
        ep_end = by_num.get(e["episode_end"]) if e.get("episode_end") else None
        nfo = video.with_suffix(".nfo")
        wrong = nfo_ok(nfo) and not e.get("has_nfo", True)   # the scan found it describes another episode
        if write_xml(nfo, episode_nfo(d, ep, ep_end), replace or wrong, out) and wrong and not replace:
            out[-1] = f"Replaced wrong {nfo.name}"
        if ep.get("still_path"):
            download(image_url(ep["still_path"]), video.with_name(f"{video.stem}-thumb.jpg"), replace, out)
    if missing:
        out.append(f"{missing} episode(s) weren't found on TMDB (numbering may differ)")
    return out
