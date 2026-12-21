"""Find the movies and TV shows on disk and work out what each one is missing.

Layouts it understands (the usual Radarr/Sonarr/Kodi ones):

    <movies root>/[category/]Title (Year)/Title (Year) Bluray-1080p.mkv
    <movies root>/[category/]Title (Year).mkv            (several movies in one folder)
    <tv root>/[category/]Show/Season 01/Show - S01E01 - Name.mkv
    <tv root>/[category/]Show/Show - S01E01.mkv           (no season folders)

Every item gets an id: "movie:<path under the movies root>" or "show:<path of
the show folder under the TV root>". Episodes are keyed by their path under the
TV root, the same relative path BackScore uses, so markers can be shared.
"""

import re
import unicodedata
import xml.etree.ElementTree as ET
from pathlib import Path

VIDEO_EXTS = {
    ".mkv", ".mp4", ".m4v", ".avi", ".mov", ".wmv", ".ts", ".m2ts",
    ".webm", ".mpg", ".mpeg", ".flv", ".vob", ".ogm",
}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".tbn"}
EXTRA_DIRS = {
    "extras", "featurettes", "behind the scenes", "deleted scenes", "interviews",
    "scenes", "shorts", "trailers", "sample", "samples", "other", "bonus", ".actors",
}
EXTRA_SUFFIXES = ("-sample", ".sample", "-trailer", "-featurette", "-deleted",
                  "-behindthescenes", "-interview", "-scene", "-short", "-other")
SEASON_DIR_RE = re.compile(r"^(?:season|series|staffel|saison)[\s._-]*(\d{1,3})\b|^s(\d{1,3})$|^(specials?)$", re.I)
EPISODE_RE = re.compile(r"(?:^|[\s._\-\[])s(\d{1,3})[\s._-]?e(\d{1,4})(?:(?:[\s._-]?e|-)(\d{1,4}))?(?![\dpi])|(?:^|[\s._\-\[])(\d{1,2})x(\d{2,3})(?:-(?:\d{1,2}x)?(\d{2,3}))?\b", re.I)
YEAR_RE = re.compile(r"[\(\[\s._-]((?:19|20)\d{2})(?=[\)\]\s._-]|$)")
ID_RES = {
    "tmdb": re.compile(r"[\[{(]tmdb(?:id)?[-=\s]?(\d+)[\]})]", re.I),
    "imdb": re.compile(r"[\[{(]?(?:imdb(?:id)?[-=\s]?)?(tt\d{6,9})[\]})]?", re.I),
    "tvdb": re.compile(r"[\[{(]tvdb(?:id)?[-=\s]?(\d+)[\]})]", re.I),
}
# Release-name noise that follows the title: quality, source, codecs, groups.
NOISE_RE = re.compile(
    r"\b(?:2160p|1080p|1080i|720p|576p|480p|4k|uhd|hdr10?\+?|hdr|dv|dovi|sdr|"
    r"blu-?ray|bdrip|brrip|bdremux|remux|web-?dl|webdl|web-?rip|webrip|web|hdtv|dvdrip|dvd|hdrip|"
    r"x26[45]|h\.?26[45]|hevc|avc|xvid|divx|aac|ac3|eac3|ddp?\d?\.?\d?|dts(?:-hd)?|truehd|atmos|"
    r"10bit|8bit|proper|repack|extended|unrated|remastered|imax|directors\.?cut|theatrical|"
    r"multi|dual|subs?)\b.*$", re.I)


def is_video(p: Path) -> bool:
    return p.suffix.lower() in VIDEO_EXTS and not p.name.startswith(".")


def is_extra(p: Path) -> bool:
    return p.stem.lower().endswith(EXTRA_SUFFIXES)


def list_dir(d: Path):
    try:
        return sorted((e for e in d.iterdir() if not e.name.startswith((".", "@"))), key=lambda e: e.name.lower())
    except OSError:
        return []


def clean_title(name: str):
    """'Abyss, The (1989) Bluray-1080p' -> ('The Abyss', 1989)."""
    s = name
    if s.count(".") >= 2 and " " not in s.strip():
        s = s.replace(".", " ")
    for rx in ID_RES.values():
        s = rx.sub(" ", s)
    s = re.sub(r"[\[{].*?[\]}]", " ", s)            # [group], {edition-...}
    s = re.sub(r"\((?:US|UK|GB|AU|CA|NZ|IE)\)", " ", s)  # "The Office (US)"
    year = None
    years = list(YEAR_RE.finditer(" " + s + " "))
    if years:
        m = years[-1]
        # Keep years that are the whole title, e.g. "1917 (2019)" or "2012".
        if m.start() > 1 or len(years) > 1:
            year = int(m.group(1))
            s = (" " + s + " ")[: m.start()]
    s = NOISE_RE.sub("", s)
    s = s.replace("_", " ")
    s = re.sub(r"\s+-\s*$|\s+", " ", s).strip(" -.")
    m = re.match(r"^(.*), (The|A|An)$", s, re.I)
    if m:
        s = f"{m.group(2)} {m.group(1)}"
    return s, year


def ids_in(text: str) -> dict:
    out = {}
    for k, rx in ID_RES.items():
        m = rx.search(text)
        if m and (k != "imdb" or "tt" in m.group(1)):
            out[k] = m.group(1)
    return out


def nfo_ids(path: Path) -> dict:
    """tmdb / imdb / tvdb ids from an existing .nfo, which may be XML or just a URL."""
    try:
        raw = path.read_text(errors="replace")
    except OSError:
        return {}
    out = {}
    try:
        root = ET.fromstring(raw[raw.find("<"):] if "<" in raw else "<x/>")
        for u in root.iter("uniqueid"):
            t = (u.get("type") or "").lower()
            if t in ("tmdb", "imdb", "tvdb") and (u.text or "").strip():
                out.setdefault(t, u.text.strip())
        for tag, key in (("tmdbid", "tmdb"), ("imdbid", "imdb"), ("tvdbid", "tvdb")):
            el = root.find(tag)
            if el is not None and (el.text or "").strip():
                out.setdefault(key, el.text.strip())
    except ET.ParseError:
        pass
    m = re.search(r"themoviedb\.org/(?:movie|tv)/(\d+)", raw)
    if m:
        out.setdefault("tmdb", m.group(1))
    m = re.search(r"\b(tt\d{6,9})\b", raw)
    if m:
        out.setdefault("imdb", m.group(1))
    return out


def is_image(p: Path) -> bool:
    """True if the file really holds a JPEG, PNG, WebP or GIF. Libraries collect
    empty files, files full of zeros, and text saved under image names."""
    try:
        with open(p, "rb") as f:
            head = f.read(12)
    except OSError:
        return False
    return (head[:3] == b"\xff\xd8\xff" or head[:8] == b"\x89PNG\r\n\x1a\n"
            or (head[:4] == b"RIFF" and head[8:12] == b"WEBP") or head[:4] == b"GIF8")


def _norm(t: str) -> str:
    t = re.sub(r"\((?:19|20)\d{2}\)|\((?:US|UK|GB|AU|CA|NZ|IE)\)", " ", (t or "").lower())
    t = re.sub(r"[^a-z0-9]+", " ", t.replace("&", " and ")).strip()
    return re.sub(r"^(the|a|an) ", "", t)


def episode_blocks(p: Path):
    """The <episodedetails> elements in an episode .nfo, or None if it can't be read.
    Multi-episode files hold several: either one after another (Kodi's way) or
    inside <xbmcmultiepisode>."""
    try:
        raw = p.read_text(errors="replace")
    except OSError:
        return None
    raw = re.sub(r"<\?xml[^>]*\?>", "", raw.lstrip("\ufeff"))
    if ">" in raw:   # Kodi allows a URL after the XML
        raw = raw[: raw.rfind(">") + 1]
    try:
        root = ET.fromstring(f"<nfo>{raw}</nfo>")
    except ET.ParseError:
        return None
    return list(root.iter("episodedetails"))


def episode_nfo_problem(p: Path, show_titles: set, season: int, episode: int, episode_end=None):
    """Why an episode .nfo describes some other episode, or None if it looks right."""
    blocks = episode_blocks(p)
    if blocks is None:
        return "isn't readable XML"
    if not blocks:
        return "has no <episodedetails>"
    wanted = set(range(episode, (episode_end or episode) + 1))
    shows = {(b.findtext("showtitle") or "").strip() for b in blocks} - {""}
    if shows and show_titles and not any(_norm(x) in show_titles for x in shows):
        return f"is for {sorted(shows)[0]}"
    numbers = set()
    for b in blocks:
        try:
            numbers.add((int(b.findtext("season") or -1), int(b.findtext("episode") or -1)))
        except ValueError:
            return None
    if all(s >= 0 and e >= 0 for s, e in numbers) and not any(s == season and e in wanted for s, e in numbers):
        s, e = sorted(numbers)[0]
        return f"is for S{s:02d}E{e:02d}"
    return None


MARKER_BLOCK_RE = re.compile(r"<curator>(.*?)</curator>", re.S)


def nfo_markers(p: Path) -> dict:
    """Markers Curator stored in an episode .nfo: {"intro": {"start", "end", "source"}, "credits": {…}}.
    The block sits inside the (first) <episodedetails>:
        <curator><intro start="0.0" end="31.3" source="detected"/>
                 <credits start="1268.4" end="1302.0" source="detected"/></curator>"""
    try:
        m = MARKER_BLOCK_RE.search(p.read_text(errors="replace"))
        block = ET.fromstring(f"<curator>{m.group(1)}</curator>") if m else None
    except (OSError, ET.ParseError):
        return {}
    out = {}
    for kind in ("intro", "recap", "credits"):
        el = block.find(kind) if block is not None else None
        try:
            if el is not None:
                out[kind] = {"start": float(el.get("start")), "end": float(el.get("end")),
                             "source": el.get("source") or ""}
        except (TypeError, ValueError):
            pass
    return out


def nfo_ok(p: Path) -> bool:
    try:
        return p.stat().st_size > 20
    except OSError:
        return False


def images_in(d: Path) -> dict:
    """lowercase stem -> file, for the images directly in a folder.
    When poster.jpg and poster.png both exist, a real image wins over a broken one."""
    out = {}
    for e in list_dir(d):
        if e.is_file() and e.suffix.lower() in IMAGE_EXTS:
            k = e.stem.lower()
            if k not in out or (not is_image(out[k]) and is_image(e)):
                out[k] = e
    return out


def first(images: dict, names, broken: list | None = None, root: Path | None = None):
    """The first of names that is a real image. Broken ones are added to broken (as paths under root)."""
    for n in names:
        f = images.get(n.lower())
        if f is None:
            continue
        if is_image(f):
            return f
        if broken is not None:
            b = f.relative_to(root).as_posix() if root else f.name
            if b not in broken:
                broken.append(b)
    return None


# ------------------------------------------------------------------ movies
def movie_art_names(stem: str, own_folder: bool) -> dict:
    """File names (without extension) Curator reads and writes for a movie's artwork, best first."""
    s = stem
    if own_folder:
        return {
            "poster": [f"{s}-poster", "poster", "folder", "cover", "movie", s],
            "fanart": [f"{s}-fanart", "fanart", "backdrop", "background", "background1"],
            "logo": [f"{s}-clearlogo", "clearlogo", "logo"],
        }
    return {"poster": [f"{s}-poster", f"{s}.poster", s, f"{s}-cover"],
            "fanart": [f"{s}-fanart", f"{s}.fanart", f"{s}-backdrop"],
            "logo": [f"{s}-clearlogo", f"{s}-logo"]}


def scan_movies(root: Path) -> list:
    return scan_movies_in(root, root, recursive=True)


def scan_movies_in(start: Path, root: Path, recursive: bool = False) -> list:
    """Movies in start (and below it if recursive), with ids relative to root."""
    items = []

    def walk(d: Path, depth: int):
        entries = list_dir(d)
        videos = [e for e in entries if e.is_file() and is_video(e) and not is_extra(e)]
        images = images_in(d) if videos else {}
        names = {e.name.lower(): e for e in entries if e.is_file()}
        for v in videos:
            own = len(videos) == 1 and d != root
            # Folder names are usually the cleanest source, "Title (Year)".
            guess_src = d.name if own and YEAR_RE.search(f" {d.name} ") else v.stem
            title, year = clean_title(guess_src)
            if not year and own:
                title2, year = clean_title(v.stem)
                title = title if YEAR_RE.search(f" {d.name} ") else (title2 or title)
            nfo = names.get(v.stem.lower() + ".nfo") or (names.get("movie.nfo") if own else None)
            broken = []
            if nfo and not nfo_ok(nfo):
                broken.append(nfo.relative_to(root).as_posix())
                nfo = None
            ids = ids_in(f"{d.name} {v.name}")
            if nfo:
                ids = {**nfo_ids(nfo), **ids}
            art = movie_art_names(v.stem, own)
            rel = v.relative_to(root).as_posix()
            parts = rel.split("/")
            items.append({
                "id": "movie:" + rel,
                "kind": "movie",
                "category": parts[0] if len(parts) > 2 or (len(parts) == 2 and not own) else "",
                "name": d.name if own else v.stem,
                "file": rel,
                "guess_title": title,
                "guess_year": year,
                "ids": ids,
                "own_folder": own,
                "has": {
                    "nfo": bool(nfo),
                    "poster": bool(first(images, art["poster"], broken, root)),
                    "fanart": bool(first(images, art["fanart"], broken, root)),
                    "logo": bool(first(images, art["logo"], broken, root)),
                },
                "broken": broken,
            })
        if recursive and depth < 6:
            for e in entries:
                if e.is_dir() and e.name.lower() not in EXTRA_DIRS:
                    walk(e, depth + 1)

    walk(start, 0)
    return items


def movie_art_path(root: Path, item: dict, kind: str):
    """The artwork file a movie uses now, or None."""
    f = root / item["file"]
    names = movie_art_names(f.stem, item["own_folder"])
    return first(images_in(f.parent), names[kind])


# ------------------------------------------------------------------ TV
def season_of_dir(name: str):
    m = SEASON_DIR_RE.match(name.strip())
    if not m:
        return None
    if m.group(3):
        return 0
    return int(m.group(1) or m.group(2))


def parse_episode(name: str):
    m = EPISODE_RE.search(name)
    if not m:
        return None
    if m.group(1) is not None:
        s, e, e2 = int(m.group(1)), int(m.group(2)), m.group(3)
    else:
        s, e, e2 = int(m.group(4)), int(m.group(5)), m.group(6)
    return s, e, (int(e2) if e2 and int(e2) > e else None)


# Where the episode title in a file name ends: release and quality tags. Words that also occur in
# titles ("Real", "Web", "Proper") only count in the capitals release names use.
_TAG_RE = re.compile(
    r"(?:^|[\s._\-\[(])(?:(?i:web[\s._-]?dl|webrip|blu[\s._-]?ray|bdrip|brrip|hdtv|sdtv|dvdrip|remux|raw-hd|"
    r"x26[45]|h\.?26[45]|hevc|xvid|divx|\d{3,4}[pi])|WEB|DVD|PROPER|REPACK|REAL|UHD|HDR\d*|SD|HD|TV|AAC|AC3|DTS)"
    r"(?=$|[\s._\-\])])|[\s._-]Unknown$")
_GENERIC_TITLE_RE = re.compile(r"^(?:(?:episode|ep|chapter|part|tba|tbd)\s*(?:\d+|one|two|three|four|five|six|seven|"
                               r"eight|nine|ten|eleven|twelve)?|\d+)$")


def episode_title(name: str) -> str:
    """The episode title a file name carries after its S01E01 / 1x01 tag, or "" when there's none
    ("Show - S01E03 - Pros and Cons WEBDL-1080p.mkv" -> "Pros and Cons")."""
    stem = name.rsplit(".", 1)[0] if "." in name else name
    m = EPISODE_RE.search(stem)
    if not m:
        return ""
    rest = stem[m.end():]
    # leftover second-episode tags (-E02, E02, -1x02, -02), but not a title that starts with a number
    rest = re.sub(r"^(?:[\s._]*-?[\s._]*(?:e|\d{1,2}x)\d{1,4}\b|[\s._]*-\d{1,4}\b)*", "", rest, flags=re.I)
    if " " not in rest.strip() and "." in rest:   # dotted release name: The.A-Team.1x03.Children.of.Jamestown.SD.TV
        rest = rest.replace(".", " ").replace("_", " ")
    tag = _TAG_RE.search(rest)
    if tag:
        rest = rest[:tag.start()]
    title = rest.strip(" ._-[")
    while title.endswith(("(", "[")) or (title.endswith(")") and title.count("(") < title.count(")")):
        title = title[:-1].rstrip(" ._-")
    if len(re.sub(r"[^a-z0-9]", "", title.lower())) < 3 or _GENERIC_TITLE_RE.match(title.lower()):
        return ""   # too short or generic to check ("x", "Episode 5"): match by number alone
    return title


def checkable_title(t: str) -> bool:
    """False for placeholder titles ("Episode One", "TBA") that can't confirm which episode it is."""
    n = re.sub(r"[^a-z0-9]+", " ", (t or "").lower()).strip()
    return len(n.replace(" ", "")) >= 3 and not _GENERIC_TITLE_RE.match(n)


def same_title(a: str, b: str) -> bool:
    """Episode titles that name the same episode, allowing small differences between TVDB and TMDB
    ("The Beast From the Belly of a Boeing" / "The Beast from the Belly of a Boeing", "Pilot (1)" / "Pilot")."""
    def n(t):
        t = unicodedata.normalize("NFKD", t or "").encode("ascii", "ignore").decode()   # "No Más" = "No Mas"
        t = re.sub(r"[^a-z0-9]+", " ", t.lower().replace("&", " and ")).strip()
        t = re.sub(r" (?:part|pt)? ?(?:\d|one|two|three|i|ii|iii)$", "", t)   # "Colony (1)", "Finale Part 2"
        return re.sub(r"^(the|a|an) ", "", t)
    x, y = n(a), n(b)
    if not x or not y:
        return False
    if x == y:
        return True
    import difflib
    if difflib.SequenceMatcher(None, x, y).ratio() >= 0.88:
        return True
    short, long_ = sorted((x, y), key=len)
    return len(short) >= 8 and (long_.startswith(short + " ") or long_.endswith(" " + short))


def looks_like_show(d: Path, entries) -> bool:
    if any(e.is_dir() and season_of_dir(e.name) is not None for e in entries):
        return True
    eps = [e for e in entries if e.is_file() and is_video(e) and parse_episode(e.name)]
    return (len(eps) >= 1 and (d / "tvshow.nfo").exists()) or len(eps) >= 2


def show_art_names() -> dict:
    return {
        "poster": ["poster", "folder", "cover", "show"],
        "fanart": ["fanart", "backdrop", "background"],
        "logo": ["clearlogo", "logo"],
    }


def season_poster_names(n: int):
    if n == 0:
        return ["season-specials-poster", "season00-poster", "season0-poster"]
    return [f"season{n:02d}-poster", f"season{n}-poster"]


def scan_episodes(show_dir: Path, tv_root: Path, broken: list | None = None, titles: set | None = None) -> list:
    """titles: normalized names of the show; episode .nfo files naming another show count as broken."""
    eps = []
    broken = [] if broken is None else broken

    def walk(d: Path, season_hint, depth):
        for e in list_dir(d):
            if e.is_dir():
                if e.name.lower() in EXTRA_DIRS or depth > 2:
                    continue
                s = season_of_dir(e.name)
                walk(e, s if s is not None else season_hint, depth + 1)
            elif e.is_file() and is_video(e) and not is_extra(e):
                parsed = parse_episode(e.name)
                if not parsed:
                    continue
                s, n, n2 = parsed
                nfo = e.with_suffix(".nfo")
                has_nfo = nfo_ok(nfo)
                if not has_nfo and nfo.exists():
                    broken.append(nfo.relative_to(tv_root).as_posix())
                elif has_nfo:
                    why = episode_nfo_problem(nfo, titles or set(), s, n, n2)
                    if why:
                        has_nfo = False
                        broken.append(nfo.relative_to(tv_root).as_posix() + f" ({why})")
                thumbs = [t for t in (e.with_name(f"{e.stem}-thumb{x}") for x in (".jpg", ".png")) if t.exists()]
                has_thumb = any(is_image(t) for t in thumbs)
                if not has_thumb:
                    broken.extend(t.relative_to(tv_root).as_posix() for t in thumbs)
                marks = nfo_markers(nfo) if has_nfo else {}
                eps.append({
                    "path": e.relative_to(tv_root).as_posix(),
                    "season": s, "episode": n, "episode_end": n2,
                    "has_nfo": has_nfo, "has_thumb": has_thumb,
                    "nfo_intro": marks.get("intro"), "nfo_credits": marks.get("credits"),
                })

    walk(show_dir, None, 0)
    eps.sort(key=lambda x: (x["season"], x["episode"], x["path"]))
    return eps


def scan_tv(root: Path) -> list:
    shows = []

    def walk(d: Path, depth: int):
        entries = list_dir(d)
        if d != root and looks_like_show(d, entries):
            shows.append(make_show(d, root))
            return
        if depth < 3:
            for e in entries:
                if e.is_dir() and e.name.lower() not in EXTRA_DIRS:
                    walk(e, depth + 1)

    walk(root, 0)
    return shows


def make_show(d: Path, root: Path) -> dict:
    rel = d.relative_to(root).as_posix()
    parts = rel.split("/")
    title, year = clean_title(d.name)
    nfo = d / "tvshow.nfo"
    broken = []
    if nfo.exists() and not nfo_ok(nfo):
        broken.append(nfo.relative_to(root).as_posix())
    ids = ids_in(d.name)
    if nfo_ok(nfo):
        ids = {**nfo_ids(nfo), **ids}
    images = images_in(d)
    art = show_art_names()
    titles = {_norm(d.name), _norm(title)}
    if nfo_ok(nfo):
        try:
            t = ET.fromstring(nfo.read_text(errors="replace").lstrip("\ufeff \r\n"))
            titles |= {_norm(t.findtext(k) or "") for k in ("title", "showtitle", "originaltitle")}
        except (OSError, ET.ParseError):
            pass
    titles.discard("")
    eps = scan_episodes(d, root, broken, titles)
    seasons = sorted({e["season"] for e in eps})
    return {
        "id": "show:" + rel,
        "kind": "show",
        "category": "/".join(parts[:-1]),
        "name": d.name,
        "file": rel,
        "guess_title": title,
        "guess_year": year,
        "ids": ids,
        "seasons": seasons,
        "episodes": eps,
        "has": {
            "nfo": nfo_ok(nfo),
            "poster": bool(first(images, art["poster"], broken, root)),
            "fanart": bool(first(images, art["fanart"], broken, root)),
            "logo": bool(first(images, art["logo"], broken, root)),
            "season_posters": sum(1 for s in seasons if first(images, season_poster_names(s), broken, root)),
            "episode_nfos": sum(e["has_nfo"] for e in eps),
            "episode_thumbs": sum(e["has_thumb"] for e in eps),
        },
        "broken": broken,
    }


def show_art_path(root: Path, item: dict, kind: str):
    d = root / item["file"]
    if kind.startswith("season"):
        return first(images_in(d), season_poster_names(int(kind[6:])))
    return first(images_in(d), show_art_names()[kind])
