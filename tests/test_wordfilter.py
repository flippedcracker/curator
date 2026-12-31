"""Offline test of the word filter: a generated movie with embedded subtitles, and a fake whisper.

    .venv/bin/python tests/test_wordfilter.py   (needs ffmpeg; no speech model or network)
"""

import json
import os
import subprocess
import sys
import tempfile
import textwrap
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app import wordfilter as wfm  # noqa: E402

tmp = Path(tempfile.mkdtemp(prefix="curator-wf-test-"))
MOVIES = tmp / "movies"
folder = MOVIES / "movies" / "Test (2020)"
folder.mkdir(parents=True)
VIDEO = folder / "Test (2020).mkv"

SRT = """1
00:00:02,000 --> 00:00:04,000
Who the <i>fuck</i> are you?

2
00:00:05,000 --> 00:00:06,000
Nice day, isn't it?

3
00:00:08,000 --> 00:00:10,000
What the f--k. You
motherfucker!
"""
(tmp / "in.srt").write_text(SRT)
subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "sine=f=440:d=14",
                "-f", "lavfi", "-i", "color=c=black:s=64x64:d=14", "-i", str(tmp / "in.srt"),
                "-map", "1:v", "-map", "0:a", "-map", "2:s", "-c:v", "libx264", "-c:a", "aac", "-ac", "6",
                "-c:s", "srt", "-metadata:s:s:0", "language=eng", "-metadata:s:a:0", "language=eng", str(VIDEO)],
               check=True)
(folder / "Test (2020).fr.srt").write_text(SRT)                 # another language: not a source
(folder / "Test (2020).en.forced.srt").write_text(SRT)          # forced: listed last
(folder / "Test (2020).en.hi.srt").write_text(SRT.replace("Nice day", "Damn, nice day"))

# A fake whisper-cli: writes the JSON whisper.cpp writes with -ojf, with the words in $FAKE_WORDS
# ([[text, dtw seconds into the clip], ...]). It records its arguments so the test can check them.
fake = tmp / "whisper-cli"
fake.write_text(textwrap.dedent(f"""\
    #!{sys.executable}
    import json, os, sys
    a = sys.argv[1:]
    open({str(tmp / "args.txt")!r}, "a").write(json.dumps(a) + "\\n")
    words = json.loads(os.environ.get("FAKE_WORDS", "[]"))
    toks = [{{"text": " " + w, "t_dtw": int(t * 100), "offsets": {{"from": int(t * 1000), "to": int(t * 1000) + 100}}}}
            for w, t in words]
    json.dump({{"transcription": [{{"tokens": [{{"text": "[_BEG_]"}}] + toks}}]}}, open(a[a.index("-of") + 1] + ".json", "w"))
    """))
fake.chmod(0o755)
models = tmp / "models"
models.mkdir()
with open(models / "ggml-base.en.bin", "wb") as f:
    f.truncate(11_000_000)
os.environ.update(WHISPER_CLI=str(fake), WHISPER_MODELS_DIR=str(models))

settings = {"wf_model": "base.en", "wf_threads": 2}
notes = []
ITEM = {"id": "movie:movies/Test (2020)/Test (2020).mkv", "kind": "movie", "category": "movies",
        "name": "Test (2020)", "file": "movies/Test (2020)/Test (2020).mkv", "ids": {"imdb": "tt0000001"}}
wf = wfm.WordFilter(MOVIES, tmp / "data", tmp / "cache", settings.get, lambda m, i=None: notes.append(m),
                    lambda: [ITEM], lambda it: {"title": "Test", "year": 2020, "imdb": "tt0000001"})


def run_job(action, **opts):
    """Run a job the way the worker does, synchronously."""
    wf.current = {"id": ITEM["id"], "action": action, "done": 0, "total": 0, "step": ""}
    try:
        if action == "process":
            wf.process(ITEM)
        else:
            wf.load_source(ITEM, opts["source"])
    finally:
        wf.current = None


def test_matching():
    g = [{**x, "_rx": wfm.word_rx(x["words"])} for x in wfm.DEFAULT_GROUPS]
    found = lambda t: [t[a:b] for a, b, _ in wfm.find_words(t, g)]
    assert found("Who the fuck are you?") == ["fuck"]
    assert found("You motherfuckers!") == ["motherfuckers"]
    assert found("what the f--k, f***ing hell") == ["f--k", "f***ing", "hell"]
    assert found("out of the way, if you want") == []          # "f---" must not become "f" + space
    assert found("so cocky, spicy cumin, Fukushima, classic pass") == []
    assert found("Oh my God. God-damn it, bitches") == ["Oh my God", "God-damn", "bitches"]


def test_sources():
    srcs = wf.sources(ITEM)
    keys = [s["key"] for s in srcs]
    assert keys[0].startswith("embedded:"), keys
    assert "file:Test (2020).en.hi.srt" in keys and "file:Test (2020).fr.srt" not in keys
    assert keys[-1] == "file:Test (2020).en.forced.srt"
    assert wf.subs_summary(ITEM) == "embedded"


def test_process_publish():
    # Words heard in every window: "who the fuck are you" (clip times; the window starts 0.8 s before the line).
    os.environ["FAKE_WORDS"] = json.dumps([["Who", 0.8], ["the", 1.0], ["fuck", 1.25], ["are", 1.6], ["you?", 1.8]])
    run_job("process")
    st = wf.state(ITEM["id"])
    hits = st["hits"]
    words = sorted(h["word"].lower() for h in hits)
    assert "fuck" in words and "f--k" in words and "motherfucker" in words, words
    first = next(h for h in hits if h["cue"] == 0)
    assert first["how"] == "heard"
    assert abs(first["start"] - (2.0 - 0.8 + 1.25 - 0.1)) < 0.01, first      # dtw - 0.1
    assert abs(first["end"] - (2.0 - 0.8 + 1.6 + 0.05)) < 0.01, first        # next word's dtw + 0.05
    args = json.loads((tmp / "args.txt").read_text().splitlines()[0])
    assert "-nfa" in args and args[args.index("--dtw") + 1] == "base.en", args
    # The line with two words: one heard, the other placed by estimate within the line.
    third = [h for h in hits if h["cue"] == 2]
    assert len(third) == 2 and {h["how"] for h in third} == {"heard", "estimated"}, third
    est = next(h for h in third if h["how"] == "estimated")
    assert 8.0 <= est["start"] < est["end"] <= 10.0

    # Keep one word by hand; processing again keeps that choice.
    i = next(n for n, h in enumerate(hits) if h["cue"] == 0)
    wf.set_hit(ITEM["id"], i, mute=False)
    run_job("process")
    again = next(h for h in wf.state(ITEM["id"])["hits"] if h["cue"] == 0)
    assert again["mute"] is False and again["by_hand"]
    j = next(n for n, h in enumerate(wf.state(ITEM["id"])["hits"]) if h["cue"] == 2)
    wf.set_hit(ITEM["id"], j, start=8.2, end=8.9)
    run_job("process")
    moved = [h for h in wf.state(ITEM["id"])["hits"] if h["how"] == "by hand"]
    assert len(moved) == 1 and (moved[0]["start"], moved[0]["end"]) == (8.2, 8.9), moved

    # An existing filter made elsewhere: a scene skip and a mute of its own.
    wf.filters_dir.mkdir(parents=True, exist_ok=True)
    f = wf.filter_file(ITEM)
    f.write_text("WEBVTT MovieContentFilter 1.1.0\n\nNOTE\nSTART 00:00:00.500\nEND 00:00:13.000\n\n"
                 "00:00:11.000 --> 00:00:12.000\nsex=high=both # a scene\n\n"
                 "00:00:05.100 --> 00:00:05.400\nswearing=high=audio # f-word\n")
    cues = lambda: wfm.parse_mcf(f.read_text())["cues"]
    d = wf.detail(ITEM)
    assert [(o["key"], o["on"], o["label"]) for o in d["other"]] == [("5.100-5.400", True, "f-word")], d["other"]
    assert d["existing"]["skips"][0]["label"] == "a scene"
    r = wf.publish(ITEM)
    m = wfm.parse_mcf(f.read_text())
    assert m["start"] == 0.5 and m["end"] == 13.0                      # kept from the file
    assert sum(not c["mute"] for c in m["cues"]) == 1
    assert sum(c["mute"] and not c["ours"] for c in m["cues"]) == 1
    ours = [c for c in m["cues"] if c["ours"]]
    assert len(ours) >= 1 and r["mutes"] == len(ours) + 1
    assert all(0 <= c["start"] < c["end"] for c in m["cues"])
    assert "IMDB http://www.imdb.com/title/tt0000001/" in f.read_text()
    assert wf.rows([ITEM])[0]["state"] == "published"
    # Publishing again replaces this tool's mutes instead of adding to them.
    wf.publish(ITEM)
    assert len([c for c in cues() if c["ours"]]) == len(ours)

    # Each mute has its own switch. One from the file, switched off, leaves the file but stays listed.
    wf.set_mutes(ITEM["id"], [{"kind": "other", "key": "5.100-5.400", "on": False}])
    assert wf.rows([ITEM])[0]["state"] == "ready"
    wf.publish(ITEM)
    assert not [c for c in cues() if c["mute"] and not c["ours"]]
    assert [o["on"] for o in wf.detail(ITEM)["other"]] == [False]
    wf.set_mutes(ITEM["id"], [{"kind": "other", "key": "5.100-5.400", "on": True}])
    wf.publish(ITEM)
    assert [c["start"] for c in cues() if c["mute"] and not c["ours"]] == [5.1]
    # A word switched off leaves the file too; so does everything, but scene skips stay.
    words = [{"kind": "word", "index": n, "on": False} for n in range(len(wf.state(ITEM["id"])["hits"]))]
    wf.set_mutes(ITEM["id"], words + [{"kind": "other", "key": "5.100-5.400", "on": False}])
    wf.publish(ITEM)
    assert [c["mute"] for c in cues()] == [False]
    wf.set_mutes(ITEM["id"], [{**w, "on": True} for w in words] + [{"kind": "other", "key": "5.100-5.400", "on": True}])
    wf.publish(ITEM)
    try:
        wf.set_mutes(ITEM["id"], [{"kind": "other", "key": "nope", "on": False}])
        raise AssertionError("an unknown mute was accepted")
    except ValueError:
        pass

    # The file rewritten by something else (the skill): its mutes are read in again, keeping switches by time.
    wf.set_mutes(ITEM["id"], [{"kind": "other", "key": "5.100-5.400", "on": False}])
    time.sleep(0.05)
    text = f.read_text() + "\n00:00:12.500 --> 00:00:12.900\nswearing=high=audio # another\n"
    f.write_text(text)
    other = {o["key"]: o["on"] for o in wf.detail(ITEM)["other"]}
    assert other == {"5.100-5.400": False, "12.500-12.900": True}, other

    # A Curator with no record of this movie (new data folder) sees every mute in the file, its own earlier
    # ones included, and publishing keeps them all.
    fresh = wfm.WordFilter(MOVIES, tmp / "data2", tmp / "cache", settings.get, lambda m, i=None: None,
                           lambda: [ITEM], lambda it: {"title": "Test", "year": 2020})
    seen = fresh.detail(ITEM)["other"]
    assert len(seen) == sum(c["mute"] for c in cues()) and any(o["curator"] for o in seen), seen
    before = sum(c["mute"] for c in cues())
    fresh.publish(ITEM)
    assert sum(c["mute"] for c in cues()) == before

    # Nothing heard: every word is placed by estimate, except the one given times by hand.
    os.environ["FAKE_WORDS"] = "[]"
    run_job("process")
    assert sorted(h["how"] for h in wf.state(ITEM["id"])["hits"]) == ["by hand", "estimated", "estimated"]


def test_never():
    """A word is never muted in one movie or in any; choices made by hand and published files are respected."""
    hits = lambda: wf.state(ITEM["id"])["hits"]
    of = lambda w: [h for h in hits() if h["word"].lower() == w]
    muted = lambda: [c for c in wfm.parse_mcf(wf.filter_file(ITEM).read_text())["cues"] if c["ours"]]
    os.environ["FAKE_WORDS"] = "[]"
    for h in hits():
        h.update(mute=True, by_hand=False, how="heard")
    run_job("process")
    wf.publish(ITEM)
    n = len(muted())
    assert of("fuck")[0]["mute"] and n
    r = wf.set_never(ITEM["id"], " Fuck ", False)
    assert r == {"changed": 1, "published": 0, "failed": 0} and not of("fuck")[0]["mute"]
    assert wf.rows([ITEM])[0]["state"] == "ready" and len(muted()) == n                 # one movie: publishing is asked for
    assert all(h["mute"] for h in hits() if h["word"].lower() != "fuck")                # "motherfucker" is another word
    run_job("process")
    assert not of("fuck")[0]["mute"] and wf.detail(ITEM)["never"] == ["fuck"]           # and after finding them again
    i = hits().index(of("fuck")[0])
    wf.set_mutes(ITEM["id"], [{"kind": "word", "index": i, "on": True}])                # this one, by hand, all the same
    run_job("process")
    assert of("fuck")[0]["mute"]
    wf.set_never(None, "fuck", True)                                                    # from the word list: that choice stays
    assert of("fuck")[0]["mute"]
    wf.set_never(ITEM["id"], "fuck", False)                                             # said on this movie: the last word
    assert not of("fuck")[0]["mute"]
    assert wf.set_never(ITEM["id"], "fuck", False, on=False)["changed"] == 0 and not of("fuck")[0]["mute"]   # still never in any
    wf.publish(ITEM)
    n = len(muted())
    r = wf.set_never(None, "fuck", True, on=False)
    assert r["published"] == 1 and of("fuck")[0]["mute"] and len(muted()) == n + 1      # every movie: the file follows
    assert wf.rows([ITEM])[0]["state"] == "published" and wf.never == []
    assert wfm.norm_word("God-damn") == wfm.norm_word("god  damn")
    try:
        wf.set_never(None, "  ", True)
        raise AssertionError("took an empty word")
    except ValueError:
        pass


def test_publish_many():
    """Several at once: what is ready is published, and no filter file is taken away without being asked."""
    f = wf.filter_file(ITEM)
    words = [{"kind": "word", "index": n, "on": True} for n in range(len(wf.state(ITEM["id"])["hits"]))]
    wf.set_mutes(ITEM["id"], words)
    new = {**ITEM, "id": "movie:movies/None (2000)/None.mkv", "file": "movies/None (2000)/None.mkv", "name": "None"}
    r = wf.publish_many([ITEM, new])
    assert r["published"] == 1 and r["mutes"] and r["nothing"] == 1 and not r["failed"], r
    assert wf.rows([ITEM])[0]["state"] == "published"
    others = [{"kind": "other", "key": o["key"], "on": False} for o in wf.state(ITEM["id"])["other"]]
    skips = [x["on"] for x in wf.state(ITEM["id"])["skips"]]
    for x in wf.state(ITEM["id"])["skips"]:
        x["on"] = False
    wf.set_mutes(ITEM["id"], [{**w, "on": False} for w in words] + others)
    before = f.read_text()
    assert wf.publish_many([ITEM])["nothing"] == 1 and f.read_text() == before
    for x, on in zip(wf.state(ITEM["id"])["skips"], skips):
        x["on"] = on
    wf.set_mutes(ITEM["id"], words)
    wf.queued[ITEM["id"]] = "process"
    assert "being worked on" in wf.publish_many([ITEM])["failed"][0]
    wf.queued.clear()
    wf.publish(ITEM)


def test_auto():
    """New movies: found once there are subtitles, published only when asked to and never over a filter."""
    d = MOVIES / "movies" / "New (2021)"
    d.mkdir()
    v = d / "New (2021).mkv"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", str(VIDEO), "-map", "0:v", "-map", "0:a", "-c", "copy", str(v)], check=True)
    new = {**ITEM, "id": "movie:movies/New (2021)/New (2021).mkv", "name": "New (2021)", "file": "movies/New (2021)/New (2021).mkv"}
    asked = []
    w = wfm.WordFilter(MOVIES, tmp / "data3", tmp / "cache3", settings.get, lambda m, i=None: notes.append(m), lambda: [new], lambda it: {"title": "New"})
    w.bazarr_search = lambda it: asked.append(it["id"])
    st = lambda: w.state(new["id"])

    def until(what):
        for _ in range(100):
            if what():
                return
            time.sleep(0.1)
        raise AssertionError((notes[-3:], st()))
    settings.update(bazarr_url="http://x", bazarr_key="k", wf_auto="find")
    try:
        assert w.auto(new)
        until(lambda: asked and (st().get("auto") or {}).get("asked"))
        w.auto_step()
        assert len(asked) == 1 and w.rows([new])[0]["waiting"] and st().get("hits") is None      # asked once, still waiting
        (d / "New (2021).en.srt").write_text(SRT)
        w.auto_step()
        until(lambda: not st().get("auto") and not w.job_of(new["id"]))
        assert len(st()["hits"]) == 3 and not w.filter_file(new).exists() and w.rows([new])[0]["state"] == "ready"
        assert not w.auto(new)                                                 # the same file: done before

        settings["wf_auto"] = "publish"
        os.utime(v, (1_600_000_000, 1_600_000_000))                            # another file under the same name
        assert w.auto(new)
        until(lambda: not st().get("auto") and not w.job_of(new["id"]))
        assert w.filter_file(new).exists()
        before = w.filter_file(new).read_text()
        os.utime(v, (1_600_000_100, 1_600_000_100))
        w.set_never(new["id"], "fuck", False)
        assert w.auto(new)
        until(lambda: not st().get("auto") and not w.job_of(new["id"]))
        assert w.filter_file(new).read_text() == before and "already has a filter" in notes[-1]

        cues = w.working(new["id"])["cues"]
        w.save_cues(new["id"], [[a, b, t + " x"] for a, b, t in cues])         # edited by hand: a new file doesn't discard that
        os.utime(v, (1_600_000_200, 1_600_000_200))
        w.auto(new)
        until(lambda: not st().get("auto"))
        assert w.working(new["id"])["edited"] and "edited here" in notes[-1]

        assert w.working(new["id"]) and w.filter_file(new).exists()
        twin = {**new, "id": "movie:movies-uhd/New (2021)/New (2021).mkv"}     # its filter goes by the same name
        w.movie_items = lambda: [new, twin]
        saved = json.dumps(w.state(new["id"])), w.working(new["id"])
        w.forget([new])
        assert w.filter_file(new).exists() and not w.working(new["id"]) and new["id"] not in w.movies
        w.movie_items = lambda: [new]
        w.forget([new])
        assert not w.filter_file(new).exists()
        w.movies[new["id"]] = json.loads(saved[0])
        w._save_working(new["id"], saved[1])

        w.carry(new["id"], "movie:other")
        assert w.movies["movie:other"] == {"never": ["fuck"]}
        (d / "New (2021).en.srt").unlink()
        w.movies[new["id"]] = {"auto": {"since": time.time() - 4 * 86400}}     # waited long enough
        (w.subs_dir / f"{w._key(new['id'])}.json").unlink()
        w.auto_step()
        assert "auto" not in st() and "no English subtitles" in notes[-1]
        for g in w.groups:
            g["on"] = False
        assert not w.auto(new)                                                 # nothing to look for
    finally:
        for k in ("bazarr_url", "bazarr_key", "wf_auto"):
            settings.pop(k)


def test_editing():
    w = wf.working(ITEM["id"])
    cues = [list(c) for c in w["cues"]]
    cues[1][2] = "Nice day, damn it."
    wf.save_cues(ITEM["id"], cues)
    groups = [{**g, "_rx": wfm.word_rx(g["words"])} for g in wf.word_groups()]
    for g in groups:
        g["on"] = True
    wf.set_groups(groups)
    d = wf.detail(ITEM)
    assert d["stale"] and 1 in d["flags"], d["flags"]
    wf.shift(ITEM["id"], -0.5)
    assert wf.working(ITEM["id"])["cues"][0][0] == 1.5
    r = wf.save_srt(ITEM)                      # embedded source: writes <stem>.en.srt
    assert r == {"exists": "Test (2020).en.srt"} or r == {"written": "Test (2020).en.srt"}
    if "exists" in r:
        r = wf.save_srt(ITEM, overwrite=True)
    text = (folder / "Test (2020).en.srt").read_text()
    assert "00:00:01,500 --> 00:00:03,500" in text and "damn it" in text
    assert wf.working(ITEM["id"])["source"] == "file:Test (2020).en.srt"
    assert wfm.parse_subs("WEBVTT\n\n00:01.000 --> 00:02.500 align:start\nHello\n") == [[1.0, 2.5, "Hello"]]


def test_clip():
    data = wf.clip(ITEM, 1.0, 4.0, muted=True)
    assert data[:3] == b"ID3" or data[:2] in (b"\xff\xfb", b"\xff\xf3"), data[:4]


def test_scenes():
    """Scene skips: read from the file, switched and edited here, published; hints from the subtitles."""
    cues = [[100.0, 102.0, "Come to bed."], [104.0, 105.0, "[MOANING]"], [130.0, 131.0, "(bed creaking)"],
            [500.0, 502.0, "Nice weather."], [900.0, 901.0, "[sighs]"], [1500.0, 1502.0, "Are you having sex? Sex!"]]
    hints, tags = wfm.scene_hints(cues)
    assert tags
    assert [(h["start"], h["end"], h["score"]) for h in hints] == [(85.0, 146.0, 7), (1485.0, 1517.0, 3)], hints
    assert hints[1]["lines"][0][2] == [[8, 18], [20, 23]]               # "having sex" and "Sex", merged spans
    assert wfm.scene_hints([[1.0, 2.0, "Hello there."]]) == ([], False)

    f = wf.filter_file(ITEM)
    d = wf.detail(ITEM)
    skips = d["skips"]
    assert [(x["start"], x["end"], x["spans"][0][:3], x["on"]) for x in skips] == [(11.0, 12.0, ["sex", "high", "both"], True)]
    assert d["skip_cats"][0][0] == "sex" and d["hints"] == [] and d["hint_tags"] is False

    # Switch the file's skip off and add one: only the new one is published; the old one stays listed, off.
    first = skips[0]
    new = {"start": 2.0, "end": 4.5, "spans": [["toplessness", "high", "both", "sunbathing"], ["bareButtocks", "medium", "both", ""]]}
    wf.set_skips(ITEM, [{**first, "on": False}, new], duration=14)
    assert wf.rows([ITEM])[0]["state"] == "ready" and wf.rows([ITEM])[0]["skips_on"] == 1
    r = wf.publish(ITEM)
    assert r["skips"] == 1
    text = f.read_text()
    assert "00:00:02.000 --> 00:00:04.500\ntoplessness=high=both # sunbathing\nbareButtocks=medium=both\n" in text, text
    assert "sex=high=both" not in text
    listed = wf.detail(ITEM)["skips"]
    assert [(x["start"], x["on"]) for x in listed] == [(2.0, True), (11.0, False)]
    assert listed[1]["id"] == first["id"]

    # Bad edits are refused.
    for bad in ({"start": 5, "end": 4, "spans": [["sex"]]}, {"start": 1, "end": 2, "spans": []},
                {"start": 1, "end": 2, "spans": [["sex scene", "high", "both"]]}, {"start": 1, "end": 30, "spans": [["sex"]]}):
        try:
            wf.set_skips(ITEM, [bad], duration=14)
            raise AssertionError(f"accepted {bad}")
        except ValueError:
            pass
    # Notes can't break the file.
    out = wf.set_skips(ITEM, listed + [{"start": 6, "end": 7, "spans": [["nudity", "x", "y", "two\nlines --> here"]]}], duration=14)
    assert out[1]["spans"][0] == ["nudity", "high", "both", "two lines → here"]

    # Rewritten by something else: its skips are read in again, switches kept by time, the off one still listed.
    wf.publish(ITEM)
    time.sleep(0.05)
    f.write_text(f.read_text() + "\n00:00:08.000 --> 00:00:09.000\nviolence=high=both # fight\n")
    got = [(x["start"], x["on"]) for x in wf.detail(ITEM)["skips"]]
    assert got == [(2.0, True), (6.0, True), (8.0, True), (11.0, False)], got

    # Hints: dismissed ones are remembered; one inside a skip is marked covered.
    wf.save_cues(ITEM["id"], [[3.0, 4.0, "[moaning] Take your clothes off."], [12.5, 13.0, "[panting] [moaning]"]])
    hints = wf.detail(ITEM)["hints"]
    assert [(h["covered"], h["dismissed"]) for h in hints] == [(True, False)], hints
    wf.dismiss_hint(ITEM["id"], hints[0]["key"])
    assert wf.detail(ITEM)["hints"][0]["dismissed"]

    # Frames and cuts.
    jpg = wf.frame(ITEM, 3.0, 160)
    assert jpg[:3] == b"\xff\xd8\xff" and wf.frame(ITEM, 3.0, 160) == jpg      # second time from the cache
    cut = folder / "Cut (2020).mkv"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                    "color=c=red:s=64x64:d=3[a];color=c=blue:s=64x64:d=3[b];[a][b]concat=n=2:v=1",
                    "-c:v", "libx264", str(cut)], check=True)
    cuts = wf.shots({**ITEM, "file": "movies/Test (2020)/Cut (2020).mkv"}, 1.0, 5.0)
    assert len(cuts) == 1 and abs(cuts[0] - 3.0) < 0.1, cuts

    # A file whose frames time out (a damaged index): remembered, so the rest of a strip fails at once.
    calls = []
    real = wfm.subprocess.run

    def slow_run(cmd, **kw):
        calls.append(cmd)
        raise wfm.subprocess.TimeoutExpired(cmd, kw.get("timeout"))
    wfm.subprocess.run = slow_run
    try:
        for t in (5.0, 6.0):
            try:
                wf.frame(ITEM, t, 160)
                raise AssertionError("a timed-out frame came back")
            except ValueError as e:
                assert "index" in str(e)
        assert len(calls) == 1, calls                       # the second frame didn't run ffmpeg
        try:
            wf.shots(ITEM, 1.0, 5.0)
            raise AssertionError("cuts were read from a slow file")
        except ValueError:
            pass
        assert len(calls) == 1
    finally:
        wfm.subprocess.run = real
    assert wf.frame({**ITEM, "file": "movies/Test (2020)/Cut (2020).mkv"}, 1.0, 160)[:3] == b"\xff\xd8\xff"   # other files still work


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
