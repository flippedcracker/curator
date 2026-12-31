"""What the title page shows about a movie or show: facts from TMDB, and what is inside the video file."""

import json
import logging
import subprocess
from pathlib import Path

from .runtime import NICE, Durations
from .tmdb import image_url
from .writer import movie_certification, tv_certification

log = logging.getLogger("uvicorn.error")


def names(xs, n=None):
    return [x["name"] for x in (xs or []) if x.get("name")][:n]


def people(cast, n=14):
    out = []
    for p in (cast or [])[:n]:
        role = p.get("character") or ", ".join(r.get("character") or "" for r in (p.get("roles") or [])[:2])
        out.append({"id": p.get("id"), "name": p.get("name"), "role": role, "photo": image_url(p.get("profile_path"), "w185")})
    return out


def crew(d, *jobs):
    return list(dict.fromkeys(p["name"] for p in (d.get("credits") or {}).get("crew") or [] if p.get("job") in jobs))[:4]


def facts(kind: str, d: dict) -> dict:
    """TMDB details as the page wants them."""
    ext = d.get("external_ids") or {}
    out = {"title": d.get("title") or d.get("name"), "original_title": d.get("original_title") or d.get("original_name"),
           "tagline": d.get("tagline"), "overview": d.get("overview"), "genres": names(d.get("genres")), "status": d.get("status"),
           "rating": d.get("vote_average") if d.get("vote_count") else None, "votes": d.get("vote_count"),
           "language": d.get("original_language"), "countries": [c.get("iso_3166_1") for c in d.get("production_countries") or []],
           "studios": names(d.get("production_companies"), 4), "homepage": d.get("homepage"),
           "ids": {"tmdb": d.get("id"), "imdb": d.get("imdb_id") or ext.get("imdb_id"), "tvdb": ext.get("tvdb_id")}}
    if kind == "movie":
        out.update(date=d.get("release_date"), runtime=d.get("runtime"), certification=movie_certification(d),
                   directors=crew(d, "Director"), writers=crew(d, "Screenplay", "Writer", "Story"),
                   collection=(d.get("belongs_to_collection") or {}).get("name"),
                   budget=d.get("budget") or None, revenue=d.get("revenue") or None,
                   cast=people((d.get("credits") or {}).get("cast")))
    else:
        cast = (d.get("aggregate_credits") or {}).get("cast") or (d.get("credits") or {}).get("cast")
        nxt = d.get("next_episode_to_air")
        out.update(date=d.get("first_air_date"), last_date=d.get("last_air_date"), certification=tv_certification(d),
                   runtime=(d.get("episode_run_time") or [None])[0], creators=names(d.get("created_by")), networks=names(d.get("networks")),
                   next_episode={"date": nxt.get("air_date"), "season": nxt.get("season_number"), "episode": nxt.get("episode_number"),
                                 "name": nxt.get("name")} if nxt else None,
                   seasons={s["season_number"]: {"name": s.get("name"), "episodes": s.get("episode_count"), "date": s.get("air_date"),
                                                 "overview": s.get("overview")} for s in d.get("seasons") or []},
                   cast=people(cast))
    return out


# ------------------------------------------------------------------ the video file
def hdr(v: dict):
    if any("DOVI" in (x.get("side_data_type") or "") for x in v.get("side_data_list") or []):
        return "Dolby Vision"
    return {"smpte2084": "HDR10", "arib-std-b67": "HLG"}.get(v.get("color_transfer"))


def resolution(w, h):
    """The usual name for a frame size. Width counts too: wide films are cropped in height."""
    for name, mw, mh in (("4K", 3200, 1800), ("1080p", 1800, 1000), ("720p", 1200, 700), ("576p", 0, 560)):
        if (mw and (w or 0) >= mw) or (h or 0) >= mh:
            return name
    return "SD"


def probe(f: Path):
    """Video, audio and subtitle tracks of a file, or None when ffprobe can't read it."""
    try:
        r = subprocess.run(NICE + ["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(f)],
                           capture_output=True, text=True, timeout=30)
        d = json.loads(r.stdout or "{}")
    except (subprocess.SubprocessError, ValueError, OSError):
        return None
    streams = d.get("streams") or []
    if not streams:
        return None
    fmt = d.get("format") or {}
    v = next((s for s in streams if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")), None)

    def tag(s, k):
        t = s.get("tags") or {}
        return t.get(k) or t.get(k.upper()) or ""
    return {"container": f.suffix.lstrip(".").lower(), "duration": float(fmt.get("duration") or 0) or None,
            "bitrate": int(fmt.get("bit_rate") or 0) or None,
            "video": {"codec": v.get("codec_name"), "width": v.get("width"), "height": v.get("height"),
                      "name": resolution(v.get("width"), v.get("height")), "hdr": hdr(v)} if v else None,
            "audio": [{"codec": s.get("codec_name"), "profile": s.get("profile"), "layout": s.get("channel_layout"),
                       "channels": s.get("channels"), "lang": tag(s, "language"), "title": tag(s, "title"),
                       "default": bool((s.get("disposition") or {}).get("default"))} for s in streams if s.get("codec_type") == "audio"],
            "subs": [{"codec": s.get("codec_name"), "lang": tag(s, "language"), "title": tag(s, "title"),
                      "forced": bool((s.get("disposition") or {}).get("forced"))} for s in streams if s.get("codec_type") == "subtitle"]}


class FileInfo(Durations):
    """path -> what probe() found, cached by size and date."""

    keep_failures = False

    def measure(self, f: Path):
        return probe(f)
