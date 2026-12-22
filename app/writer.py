"""Write Kodi-style .nfo files and artwork next to the media.

File names (what Kodi, Jellyfin, Plex's local-media agent, Emby and BackScore read):

  Movie in its own folder:  <stem>.nfo  poster.jpg  fanart.jpg  clearlogo.png
  Movies sharing a folder:  <stem>.nfo  <stem>-poster.jpg  <stem>-fanart.jpg  <stem>-clearlogo.png
  Show folder:              tvshow.nfo  poster.jpg  fanart.jpg  clearlogo.png
                            season01-poster.jpg ... season-specials-poster.jpg
  Episode:                  <stem>.nfo  <stem>-thumb.jpg

Existing files are left alone unless replace=True, and "existing" means any
name the scanner accepts (Radarr's <stem>-poster.jpg, folder.jpg, cover.jpg…),
not only the name Curator would choose. Every write goes to a
temporary file first and is then renamed, so a half-written file never appears.
"""

import io
import logging
import os
import re
from xml.sax.saxutils import escape as xml_escape
import time
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

from PIL import Image, ImageOps

from .library import (IMAGE_EXTS, is_image, list_dir, movie_art_names, nfo_ok, season_poster_names,
                      show_art_names)
from .tmdb import image_url, pick_image
from .library import checkable_title, episode_title, same_title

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


def is_image_bytes(b: bytes) -> bool:
    return (b[:3] == b"\xff\xd8\xff" or b[:8] == b"\x89PNG\r\n\x1a\n"
            or (b[:4] == b"RIFF" and b[8:12] == b"WEBP") or b[:4] == b"GIF8")


def existing_images(folder: Path, names) -> tuple[list, list]:
    """(good, broken) image files in folder whose name (without extension) is one of names.
    good is in the order of names, so good[0] is the file players use now."""
    by_stem = {}
    for e in list_dir(folder):
        if e.is_file() and e.suffix.lower() in IMAGE_EXTS:
            by_stem.setdefault(e.stem.lower(), []).append(e)
    good, broken = [], []
    for n in names:
        for f in by_stem.get(n.lower(), []):
            (good if is_image(f) else broken).append(f)
    return good, broken


MAX_IMAGE_BYTES = 40 * 1024 * 1024


def fetch(url: str, label: str, log_list: list):
    req = urllib.request.Request(url, headers={"User-Agent": "Curator"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                data = r.read(MAX_IMAGE_BYTES + 1)
            if len(data) > MAX_IMAGE_BYTES:
                log_list.append(f"Skipped {label}: the image is bigger than {MAX_IMAGE_BYTES // 2**20} MB")
                return None
            break
        except OSError as e:
            if attempt == 2:
                log_list.append(f"Couldn't download {label}: {e}")
                return None
            time.sleep(1 + attempt)
    if len(data) < 1000 or not is_image_bytes(data):
        log_list.append(f"Skipped {label}: the download wasn't an image")
        return None
    return data


def put_image(url: str, folder: Path, names: list, default: str, replace: bool, log_list: list) -> bool:
    """Save one piece of artwork.

    names: every file name (without extension) that counts as this artwork, as
    the scanner reads them. If any of them is a real image and replace is
    False, nothing happens. When replacing, the new image takes the name of the
    one players use now (so <stem>-poster.jpg stays <stem>-poster.jpg);
    otherwise it's saved as default. Broken files under these names are removed.
    """
    if not url:
        return False
    good, broken = existing_images(folder, names)
    if good and not replace:
        return False
    ext = ".png" if url.lower().endswith(".png") else ".jpg"
    dest = good[0].with_suffix(ext) if good else folder / (default + ext)
    data = fetch(url, dest.name, log_list)
    if data is None:
        return False
    return _save_image(data, ext, folder, names, default, log_list)


def normalize_image(data: bytes, logo: bool) -> tuple[bytes, str]:
    """An image someone uploaded or linked, as bytes players read and the extension to save it with.
    JPEG and PNG are kept as they are; anything else (WebP, GIF, BMP…) becomes JPEG, or PNG for a
    logo so its transparency survives. Raises ValueError if it isn't an image."""
    try:
        with Image.open(io.BytesIO(data)) as im:
            im.verify()
        im = Image.open(io.BytesIO(data))
        fmt = im.format
        if fmt == "JPEG":
            return data, ".jpg"
        if fmt == "PNG":
            return data, ".png"
        im.seek(0)   # first frame of an animated GIF or WebP
        im = ImageOps.exif_transpose(im)
        buf = io.BytesIO()
        if logo:
            im.convert("RGBA").save(buf, "PNG", optimize=True)
            return buf.getvalue(), ".png"
        im.convert("RGB").save(buf, "JPEG", quality=92)
        return buf.getvalue(), ".jpg"
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError) as e:
        raise ValueError("That isn't an image Curator can read") from e


def put_image_data(data: bytes, folder: Path, names: list, default: str, logo: bool, log_list: list) -> bool:
    """Save an uploaded or linked image as this artwork, replacing what is there."""
    data, ext = normalize_image(data, logo)
    return _save_image(data, ext, folder, names, default, log_list)


def _save_image(data: bytes, ext: str, folder: Path, names: list, default: str, log_list: list) -> bool:
    good, broken = existing_images(folder, names)
    dest = good[0].with_suffix(ext) if good else folder / (default + ext)
    _atomic_write(dest, data)
    old = good[0] if good and good[0] != dest else None   # e.g. poster.png replaced by poster.jpg
    for f in broken + ([old] if old else []):
        if f != dest and f.exists():
            f.unlink()
    if good:
        log_list.append(f"Replaced {dest.name}")
    elif broken:
        log_list.append(f"Replaced broken {broken[0].name}" + (f" with {dest.name}" if broken[0].name != dest.name else ""))
    else:
        log_list.append(f"Wrote {dest.name}")
    return True


def write_xml(dest: Path, root, replace: bool, log_list: list) -> bool:
    """root: one element, or a list of them written one after another (Kodi's multi-episode .nfo)."""
    if nfo_ok(dest) and not replace:
        return False
    parts = []
    for el in (root if isinstance(root, list) else [root]):
        ET.indent(el, "  ")
        parts.append(ET.tostring(el, encoding="unicode"))
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    text = (f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            f"<!--created on {stamp} by Curator-->\n" + "\n".join(parts) + "\n")
    _atomic_write(dest, text.encode("utf-8"))
    log_list.append(f"Wrote {dest.name}")
    return True


_BLOCK_RE = re.compile(r"[ \t]*<curator>.*?</curator>[ \t]*\r?\n?", re.S)


def set_nfo_markers(nfo: Path, intro: dict | None, credits: dict | None = None) -> bool:
    """Put Curator's marker block in an existing episode .nfo, or take it out (no markers).
    Only that block changes; the rest of the file stays byte for byte. Returns True if written."""
    try:
        raw = nfo.read_bytes()
        text = raw.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    new = _BLOCK_RE.sub("", text)
    if intro or credits:
        nl = "\r\n" if "\r\n" in text else "\n"
        lines = "".join(f'    <{k} start="{m["start"]:.1f}" end="{m["end"]:.1f}" '
                        f'source="{xml_escape(m.get("source") or "", {chr(34): "&quot;"})}"/>{nl}'
                        for k, m in (("intro", intro), ("credits", credits)) if m)
        block = f"  <curator>{nl}{lines}  </curator>{nl}"
        i = new.find("</episodedetails>")
        if i < 0:
            return False
        line = new.rfind("\n", 0, i) + 1
        new = new[:line] + block + new[line:] if not new[line:i].strip() else new[:i] + nl + block + new[i:]
    if new == text:
        return False
    _atomic_write(nfo, new.encode("utf-8"))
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


def best_images(imgs: dict, lang: str) -> dict:
    """The poster, fanart and logo Curator picks from a TMDB images list."""
    return {"poster": pick_image(imgs.get("posters"), lang),
            "fanart": pick_image(imgs.get("backdrops"), lang, textless=True),
            "logo": pick_image(png_logos(imgs), lang)}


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
    nfo = folder / f"{stem}.nfo"
    if own_folder and not nfo_ok(nfo) and nfo_ok(folder / "movie.nfo"):
        nfo = folder / "movie.nfo"   # the movie already has its .nfo under the other accepted name
    write_xml(nfo, movie_nfo(d, lang), replace, out)
    imgs = d.get("images") or {}
    names = movie_art_names(stem, own_folder)
    default = ({"poster": "poster", "fanart": "fanart", "logo": "clearlogo"} if own_folder else
               {"poster": f"{stem}-poster", "fanart": f"{stem}-fanart", "logo": f"{stem}-clearlogo"})
    for kind, pick in best_images(imgs, lang).items():
        if pick:
            put_image(image_url(pick["file_path"]), folder, names[kind], default[kind], replace, out)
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


def episode_nfo(show: dict, ep: dict) -> ET.Element:
    root = ET.Element("episodedetails")
    sub(root, "title", ep.get("name"))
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


def write_show(show_dir: Path, tv_root: Path, d: dict, seasons: dict, episodes: list, lang: str,
               replace: bool) -> list:
    """seasons: number -> TMDB season details. episodes: Curator episode dicts."""
    out = []
    write_xml(show_dir / "tvshow.nfo", tvshow_nfo(d, lang), replace, out)
    imgs = d.get("images") or {}
    names = show_art_names()
    default = {"poster": "poster", "fanart": "fanart", "logo": "clearlogo"}
    for kind, pick in best_images(imgs, lang).items():
        if pick:
            put_image(image_url(pick["file_path"]), show_dir, names[kind], default[kind], replace, out)
    for n, sd in seasons.items():
        sp = pick_image((sd.get("images") or {}).get("posters"), lang)
        path = sp["file_path"] if sp else sd.get("poster_path")
        if path:
            put_image(image_url(path), show_dir, season_poster_names(n), season_poster_names(n)[0], replace, out)
    missing, unsure, moved = [], [], []
    for e in episodes:
        found, how = tmdb_episodes_for(e, seasons)
        tag = f"S{e['season']:02d}E{e['episode']:02d}"
        if how == "missing":
            missing.append(tag)
            continue
        if how == "unsure":
            unsure.append(f"{tag} “{episode_title(Path(e['path']).name)}” (TMDB {tag}: “{found}”)")
            continue
        if how == "moved":
            moved.append(f"{tag} → TMDB S{found[0]['season_number']:02d}E{found[0]['episode_number']:02d}")
        video = tv_root / e["path"]
        # Keep the file's numbers in the .nfo (the player matches it to the file by them); the rest
        # comes from the TMDB episode it really is. A multi-episode file gets one block per episode.
        blocks = []
        for i, x in enumerate(found):
            x = dict(x, season_number=e["season"], episode_number=e["episode"] + i)
            blocks.append(episode_nfo(d, x))
        ep = found[0]
        nfo = video.with_suffix(".nfo")
        wrong = nfo_ok(nfo) and not e.get("has_nfo", True)   # the scan found it describes another episode
        if write_xml(nfo, blocks if len(blocks) > 1 else blocks[0], replace or wrong, out) and wrong and not replace:
            out[-1] = f"Replaced wrong {nfo.name}"
        if ep.get("still_path"):
            put_image(image_url(ep["still_path"]), video.parent, [f"{video.stem}-thumb"], f"{video.stem}-thumb", replace, out)
    if moved:
        out.append(f"{len(moved)} episode(s) are numbered differently on TMDB; matched by title: "
                   + ", ".join(moved[:6]) + (" …" if len(moved) > 6 else ""))
    if unsure:
        out.append(f"{len(unsure)} episode(s) skipped: the title in the file name doesn't match TMDB's — "
                   + "; ".join(unsure[:4]) + (" …" if len(unsure) > 4 else ""))
    if missing:
        out.append(f"{len(missing)} episode(s) weren't found on TMDB: " + ", ".join(missing[:8])
                   + (" …" if len(missing) > 8 else ""))
    return out


def tmdb_episodes_for(e: dict, seasons: dict):
    """Which TMDB episode(s) a file holds: (episodes, how).
    how: "number" (its numbers match and so does its title, or it has no title), "moved" (the title
    belongs to another TMDB episode, as when TVDB and TMDB number a show differently), "unsure"
    (episodes is then TMDB's title for that number) or "missing" (nothing fits)."""
    title = episode_title(Path(e["path"]).name)
    sd = seasons.get(e["season"]) or {}
    by_num = {x["episode_number"]: x for x in sd.get("episodes", [])}
    last = e.get("episode_end") or e["episode"]
    numbered = [by_num[n] for n in range(e["episode"], last + 1) if n in by_num]
    if not title:
        return (numbered, "number") if numbered else ([], "missing")
    # Several titles in one file: "Pilot (1) + Pilot (2)", "Title A / Title B".
    parts = [t.strip() for t in re.split(r"\s+[+&/]\s+|\s+-\s+(?=\S)", title) if t.strip()] or [title]
    if numbered and not any(checkable_title(x.get("name")) for x in numbered):
        return numbered, "number"   # TMDB only has "Episode 3" here: nothing to compare
    fits = [x for x in numbered if same_title(title, x.get("name")) or any(same_title(p, x.get("name")) for p in parts)]
    if fits:   # for S01E01-02 holding one long pilot, only the TMDB episodes its title names
        return fits, "number"
    # The title names a different episode: look in this season first, then the others.
    pool = list(sd.get("episodes", [])) + [x for n, s2 in sorted(seasons.items()) if n != e["season"]
                                           for x in (s2 or {}).get("episodes", [])]
    hits = []
    for p in dict.fromkeys([title] + parts):   # whole title first, then segments ("Live part - Cartoon")
        cand = [x for x in pool if same_title(p, x.get("name"))]
        if not cand:
            continue
        near = min(cand, key=lambda x: (x["season_number"] != e["season"], abs(x["episode_number"] - e["episode"])))
        if near not in hits:
            hits.append(near)
        if p == title:
            break
    if hits:
        return hits, "moved"
    if numbered:
        return numbered[0].get("name") or "?", "unsure"
    return [], "missing"
