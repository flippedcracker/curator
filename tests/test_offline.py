"""Offline end-to-end test: scan a fake library, match against a stubbed TMDB, write files.

    .venv/bin/python -m pytest tests  (or: .venv/bin/python tests/test_offline.py)
"""

import os
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

tmp = Path(tempfile.mkdtemp(prefix="curator-test-"))
os.environ.update(MOVIES_DIR=str(tmp / "movies"), TV_DIR=str(tmp / "tv"), MUSIC_DIR=str(tmp / "music"),
                  DATA_DIR=str(tmp / "data"), CACHE_DIR=str(tmp / "cache"), TMDB_API_KEY="test")

sys.path.insert(0, str(ROOT / "tests"))
from app import main, writer, library  # noqa: E402

REAL_URLOPEN = writer.urllib.request.urlopen

IMAGES = {"posters": [{"file_path": "/p_de.jpg", "iso_639_1": "de", "vote_average": 9},
                      {"file_path": "/p_en.jpg", "iso_639_1": "en", "vote_average": 5}],
          "backdrops": [{"file_path": "/b_en.jpg", "iso_639_1": "en", "vote_average": 9},
                        {"file_path": "/b_none.jpg", "iso_639_1": None, "vote_average": 4}],
          "logos": [{"file_path": "/l_en.svg", "iso_639_1": "en", "vote_average": 9},
                    {"file_path": "/l_en.png", "iso_639_1": "en", "vote_average": 5}]}
FAKE = {
    "/search/movie": {"results": [
        {"id": 949, "title": "Heat", "original_title": "Heat", "release_date": "1995-12-15", "popularity": 30, "poster_path": "/x.jpg"},
        {"id": 1111, "title": "Heat", "original_title": "Heat", "release_date": "1986-07-04", "popularity": 3},
    ]},
    "/movie/949": {"id": 949, "title": "Heat", "original_title": "Heat", "release_date": "1995-12-15", "runtime": 170,
                   "overview": "Obsessive master thief...", "vote_average": 7.9, "vote_count": 7000, "imdb_id": "tt0113277",
                   "genres": [{"name": "Crime"}], "images": IMAGES,
                   "credits": {"cast": [{"id": 1, "name": "Al Pacino", "character": "Vincent Hanna"}],
                               "crew": [{"name": "Michael Mann", "job": "Director"}]},
                   "release_dates": {"results": [{"iso_3166_1": "US", "release_dates": [{"certification": "R"}]}]}},
    "/search/tv": {"results": [{"id": 1399, "name": "Chucky", "original_name": "Chucky", "first_air_date": "2021-10-12", "popularity": 20}]},
    "/tv/1399": {"id": 1399, "name": "Chucky", "first_air_date": "2021-10-12", "overview": "Killer doll.", "images": IMAGES,
                 "seasons": [{"season_number": 1, "name": "Season 1", "poster_path": "/s1.jpg"}],
                 "external_ids": {"imdb_id": "tt8388390", "tvdb_id": 385548}, "aggregate_credits": {"cast": []}},
    "/tv/1399/season/1": {"poster_path": "/s1.jpg", "images": {"posters": []}, "episodes": [
        {"episode_number": 1, "season_number": 1, "name": "Death by Misadventure", "id": 5, "still_path": "/e1.jpg", "air_date": "2021-10-12"},
        {"episode_number": 2, "season_number": 1, "name": "Give Me Something Good to Eat", "id": 6, "still_path": "/e2.jpg"},
    ]},
}


def fake_get(path, **params):
    if path not in FAKE:
        raise main.TMDBError("Not found on TMDB.")
    return FAKE[path]


downloads = []


JPEG = b"\xff\xd8\xff\xe0" + b"x" * 2000


class FakeResponse:
    def __init__(self, url): self.url = url
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def read(self, n=-1):
        downloads.append((self.url, self.url.rsplit("/", 1)[-1]))
        return b"\x89PNG\r\n\x1a\n" + b"x" * 2000 if self.url.endswith(".png") else JPEG


def fake_urlopen(req, timeout=None):
    return FakeResponse(req.full_url)


def setup_library():
    for f in ["movies/Heat (1995)/Heat (1995) Bluray-1080p.mkv", "movies/Shared/Alien (1979).mkv",
              "movies/Shared/Aliens (1986).mkv"]:
        p = tmp / "movies" / f
        p.parent.mkdir(parents=True, exist_ok=True)
        p.touch()
    for e in (1, 2, 3):
        p = tmp / "tv/shows-horror/Chucky/Season 01" / f"Chucky - S01E0{e} - x WEBDL-1080p.mkv"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.touch()


def test_end_to_end():
    setup_library()
    main.tmdb.get = fake_get
    writer.urllib.request.urlopen = fake_urlopen
    main.intros = None
    main.run_scan()
    items = main.index["items"]
    heat = "movie:movies/Heat (1995)/Heat (1995) Bluray-1080p.mkv"
    assert heat in items and items[heat]["own_folder"]
    assert not items["movie:movies/Shared/Alien (1979).mkv"]["own_folder"]

    # Two "Heat" results, but the year settles it.
    main.do_write(heat, replace=False)
    m = main.store["matches"][heat]
    assert m["tmdb_id"] == 949 and m["state"] == "matched", m
    d = tmp / "movies/movies/Heat (1995)"
    nfo = ET.parse(d / "Heat (1995) Bluray-1080p.nfo").getroot()
    assert nfo.tag == "movie" and nfo.findtext("title") == "Heat" and nfo.findtext("mpaa") == "R"
    assert nfo.find("uniqueid[@type='imdb']").text == "tt0113277"
    assert nfo.findtext("director") == "Michael Mann"
    for name in ("poster.jpg", "fanart.jpg", "clearlogo.png"):
        assert (d / name).exists(), name
    got = [u for u, _ in downloads]
    assert any(u.endswith("/p_en.jpg") for u in got)       # English over a better-rated German poster
    assert not any(u.endswith("/p_de.jpg") for u in got)
    assert any(u.endswith("/b_none.jpg") for u in got)     # textless fanart preferred
    assert any(u.endswith("/l_en.png") for u in got) and not any(u.endswith(".svg") for u in got)  # only PNG logos
    assert nfo.find("thumb[@aspect='clearlogo']").text.endswith("/l_en.png")
    assert main.index["items"][heat]["has"] == {"nfo": True, "poster": True, "fanart": True, "logo": True}

    # Second run without replace writes nothing new.
    n = len(downloads)
    main.do_write(heat, replace=False)
    assert len(downloads) == n
    assert "Nothing to write" in main.store["matches"][heat]["log"][0]["lines"][0]

    # TV: show files, season poster, episode NFOs and thumbs; episode 3 isn't on TMDB.
    show = "show:shows-horror/Chucky"
    main.do_write(show, replace=False)
    sd = tmp / "tv/shows-horror/Chucky"
    assert ET.parse(sd / "tvshow.nfo").getroot().find("uniqueid[@type='tvdb']").text == "385548"
    assert (sd / "season01-poster.jpg").exists()
    e1 = sd / "Season 01/Chucky - S01E01 - x WEBDL-1080p.nfo"
    assert ET.parse(e1).getroot().findtext("title") == "Death by Misadventure"
    assert (sd / "Season 01/Chucky - S01E02 - x WEBDL-1080p-thumb.jpg").exists()
    assert not (sd / "Season 01/Chucky - S01E03 - x WEBDL-1080p.nfo").exists()
    h = main.index["items"][show]["has"]
    assert h["season_posters"] == 1 and h["episode_nfos"] == 2 and h["episode_thumbs"] == 2
    assert "1 episode(s) weren't found" in main.store["matches"][show]["log"][0]["lines"][-1]

    # File search covers episode files and needs every word.
    hits = main.find("s01e02 chucky")["hits"]
    assert list(hits) == [show] and hits[show][0].endswith("S01E02 - x WEBDL-1080p.mkv")
    assert heat in main.find("bluray heat")["hits"] and not main.find("bluray nothere")["hits"]
    assert heat in main.find("949")["hits"]  # by TMDB id

    # Broken files: an XML "poster", an empty fanart and an empty episode thumb count as missing,
    # show up in "broken", and get replaced by a normal (non-replace) write.
    (d / "poster.jpg").write_text('<?xml version="1.0"?><episodedetails/>')
    (d / "fanart.jpg").write_bytes(b"")
    th = sd / "Season 01/Chucky - S01E01 - x WEBDL-1080p-thumb.jpg"
    th.write_bytes(b"\0" * 4096)
    e2 = sd / "Season 01/Chucky - S01E02 - x WEBDL-1080p.nfo"
    e2.write_text("<episodedetails><showtitle>Batwoman</showtitle><season>1</season><episode>6</episode></episodedetails>")
    main.rescan_item(heat)
    main.rescan_item(show)
    assert any("is for Batwoman" in b for b in main.index["items"][show]["broken"])
    hv = main.index["items"][heat]
    assert hv["has"]["poster"] is False and hv["has"]["fanart"] is False and len(hv["broken"]) == 2
    assert "broken files" in main.missing(hv)
    assert main.index["items"][show]["has"]["episode_thumbs"] == 1
    main.do_write(heat, replace=False)
    assert main.index["items"][heat]["broken"] == [] and main.index["items"][heat]["has"]["poster"]
    assert any(l.startswith("Replaced broken poster.jpg") for l in main.store["matches"][heat]["log"][0]["lines"])
    main.do_write(show, replace=False)
    assert ET.parse(e2).getroot().findtext("showtitle") == "Chucky"
    assert main.index["items"][show]["broken"] == [] and main.index["items"][show]["has"]["episode_thumbs"] == 2

    # Radarr-style art (<stem>-poster.jpg) counts as existing: no second poster.jpg is written,
    # and "replace" rewrites it under its own name.
    d2 = tmp / "movies/movies/Heat Two (1995)"
    d2.mkdir(parents=True)
    (d2 / "Heat Two (1995) Bluray-1080p.mkv").touch()
    (d2 / "Heat Two (1995) Bluray-1080p-poster.jpg").write_bytes(JPEG + b"old")
    (d2 / "Heat Two (1995) Bluray-1080p-fanart.jpg").write_bytes(JPEG)
    (d2 / "folder.jpg").write_bytes(b"")   # broken, and an accepted poster name
    main.run_scan()
    h2 = "movie:movies/Heat Two (1995)/Heat Two (1995) Bluray-1080p.mkv"
    main.store["matches"][h2] = {"tmdb_id": 949, "state": "picked"}
    main.do_write(h2, replace=False)
    names = sorted(x.name for x in d2.iterdir())
    assert "poster.jpg" not in names and "fanart.jpg" not in names, names
    assert "clearlogo.png" in names and "folder.jpg" in names, names   # untouched: a good poster comes first
    lines = main.store["matches"][h2]["log"][0]["lines"]
    assert not any("poster" in l and "Wrote" in l for l in lines), lines
    before = (d2 / "Heat Two (1995) Bluray-1080p-poster.jpg").read_bytes()
    main.do_write(h2, replace=True)
    assert (d2 / "Heat Two (1995) Bluray-1080p-poster.jpg").read_bytes() != before
    assert not (d2 / "poster.jpg").exists()

    # Nothing temporary left behind.
    assert not list(tmp.rglob("*.curator-tmp"))


def test_parsing():
    assert library.clean_title("Abyss, The (1989)") == ("The Abyss", 1989)
    assert library.clean_title("Blade.Runner.2049.2017.2160p.UHD.BluRay.x265") == ("Blade Runner 2049", 2017)
    assert library.clean_title("1917 (2019)") == ("1917", 2019)
    assert library.clean_title("The Office (US)") == ("The Office", None)
    assert library.ids_in("Heat (1995) {tmdb-949}") == {"tmdb": "949"}
    assert library.parse_episode("Show - S02E03E04 - x.mkv") == (2, 3, 4)
    assert library.parse_episode("show.1x02.mkv") == (1, 2, None)
    assert library.parse_episode("The.A-Team.1x01-02.Mexican.Slayride.SD.TV.mkv") == (1, 1, 2)
    assert library.parse_episode("Show - S03E17-18 - justice.mkv") == (3, 17, 18)


def test_multi_episode_nfos():
    d = tmp / "nfos"
    d.mkdir(exist_ok=True)
    titles = {library._norm("A Million Little Things")}
    two = ("<episodedetails><showtitle>A Million Little Things</showtitle><season>3</season><episode>{}</episode></episodedetails>\n")
    f = d / "concat.nfo"   # Kodi / tinyMediaManager: blocks one after another
    f.write_text('<?xml version="1.0"?>\n<!--x-->\n' + two.format(17) + two.format(18) + "https://www.themoviedb.org/tv/1\n")
    assert library.episode_nfo_problem(f, titles, 3, 17, 18) is None
    g = d / "wrapped.nfo"  # <xbmcmultiepisode>
    g.write_text("<xbmcmultiepisode>" + two.format(17) + two.format(18) + "</xbmcmultiepisode>")
    assert library.episode_nfo_problem(g, titles, 3, 17, 18) is None
    assert library.episode_nfo_problem(g, titles, 3, 20) == "is for S03E17"
    assert library.episode_nfo_problem(g, {library._norm("Batwoman")}, 3, 17, 18) == "is for A Million Little Things"
    (d / "bad.nfo").write_text("<episodedetails><title>x</episodedetails>")
    assert library.episode_nfo_problem(d / "bad.nfo", titles, 1, 1) == "isn't readable XML"


def test_nfo_markers():
    d = tmp / "markers"
    d.mkdir(exist_ok=True)
    f = d / "ep.nfo"
    original = ('<?xml version="1.0" encoding="UTF-8"?>\r\n<episodedetails>\r\n  <title>Pilot</title>\r\n'
                '  <season>1</season>\r\n  <episode>1</episode>\r\n</episodedetails>\r\nhttps://x\r\n')
    f.write_bytes(original.encode())
    assert writer.set_nfo_markers(f, {"start": 0.04, "end": 31.26, "source": "detected"})
    text = f.read_bytes().decode()
    assert '  <curator>\r\n    <intro start="0.0" end="31.3" source="detected"/>\r\n  </curator>\r\n</episodedetails>' in text
    assert text.replace('  <curator>\r\n    <intro start="0.0" end="31.3" source="detected"/>\r\n  </curator>\r\n', "") == original
    assert library.nfo_markers(f)["intro"] == {"start": 0.0, "end": 31.3, "source": "detected"}
    assert library.episode_nfo_problem(f, set(), 1, 1) is None      # still a valid episode .nfo
    assert not writer.set_nfo_markers(f, {"start": 0.0, "end": 31.3, "source": "detected"})  # no change, no write
    assert writer.set_nfo_markers(f, {"start": 5, "end": 40, "source": "chapters"})         # replaced, not added twice
    assert f.read_text().count("<curator>") == 1 and library.nfo_markers(f)["intro"]["start"] == 5.0
    assert writer.set_nfo_markers(f, None) and f.read_bytes().decode() == original           # removed cleanly
    # Intro and credits together, then credits alone.
    assert writer.set_nfo_markers(f, {"start": 5, "end": 40, "source": "chapters"}, {"start": 1268.44, "end": 1302, "source": "detected"})
    mk = library.nfo_markers(f)
    assert mk["intro"]["end"] == 40.0 and mk["credits"] == {"start": 1268.4, "end": 1302.0, "source": "detected"}
    assert writer.set_nfo_markers(f, None, {"start": 1, "end": 2, "source": "detected"})
    assert "intro" not in library.nfo_markers(f) and f.read_text().count("<curator>") == 1
    assert writer.set_nfo_markers(f, None, None) and f.read_bytes().decode() == original
    # Multi-episode .nfo: the block goes in the first <episodedetails>.
    g = d / "multi.nfo"
    g.write_text("<episodedetails>\n  <episode>1</episode>\n</episodedetails>\n<episodedetails>\n  <episode>2</episode>\n</episodedetails>\n")
    writer.set_nfo_markers(g, {"start": 1, "end": 2, "source": "detected"})
    first, second = g.read_text().split("</episodedetails>")[:2]
    assert "<curator>" in first and "<curator>" not in second


def test_marker_sync():
    """Scan -> markers.json results go into the .nfo; a marker only in an .nfo is adopted."""
    class FakeIntros:
        def __init__(self): self.results, self.pending = {}, set()
        def _mtime(self, p): return 1
        def _save(self): pass
        def is_pending(self, p): return False
    main.intros = FakeIntros()
    show = main.index["items"]["show:shows-horror/Chucky"]
    e1, e2 = show["episodes"][0], show["episodes"][1]
    main.intros.results[e1["path"]] = {"start": 10.0, "end": 52.5, "source": "detected", "mtime": 1}
    main.intros.results[e2["path"]] = {"source": "none", "mtime": 1}
    assert main.sync_markers(show) == 1
    nfo1 = tmp / "tv" / Path(e1["path"]).with_suffix(".nfo")
    assert library.nfo_markers(nfo1)["intro"]["end"] == 52.5
    assert main.sync_markers(show) == 0          # already in sync: nothing rewritten
    main.rescan_item(show["id"])
    show = main.index["items"]["show:shows-horror/Chucky"]
    assert show["episodes"][0]["nfo_intro"]["start"] == 10.0
    assert main.sync_markers(show) == 0
    # Credits found later: the .nfo gets both markers.
    main.intros.results[e1["path"]]["credits"] = {"start": 1250.0, "end": 1290.5, "source": "detected"}
    main.intros.results[e2["path"]]["credits"] = {"source": "none"}
    assert main.sync_markers(show) == 1
    assert library.nfo_markers(nfo1) == {"intro": {"start": 10.0, "end": 52.5, "source": "detected"},
                                         "credits": {"start": 1250.0, "end": 1290.5, "source": "detected"}}
    assert main.marker_of(e1["path"])["credits"]["start"] == 1250.0
    assert main.markers_all()["markers"][e1["path"]]["credits"]["end"] == 1290.5
    main.rescan_item(show["id"])
    show = main.index["items"]["show:shows-horror/Chucky"]
    assert main.sync_markers(show) == 0
    # Lost markers.json: the .nfo markers are adopted back, credits too.
    main.intros.results.clear()
    main.sync_markers(show)
    assert main.intros.results[e1["path"]]["end"] == 52.5
    assert main.intros.results[e1["path"]]["credits"]["start"] == 1250.0
    main.intros = None


def test_credits_detection():
    """The closing theme repeats at different points near the end of each episode."""
    import numpy as np
    from app import intros as im
    rng = np.random.default_rng(7)
    theme = rng.integers(0, 2**32, 485, dtype=np.uint32)            # 60 s of shared audio
    where = {"e1": 2400, "e2": 2500, "e3": 2300}                       # point where it starts in each tail

    def fake_fp(f, start=0.0):
        r = np.random.default_rng(abs(hash((str(f), start))) % 2**32).integers(0, 2**32, 3392, dtype=np.uint32)
        if start:   # the tail
            k = where[Path(f).stem]
            r[k:k + len(theme)] = theme
        return r
    saved = (im.fingerprint, im.duration, im.chapter_credits, im.chapter_intro, im.black_spans)
    im.fingerprint, im.duration, im.black_spans = fake_fp, lambda f: 1500.0, lambda f, start: []
    im.chapter_credits = im.chapter_intro = lambda f: None
    try:
        d = Path(tempfile.mkdtemp())
        for n in where:
            (d / f"{n}.mkv").write_bytes(b"")
        finder = im.IntroFinder(d / "markers.json", lambda p: d / p)
        finder._analyse_season(["e1.mkv", "e2.mkv", "e3.mkv"])
        for n, k in where.items():
            c = finder.results[f"{n}.mkv"]["credits"]
            assert c["source"] == "detected" and abs(c["start"] - (1080 + k * im.POINT)) < 1, (n, c)
            assert 55 < c["end"] - c["start"] < 65, c       # ends with the theme, not at the end of the file
            assert finder.results[f"{n}.mkv"]["source"] == "none"   # no shared intro in this fake audio
        # Already analysed: only a changed file is looked at again.
        assert all(finder._done(f"{n}.mkv") for n in where)
        # An old result without credits gets a credits-only pass; the intro result is kept.
        finder.results["e1.mkv"] = {"start": 1.0, "end": 30.0, "source": "detected", "mtime": finder._mtime("e1.mkv")}
        assert not finder._done("e1.mkv")
        finder._analyse_season(["e1.mkv", "e2.mkv", "e3.mkv"])
        assert finder.results["e1.mkv"]["start"] == 1.0 and finder.results["e1.mkv"]["credits"]["source"] == "detected"
        # Chapters win.
        im.chapter_credits = lambda f: (1400.0, 1460.0) if f.name == "e2.mkv" else None
        finder.results.clear()
        finder._analyse_season(["e1.mkv", "e2.mkv", "e3.mkv"])
        assert finder.results["e2.mkv"]["credits"] == {"source": "chapters", "start": 1400.0, "end": 1460.0}
        # Text on black: merged across short breaks, and it moves the start earlier when it runs into the theme.
        im.chapter_credits = lambda f: None
        assert im.black_credits([(1300, 1320), (1335, 1360), (1365, 1499)], 1500) == (1300, 1500)
        assert im.black_credits([(1300, 1320)], 1500) is None              # too short
        assert im.black_credits([(900, 1000)], 1500) is None               # not near the end
        im.black_spans = lambda f, start: [(1340.0, 1380.0)] if f.name == "e1.mkv" else []
        finder.results.clear()
        finder._analyse_season(["e1.mkv", "e2.mkv", "e3.mkv"])
        c = finder.results["e1.mkv"]["credits"]
        assert c["start"] == 1340.0 and abs(c["end"] - (1080 + (2400 + 485) * im.POINT + 0.8)) < 1, c
        # Black credits that start after the theme (theme over the last scene): the black frames decide.
        im.black_spans = lambda f, start: [(1400.0, 1499.0)] if f.name == "e1.mkv" else []
        finder.results.clear()
        finder._analyse_season(["e1.mkv", "e2.mkv", "e3.mkv"])
        assert finder.results["e1.mkv"]["credits"]["start"] == 1400.0
    finally:
        im.fingerprint, im.duration, im.chapter_credits, im.chapter_intro, im.black_spans = saved


def test_stop():
    """Stop empties the queues and stops the season being analysed at its next file, saving nothing partial."""
    import threading
    import time as t
    from app import intros as im
    # Main queue (no worker runs in the tests, so queued jobs just sit there).
    if not main.index["items"]:
        test_end_to_end()
    ids = list(main.index["items"])[:3]
    for i in ids:
        main.enqueue("match", i)
    assert main.jobs_status()["queued"] == 3
    r = main.stop_all()
    assert main.jobs_status()["queued"] == 0 and main.jobs.empty() and "3 queued title(s) dropped" in r["stopped"]

    calls, started, release = [], threading.Event(), threading.Event()

    def slow_fp(f, start=0.0):
        calls.append(f.name)
        started.set()
        release.wait(5)
        return None
    saved = (im.fingerprint, im.duration, im.chapter_credits, im.chapter_intro, im.black_spans)
    im.fingerprint, im.duration, im.black_spans = slow_fp, lambda f: 1500.0, lambda f, start: []
    im.chapter_credits = im.chapter_intro = lambda f: None
    try:
        d = Path(tempfile.mkdtemp())
        season = [f"e{n}.mkv" for n in range(1, 6)]
        for n in season:
            (d / n).write_bytes(b"")
        finder = im.IntroFinder(d / "markers.json", lambda p: d / p)
        finder.queue_season(season)
        finder.queue_season(["other1.mkv", "other2.mkv"])   # waits behind the first season
        assert started.wait(5)
        assert finder.stop() == 7
        release.set()
        for _ in range(100):
            if not finder.pending:
                break
            t.sleep(0.05)
        assert not finder.pending and calls == ["e1.mkv"], calls     # stopped before the second file
        assert not finder.results                                     # nothing half-done was saved
        # A season queued after the stop runs normally.
        calls.clear()
        im.fingerprint = lambda f, start=0.0: calls.append(f.name)
        finder.queue_season(season[:2])
        for _ in range(100):
            if not finder.pending:
                break
            t.sleep(0.05)
        assert calls and finder.results.get("e1.mkv", {}).get("source") == "none"
    finally:
        release.set()
        im.fingerprint, im.duration, im.chapter_credits, im.chapter_intro, im.black_spans = saved


def test_auto_fill():
    """Confident titles are queued once; titles needing a person, or with the same gaps as last time, aren't."""
    main.intros = None
    while not main.jobs.empty():
        main.jobs.get()
    main.job_state["queued"].clear()
    items = main.index["items"]
    gap = next(i for i in items if main.missing(items[i]) and items[i]["kind"] == "movie")
    review = "movie:movies/Shared/Aliens (1986).mkv"
    main.store["matches"][review] = {"state": "review"}
    main.store["matches"][gap] = {"tmdb_id": 1, "state": "matched"}
    main.auto_fill()
    assert gap in main.job_state["queued"] and review not in main.job_state["queued"]
    main.job_state["queued"].clear()
    main.store["matches"][gap]["auto_missing"] = sorted(main.missing(items[gap]))
    main.auto_fill()
    assert gap not in main.job_state["queued"]       # same gaps as after the last automatic try
    main.job_state["queued"].clear()
    while not main.jobs.empty():
        main.jobs.get()


def test_episode_titles():
    """Files numbered differently from TMDB (TVDB order) get the episode their title names."""
    from app.library import episode_title, parse_episode
    assert parse_episode("Show.S02E03.1080p.WEB-DL.mkv") == (2, 3, None)       # 1080 isn't a 2nd episode
    assert episode_title("The.A-Team.1x01-02.Mexican.Slayride.SD.TV.avi") == "Mexican Slayride"
    assert episode_title("Show - S01E05 - Episode 5 WEBDL-1080p.mkv") == ""
    assert episode_title("The.West.Wing.6x12.365.Days.720p.WEB-DL.mkv") == "365 Days"
    assert episode_title("Adventure.Time.2x15.The.Real.You.HD.TV.mkv") == "The Real You"
    assert episode_title("The X-Files - S02E16 - Colony (1) Bluray-1080p.mkv") == "Colony (1)"
    assert episode_title("Show - S01E01E02 - Pilot WEBDL-1080p.mkv") == "Pilot"
    assert library.same_title("No Mas", "No Más") and not library.same_title("Pros and Cons", "Children of Jamestown")
    names = ["Mexican Slayride", "Children of Jamestown", "Pros and Cons"]
    seasons = {1: {"episodes": [{"season_number": 1, "episode_number": i + 1, "name": n, "id": i}
                                for i, n in enumerate(names)]}}
    ep = lambda name, s, e, end=None: {"path": f"shows/A/Season 01/{name}", "season": s, "episode": e, "episode_end": end}
    f, how = writer.tmdb_episodes_for(ep("The.A-Team.1x01-02.Mexican.Slayride.SD.TV.avi", 1, 1, 2), seasons)
    assert how == "number" and [x["name"] for x in f] == ["Mexican Slayride"]
    f, how = writer.tmdb_episodes_for(ep("The.A-Team.1x03.Children.of.Jamestown.SD.TV.avi", 1, 3), seasons)
    assert how == "moved" and f[0]["episode_number"] == 2
    f, how = writer.tmdb_episodes_for(ep("A - S01E02 - Something Else Entirely.mkv", 1, 2), seasons)
    assert how == "unsure" and f == "Children of Jamestown"
    f, how = writer.tmdb_episodes_for(ep("A - S01E03.mkv", 1, 3), seasons)
    assert how == "number" and f[0]["name"] == "Pros and Cons"
    f, how = writer.tmdb_episodes_for(ep("A - S01E09 - Nowhere.mkv", 1, 9), seasons)
    assert how == "missing"
    # The NFO keeps the file's own numbers, so the scan doesn't call it wrong.
    tmp = Path(tempfile.mkdtemp())
    v = tmp / "A/Season 01/The.A-Team.1x03.Children.of.Jamestown.SD.TV.avi"
    v.parent.mkdir(parents=True)
    v.write_bytes(b"")
    out = writer.write_show(tmp / "A", tmp, {"name": "A"}, seasons,
                            [dict(ep(v.name, 1, 3), path=str(v.relative_to(tmp)))], "en-US", False)
    root = ET.parse(v.with_suffix(".nfo")).getroot()
    assert (root.findtext("title"), root.findtext("episode")) == ("Children of Jamestown", "3"), out
    assert any("matched by title" in line for line in out)


MB_ACDC, MB_META = "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"
RG_BIB, RG_MOP = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
music_calls = []


def fake_music_json(url, headers=None, cache=True, secret=""):
    music_calls.append(url)
    if "/api/v1/artist" in url:
        return [{"id": 1, "artistName": "AC/DC", "foreignArtistId": MB_ACDC, "path": "/Library/AC_DC"}]
    if "/api/v1/trackfile" in url:
        return [{"path": "/Library/AC_DC/Back in Black (1980)/01 - Hells Bells.mp3", "albumId": 10}]
    if "/api/v1/album" in url:
        return [{"id": 10, "foreignAlbumId": RG_BIB}]
    if "ws/2/artist?" in url and "Metallica" in url:
        return {"artists": [{"id": MB_META, "name": "Metallica", "score": 100},
                            {"id": "x", "name": "Metallica Tribute Band", "score": 60}]}
    if "ws/2/artist?" in url:   # "Unknown Band": two bands with that exact name
        return {"artists": [{"id": "u1", "name": "Unknown Band", "score": 100, "country": "US"},
                            {"id": "u2", "name": "Unknown Band", "score": 100, "country": "GB"}]}
    if "ws/2/release-group?" in url:
        return {"release-groups": [{"id": RG_MOP, "title": "Master of Puppets", "first-release-date": "1986-03-03",
                                    "primary-type": "Album", "score": 100}]}
    if "coverartarchive.org/release-group/" + RG_BIB in url:
        return {"images": [{"front": True, "image": "https://caa/bib.jpg", "thumbnails": {"1200": "https://caa/bib-1200.jpg"}}]}
    if "coverartarchive.org" in url:
        return None
    if "fanart.tv/v3/music/" + MB_ACDC in url:
        return {"artistthumb": [{"url": "https://fa/fanart/thumb_low.jpg", "likes": "1"},
                                {"url": "https://fa/fanart/thumb_top.jpg", "likes": "9"}],
                "artistbackground": [{"url": "https://fa/fanart/bg.jpg", "likes": "2"}],
                "musiclogo": [{"url": "https://fa/fanart/old_logo.png", "likes": "5"}],
                "hdmusiclogo": [{"url": "https://fa/fanart/hd_logo.png", "likes": "0"}]}
    if "fanart.tv/v3/music/" + MB_META in url:
        return {"albums": {RG_MOP: {"albumcover": [{"url": "https://fa/fanart/mop.jpg", "likes": "3"}]}}}
    return None


def test_music():
    for f in ["AC_DC/Back in Black (1980)/01 - Hells Bells.mp3", "AC_DC/Highway to Hell (1979)/01 - Highway to Hell.mp3",
              "Metallica/Master of Puppets (1986)/CD1/01 - Battery.flac", "Unknown Band/Demo/01.mp3", "Empty/notes.txt"]:
        p = tmp / "music" / f
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"")
    (tmp / "music/AC_DC/Highway to Hell (1979)/albumart.jpg").write_bytes(JPEG)
    for h in (main.sources.mb, main.sources.web, main.sources.lidarr_http):
        h.get_json = fake_music_json
    writer.urllib.request.urlopen = fake_urlopen
    main.store["settings"].update(fanart_key="fk", lidarr_url="http://lidarr:8686", lidarr_key="lk")
    main.run_scan()
    items = main.index["items"]
    assert "artist:Empty" not in items
    acdc = items["artist:AC_DC"]
    assert [a["has_cover"] for a in acdc["albums"]] == [False, True]       # Back in Black: none; Highway: albumart.jpg
    assert main.missing(acdc) == ["artist photo", "fanart", "logo", "album covers"]
    assert items["artist:Metallica"]["albums"][0]["tracks"] == 1        # tracks in CD1/ count

    downloads.clear()
    music_calls.clear()
    main.do_write("artist:AC_DC", replace=False)
    m = main.store["matches"]["artist:AC_DC"]
    assert m["mbid"] == MB_ACDC and m["source"] == "Lidarr", m
    d = tmp / "music/AC_DC"
    got = [u for u, _ in downloads]
    assert "https://fa/fanart/thumb_top.jpg" in got and "https://fa/fanart/hd_logo.png" in got   # most liked; HD logo first
    assert (d / "folder.jpg").exists() and (d / "fanart.jpg").exists() and (d / "logo.png").exists()
    assert (d / "Back in Black (1980)/cover.jpg").exists() and "https://caa/bib-1200.jpg" in got
    assert not (d / "Highway to Hell (1979)/cover.jpg").exists()             # albumart.jpg already counts
    assert not any("musicbrainz.org" in u for u in music_calls)             # Lidarr knew everything
    assert main.missing(main.index["items"]["artist:AC_DC"]) == []

    # No Lidarr record: MusicBrainz search, and a cover from fanart.tv when the archive has none.
    main.do_write("artist:Metallica", replace=False)
    m = main.store["matches"]["artist:Metallica"]
    assert m["mbid"] == MB_META and m["source"] == "MusicBrainz"
    assert (tmp / "music/Metallica/Master of Puppets (1986)/cover.jpg").exists()
    assert m["albums"]["Metallica/Master of Puppets (1986)"] == RG_MOP

    # Two artists with the exact name: a person picks.
    main.do_write("artist:Unknown Band", replace=False)
    m = main.store["matches"]["artist:Unknown Band"]
    assert m["state"] == "review" and not m.get("mbid") and len(m["candidates"]) == 2
    assert not list((tmp / "music/Unknown Band").glob("*.jpg"))

    # Replacing by hand only accepts an image the picker offered.
    opts = main.images("artist:AC_DC", "poster")["images"]
    assert opts[0]["path"] == "https://fa/fanart/thumb_top.jpg" and opts[0]["source"] == "fanart.tv"
    try:
        main.set_image(main.SetImage(id="artist:AC_DC", kind="poster", path="https://evil.example/x.jpg"))
        raise AssertionError("accepted an image nobody offered")
    except main.HTTPException as e:
        assert e.status_code == 400
    n = len(downloads)
    v = main.set_image(main.SetImage(id="artist:AC_DC", kind="album0", path="https://caa/bib-1200.jpg"))
    assert v["albums"][0]["has_cover"] and len(downloads) == n + 1
    assert sorted(f.name for f in (d / "Back in Black (1980)").iterdir()) == ["01 - Hells Bells.mp3", "cover.jpg"]
    main.store["settings"].update(fanart_key="", lidarr_url="", lidarr_key="")


def test_lengths():
    """Files far shorter or longer than TMDB's runtime, or unreadable, are flagged."""
    from app import runtime
    assert runtime.verdict(None, 1320, "episode") == "unreadable"
    assert runtime.verdict(1250, 1320, "episode") is None              # a minute short: fine
    assert runtime.verdict(2520, 3600, "episode") is None              # "60 minutes" on TMDB, 42 without ads: fine
    assert runtime.verdict(480, 1320, "episode") == "short"
    assert runtime.verdict(2640, 1320, "episode") == "long"
    assert runtime.verdict(9000, 6600, "movie") is None                # an extended cut
    assert runtime.verdict(120, 180, "episode") is None                # TMDB runtime too small to judge
    d = Path(tempfile.mkdtemp())
    for n in ("A - S01E01 - Pilot.mkv", "A - S01E02 - Two.mkv", "A - S01E03-04 - Three.mkv"):
        (d / n).write_bytes(b"x")
    fake = {"A - S01E01 - Pilot.mkv": 1300.0, "A - S01E02 - Two.mkv": 500.0, "A - S01E03-04 - Three.mkv": 2600.0}
    saved = runtime.probe
    runtime.probe = lambda f: fake[f.name]
    try:
        durs = runtime.Durations(d / "durations.json")
        seasons = {1: {"episodes": [{"season_number": 1, "episode_number": n, "name": t, "runtime": 22}
                                    for n, t in ((1, "Pilot"), (2, "Two"), (3, "Three"), (4, "Four"))]}}
        eps = [{"path": "A - S01E01 - Pilot.mkv", "season": 1, "episode": 1, "episode_end": None},
               {"path": "A - S01E02 - Two.mkv", "season": 1, "episode": 2, "episode_end": None},
               {"path": "A - S01E03-04 - Three.mkv", "season": 1, "episode": 3, "episode_end": 4}]
        issues = runtime.check_show(durs, d, eps, seasons, writer.tmdb_episodes_for)
        # E02 is 8 minutes of a 22-minute episode. E03-04 is one 43-minute file named after "Three" only:
        # the title check keeps just that episode, so it's flagged as long rather than passed as a double.
        assert [(x["path"], x["problem"]) for x in issues] == [("A - S01E02 - Two.mkv", "short"),
                                                              ("A - S01E03-04 - Three.mkv", "long")], issues
        # A season whose files all run 10 minutes while TMDB says 30: TMDB is wrong, not the files.
        names = [f"B - S02E{n:02d} - Ep {n}.mkv" for n in range(1, 7)]
        for n in names:
            (d / n).write_bytes(b"x")
            fake[n] = 600.0
        fake[names[5]] = 250.0                                         # …but this one is cut short
        s2 = {2: {"episodes": [{"season_number": 2, "episode_number": k, "name": f"Ep {k}", "runtime": 30} for k in range(1, 7)]}}
        eps2 = [{"path": n, "season": 2, "episode": k + 1, "episode_end": None} for k, n in enumerate(names)]
        issues = runtime.check_show(durs, d, eps2, s2, writer.tmdb_episodes_for)
        assert [(x["path"], x["problem"]) for x in issues] == [(names[5], "short")], issues
        # Cached: an unchanged file isn't probed again.
        runtime.probe = lambda f: (_ for _ in ()).throw(AssertionError("probed again"))
        assert durs.get(d / "A - S01E01 - Pilot.mkv") == (1300.0, True)
    finally:
        runtime.probe = saved


def test_empty_files():
    """Movie files that are partly zeros are flagged, sound ones aren't, and only changed files are read again."""
    import random
    from app import holes
    if not main.index["items"]:
        test_end_to_end()
    size, old = 20 * 1024 * 1024, 1_600_000_000
    noise = random.Random(1).randbytes(size)
    d = Path(tempfile.mkdtemp())

    def make(name, data):
        (d / name).write_bytes(data)
        os.utime(d / name, (old, old))
        return d / name
    good = make("good.mkv", noise)
    bad = make("bad.mkv", noise[:size // 10] + bytes(size - size // 10))
    padded = make("padded.mkv", noise[:size // 2] + bytes(200_000) + noise[size // 2 + 200_000:])
    assert holes.percent(holes.measure(good)) == 0
    assert 87 <= holes.percent(holes.measure(bad)) <= 92
    assert holes.percent(holes.measure(padded)) == 0                   # a short run of padding is fine
    assert holes.measure(d / "gone.mkv") is None and holes.percent(None) is None

    shares = holes.EmptyShares(d / "empty.json")
    shares.check(bad)
    shares.save()
    shares = holes.EmptyShares(d / "empty.json")
    saved, reads = holes.measure, []
    holes.measure = lambda f: reads.append(f.name) or saved(f)
    try:
        shares.check(bad)
        assert not reads and shares.known(bad) > 0.8                   # remembered across restarts
        bad.write_bytes(noise)                                         # replaced, but may still be copying
        shares.check(bad)
        assert not reads
        os.utime(bad, (old + 5, old + 5))
        shares.check(bad)
        assert reads == ["bad.mkv"] and shares.known(bad) == 0
        holes.measure = lambda f: None                                 # a read error isn't remembered
        os.utime(bad, (old + 9, old + 9))
        shares.check(bad)
        assert shares.known(bad) is None
    finally:
        holes.measure = saved

    # Through the library: the flag reaches the list, and Stop ends the check.
    it = next(i for i in main.index["items"].values() if i["kind"] == "movie")
    f = main.MOVIES_DIR / it["file"]
    before = f.read_bytes()
    try:
        f.write_bytes(noise[:size // 2] + bytes(size // 2))
        os.utime(f, (old, old))
        assert main.view(it)["empty"] is None
        assert main.check_all_empty("movie") is True
        assert 45 <= main.view(it)["empty"] <= 55
        assert any("of the file is empty" in a["msg"] for a in main.activity)
        check = main.empties.check
        main.empties.check = lambda p: main.stop_all()
        try:
            assert main.check_all_empty("movie") is False and not main.empty_state["running"]
        finally:
            main.empties.check = check
    finally:
        f.write_bytes(before)


def test_arr():
    """Radarr and Sonarr entries are found by folder, then by id; keys stay private and only go where they belong."""
    import time as t
    import urllib.request as ur
    from fastapi import HTTPException
    import fake_arr
    from app import arr
    if not main.index["items"]:
        test_end_to_end()
    heat = main.get_item("movie:movies/Heat (1995)/Heat (1995) Bluray-1080p.mkv")
    alien = main.get_item("movie:movies/Shared/Alien (1979).mkv")
    chucky = main.get_item("show:shows-horror/Chucky")
    main.set_match(heat["id"], tmdb_id=949, state="matched")
    main.set_match(chucky["id"], tmdb_id=1399, state="matched")
    hd = [fake_arr.movie(1, "/movies/Heat (1995)", 949), fake_arr.movie(2, "/movies/Alien (1979)", 348)]
    uhd = [fake_arr.movie(7, "/data/movies-uhd/Heat (1995)", 949, monitored=False)]
    series = {"id": 3, "title": "Chucky", "titleSlug": "chucky", "path": "/tv/shows-horror/Chucky", "tvdbId": 385548, "monitored": True,
              "qualityProfileId": 4, "ratings": {"value": 7.7}, "seasons": [{"seasonNumber": 1, "monitored": True, "statistics": {"episodeFileCount": 3, "episodeCount": 4, "totalEpisodeCount": 5}}],
              "statistics": {"episodeFileCount": 3, "episodeCount": 4, "totalEpisodeCount": 5, "sizeOnDisk": 5}}
    eps = [{"seasonNumber": 1, "episodeNumber": n, "title": f"Title {n}", "airDate": d, "airDateUtc": d + "T01:00:00Z", "monitored": True, "hasFile": n < 4}
           for n, d in ((1, "2021-10-12"), (2, "2021-10-19"), (3, "2021-10-26"), (4, "2021-11-02"), (5, "2999-01-01"))]
    queue = [{"title": "Heat.2160p", "size": 100, "sizeleft": 25, "status": "downloading", "timeleft": "00:10:00"}]
    status = lambda n: {"system/status": {"appName": n}, "qualityprofile": fake_arr.PROFILES}
    stubbed, ur.urlopen = ur.urlopen, REAL_URLOPEN
    servers = [fake_arr.start({**status("Radarr"), "movie": hd, "movie/1": hd[0], "movie/2": hd[1], "queue/details": queue}),
               fake_arr.start({**status("Radarr"), "movie": uhd, "movie/7": uhd[0], "queue/details": []}),
               fake_arr.start({**status("Sonarr"), "series": [series], "series/3": series, "queue/details": [], "episode": eps})]
    (a, seen_a, _), (b, _, _), (c, _, _) = servers
    try:
        def save(rows):
            return main.post_settings(main.SettingsIn(arrs=rows))
        for bad in ({"type": "radarr", "url": "file:///etc/passwd", "key": "k"}, {"type": "radarr", "url": a, "key": ""}, {"type": "other", "url": a, "key": "k"}):
            try:
                save([bad])
                raise AssertionError(f"accepted {bad}")
            except HTTPException as e:
                assert e.status_code == 400 and not main.store["settings"]["arrs"]
        try:
            save([{"type": "sonarr", "url": a, "key": fake_arr.KEY}])
            raise AssertionError("took Radarr for Sonarr")
        except HTTPException as e:
            assert "is Radarr, not Sonarr" in e.detail, e.detail
        view = save([{"type": "radarr", "name": "Radarr", "url": a + "/", "key": fake_arr.KEY, "link": "https://radarr.example.com"},
                     {"type": "radarr", "name": "Radarr UHD", "url": b, "key": fake_arr.KEY},
                     {"type": "sonarr", "url": c, "key": fake_arr.KEY}])
        assert fake_arr.KEY not in str(view) and all(x["key_set"] for x in view["arrs"])
        # A key left empty is kept for the same address, and never sent to a new one.
        rows = [{**x, "key": ""} for x in view["arrs"]]
        save(rows)
        assert all(x["key"] == fake_arr.KEY for x in main.store["settings"]["arrs"])
        try:
            save([{**rows[0], "url": "http://127.0.0.1:9"}])
            raise AssertionError("kept the key for another address")
        except HTTPException as e:
            assert "API key" in e.detail
        for _ in range(100):
            if not main.arrs.refreshing:
                break
            t.sleep(0.02)
        main.arrs.refresh()

        r = main.title_arr(heat["id"])["entries"]
        assert [(e["server"], e["same_folder"]) for e in r] == [("Radarr", True), ("Radarr UHD", False)], r
        assert r[0]["url"] == "https://radarr.example.com/movie/949" and r[0]["quality"] == "Bluray-1080p" and r[0]["profile"] == "HD-1080p"
        assert r[0]["ratings"] == [["IMDb", "8.3"], ["Rotten Tomatoes", "83%"]] and r[0]["queue"][0]["percent"] == 75
        assert r[1]["monitored"] is False and fake_arr.KEY not in str(r)
        assert main.view(heat)["arr"] is True and main.view(alien)["arr"] is False       # shares its folder and has no id yet
        main.set_match(alien["id"], tmdb_id=348)
        assert main.view(alien)["arr"] is True
        main.store["matches"].pop(alien["id"])

        # A movie in two parts shares its folder with itself: linked by that folder, unless an id says it's another movie.
        find = lambda ids: main.arrs.find(main.arrs.servers()[0], "movies/Heat (1995)", ids, shared=True)
        assert find({})[1] and find({"tmdb": "949"})[1] and find({"tmdb": "5"}) == (None, False)

        r = main.title_arr(chucky["id"])["entries"][0]
        assert r["url"] == c + "/series/chucky" and (r["files"], r["wanted"]) == (3, 4)
        season = main.title_season(chucky["id"], 1)["episodes"]
        assert [(e["episode"], e["title"], bool(e["path"])) for e in season] == [(n, f"Title {n}", n < 4) for n in range(1, 6)], season
        assert season[3]["aired"] and not season[4]["aired"]
        assert all(m == "GET" for m, _, _ in seen_a)                                    # only ever reads

        # A server that stops answering: the saved list still links titles, and the page says what's wrong.
        servers[0][2]()
        fetch, arr.fetch = arr.fetch, lambda *a, **k: (_ for _ in ()).throw(arr.ArrError("Radarr didn't answer"))
        try:
            main.arrs.refresh()
            r = main.title_arr(heat["id"])["entries"][0]
            assert r["same_folder"] and "didn't answer" in r["error"] and r["url"].endswith("/movie/949")
            assert "didn't answer" in main.settings_view()["arrs"][0]["error"]
        finally:
            arr.fetch = fetch
        assert arr.Arrs(main.arrs.file, main.arrs.servers).find(main.arrs.servers()[0], "movies/Heat (1995)", {})[1]   # survives a restart

        f = main.title_facts(heat["id"])["facts"]
        assert f["directors"] == ["Michael Mann"] and f["certification"] == "R" and f["runtime"] == 170 and f["cast"][0]["role"] == "Vincent Hanna"
        assert main.title_facts(chucky["id"])["facts"]["seasons"][1]["name"] == "Season 1"
        assert main.title_facts(alien["id"]) == {"facts": None}
    finally:
        ur.urlopen = stubbed
        main.store["settings"]["arrs"] = []


def test_file_info():
    """The tracks of a real little file, and None for one that isn't a video."""
    import shutil
    import subprocess
    from app import info
    assert [info.resolution(*x) for x in ((3840, 1600), (1920, 800), (1440, 1080), (1280, 536), (720, 480))] == ["4K", "1080p", "1080p", "720p", "SD"]
    assert info.hdr({"color_transfer": "smpte2084"}) == "HDR10" and info.hdr({}) is None
    if not shutil.which("ffmpeg"):
        return
    f = Path(tempfile.mkdtemp()) / "a.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=s=1280x720:d=1", "-f", "lavfi", "-i", "sine=d=1", "-metadata:s:a:0", "language=eng",
                    "-c:v", "mpeg4", "-c:a", "ac3", str(f)], check=True)
    p = info.probe(f)
    assert p["video"]["name"] == "720p" and p["audio"][0]["codec"] == "ac3" and p["audio"][0]["lang"] == "eng" and p["duration"] > 0.9
    f.write_bytes(b"nope" * 100)
    assert info.probe(f) is None


def test_scan_title():
    """Scanning one title: checks its file anew, follows a replaced file, and drops one that is gone."""
    from fastapi import HTTPException
    if not main.index["items"]:
        test_end_to_end()
    d = main.MOVIES_DIR / "movies/Rescan (2001)"
    d.mkdir()
    size, old = 12 * 1024 * 1024, 1_600_000_000
    a = d / "Rescan (2001) Bluray-720p.mkv"
    a.write_bytes(bytes(size))
    os.utime(a, (old, old))
    main.index["items"].update({x["id"]: x for x in library.scan_movies_in(d, main.MOVIES_DIR)})
    one = "movie:movies/Rescan (2001)/Rescan (2001) Bluray-720p.mkv"
    main.set_match(one, tmdb_id=949, title="Rescan", state="picked")
    assert main.scan_title(main.ScanTitle(id=one)) == {"id": one}
    assert main.view(main.get_item(one))["empty"] == 100
    a.write_bytes(os.urandom(size))                                    # same size and date: only a forced look sees it
    os.utime(a, (old, old))
    (d / "poster.jpg").write_bytes(JPEG)
    main.rescan_title(one)
    v = main.view(main.get_item(one))
    assert v["empty"] == 0 and v["has"]["poster"]

    a.rename(d / "Rescan (2001) Remux-1080p.mkv")                      # replaced under a new name: same movie, same match
    two = "movie:movies/Rescan (2001)/Rescan (2001) Remux-1080p.mkv"
    assert main.rescan_title(one) == two and one not in main.index["items"]
    assert main.match_of(two)["title"] == "Rescan" and not main.match_of(one)

    root, main.MOVIES_DIR = main.MOVIES_DIR, main.MOVIES_DIR / "unmounted"        # a missing share isn't a deleted movie
    try:
        main.rescan_title(two)
        raise AssertionError("dropped a movie from a missing share")
    except HTTPException as e:
        assert e.status_code == 503 and two in main.index["items"]
    finally:
        main.MOVIES_DIR = root
    for f in d.iterdir():
        f.unlink()
    d.rmdir()
    assert main.rescan_title(two) is None and two not in main.index["items"]

    show = "show:shows-horror/Chucky"
    n = len(main.get_item(show)["episodes"])
    e = tmp / "tv/shows-horror/Chucky/Season 01/Chucky - S01E09 - x.mkv"
    e.touch()
    assert main.rescan_title(show) == show and len(main.get_item(show)["episodes"]) == n + 1
    e.unlink()
    main.rescan_title(show)


def test_arr_hook():
    """Radarr's and Sonarr's messages scan just the folder they are about, and nothing outside the library."""
    from fastapi import HTTPException
    from starlette.requests import Request
    if not main.index["items"]:
        test_end_to_end()
    main.store["settings"]["hook_key"] = "hook"
    req = lambda key: Request({"type": "http", "headers": [(b"x-api-key", key)] if key else []})
    for bad in (None, b"nope"):
        try:
            main.arr_hook(req(bad), {"eventType": "Test"})
            raise AssertionError("took a message without the key")
        except HTTPException as e:
            assert e.status_code == 401
    send = lambda body: main.arr_hook(req(b"hook"), body)["result"]
    assert send({"eventType": "Test", "instanceName": "Radarr", "movie": {"folderPath": "C:\\testpath"}}) == "test"

    d = main.MOVIES_DIR / "movies/Hooked (2002)"
    d.mkdir()
    (d / "Hooked (2002).mkv").write_bytes(bytes(12 * 1024 * 1024))
    one = "movie:movies/Hooked (2002)/Hooked (2002).mkv"
    imported = {"eventType": "Download", "movie": {"folderPath": "/movies/Hooked (2002)"}}
    assert send(imported) == send({**imported, "movie": {"folderPath": "/movies/movies/Hooked (2002)"}}) == "queued"   # two servers' views of it
    assert list(main.hook_due) == [("movie", "movies/Hooked (2002)")]
    for p in ("/movies/../../etc", "/etc", "/movies", "", None, "/movies/Never Downloaded (2030)", "a\0b/c"):
        assert send({"eventType": "Download", "movie": {"folderPath": p}}) == "no such folder here", p
    assert send({"eventType": "Health"}) == "ignored"

    def due():
        for k in main.hook_due:
            main.hook_due[k] = 0
        return main.scan_due()
    assert main.scan_due() > 1 and one not in main.index["items"]      # waits for more messages first
    main.index["scanning"] = True
    due()
    main.index["scanning"] = False
    assert main.hook_due                                               # and for a full scan to finish
    assert due() is None
    assert main.view(main.get_item(one))["empty"] == 100 and "100% of the file is empty" in main.activity[0]["msg"]

    (d / "Hooked (2002).mkv").unlink()                                 # deleted in Radarr, folder and all
    d.rmdir()
    assert send({"eventType": "MovieDelete", "movie": {"folderPath": "/movies/Hooked (2002)"}}) == "queued"
    due()
    assert one not in main.index["items"]

    e = main.TV_DIR / "shows-horror/Chucky/Season 01/Chucky - S01E08 - x.mkv"
    n = len(main.get_item("show:shows-horror/Chucky")["episodes"])
    e.touch()
    assert send({"eventType": "Download", "series": {"path": "/tv/shows-horror/Chucky"}}) == "queued"
    due()
    assert len(main.get_item("show:shows-horror/Chucky")["episodes"]) == n + 1
    e.unlink()
    main.rescan_title("show:shows-horror/Chucky")


def test_auto_filter():
    """Only a movie that is new, or got a new file, has its content filter started; damaged ones and a moved library don't."""
    if not main.index["items"]:
        test_end_to_end()
    started, carried = [], []

    class Filter:
        auto = staticmethod(lambda it: started.append(it["name"]) or True)
        carry = staticmethod(lambda a, b: carried.append((a, b)))
        sources = staticmethod(lambda it, fresh=False: [])
        rows = staticmethod(lambda items: [])
    main.store["settings"]["hook_key"] = "hook"
    d = main.MOVIES_DIR / "movies/Fresh (2007)"
    d.mkdir()
    was, main.wf = main.wf, Filter()

    def hook(event, folder="/movies/Fresh (2007)"):
        main.hook_event({"eventType": event, "movie": {"folderPath": folder}})
        for k in main.hook_due:
            main.hook_due[k] = 0
        main.scan_due()
    try:
        (d / "Fresh (2007) A.mkv").write_bytes(os.urandom(1 << 20))
        hook("Rename")
        assert not started
        hook("Download")
        assert started == ["Fresh (2007)"] or len(started) == 1, started
        started.clear()
        (d / "Fresh (2007) A.mkv").rename(d / "Fresh (2007) B.mkv")            # an upgrade under a new name
        hook("Download")
        assert len(started) == 1 and carried == [("movie:movies/Fresh (2007)/Fresh (2007) A.mkv", "movie:movies/Fresh (2007)/Fresh (2007) B.mkv")]
        started.clear()
        (d / "Fresh (2007) B.mkv").write_bytes(bytes(12 << 20))                # damaged
        os.utime(d / "Fresh (2007) B.mkv", (1_600_000_000, 1_600_000_000))
        hook("Download")
        assert not started
        assert not main.hook_imports

        items = dict(main.index["items"])
        one = next(i for i, x in items.items() if x["kind"] == "movie" and "Heat" in i)
        run = lambda ms: (started.clear(), main.auto_filter(ms), list(started))[2]
        assert len(run([items[one]])) == 1 and run([items[one]] * 51) == []
        main.store["settings"]["wf_auto"] = "off"
        assert run([items[one]]) == []
        main.store["settings"]["wf_auto"] = "find"
        main.new_movies({i: x for i, x in items.items() if i != one}, items)   # a full scan: only the one that wasn't there
        for _ in range(50):
            if started:
                break
            time.sleep(0.05)
        assert len(started) == 1 and "Heat" in started[0], started
    finally:
        main.wf = was
        main.store["settings"].pop("wf_auto", None)
        for f in d.iterdir():
            f.unlink()
        d.rmdir()
        main.sync_folder("movie", "movies/Fresh (2007)")


def test_replace():
    """Replacing deletes only a file that is damaged right now and is the one Radarr has, then searches."""
    import urllib.request as ur
    from fastapi import HTTPException
    import fake_arr
    from app import arr
    if not main.index["items"]:
        test_end_to_end()
    d = main.MOVIES_DIR / "movies/Damaged (2003)"
    d.mkdir()
    size, old = 12 * 1024 * 1024, 1_600_000_000
    f = d / "Damaged (2003) Remux-1080p.mkv"

    def put(data, name=f):
        name.write_bytes(data)
        os.utime(name, (old, old))
    put(bytes(size))
    one = "movie:movies/Damaged (2003)/Damaged (2003) Remux-1080p.mkv"
    main.sync_folder("movie", "movies/Damaged (2003)")
    main.set_match(one, tmdb_id=5, title="Damaged", state="picked")
    m = fake_arr.movie(1, "/movies/Damaged (2003)", 5)
    rec = m["movieFile"] = {"id": 77, "relativePath": f.name, "size": size}
    broken = set()

    def change(method, path, body):
        if path in broken:
            return False
        if method == "DELETE":
            f.unlink()
        return True
    stubbed, ur.urlopen = ur.urlopen, REAL_URLOPEN
    url, seen, stop = fake_arr.start({"movie": [m], "movie/1": m, "config/mediamanagement": {"recycleBin": ""}, "on change": change})
    s = {"id": "r", "type": "radarr", "name": "Radarr", "url": url, "key": fake_arr.KEY, "link": ""}
    main.store["settings"]["arrs"] = [s]
    changes = lambda: [(a, b, c) for a, b, c in seen if a != "GET"]
    body = main.Replace(id=one, server="r")

    def refused(code, why):
        try:
            main.replace_title(body)
            raise AssertionError("replaced it anyway")
        except HTTPException as e:
            assert e.status_code == code and why in e.detail, e.detail
        assert not changes() and f.exists()
    try:
        main.arrs.refresh()
        assert main.replace_check(body) == {"file": f.name, "size": size, "empty": 100, "server": "Radarr", "recycle_bin": ""}
        put(os.urandom(size))                                          # sound by now, though still listed as damaged
        refused(409, "no empty parts")
        put(bytes(size))
        for k, v in (("size", size + 1), ("relativePath", "Another.mkv")):
            was, rec[k] = rec[k], v
            refused(400, "another file")
            rec[k] = was
        extra = d / "Second.mkv"
        extra.touch()
        main.sync_folder("movie", "movies/Damaged (2003)")
        refused(400, "several video files")
        extra.unlink()
        main.sync_folder("movie", "movies/Damaged (2003)")
        broken.add("moviefile/77")                                     # Radarr can't delete it: nothing else is asked
        try:
            main.replace_title(body)
            raise AssertionError("went on without deleting")
        except HTTPException as e:
            assert e.status_code == 502 and "Nothing was deleted" in e.detail
        assert [c[0] for c in changes()] == ["DELETE"] and one not in main.store["replacing"]
        seen.clear()
        broken.clear()

        assert main.replace_title(body)["warning"] is None
        assert changes() == [("DELETE", "moviefile/77", None), ("PUT", "movie/editor", {"movieIds": [1], "monitored": True}),
                             ("POST", "command", {"name": "MoviesSearch", "movieIds": [1]})]
        assert one not in main.index["items"] and [w["name"] for w in main.jobs_status()["replacing"]] == ["Damaged (2003)"]
        main.sync_folder("movie", "movies/Damaged (2003)")             # Radarr's own message about the delete: still waiting
        assert one in main.store["replacing"]

        put(os.urandom(size), d / "Damaged (2003) Bluray-1080p.mkv")   # the new file: waiting is over, the match is kept
        main.sync_folder("movie", "movies/Damaged (2003)")
        two = "movie:movies/Damaged (2003)/Damaged (2003) Bluray-1080p.mkv"
        assert not main.store["replacing"] and main.match_of(two)["title"] == "Damaged"

        (d / "Damaged (2003) Bluray-1080p.mkv").unlink()               # deleted, but the search fails: said so, and listed
        put(bytes(size))
        main.sync_folder("movie", "movies/Damaged (2003)")
        broken.add("command")
        assert "search didn't start" in main.replace_title(body)["warning"]
        assert "search didn't start" in main.jobs_status()["replacing"][0]["warning"]
        main.replacing_forget(main.Forget(id=one))
        assert not main.store["replacing"]
    finally:
        stop()
        ur.urlopen = stubbed
        main.store["settings"]["arrs"] = []


def test_empty_episodes():
    """Episodes with missing parts are found, counted on the show, and forgotten once replaced."""
    if not main.index["items"]:
        test_end_to_end()
    show = "show:shows-horror/Chucky"
    e = main.TV_DIR / "shows-horror/Chucky/Season 01/Chucky - S01E19 - x.mkv"
    e.write_bytes(bytes(12 << 20))
    os.utime(e, (1_600_000_000, 1_600_000_000))
    main.sync_folder("show", "shows-horror/Chucky")
    rel = "shows-horror/Chucky/Season 01/Chucky - S01E19 - x.mkv"
    try:
        v = main.view(main.get_item(show), full=True)
        assert v["episodes_unchecked"], ([(x["path"], main.empties.known(main.TV_DIR / x["path"])) for x in v["episodes"]], main.empties.data.get(str(e)))
        assert main.check_all_empty("show") is True
        main.empties._flagged = (0, [])
        v = main.view(main.get_item(show), full=True)
        assert v["empty_episodes"] == 1 and v["damaged"] == {rel: 100} and v["empty"] is None, v["damaged"]
        assert "1 episode(s)" in main.activity[0]["msg"]
        e.write_bytes(os.urandom(12 << 20))
        main.check_title(show)
        main.empties._flagged = (0, [])
        assert main.view(main.get_item(show))["empty_episodes"] == 0
    finally:
        e.unlink()
        main.sync_folder("show", "shows-horror/Chucky")


def test_replace_episodes():
    """Replacing episodes deletes only files that are damaged right now and that Sonarr has, then searches for just those."""
    import urllib.request as ur
    from fastapi import HTTPException
    import fake_arr
    if not main.index["items"]:
        test_end_to_end()
    size, old = 12 << 20, 1_600_000_000
    d = main.TV_DIR / "shows-horror/Holey (2001)"
    (d / "Season 01").mkdir(parents=True)
    show = "show:shows-horror/Holey (2001)"

    def put(name, data=None):
        f = d / "Season 01" / name
        f.write_bytes(bytes(size) if data is None else data)
        os.utime(f, (old, old))
        return f"shows-horror/Holey (2001)/Season 01/{name}"
    a, b, c = put("Holey - S01E01 - a.mkv"), put("Holey - S01E02-E03 - b.mkv"), put("Holey - S01E04 - c.mkv", os.urandom(size))
    unknown, twin = put("Holey - S01E05 - e.mkv"), put("Holey - S01E01 - other copy.mkv", os.urandom(size))
    main.sync_folder("show", "shows-horror/Holey (2001)")
    rec = lambda i, p: {"id": i, "relativePath": "Season 01/" + p.split("/")[-1], "size": size}
    files = [rec(11, a), rec(12, b), rec(14, c)]
    eps = [{"id": 100 + n, "seasonNumber": 1, "episodeNumber": n, "episodeFileId": f} for n, f in ((1, 11), (2, 12), (3, 12), (4, 14), (5, 0))]
    broken = set()

    def change(method, path, body):
        if path in broken:
            return False
        if method == "DELETE":
            (main.TV_DIR / {"episodefile/11": a, "episodefile/12": b}[path]).unlink()
        return True
    series = {"id": 1, "title": "Holey", "titleSlug": "holey", "path": "/tv/shows-horror/Holey (2001)", "monitored": True}
    stubbed, ur.urlopen = ur.urlopen, REAL_URLOPEN
    url, seen, stop = fake_arr.start({"series": [series], "series/1": series, "episodefile": files, "episode": eps, "config/mediamanagement": {"recycleBin": ""}, "on change": change})
    main.store["settings"]["arrs"] = [{"id": "s", "type": "sonarr", "name": "Sonarr", "url": url, "key": fake_arr.KEY, "link": ""}]
    changes = lambda: [x for x in seen if x[0] != "GET"]
    body = lambda *p: main.ReplaceEpisodes(id=show, server="s", paths=list(p))

    def refused(code, why, *p):
        try:
            main.replace_episodes(body(*p))
            raise AssertionError("replaced it anyway")
        except HTTPException as e:
            assert e.status_code == code and why in e.detail, e.detail
    try:
        main.arrs.refresh()
        r = main.replace_episodes_check(body(a, b, c, unknown, "shows-horror/Chucky/x.mkv"))
        assert [(f["path"], f["empty"]) for f in r["files"]] == [(a, 100), (b, 100)] and r["monitored"] and r["recycle_bin"] == ""
        assert [w.split(".")[0] for _, w in r["skipped"]] == ["it has no empty parts any more", "Sonarr doesn't know this file", "it isn't in this show's folder any more"], r["skipped"]
        refused(409, "no empty parts", c)
        refused(409, "doesn't know this file", unknown)
        files[0]["size"] += 1
        refused(409, "doesn't know this file", a)
        files[0]["size"] -= 1
        files[0]["relativePath"] = files[0]["relativePath"].replace("Season 01", "Season 02")
        refused(409, "doesn't know this file", a)
        files[0]["relativePath"] = files[0]["relativePath"].replace("Season 02", "Season 01")
        assert not changes()
        broken.add("episodefile/11")
        refused(502, "Nothing was deleted", a)
        assert [x[:2] for x in changes()] == [("DELETE", "episodefile/11")] and not main.store["replacing"]
        broken.clear()
        seen.clear()

        broken.add("episodefile/12")                                       # the second can't be deleted: the first is still searched for
        r = main.replace_episodes(body(a, b))
        assert r["deleted"] == 1 and "not every file" in r["warning"]
        assert changes()[-1] == ("POST", "command", {"name": "EpisodeSearch", "episodeIds": [101]})
        assert (main.TV_DIR / b).exists() and [w["name"] for w in main.jobs_status()["replacing"]] == ["Holey (2001) S01E01"]
        broken.clear()
        seen.clear()
        r = main.replace_episodes(body(b))                                 # one file, two episodes
        assert r["warning"] is None and changes() == [("DELETE", "episodefile/12", None), ("PUT", "episode/monitor", {"episodeIds": [102, 103], "monitored": True}),
                                                      ("POST", "command", {"name": "EpisodeSearch", "episodeIds": [102, 103]})]
        main.sync_folder("show", "shows-horror/Holey (2001)")
        assert len(main.store["replacing"]) == 2                           # the other copy of E01 was there before: still waiting
        put("Holey - S01E03 - new.mkv", os.urandom(size))
        main.sync_folder("show", "shows-horror/Holey (2001)")
        assert [w["path"] for w in main.store["replacing"].values()] == [a]
        put("Holey - S01E01 - a.mkv", os.urandom(size + 5))                # the same name again, another file
        main.sync_folder("show", "shows-horror/Holey (2001)")
        assert not main.store["replacing"]

        put("Holey - S01E01 - a.mkv")
        main.sync_folder("show", "shows-horror/Holey (2001)")
        broken.add("command")
        assert "search didn't start" in main.replace_episodes(body(a))["warning"]
        assert main.jobs_status()["replacing"][0]["warning"].startswith("The search didn't start: Sonarr")
        main.forget_titles([main.get_item(show)])
        assert not main.store["replacing"]
    finally:
        stop()
        ur.urlopen = stubbed
        main.store["settings"]["arrs"] = []
        import shutil
        shutil.rmtree(d)
        main.sync_folder("show", "shows-horror/Holey (2001)")


def test_copies_on_other_disks():
    """On Unraid a deleted file can reappear from another disk: identical copies go too, a different file stays."""
    import tempfile as tf
    from fastapi import HTTPException
    from app import cleanup
    if not main.index["items"]:
        test_end_to_end()
    real, disks = Path.unlink, {}
    d = main.MOVIES_DIR / "movies/Double (1992)"

    def unlink(self, missing_ok=False):
        real(self, missing_ok=missing_ok)
        if disks.get(self.name):
            data, when = disks[self.name].pop(0)
            self.write_bytes(data)
            os.utime(self, (when, when))

    def put(name, *others):
        d.mkdir(exist_ok=True)
        (d / name).write_bytes(b"same")
        os.utime(d / name, (1_600_000_000, 1_600_000_000))
        disks[name] = list(others)
    same = (b"same", 1_600_000_000)
    Path.unlink = unlink
    try:
        put("a.avi", same, same)
        assert cleanup.unlink(d / "a.avi") is True and not (d / "a.avi").exists()
        for other in ((b"other one", 1_600_000_000), (b"same", 1_500_000_000)):
            put("a.avi", same, other)
            assert cleanup.unlink(d / "a.avi") is False and (d / "a.avi").read_bytes() == other[0]
        real(d / "a.avi")

        put("Double-part1.avi", same)
        put("Double-part2.avi", (b"other one", 1_600_000_000))
        put("Double (1992).mkv")
        main.sync_folder("movie", "movies/Double (1992)")
        drop = lambda n: main.delete_title_file(main.DeleteFile(id=f"movie:movies/Double (1992)/{n}", path=n, size=4, modified=1_600_000_000))
        assert drop("Double-part1.avi")["ok"] and not (d / "Double-part1.avi").exists()
        try:
            drop("Double-part2.avi")
            raise AssertionError("didn't say that another file is there")
        except HTTPException as e:
            assert e.status_code == 409 and "another disk" in e.detail
        assert (d / "Double-part2.avi").exists() and (d / "Double (1992).mkv").exists()
    finally:
        Path.unlink = real
        import shutil
        shutil.rmtree(d, ignore_errors=True)
        main.sync_folder("movie", "movies/Double (1992)")


def test_cleanup():
    """Leftovers are listed by strict rules, and only what is listed and unchanged is ever deleted."""
    import tempfile as tf
    from fastapi import HTTPException
    from app import cleanup
    k = cleanup.classify
    assert k("show", "shows/Chuck/Season 03/Chuck.Versus.the.Nacho.Sampler.mkv") is None
    assert k("movie", "movies/A (2000)/readme.txt") == "extra" and k("movie", "movies/notes.txt") is None and k("artist", "A/B/lyrics.txt") is None
    assert k("movie", "movies/A (2000)/._A.mkv") == k("artist", "A/.DS_Store") == "system" and k("movie", "movies/A (2000)/A.nfo") is None

    root, tv = Path(tf.mkdtemp()), Path(tf.mkdtemp())
    old = 1_600_000_000

    def put(rel, data=b"x", base=root):
        f = base / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(data)
        os.utime(f, (old, old))
        return f
    keep = [put("movies/A (2000)/A.mkv"), put("movies/A (2000)/A.nfo"), put("movies/A (2000)/poster.jpg"), put("movies/notes.txt"),
            put("movies/B (2001)/B.nfo-orig"), put("movies/B (2001)/B.mkv"),                  # the only .nfo there is
            put("movies/Disc (2002)/Disc.iso"), put("movies/Disc (2002)/poster.jpg"),         # not a video Curator knows, but something
            put("movies/Wanted (2030)/poster.jpg"), put("movies/Collection/poster.jpg"), put("filters/A.txt")]
    fake = put("movies/A (2000)/._mine", b"my own notes")
    gone = {"system": [put("movies/A (2000)/._A.mkv", cleanup.APPLE + b"x"), put("movies/.DS_Store")], "nfo": [put("movies/A (2000)/A.nfo-orig")],
            "extra": [put("movies/A (2000)/Downloaded from X.txt")]}
    put("movies/Gone (1999)/poster.jpg")
    put("movies/Gone (1999)/Subs/en.srt")
    (root / "movies/Bare (1998)").mkdir()
    (root / "movies/New (2031)").mkdir()
    for n in ("Gone (1999)", "Bare (1998)", "Wanted (2030)"):
        os.utime(root / "movies" / n, (old, old))
    outside = put("precious.srt", base=tv)
    (root / "movies/Linked (1997)").symlink_to(tv)
    put("movies/A (2000)/new.mkv.part")                                       # ctime is now: may still be downloading
    c = cleanup.Cleanup(lambda: {"movie": root}, lambda: [root / "filters"], lambda kind: {"wanted (2030)"}, lambda m: None)
    c._look()
    names = lambda cat: sorted(p for _, p in c.found[cat])
    assert names("husk") == ["movies/Bare (1998)", "movies/Gone (1999)"], names("husk")     # not the wanted, the new or the linked one
    assert names("system") == ["movies/.DS_Store", "movies/A (2000)/._A.mkv", "movies/A (2000)/._mine"]
    assert names("nfo") == ["movies/A (2000)/A.nfo-orig"] and names("extra") == ["movies/A (2000)/Downloaded from X.txt"] and not names("partial")
    drop = lambda cat: c._delete(cat, dict(c.found[cat]))
    gone["extra"][0].write_text("changed meanwhile")
    drop("extra")
    assert gone["extra"].pop().exists()
    put("movies/Bare (1998)/Bare.mkv")                                        # its video came after all
    for cat in ("system", "nfo", "husk"):
        drop(cat)
    assert not any(f.exists() for fs in gone.values() for f in fs) and not (root / "movies/Gone (1999)").exists()
    assert all(f.exists() for f in keep) and fake.read_bytes() == b"my own notes" and outside.exists() and (root / "movies/Bare (1998)/Bare.mkv").exists()
    c.found["extra"][("movie", "../" + tv.name + "/precious.srt")] = [1, old, 1]
    c.found["husk"][("movie", "movies/A (2000)")] = [1, int((root / "movies/A (2000)").stat().st_mtime), 9]
    drop("extra")
    drop("husk")
    assert outside.exists() and keep[0].exists()
    c.wanted = lambda kind: None                                              # Radarr's list can't be read
    put("movies/Gone (1999)/poster.jpg")
    os.utime(root / "movies/Gone (1999)", (old, old))
    c._look()
    assert not c.found["husk"] and c.unsure == ["movie"]

    mv = lambda f: {"id": "movie:" + f, "kind": "movie", "name": Path(f).stem, "file": f}
    ep = lambda s, e, p, e2=None: {"season": s, "episode": e, "episode_end": e2, "path": "shows/S/" + p}
    items = [mv("movies/Q (2021)/Q 2160p.mkv"), mv("movies/Q (2021)/Q Remux.mkv"), mv("movies/F (1982)/F-part1.mkv"), mv("movies/F (1982)/F-part2.mkv"),
             mv("movies/M (1999)/M.mkv"), mv("movies-uhd/M (1999)/M.mkv"), mv("Mickey/One.mkv"), mv("Mickey/Two.mkv"),
             {"id": "show:shows/S", "kind": "show", "name": "S", "file": "shows/S", "episodes": [
                 ep(1, 1, "a.mkv"), ep(1, 1, "b.mkv"), ep(1, 2, "c.mkv", 3), ep(1, 3, "d.mkv"), ep(1, 4, "e-part1.mkv"), ep(1, 4, "e-part2.mkv"), ep(1, 5, "f.mkv")]}]
    g = cleanup.copies(items, lambda x: "9" if "/M (" in x["file"] else None)
    assert [(x["name"], x["where"], len(x["files"])) for x in g] == [("M", "2 folders", 2), ("Q (2021)", "one folder", 2), ("S", "S01E01", 2), ("S", "S01E03", 2)], g
    assert g[2]["files"][0] == ("show:shows/S", "a.mkv", "shows/S/a.mkv")

    if not main.index["items"]:
        test_end_to_end()
    assert "copies" in main.get_cleanup()
    main.tidy.found["extra"] = {("movie", "x/y/z.txt"): [1, 1, 1]}
    for body, code in (({"category": "nope", "count": 1}, 400), ({"category": "extra", "count": 2}, 409), ({"category": "extra", "count": 1, "items": [["movie", "etc/passwd"]]}, 409)):
        try:
            main.cleanup_delete(main.CleanupDelete(**body))
            raise AssertionError("took it")
        except HTTPException as e:
            assert e.status_code == code
    main.tidy.found["extra"] = {}


def test_remove():
    """Removing a title takes its folder, its Radarr entry and its downloads, and never anything of another title."""
    import shutil
    import urllib.request as ur
    from fastapi import HTTPException
    import fake_arr
    if not main.index["items"]:
        test_end_to_end()
    root = main.MOVIES_DIR / "movies"

    def make(folder, *names):
        d = root / folder
        d.mkdir(exist_ok=True)
        for n in names:
            (d / n).parent.mkdir(exist_ok=True)
            (d / n).write_bytes(b"x")
        main.sync_folder("movie", f"movies/{folder}")
        return d, [f"movie:movies/{folder}/{n}" for n in names if n.endswith(".mkv")]
    d, (one,) = make("Doomed (2004)", "Doomed (2004).mkv", "poster.jpg", ".hidden", "Subs/en.srt")
    keep = main.MOVIES_DIR / "keep.txt"
    keep.write_text("keep")
    (d / "link").symlink_to(keep)
    (d / "linked").symlink_to(root / "Heat (1995)")
    main.set_match(one, tmdb_id=70, title="Doomed", state="picked")
    m = fake_arr.movie(1, "/movies/Doomed (2004)", 70)
    other = fake_arr.movie(2, "/movies/movies-uhd/Doomed (2004)", 70)
    broken, by_radarr = set(), []

    def change(method, path, sent):
        if path in broken:
            return False
        if path == "movie/1" and by_radarr:
            shutil.rmtree(d)
        return True
    stubbed, ur.urlopen = ur.urlopen, REAL_URLOPEN
    downloads = [{"id": 5, "downloadId": "A", "title": "Doomed.2160p"}, {"id": 6, "downloadId": "A", "title": "Doomed.2160p"}]
    base = {"config/mediamanagement": {"recycleBin": ""}, "on change": change}
    u1, seen1, stop1 = fake_arr.start({**base, "movie": [m], "movie/1": m, "queue/details": downloads})
    u2, seen2, stop2 = fake_arr.start({**base, "movie": [other], "movie/2": other, "queue/details": []})
    main.store["settings"]["arrs"] = [{"id": i, "type": "radarr", "name": n, "url": u, "key": fake_arr.KEY, "link": ""}
                                      for i, n, u in (("a", "Radarr", u1), ("b", "Radarr UHD", u2))]
    changes = lambda seen: [(a, b, c) for a, b, c in seen if a != "GET"]
    wait, main.REMOVE_WAIT = main.REMOVE_WAIT, 0.3

    def go(i, **kw):
        c = main.remove_check(i)
        return main.remove(main.RemoveTitle(**{"id": i, "count": c["count"], "size": c["size"], **kw}))

    def refused(code, why, i=one, **kw):
        try:
            go(i, **kw)
            raise AssertionError("removed it anyway")
        except HTTPException as e:
            assert e.status_code == code and why in e.detail, e.detail
    try:
        main.arrs.refresh()
        c = main.remove_check(one)
        assert c["whole"] and c["count"] == 5 and c["folder"] == "movies/Doomed (2004)", c     # a linked folder is not a file
        assert [(e["server"], e["same"], e["downloads"]) for e in c["entries"]] == [("Radarr", True, ["Doomed.2160p"]), ("Radarr UHD", False, [])]
        refused(409, "files changed", count=99)
        main.job_state["queued"][one] = "write"
        refused(409, "working on this")
        main.job_state["queued"].clear()
        m["path"] = "/movies/Elsewhere (2004)"
        refused(409, "moved this title")
        m["path"] = "/movies/Doomed (2004)"
        assert not changes(seen1) and not changes(seen2) and len(list(d.iterdir())) == 6
        broken.add("movie/1")
        refused(502, "deleted no files")
        assert (d / "poster.jpg").exists() and one in main.index["items"]
        broken.clear()
        seen1.clear()

        assert go(one, exclude=True) == {"ok": True, "removed_from": ["Radarr"], "problems": []}     # Radarr left the files: Curator does it
        assert changes(seen1) == [("DELETE", "queue/6", "removeFromClient=true&blocklist=false"), ("DELETE", "movie/1", "deleteFiles=true&addImportExclusion=true")]
        assert not changes(seen2)                                             # the other copy wasn't asked for
        assert not d.exists() and keep.read_text() == "keep" and (root / "Heat (1995)").is_dir() and any((root / "Heat (1995)").iterdir())
        assert one not in main.index["items"] and one not in main.store["matches"]

        make("Doomed (2004)", "Doomed (2004).mkv")                            # Radarr deletes the folder itself; both copies
        main.set_match(one, tmdb_id=70, title="Doomed", state="picked")
        by_radarr.append(1)
        main.REMOVE_WAIT = 5
        assert go(one, others=["b"])["removed_from"] == ["Radarr", "Radarr UHD"] and not d.exists()
        assert changes(seen2) == [("DELETE", "movie/2", "deleteFiles=true&addImportExclusion=false")]
        by_radarr.clear()
        main.REMOVE_WAIT = 0.3

        base["config/mediamanagement"]["recycleBin"] = "/bin"                 # still being moved to the bin: left alone
        make("Doomed (2004)", "Doomed (2004).mkv")
        main.set_match(one, tmdb_id=70, title="Doomed", state="picked")
        assert "recycle bin" in go(one)["problems"][0] and d.exists() and one in main.index["items"]
        base["config/mediamanagement"]["recycleBin"] = ""

        # Two different movies in one folder: only the one's own files, and Radarr is told to leave the folder.
        both, (x, y) = make("Pair", "Doomed (2004).mkv", "Saved (2005).mkv")
        (both / "Doomed (2004).en.srt").write_text("x")
        seen1.clear()
        m["path"] = "/movies/movies/Pair"
        main.arrs.refresh()
        main.set_match(x, tmdb_id=70, title="Doomed", state="picked")
        assert not main.remove_check(x)["whole"]
        go(x)
        assert changes(seen1)[-1] == ("DELETE", "movie/1", "deleteFiles=false&addImportExclusion=false")
        assert [f.name for f in both.iterdir()] == ["Saved (2005).mkv"] and y in main.index["items"]
        # Two files known to be the same movie: the folder is one title.
        _, (p1, p2) = make("Pair", "Saved (2005).mkv", "Saved (2005) 2160p.mkv")
        for i in (p1, p2):
            main.set_match(i, tmdb_id=71, title="Saved", state="picked")
        go(p1)
        assert not both.exists() and p2 not in main.index["items"]
        # Not matched to anything: by their names, strictly.
        vids = lambda folder, *stems: [{"id": f"movie:x/{folder}/{s}", "kind": "movie", "file": f"x/{folder}/{s}.mkv", "ids": {}} for s in stems]
        for folder, stems, want in (("Firefox (1982)", ("Firefox-part1", "Firefox-part2"), True), ("Herbie 2 (1974)", ("Herbie Rides Again cd1", "Herbie Rides Again cd2"), True),
                                    ("Unforgiven (1992)", ("Unforgiven (1992) Bluray-1080p - Remastered", "Unforgiven-part1", "Unforgiven-part2"), True),
                                    ("Alien (1979)", ("Alien (1979) Bluray-1080p", "Alien 3"), False), ("Alien (1979)", ("Alien", "Aliens"), False),
                                    ("Mickey Mouse", ("Short-part1", "Short-part2"), False), ("SubUrbia (1996)", ("SubUrbia (1997) WEBRip", "SubUrbia cd2"), False)):
            assert main.one_movie(vids(folder, *stems)) is want, (folder, stems)
        a, b = vids("Hallows (2010)", "Hallows-part1", "Hallows-part2")
        a["ids"], b["ids"] = {"tmdb": "1"}, {"tmdb": "2"}
        assert not main.one_movie([a, b])                                     # two films after all
        # A loose movie: never its category folder.
        loose = root / "Loose (2008).mkv"
        loose.write_bytes(b"x")
        main.index["items"].update({q["id"]: q for q in library.scan_movies_in(root, main.MOVIES_DIR)})
        c = main.remove_check("movie:movies/Loose (2008).mkv")
        assert not c["whole"] and c["count"] == 1
        go("movie:movies/Loose (2008).mkv")
        assert not loose.exists() and (root / "Heat (1995)").is_dir()

        s = main.TV_DIR / "shows-horror/Doomed Show"                          # a show, in no Sonarr
        (s / "Season 01").mkdir(parents=True)
        (s / "Season 01/Doomed Show - S01E01 - x.mkv").write_bytes(b"x")
        main.sync_folder("show", "shows-horror/Doomed Show")
        assert go("show:shows-horror/Doomed Show")["ok"] and not s.exists() and (main.TV_DIR / "shows-horror/Chucky").is_dir()
    finally:
        stop1()
        stop2()
        ur.urlopen = stubbed
        main.REMOVE_WAIT = wait
        main.store["settings"]["arrs"] = []
        keep.unlink()


def test_title_files():
    """Any file in a title's folder can be deleted, and nothing outside it."""
    from fastapi import HTTPException
    if not main.index["items"]:
        test_end_to_end()
    d = main.MOVIES_DIR / "movies/Filed (2005)"
    (d / "Subs").mkdir(parents=True)
    for n in ("Filed (2005).mkv", "Filed (2005).en.srt", "RARBG.txt", ".hidden", "Subs/2_English.srt"):
        (d / n).write_bytes(b"x")
    outside = main.MOVIES_DIR / "outside.txt"
    outside.write_text("keep")
    (d / "link").symlink_to(outside)
    (d / "linked folder").symlink_to(main.MOVIES_DIR / "movies/Heat (1995)")
    main.sync_folder("movie", "movies/Filed (2005)")
    one = "movie:movies/Filed (2005)/Filed (2005).mkv"
    ls = lambda i=one: {f["path"]: f for f in main.get_title_files(i)["files"]}
    assert set(ls()) == {"Filed (2005).mkv", "Filed (2005).en.srt", "RARBG.txt", ".hidden", "link", "Subs/2_English.srt"}, ls()
    assert ls()["Filed (2005).mkv"]["kind"] == "main" and ls()["Subs/2_English.srt"]["kind"] == "subtitles"

    def delete(path, i=one, **kw):
        f = {**(ls(i).get(path) or {"size": 1, "modified": 1}), **kw}
        return main.delete_title_file(main.DeleteFile(id=i, path=path, size=f["size"], modified=f["modified"]))["id"]

    def refused(code, *a, **kw):
        try:
            delete(*a, **kw)
            raise AssertionError(f"deleted {a}")
        except HTTPException as e:
            assert e.status_code == code, e.detail
    for p in ("../../outside.txt", str(outside), "", ".", "Subs", "../Heat (1995)/poster.jpg", "linked folder/poster.jpg", "nope.txt"):
        refused(404, p)
    refused(409, "RARBG.txt", size=99)                                 # not the file that was listed
    assert delete("RARBG.txt") == one and delete("Subs/2_English.srt") == one and delete(".hidden") == one
    assert delete("link") == one and outside.read_text() == "keep"     # the link goes, what it points to stays
    assert delete("Filed (2005).mkv") is None and one not in main.index["items"] and (d / "Filed (2005).en.srt").exists()

    # Movies sharing a folder, and a loose movie next to other movies' folders: only their own files.
    shared = main.MOVIES_DIR / "movies/Shared"
    (shared / "Alien (1979).en.srt").write_bytes(b"x")
    mine = ls("movie:movies/Shared/Alien (1979).mkv")
    assert {"Alien (1979).mkv", "Alien (1979).en.srt"} <= set(mine) and not any(n.startswith("Aliens") for n in mine), mine
    refused(404, "Aliens (1986).mkv", "movie:movies/Shared/Alien (1979).mkv")
    loose = main.MOVIES_DIR / "movies/Loose (2006).mkv"
    loose.write_bytes(b"x")
    main.index["items"].update({x["id"]: x for x in library.scan_movies_in(loose.parent, main.MOVIES_DIR)})
    assert set(ls("movie:movies/Loose (2006).mkv")) == {"Loose (2006).mkv"}
    assert delete("Loose (2006).mkv", "movie:movies/Loose (2006).mkv") is None
    outside.unlink()

    show = "show:shows-horror/Chucky"
    e = main.TV_DIR / "shows-horror/Chucky/Season 01/Chucky - S01E07 - x.mkv"
    e.touch()
    main.rescan_title(show)
    n = len(main.get_item(show)["episodes"])
    assert delete("Season 01/Chucky - S01E07 - x.mkv", show) == show and len(main.get_item(show)["episodes"]) == n - 1


def test_own_images():
    """Images uploaded or linked by hand: JPEG/PNG kept as they are, other formats converted, junk refused."""
    import io
    from fastapi import HTTPException
    from PIL import Image
    if not main.index["items"]:
        test_end_to_end()
    alien = main.get_item("movie:movies/Shared/Alien (1979).mkv")   # shares its folder: <stem>-poster names
    d = tmp / "movies/movies/Shared"

    def img(fmt, mode="RGB"):
        b = io.BytesIO()
        Image.new(mode, (60, 90), (10, 20, 30, 100) if mode == "RGBA" else (10, 20, 30)).save(b, fmt)
        return b.getvalue()

    main.save_own_image(alien, "poster", img("WEBP"), "uploaded")
    assert Image.open(d / "Alien (1979)-poster.jpg").format == "JPEG"
    png = img("PNG")
    main.save_own_image(alien, "poster", png, "uploaded")   # PNG replaces the JPEG and is kept byte for byte
    assert (d / "Alien (1979)-poster.png").read_bytes() == png and not (d / "Alien (1979)-poster.jpg").exists()
    main.save_own_image(alien, "logo", img("WEBP", "RGBA"), "uploaded")
    logo = Image.open(d / "Alien (1979)-clearlogo.png")
    assert logo.mode == "RGBA" and logo.getpixel((1, 1))[3] == 100
    assert "uploaded" in main.store["matches"][alien["id"]]["log"][0]["lines"][0]
    for bad in (b"not an image" * 200, img("PNG")[:200]):
        try:
            main.save_own_image(alien, "fanart", bad, "uploaded")
            raise AssertionError("junk was saved")
        except HTTPException as e:
            assert e.status_code == 400
    assert not list(d.glob("Alien (1979)-fanart.*"))


if __name__ == "__main__":
    test_parsing()
    test_multi_episode_nfos()
    test_nfo_markers()
    test_end_to_end()
    test_own_images()
    test_marker_sync()
    test_credits_detection()
    test_stop()
    test_lengths()
    test_empty_files()
    test_arr()
    test_file_info()
    test_scan_title()
    test_arr_hook()
    test_auto_filter()
    test_replace()
    test_title_files()
    test_empty_episodes()
    test_replace_episodes()
    test_copies_on_other_disks()
    test_cleanup()
    test_remove()
    test_auto_fill()
    test_episode_titles()
    test_music()
    print("ok", tmp)
