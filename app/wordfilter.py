"""Word filter: mute chosen words in movies, for players that read MovieContentFilter files (.mcf).

Rivulet (Apple TV) loads `<video file name>.mcf` from a folder URL and mutes each cue marked
`channel=audio` during playback. The movie file itself is never changed.

How a movie is processed:
  1. Its English text subtitles (embedded, or a sidecar file such as Bazarr's `<name>.en.srt`)
     are copied into a working copy that can be edited here.
  2. Every subtitle line containing a word from the word list is flagged.
  3. whisper.cpp re-hears just that line (the centre channel of 5.1 audio, where dialogue is, with
     the full mix as a fallback) to find exactly when the word is said. If it can't, the word's
     place is estimated from its position in the line and a wider stretch is muted.
  4. Publishing writes `filters/<video file stem>.mcf`. Cues this tool didn't make (scene skips,
     mutes made by hand) are kept.

Words only spoken without a subtitle line are not found: only flagged lines are re-heard.

Scene skips (cues on the `both` or `video` channel) are listed with their own on/off switches and can be
edited and added here; publishing writes the ones switched on. The subtitles also point at likely sex and
nudity scenes (SDH tags such as [moaning], and words in the dialogue), as a list to check by eye.
"""

import hashlib
import secrets
import json
import logging
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

log = logging.getLogger("uvicorn.error")
NICE = ["nice", "-n", "10"] if shutil.which("nice") else []

MODELS = {"base.en": 142, "small.en": 466}     # whisper.cpp models, size in MB (tiny.en times words too poorly)
# Word times come from whisper.cpp's DTW token timestamps, which mark roughly the start of each word; a word
# is taken to last until the next word's DTW time. Tested on 28 f-word lines of a real movie, muting the
# result in the full mix and asking whisper large-v3 whether it could still hear the word: whisper's plain
# token times (~0.3 s late) let 13 through; DTW with these pads, 2 (as many as muting the whole line did).
PAD_BEFORE = 0.25     # seconds muted before a heard word (on top of the 0.1 s in hear())
PAD_AFTER = 0.15
MIN_MUTE = 0.35       # shortest mute
MERGE_GAP = 0.3       # mutes closer than this become one
WINDOW = 0.8          # seconds of audio heard before and after a flagged line
MAX_WORD = 1.5        # a "word" longer than this is a whisper timing error
OURS = "(Curator)"    # ends the comment of every cue this tool writes
LANGUAGE_CATS = {"language", "swearing", "blasphemy", "nameCalling", "sexualDialogue", "vulgarity"}
TEXT_CODECS = {"subrip", "srt", "ass", "ssa", "mov_text", "webvtt", "text"}
SUB_EXTS = (".srt", ".vtt", ".ass", ".ssa")
ENGLISH = {"en", "eng", "english"}
HI_TAGS = {"hi", "sdh", "cc"}


def W(word, inside=False):
    return {"w": word, "inside": inside}


# The starting word list. Only the f-word group is on; the others are there to switch on when wanted.
DEFAULT_GROUPS = [
    {"id": "fword", "name": "F-word", "on": True, "words": [
        W("fuck", True), W("f*ck", True), W("f**k", True), W("f***", True), W("f--k", True), W("f---", True),
        W("fcuk", True), W("fck"), W("fuk")]},
    {"id": "swearing", "name": "Other swearing", "on": False, "words": [
        W("shit", True), W("damn", True), W("hell"), W("ass"), W("asshole", True), W("dumbass", True),
        W("jackass", True), W("smartass", True), W("badass", True), W("bitch", True), W("bastard", True),
        W("crap"), W("piss", True), W("dick"), W("prick"), W("douche", True), W("bollocks"), W("wanker", True),
        W("twat")]},
    {"id": "religious", "name": "Taking God's name in vain", "on": False, "words": [
        W("goddamn", True), W("god damn"), W("god-damn"), W("oh my god"), W("my god"), W("oh god"),
        W("jesus christ"), W("jesus"), W("christ"), W("for god's sake"), W("omg")]},
    {"id": "slurs", "name": "Slurs", "on": False, "words": [
        W("nigger", True), W("nigga", True), W("faggot", True), W("fag"), W("retard", True), W("spic"),
        W("kike"), W("chink"), W("gook"), W("tranny"), W("dyke"), W("wetback", True), W("towelhead", True),
        W("raghead", True)]},
    {"id": "sexual", "name": "Crude and sexual", "on": False, "words": [
        W("pussy"), W("cunt", True), W("whore", True), W("slut", True), W("cock"), W("tits"), W("titties"),
        W("boobs"), W("blowjob", True), W("blow job"), W("cum"), W("jizz", True), W("horny"), W("dildo", True),
        W("boner")]},
]

ENDINGS = r"(?:s|es|ing)?"   # kept short: "cocky", "spicy" and "cumin" must not match


def word_rx(words):
    """One regex for a group's words. Plain words match as whole words (plus -s, -es, -ing:
    "bitch" finds "bitches"); words marked inside also match within longer words ("fuck" finds
    "motherfucker"). Spaces in phrases, and hyphens between letters, match any run of spaces or hyphens."""
    parts = []
    for e in sorted(words, key=lambda e: -len(e["w"])):
        w = e["w"].strip().lower()
        if not w:
            continue
        # Spaces, and hyphens between letters ("god-damn"), match any run of spaces or hyphens;
        # other hyphens are literal, so censored spellings like "f--k" and "f---" stay what they are.
        body = r"[\s\-]+".join(r"[\s\-]+".join(re.escape(x) for x in re.split(r"(?<=[a-z])-(?=[a-z])", tok))
                                 for tok in w.split())
        if e.get("inside"):
            parts.append(body)
        else:
            parts.append(r"(?<![a-z0-9])" + body + ENDINGS + r"(?![a-z0-9])")
    return re.compile("|".join(parts), re.I) if parts else None


def find_words(text, groups):
    """[(start char, end char, group id)] of every listed word in text, without overlaps."""
    out = []
    for g in groups:
        rx = g.get("_rx") or word_rx(g["words"])
        if rx:
            for m in rx.finditer(text):
                a, b = m.start(), m.end()
                while a > 0 and (text[a - 1].isalnum() or text[a - 1] == "*"):   # the whole word: "motherfucker"
                    a -= 1
                while b < len(text) and (text[b].isalnum() or text[b] == "*"):
                    b += 1
                out.append((a, b, g["id"]))
    out.sort()
    kept = []
    for s in out:
        if not kept or s[0] >= kept[-1][1]:
            kept.append(s)
    return kept


# ------------------------------------------------------------------ time and subtitle files
def secs(t):
    total = 0.0
    for p in str(t).strip().replace(",", ".").split(":"):
        total = total * 60 + float(p)
    return total


def stamp(s):
    s = max(0.0, s)
    h, r = divmod(s, 3600)
    m, r = divmod(r, 60)
    return f"{int(h):02d}:{int(m):02d}:{r:06.3f}"


def read_text(p: Path):
    raw = p.read_bytes()
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


CUE_RE = re.compile(r"(\d+:\d{1,2}:\d{1,2}[,.]\d+|\d{1,2}:\d{1,2}[,.]\d+)\s*-->\s*(\d+:\d{1,2}:\d{1,2}[,.]\d+|\d{1,2}:\d{1,2}[,.]\d+)[^\n]*\n(.*)", re.S)


def parse_subs(text):
    """SRT or WebVTT text -> [[start, end, text]], text keeping its line breaks and any tags."""
    cues = []
    for block in re.split(r"\n\s*\n", text.replace("\r\n", "\n").replace("\r", "\n")):
        m = CUE_RE.search(block)
        if not m:
            continue
        body = re.sub(r"\{\\[^}]*\}", "", m.group(3)).strip()   # ASS override codes left by converters
        if body:
            cues.append([round(secs(m.group(1)), 3), round(secs(m.group(2)), 3), body])
    cues.sort(key=lambda c: c[0])
    return cues


def to_srt(cues):
    out = []
    for n, (s, e, t) in enumerate(cues, 1):
        out.append(f"{n}\n{stamp(s).replace('.', ',')} --> {stamp(e).replace('.', ',')}\n{t}\n")
    return "\n".join(out)


def plain(t):
    return re.sub(r"<[^>]+>", "", t).replace("\n", " ")


def atomic_write(p: Path, data: str):
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(data, encoding="utf-8")
    tmp.replace(p)


# ------------------------------------------------------------------ scene skips
# Categories offered for a skip, all from the MCF 1.1.0 spec. Rivulet files each under one of its switches:
# the first six under Sex & Nudity, then Crude & Sexual Language, Violence, Drugs and Frightening.
# (Rivulet ignores "kissing", so a kiss that must go is filed as "sex".)
SKIP_CATS = [("sex", "Sex scene"), ("nudity", "Nudity"), ("toplessness", "Toplessness"),
             ("bareButtocks", "Bare buttocks"), ("fullNudity", "Full nudity"), ("exposedGenitalia", "Exposed genitals"),
             ("sexualDialogue", "Sexual talk"), ("violence", "Violence"), ("drugs", "Drugs"), ("fear", "Frightening")]
SEVERITIES = ("low", "medium", "high")
CHANNELS = ("both", "video", "audio")

# What in the subtitles points at a sex or nudity scene, with a weight. Tags are the sound descriptions of
# SDH subtitles, in [brackets] or (parentheses); the rest is dialogue.
HINT_TAGS = [(re.compile(r"\bmoan|\borgasm|\bsexual|bed (?:creak|squeak|rock)|\bundress|\bclimax", re.I), 3),
             (re.compile(r"\bkiss|\bmaking out|\bunzip|\bclothes (?:rustl|com)", re.I), 2),
             (re.compile(r"\bpant|\bgasp|\bsigh|breath(?:ing|es) (?:heavily|hard)|\bgrunt|\bgiggl|\bpleasur", re.I), 1)]
HINT_WORDS = [(re.compile(r"\b(?:naked|nude|nudity|topless|orgasm|condom|horny|"
                          r"(?:have|having|had) sex|make love|making love|made love|"
                          r"take (?:off )?your (?:clothes|shirt|top|bra|pants)|take it off|undress\w*)\b", re.I), 2),
              (re.compile(r"\b(?:sex|sexy|boobs|tits|breasts|nipples?|bra|panties|underwear|strip\w*|"
                          r"come to bed|in bed|bedroom|shower|kiss(?:es|ing)?)\b", re.I), 1)]
TAG_RX = re.compile(r"[\[(]([^\])]{1,60})[\])]")
HINT_GAP = 45        # hits closer than this (seconds) are one scene
HINT_MIN = 3         # a scene needs this much weight to be listed
HINT_PAD = 15        # seconds added before and after a scene's lines
FRAME_JOBS = threading.BoundedSemaphore(2)   # frame and cut reads at once: a strip asks for 21 frames together
FRAME_TIMEOUT = 30
SLOW_FILE = ("This file can't jump to a time quickly (its index is damaged or missing), so each frame would take "
             "minutes. Copying its tracks into a new file (a remux, no re-encoding) repairs it.")


def scene_hints(cues):
    """Likely sex and nudity scenes from the subtitle lines: [{"key", "start", "end", "score", "lines"}],
    each line [start, text, [[a, b], ...] matched spans]. Also whether the subtitles describe sounds at all."""
    hits, has_tags = [], False
    for c in cues:
        text = plain(c[2])
        spans, score = [], 0
        for m in TAG_RX.finditer(text):
            has_tags = True
            w = max((w for rx, w in HINT_TAGS if rx.search(m.group(1))), default=0)
            if w:
                spans.append([m.start(), m.end()])
                score += w
        tagless = TAG_RX.sub(lambda m: " " * len(m.group(0)), text)
        for rx, w in HINT_WORDS:          # stronger first; a match is blanked so "having sex" isn't also "sex"
            for m in rx.finditer(tagless):
                spans.append([m.start(), m.end()])
                score += w
            tagless = rx.sub(lambda m: " " * len(m.group(0)), tagless)
        if score:
            merged = []
            for a, b in sorted(spans):
                if merged and a <= merged[-1][1]:
                    merged[-1][1] = max(merged[-1][1], b)
                else:
                    merged.append([a, b])
            hits.append((c[0], c[1], text, merged, score))
    scenes = []
    for h in hits:
        if scenes and h[0] - scenes[-1]["last"] <= HINT_GAP:
            sc = scenes[-1]
        else:
            sc = {"first": h[0], "last": h[1], "score": 0, "lines": []}
            scenes.append(sc)
        sc["last"] = max(sc["last"], h[1])
        sc["score"] += h[4]
        sc["lines"].append([h[0], h[2], h[3]])
    out = [{"key": f"{sc['first']:.1f}", "start": round(max(0.0, sc["first"] - HINT_PAD), 3),
            "end": round(sc["last"] + HINT_PAD, 3), "score": sc["score"], "lines": sc["lines"][:12],
            "more": max(0, len(sc["lines"]) - 12)}
           for sc in scenes if sc["score"] >= HINT_MIN]
    return out, has_tags


def skip_from_cue(c):
    """A non-mute cue of a filter file as a skip: spans [[category, severity, channel, note]]."""
    spans = []
    for line in c["lines"]:
        body, _, note = line.partition("#")
        parts = [x.strip() for x in body.strip().split("=")]
        if not parts or not parts[0] or parts[0] == "channel":
            continue
        spans.append([parts[0], parts[1] if len(parts) > 1 and parts[1] else "high",
                      parts[2] if len(parts) > 2 and parts[2] else "both", note.strip()])
    return {"id": secrets.token_hex(4), "start": round(c["start"], 3), "end": round(c["end"], 3),
            "spans": spans, "on": True} if spans else None


def skip_lines(sk):
    return [f"{cat}={sev}={ch}" + (f" # {note}" if note else "") for cat, sev, ch, note in sk["spans"]]


# ------------------------------------------------------------------ MCF files
def parse_mcf(text):
    """-> {"start", "end", "cues": [{"start", "end", "lines": [...], "mute": bool, "ours": bool}]}"""
    out = {"start": None, "end": None, "cues": []}
    for block in re.split(r"\n\s*\n", text.replace("\r", "")):
        lines = [x for x in block.strip().split("\n") if x.strip()]
        if not lines:
            continue
        if lines[0].startswith("NOTE"):
            for x in lines[1:]:
                if x.startswith("START "):
                    out["start"] = secs(x[6:])
                elif x.startswith("END "):
                    out["end"] = secs(x[4:])
            continue
        if "-->" not in lines[0]:
            continue
        a, b = (p.strip().split()[0] for p in lines[0].split("-->", 1))
        spans = lines[1:]
        cats = [s.split("#")[0].strip().split("=") for s in spans]
        mute = bool(cats) and all(len(c) == 3 and c[2] == "audio" and c[0] in LANGUAGE_CATS for c in cats)
        out["cues"].append({"start": secs(a), "end": secs(b), "lines": spans, "mute": mute,
                            "ours": any(s.rstrip().endswith(OURS) for s in spans)})
    return out


def merge_ranges(ranges):
    ranges = sorted(ranges)
    out = []
    for s, e, label in ranges:
        if out and s <= out[-1][1] + MERGE_GAP:
            out[-1][1] = max(out[-1][1], e)
            if label not in out[-1][2]:
                out[-1][2].append(label)
        else:
            out.append([s, e, [label]])
    return out


def build_mcf(meta, start, end, cues):
    """cues: [(start, end, [span lines])]. Metadata order is fixed by MCF 1.1.0."""
    lines = ["WEBVTT MovieContentFilter 1.1.0", "", "NOTE"]
    for k in ("title", "year"):
        if meta.get(k):
            lines.append(f"{k.upper()} {meta[k]}")
    lines.append("TYPE movie")
    if meta.get("imdb"):
        lines.append(f"IMDB http://www.imdb.com/title/{meta['imdb']}/")
    lines += [f"RELEASE {meta['release']}", "COMMENT made with Curator", "",
              "NOTE", f"START {stamp(start)}", f"END {stamp(end)}", ""]
    for s, e, spans in sorted(cues, key=lambda c: c[0]):
        lines.append(f"{stamp(s)} --> {stamp(e)}")
        lines += spans
        lines.append("")
    return "\n".join(lines)


# ------------------------------------------------------------------ the tool
def norm_word(w):
    """How a word is compared with the words never to mute: "God-damn" and "god damn" are the same."""
    return re.sub(r"(?<=[a-z])[\s\-]+(?=[a-z])", " ", str(w).strip().lower())[:60]


AUTO_EVERY = 600            # seconds between looks for subtitles that new movies are waiting for
AUTO_GIVE_UP = 3 * 86400    # how long a new movie waits for them


class Stopped(Exception):
    """Someone pressed Stop."""


class WordFilter:
    def __init__(self, movies_dir: Path, data_dir: Path, cache_dir: Path, setting, note, movie_items, movie_meta):
        self.movies_dir = movies_dir
        self.filters_dir = Path(os.environ.get("FILTERS_DIR") or movies_dir / "filters")
        self.dir = data_dir / "wordfilter"
        self.subs_dir = self.dir / "subs"
        self.backup_dir = self.dir / "backup"
        self.models_dir = Path(os.environ.get("WHISPER_MODELS_DIR") or cache_dir / "whisper")
        self.probe_file = cache_dir / "wordfilter-probe.json"
        self.frames_dir = cache_dir / "frames"
        self._slow = set()                   # (path, mtime) of files whose frames timed out: see SLOW_FILE
        self.setting, self.note = setting, note
        self.movie_items = movie_items       # () -> [movie item]
        self.movie_meta = movie_meta         # item -> {"title", "year", "imdb"}
        self.lock = threading.RLock()
        self.jobs = queue.Queue()
        self.queued = {}                     # item id -> action
        self.current = None                  # {"id", "action", "done", "total"}
        self.probe_state = {"running": False, "done": 0, "total": 0}
        self.stops = 0                       # bumped by stop(); work started before the bump gives up
        self._run = 0
        self._bazarr_ids = {}
        self.groups = self._load(self.dir / "words.json", None) or json.loads(json.dumps(DEFAULT_GROUPS))
        self.movies = self._load(self.dir / "movies.json", {})
        self.never = self._load(self.dir / "never.json", [])     # words never muted in any movie
        self.auto_wake = threading.Event()
        self.probes = self._load(self.probe_file, {})
        self._compile()
        threading.Thread(target=self._worker, daemon=True, name="wordfilter").start()
        threading.Thread(target=self._auto_loop, daemon=True, name="wordfilter-auto").start()

    # ---------------------------------------------------------- storage
    @staticmethod
    def _load(p, default):
        try:
            return json.loads(p.read_text())
        except (OSError, ValueError):
            return default

    def _save_movies(self):
        with self.lock:
            data = json.dumps(self.movies, indent=1)
        atomic_write(self.dir / "movies.json", data)

    def _save_probes(self):
        with self.lock:
            data = json.dumps(self.probes)
        atomic_write(self.probe_file, data)

    def _compile(self):
        for g in self.groups:
            g["_rx"] = word_rx(g["words"])

    def word_groups(self):
        with self.lock:
            return [{k: v for k, v in g.items() if k != "_rx"} for g in self.groups]

    def set_groups(self, groups):
        clean, seen = [], set()
        for g in groups:
            gid = re.sub(r"[^a-z0-9_-]", "", str(g.get("id") or g.get("name", "")).lower())[:40] or f"g{len(clean)}"
            while gid in seen:
                gid += "x"
            seen.add(gid)
            words, wseen = [], set()
            for e in g.get("words", []):
                w = re.sub(r"\s+", " ", str(e.get("w", "")).strip().lower())[:60]
                if w and w not in wseen:
                    wseen.add(w)
                    words.append({"w": w, "inside": bool(e.get("inside"))})
            clean.append({"id": gid, "name": str(g.get("name") or gid)[:60], "on": bool(g.get("on")), "words": words})
        with self.lock:
            self.groups = clean
            self._compile()
        atomic_write(self.dir / "words.json", json.dumps(self.word_groups(), indent=1))
        return self.word_groups()

    def state(self, item_id):
        with self.lock:
            return self.movies.setdefault(item_id, {})

    def update(self, item_id, **kw):
        with self.lock:
            self.movies.setdefault(item_id, {}).update(kw)
        self._save_movies()

    # ---------------------------------------------------------- words never to mute
    def set_never(self, item_id, word, everywhere, on=True):
        """Never mute a word in this movie, or in any; or take that back. Turns off the mutes already found for
        it. For any movie, choices made by hand elsewhere stay, and published filters that were up to date are
        written again. Returns {"changed": movies, "published": filters written, "failed": filters that weren't}."""
        word = norm_word(word)
        if not word:
            raise ValueError("Which word?")
        filters, todo, changed = set(), [], 0
        if everywhere:
            try:
                filters = set(os.listdir(self.filters_dir))
            except OSError:
                pass
        with self.lock:
            if everywhere:
                self.never = sorted(({*self.never} | {word}) if on else ({*self.never} - {word}))
            else:
                st = self.state(item_id)
                st["never"] = sorted(({*st.get("never", [])} | {word}) if on else ({*st.get("never", [])} - {word}))
            items = {it["id"]: it for it in self.movie_items()} if everywhere else {}
            for i in list(self.movies) if everywhere else [item_id]:
                st, hit = self.movies[i], False
                current = (st.get("published_at") or 0) >= max(st.get("processed_at") or 0, st.get("changed_at") or 0, 1)
                excepted = {*self.never, *st.get("never", [])}
                for h in st.get("hits") or []:
                    if norm_word(h["word"]) != word:
                        continue
                    if on and (i == item_id or not h.get("by_hand")):
                        hit |= bool(h.get("mute"))
                        h["mute"], h["never"] = False, True
                        h["by_hand"] = h["how"] == "by hand"      # times set by hand are still kept
                    elif not on and h.get("never") and word not in excepted:
                        del h["never"]
                        h["mute"] = hit = True
                if hit:
                    changed += 1
                    st["changed_at"] = time.time()
                    if current and i in items and self.filter_file(items[i]).name in filters:
                        todo.append(items[i])
        if everywhere:
            atomic_write(self.dir / "never.json", json.dumps(self.never))
        self._save_movies()
        failed = 0
        for it in todo:
            try:
                self.publish(it)
            except (ValueError, OSError) as e:
                failed += 1                # stays "Ready to publish"
                log.warning("Word filter: %s wasn't published again: %s", it["name"], e)
        return {"changed": changed, "published": len(todo) - failed, "failed": failed}

    # ---------------------------------------------------------- new movies, without being asked
    def _file_sig(self, it):
        st = self.video(it).stat()
        return [st.st_size, int(st.st_mtime)]

    def carry(self, old, new):
        """A movie's file was replaced under a new name: its own word choices go along (its mutes don't fit)."""
        with self.lock:
            a = self.movies.get(old) or {}
            keep = {k: a[k] for k in ("groups", "never") if a.get(k) is not None and k not in self.movies.get(new, {})}
        if keep:
            self.update(new, **keep)

    def auto(self, it):
        """Find the words in a new movie as soon as it has subtitles. Not when this very file was done before."""
        if not self.groups_for(it["id"]):
            return False
        try:
            sig = self._file_sig(it)
        except OSError:
            return False
        st = self.state(it["id"])
        if st.get("hits") is not None and (st["processed_file"] == sig if st.get("processed_file")
                                           else sig[1] <= (st.get("processed_at") or 0)):
            return False
        self.update(it["id"], auto={"since": time.time(), "asked": False, "noted": False})
        self.auto_wake.set()
        return True

    def forget(self, items):
        """These movies were removed: drop their filter files and everything known about them."""
        ids = {it["id"] for it in items}
        used = {self.filter_file(x).name for x in self.movie_items() if x["id"] not in ids}
        for it in items:
            f = self.filter_file(it)
            if f.name not in used:                # filters go by file name: another copy may use the same one
                f.unlink(missing_ok=True)
            key = self._key(it["id"])
            (self.subs_dir / f"{key}.json").unlink(missing_ok=True)
            for b in self.backup_dir.glob(f"{key}-*"):
                b.unlink(missing_ok=True)
            with self.lock:
                self.movies.pop(it["id"], None)
                self.probes.pop(it["file"], None)
        self._save_movies()

    def _auto_done(self, item_id):
        with self.lock:
            had = (self.movies.get(item_id) or {}).pop("auto", None)
        if had:
            self._save_movies()

    def auto_step(self):
        """Start on every new movie that has subtitles by now; for the others, ask Bazarr once and go on waiting."""
        with self.lock:
            waiting = [i for i, st in self.movies.items() if st.get("auto")]
        items = {it["id"]: it for it in self.movie_items()} if waiting else {}
        for i in waiting:
            a, it = (self.movies[i].get("auto") or {}), items.get(i)
            if not a or self.job_of(i):
                continue
            expired = time.time() - a["since"] > AUTO_GIVE_UP
            try:
                sig = self._file_sig(it) if it else None
            except OSError:
                sig = None
            if not sig:                                   # gone, or its disk is
                if expired:
                    self._auto_done(i)
                continue
            w = self.working(i)
            if w and w.get("file") != sig and (w.get("file") or self.state(i).get("hits") is not None):
                if w.get("edited"):                       # someone's work: not thrown away, and it may not fit
                    self._auto_done(i)
                    self.note(f"Word filter: {it['name']}: the movie file is new, but its subtitles were edited here. "
                              "Check that they still fit, then find the words again", i)
                    continue
                (self.subs_dir / f"{self._key(i)}.json").unlink(missing_ok=True)
                w = None
            if w or any(s["usable"] and not s["forced"] for s in self.sources(it)):
                self.enqueue("process", i, item=it, auto=True)
                continue
            if expired:
                self._auto_done(i)
                self.note(f"Word filter: {it['name']}: no English subtitles turned up in {AUTO_GIVE_UP // 86400} days, so no words were found", i)
                continue
            if not a.get("noted"):
                a["noted"] = True
                self.note(f"Word filter: {it['name']}: waiting for English subtitles", i)
            if not a.get("asked") and self.setting("bazarr_url") and self.setting("bazarr_key"):
                try:
                    self.bazarr_search(it)
                    a["asked"] = True
                except ValueError as e:                   # Bazarr hears about new movies later than we do: asked again
                    log.info("Word filter: %s: %s", it["name"], e)
            self._save_movies()

    def _auto_loop(self):
        while True:
            self.auto_wake.wait(AUTO_EVERY)
            self.auto_wake.clear()
            try:
                self.auto_step()
            except Exception:
                log.exception("Word filter: looking after new movies failed")

    def _auto_publish(self, it):
        if self.setting("wf_auto") != "publish" or not self.word_ranges(it["id"]):
            return
        if self.filter_file(it).exists():
            self.note(f"Word filter: {it['name']}: it already has a filter file, so the new mutes wait for you to publish them", it["id"])
        else:
            self.publish(it)

    def _key(self, item_id):
        return hashlib.sha1(item_id.encode()).hexdigest()[:16]

    def working(self, item_id):
        """The working copy of a movie's subtitles: {"source", "cues", "edited", "version"} or None."""
        return self._load(self.subs_dir / f"{self._key(item_id)}.json", None)

    def _save_working(self, item_id, w):
        atomic_write(self.subs_dir / f"{self._key(item_id)}.json", json.dumps(w))

    def groups_for(self, item_id):
        """The word groups used for this movie: its own choice, or the groups switched on."""
        chosen = self.state(item_id).get("groups")
        with self.lock:
            return [g for g in self.groups if (g["id"] in chosen if chosen is not None else g["on"])]

    # ---------------------------------------------------------- probing
    def video(self, it) -> Path:
        return self.movies_dir / it["file"]

    def probe(self, it, fresh=False):
        """Streams of a movie file, cached by size and date: subtitles, audio, duration."""
        f = self.video(it)
        try:
            st = f.stat()
        except OSError:
            return None
        sig = [st.st_size, int(st.st_mtime)]
        with self.lock:
            hit = self.probes.get(it["file"])
        if hit and hit.get("sig") == sig and not fresh:
            return hit
        try:
            r = subprocess.run(NICE + ["ffprobe", "-v", "error", "-show_entries",
                                       "format=duration:stream=index,codec_type,codec_name,channels:"
                                       "stream_tags=language,title:stream_disposition=default,forced,hearing_impaired",
                                       "-of", "json", str(f)], capture_output=True, text=True, timeout=120)
            info = json.loads(r.stdout or "{}")
        except (subprocess.SubprocessError, ValueError, OSError):
            info = {}
        subs, audio = [], []
        for s in info.get("streams", []):
            tags, disp = s.get("tags") or {}, s.get("disposition") or {}
            lang = (tags.get("language") or "").lower()
            title = tags.get("title") or ""
            if s.get("codec_type") == "subtitle":
                subs.append({"index": s["index"], "codec": s.get("codec_name") or "?", "lang": lang, "title": title,
                             "forced": bool(disp.get("forced")) or "forced" in title.lower(),
                             "hi": bool(disp.get("hearing_impaired")) or bool(re.search(r"\b(sdh|cc|hi)\b", title, re.I)),
                             "text": (s.get("codec_name") or "") in TEXT_CODECS})
            elif s.get("codec_type") == "audio":
                audio.append({"index": s["index"], "lang": lang, "channels": s.get("channels") or 2,
                              "default": bool(disp.get("default"))})
        dur = float((info.get("format") or {}).get("duration") or 0) or None
        p = {"sig": sig, "duration": dur, "subs": subs, "audio": audio}
        if hit and "side" in hit:
            p["side"] = hit["side"]
        with self.lock:
            self.probes[it["file"]] = p
        return p

    def probe_all(self, items):
        with self.lock:
            if self.probe_state["running"]:
                return
            self.probe_state.update(running=True, done=0, total=len(items))
            run = self.stops
        try:
            for n, it in enumerate(items, 1):
                self._check(run)
                self.probe(it)
                self.sidecars(it, fresh=True)    # new downloads from Bazarr show up after each scan
                self.probe_state["done"] = n
                if n % 100 == 0:
                    self._save_probes()
            self._save_probes()
        except Stopped:
            self._save_probes()
            self.note("Subtitle check stopped")
        except Exception:
            log.exception("Subtitle check failed")
        finally:
            self.probe_state["running"] = False

    def sidecars(self, it, fresh=False):
        """English (or untagged) subtitle files next to the video: [{"name", "hi", "forced"}].
        Cached with the probe (listing 2,000+ folders each time the list loads is slow); refreshed by every
        library scan and whenever the movie is opened."""
        with self.lock:
            p = self.probes.get(it["file"])
            if p is not None and "side" in p and not fresh:
                return p["side"]
        f = self.video(it)
        stem = f.stem.lower()
        out = []
        try:
            names = os.listdir(f.parent)
        except OSError:
            return out
        for n in sorted(names):
            low = n.lower()
            if not low.startswith(stem) or not low.endswith(SUB_EXTS) or n.startswith("."):
                continue
            tags = [t for t in low[len(stem):].rsplit(".", 1)[0].split(".") if t]
            if any(len(t) in (2, 3) and t.isalpha() and t not in ENGLISH | HI_TAGS for t in tags) and not set(tags) & ENGLISH:
                continue      # another language
            out.append({"name": n, "hi": bool(set(tags) & HI_TAGS), "forced": "forced" in tags})
        with self.lock:
            if it["file"] in self.probes:
                self.probes[it["file"]]["side"] = out
        return out

    def sources(self, it, fresh=False):
        """Every subtitle source for a movie, best first."""
        p = self.probe(it, fresh) or {"subs": []}
        out = []
        for s in p["subs"]:
            if s["lang"] not in ENGLISH | {"", "und"}:
                continue
            label = f"Embedded track {s['index']}" + (f" · {s['title']}" if s["title"] else "") + f" ({s['codec']})"
            out.append({"key": f"embedded:{s['index']}", "label": label, "kind": "embedded", "usable": s["text"],
                        "forced": s["forced"], "hi": s["hi"], "lang": s["lang"] or "und"})
        for s in self.sidecars(it, fresh=True):
            out.append({"key": "file:" + s["name"], "label": s["name"], "kind": "file", "usable": True,
                        "forced": s["forced"], "hi": s["hi"], "lang": "en"})
        # This file's own English track first (its timing matches); then files; SDH before plain (more words).
        out.sort(key=lambda s: (not s["usable"], s["forced"], s["lang"] != "eng" and s["kind"] == "embedded",
                                s["kind"] != "embedded", not s["hi"]))
        return out

    def subs_summary(self, it):
        with self.lock:
            p = self.probes.get(it["file"])
        if p is None:
            return "unchecked"
        if any(s["text"] and not s["forced"] and s["lang"] in ENGLISH | {"", "und"} for s in p["subs"]):
            return "embedded"
        if self.sidecars(it):
            return "file"
        if any(not s["text"] and s["lang"] in ENGLISH | {"", "und"} for s in p["subs"]):
            return "image"
        return "none"

    # ---------------------------------------------------------- loading subtitles
    def load_source(self, it, key):
        """Copy a subtitle source into the working copy."""
        f = self.video(it)
        if key.startswith("file:"):
            p = f.parent / key[5:]
            if p.parent != f.parent or not p.is_file():
                raise ValueError("That subtitle file is gone")
            if p.suffix.lower() in (".srt", ".vtt"):
                text = read_text(p)
            else:
                text = self._ffmpeg_subs(["-i", str(p)])
        elif key.startswith("embedded:"):
            dur = (self.probe(it) or {}).get("duration")
            text = self._ffmpeg_subs(["-i", str(f), "-map", f"0:{int(key.split(':')[1])}"], dur)
        else:
            raise ValueError("Unknown subtitle source")
        cues = parse_subs(text)
        if not cues:
            raise ValueError("No subtitle lines could be read from it")
        old = self.working(it["id"]) or {}
        self._save_working(it["id"], {"source": key, "cues": cues, "edited": False,
                                      "file": self._file_sig(it), "version": old.get("version", 0) + 1, "loaded_at": time.time()})
        return cues

    def _ffmpeg_subs(self, args, duration=None):
        """Subtitles as SRT text. An embedded track means reading through the whole movie file, so with the
        movie's length, ffmpeg's position (it reports how far into the movie it has read) is shown as progress."""
        with tempfile.TemporaryDirectory() as td:
            out, err = Path(td) / "s.srt", Path(td) / "err.txt"
            with open(err, "w") as ef:
                proc = subprocess.Popen(NICE + ["ffmpeg", "-loglevel", "error", "-nostdin", "-y", *args, "-c:s", "srt",
                                                "-progress", "pipe:1", "-nostats", str(out)],
                                        stdout=subprocess.PIPE, stderr=ef, text=True)
                t0 = time.time()
                try:
                    for line in proc.stdout:
                        if self.stops != self._run:
                            proc.kill()
                            proc.wait()
                            raise Stopped
                        if duration and line.startswith("out_time_us=") and self.current:
                            try:
                                at = int(line.split("=", 1)[1]) / 1e6
                            except ValueError:
                                continue
                            frac = max(0.0, min(1.0, at / duration))
                            spent = time.time() - t0
                            self.current.update(unit="%", total=100, done=int(frac * 100),
                                                eta=round(spent * (1 - frac) / frac) if frac > 0.02 and spent > 5 else None)
                    proc.wait(timeout=3600)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    raise ValueError("Reading the subtitles took over an hour")
            if proc.returncode or not out.exists():
                msg = err.read_text(errors="replace").strip().splitlines() or ["?"]
                raise ValueError("ffmpeg couldn't read those subtitles: " + msg[-1])
            if self.current:
                self.current.update(unit=None, total=0, done=0, eta=None)
            return read_text(out)

    def save_cues(self, item_id, cues):
        w = self.working(item_id)
        if not w:
            raise ValueError("Load subtitles first")
        clean = []
        for c in cues:
            s, e, t = float(c[0]), float(c[1]), str(c[2]).strip()
            if t and 0 <= s < e:
                clean.append([round(s, 3), round(e, 3), t])
        clean.sort(key=lambda c: c[0])
        w.update(cues=clean, edited=True, version=w.get("version", 0) + 1)
        self._save_working(item_id, w)
        return w

    def shift(self, item_id, seconds, from_index=0):
        w = self.working(item_id)
        if not w:
            raise ValueError("Load subtitles first")
        for c in w["cues"][max(0, from_index):]:
            c[0], c[1] = round(max(0.0, c[0] + seconds), 3), round(max(0.001, c[1] + seconds), 3)
        w.update(edited=True, version=w.get("version", 0) + 1)
        self._save_working(item_id, w)
        return w

    def save_srt(self, it, overwrite=False):
        """Write the working copy next to the movie: over the file it came from, or as <stem>.en.srt."""
        w = self.working(it["id"])
        if not w:
            raise ValueError("Load subtitles first")
        f = self.video(it)
        src = w["source"]
        target = f.parent / src[5:] if src.startswith("file:") and src.lower().endswith(".srt") else f.with_name(f.stem + ".en.srt")
        if target.exists() and not src.startswith("file:") and not overwrite:
            return {"exists": target.name}
        if target.exists():
            self.backup_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(target, self.backup_dir / f"{self._key(it['id'])}-{int(time.time())}-{target.name}")
        atomic_write(target, to_srt(w["cues"]))
        if not src.startswith("file:"):
            w["source"] = "file:" + target.name
            self._save_working(it["id"], w)
        return {"written": target.name}

    # ---------------------------------------------------------- jobs
    def enqueue(self, action, item_id, **opts):
        with self.lock:
            if item_id in self.queued or (self.current and self.current["id"] == item_id):
                return False
            self.queued[item_id] = action
        self.jobs.put((action, item_id, opts))
        return True

    def stop(self) -> int:
        """Drop the queue and stop the movie being worked on, and the subtitle check, at their next step.
        Returns how many movies were queued or working."""
        with self.lock:
            self.stops += 1
            n = len(self.queued) + bool(self.current)
            for i in self.queued:                    # new movies too: Stop means stop
                (self.movies.get(i) or {}).pop("auto", None)
            while True:
                try:
                    self.jobs.get_nowait()
                except queue.Empty:
                    break
            self.queued.clear()
        if n:
            self._save_movies()
        return n

    def _check(self, run=None):
        if self.stops != (self._run if run is None else run):
            raise Stopped

    def status(self):
        with self.lock:
            return {"queued": len(self.queued), "current": dict(self.current) if self.current else None,
                    "probe": dict(self.probe_state)}

    def job_of(self, item_id):
        with self.lock:
            if self.current and self.current["id"] == item_id:
                return dict(self.current)
            if item_id in self.queued:
                return {"id": item_id, "action": self.queued[item_id], "queued": True}
        return None

    def _worker(self):
        while True:
            action, item_id, opts = self.jobs.get()
            with self.lock:
                self._run = self.stops
                self.queued.pop(item_id, None)
                self.current = {"id": item_id, "action": action, "done": 0, "total": 0, "step": ""}
            it = opts["item"]
            try:
                if action == "load":
                    self.current["step"] = "Reading subtitles"
                    n = len(self.load_source(it, opts["source"]))
                    self.update(item_id, error=None, source=opts["source"])
                    self.note(f"Word filter: {it['name']}: read {n} subtitle lines", item_id)
                elif action == "process":
                    self.process(it)
                    if opts.get("auto"):
                        self._auto_publish(it)
            except Stopped:
                self.note(f"Word filter: {it['name']}: stopped", item_id)
            except Exception as e:
                log.exception("Word filter %s %s failed", action, item_id)
                self.update(item_id, error=str(e))
                self.note(f"Word filter: {it['name']}: {e}", item_id)
            finally:
                if action == "process":
                    self._auto_done(item_id)
                with self.lock:
                    self.current = None

    # ---------------------------------------------------------- finding the words
    def _model(self):
        name = self.setting("wf_model") or "base.en"
        if name not in MODELS:
            name = "base.en"
        p = self.models_dir / f"ggml-{name}.bin"
        if p.exists() and p.stat().st_size > 10_000_000:
            return p
        self.models_dir.mkdir(parents=True, exist_ok=True)
        if self.current:
            self.current["step"] = f"Downloading the {name} speech model ({MODELS[name]} MB)"
        tmp = p.with_suffix(".part")
        url = f"https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-{name}.bin"
        with urllib.request.urlopen(url, timeout=60) as r, open(tmp, "wb") as out:
            shutil.copyfileobj(r, out, 1 << 20)
        if tmp.stat().st_size < 10_000_000:
            tmp.unlink(missing_ok=True)
            raise RuntimeError("The speech model didn't download properly")
        tmp.replace(p)
        return p

    @staticmethod
    def _audio_stream(p):
        audio = (p or {}).get("audio") or []
        if not audio:
            return None
        eng = [a for a in audio if a["lang"] in ENGLISH]
        pick = next((a for a in eng if a["default"]), None) or (eng[0] if eng else None) \
            or next((a for a in audio if a["default"]), audio[0])
        return pick

    def hear(self, f: Path, stream, t0, t1, centre, model):
        """[(start, end, word)] whisper hears between t0 and t1 of the movie."""
        with tempfile.TemporaryDirectory() as td:
            wav = Path(td) / "a.wav"
            af = ["-af", "pan=mono|c0=FC"] if centre else ["-ac", "1"]
            r = subprocess.run(NICE + ["ffmpeg", "-loglevel", "error", "-nostdin", "-y", "-ss", f"{t0:.3f}", "-i", str(f),
                                       "-t", f"{t1 - t0:.3f}", "-map", f"0:{stream['index']}", *af, "-ar", "16000",
                                       "-c:a", "pcm_s16le", str(wav)], capture_output=True, text=True, timeout=300)
            if r.returncode or not wav.exists():
                raise RuntimeError("ffmpeg couldn't read the audio: " + (r.stderr.strip().splitlines() or ["?"])[-1])
            threads = str(int(self.setting("wf_threads") or 0) or min(12, os.cpu_count() or 4))
            cli = os.environ.get("WHISPER_CLI") or "whisper-cli"
            # -nfa: DTW timestamps need flash attention off. -ac: whisper always encodes 30 s (1,500 frames);
            # a short clip needs only as many as it lasts, which made it ~4x faster on sdg with the same word
            # times, and greedy decoding (-bs 1 -bo 1) helps too. Leak test: 5 of 28 lines vs 4 at full size.
            ctx = min(1500, max(512, int((t1 - t0 + 1) * 50) // 64 * 64 + 64))
            r = subprocess.run(NICE + [cli, "-m", str(model), "-f", str(wav), "-l", "en", "-t", threads, "-mc", "0",
                                       "-np", "-nfa", "--dtw", model.stem.replace("ggml-", ""), "-ac", str(ctx),
                                       "-bs", "1", "-bo", "1", "-ojf", "-of", str(Path(td) / "out")],
                               capture_output=True, text=True, timeout=600)
            try:
                result = json.loads((Path(td) / "out.json").read_text(errors="replace"))
            except (OSError, ValueError):
                raise RuntimeError("whisper failed: " + ((r.stderr or "").strip().splitlines() or ["no output"])[-1])
        words = []                                    # [text, dtw time]
        for seg in result.get("transcription", []):
            for t in seg.get("tokens", []):
                x = t.get("text", "")
                if x.startswith("[") and x.endswith("]"):          # [_BEG_], [_TT_123] and the like
                    continue
                at = (t.get("t_dtw", -1) or -1) / 100
                if at < 0:
                    at = t["offsets"]["from"] / 1000
                if x.startswith(" ") or not words:
                    words.append([x.strip(), at])
                else:
                    words[-1][0] += x
        out = []
        for i, (w, at) in enumerate(words):
            if not w.strip(" ,.!?-\"'"):
                continue
            nxt = next((w2[1] for w2 in words[i + 1:] if w2[1] > at), at + 0.6)
            out.append((t0 + max(0.0, at - 0.1), t0 + min(nxt, at + 1.0) + 0.05, w))
        return out

    @staticmethod
    def _listed(heard, groups):
        """The heard words that are on the word list: [(start, end, word, group id)]."""
        out = []
        for a, b, w in heard:
            if b - a <= MAX_WORD:
                gid = next((g["id"] for g in groups if find_words(w, [g])), None)
                if gid:
                    out.append((a, b, w, gid))
        return out

    def process(self, it):
        item_id = it["id"]
        p = self.probe(it)
        sig = self._file_sig(it)
        w = self.working(item_id)
        if not w:
            srcs = [s for s in self.sources(it) if s["usable"] and not s["forced"]]
            if not srcs:
                raise RuntimeError("No English text subtitles. Ask Bazarr to find some, then try again.")
            self.current["step"] = "Reading subtitles"
            self.load_source(it, srcs[0]["key"])
            w = self.working(item_id)
        groups = self.groups_for(item_id)
        if not groups:
            raise RuntimeError("No word groups are switched on")
        stream = self._audio_stream(p)
        if not stream:
            raise RuntimeError("The file has no audio track")
        centre = stream["channels"] >= 6
        model = self._model()
        cues = w["cues"]
        flagged = [(i, c, find_words(c[2], groups)) for i, c in enumerate(cues)]
        flagged = [x for x in flagged if x[2]]
        # Choices made by hand survive processing again (matched by line text, as edits move line numbers).
        old = {(h["text"], h["word"].lower(), h.get("n", 0)): h for h in self.state(item_id).get("hits") or []}
        self.current.update(total=len(flagged), done=0, step="Listening")
        f = self.video(it)
        hits = []
        t_start = time.time()
        failed = 0
        for k, (i, (cs, ce, text), found) in enumerate(flagged):
            self._check()
            t0, t1 = max(0.0, cs - WINDOW), ce + WINDOW
            try:
                matches = self._listed(self.hear(f, stream, t0, t1, centre, model), groups)
                if not matches and centre:   # nothing on the centre channel: try the full mix
                    matches = self._listed(self.hear(f, stream, t0, t1, False, model), groups)
            except (RuntimeError, subprocess.SubprocessError) as e:
                # One unreadable stretch shouldn't sink the movie: its words get estimated mutes.
                failed += 1
                log.warning("Word filter: %s at %s: %s", it["name"], stamp(cs), e)
                if failed >= 5 and failed == k + 1:
                    raise
                matches = []
            # Only words heard within the line (give or take half a second), not the neighbouring line's.
            matches = [m for m in matches if cs - 0.5 <= m[0] <= ce + 0.5]
            used = set()
            seen_words = {}
            line = plain(text)
            for a, b, gid in found:
                word = text[a:b]
                n = seen_words.get(word.lower(), 0)
                seen_words[word.lower()] = n + 1
                # Where the word should be, from its place in the line.
                frac0, frac1 = a / max(1, len(text)), b / max(1, len(text))
                est = cs + (ce - cs) * (frac0 + frac1) / 2
                best = min((m for j, m in enumerate(matches) if j not in used),
                           key=lambda m: abs((m[0] + m[1]) / 2 - est), default=None)
                if best is not None:
                    used.add(matches.index(best))
                    h = {"start": round(best[0], 3), "end": round(best[1], 3), "how": "heard", "heard": best[2]}
                else:
                    span = max(0.6, (ce - cs) * (frac1 - frac0) * 1.5)
                    h = {"start": round(max(cs, est - span), 3), "end": round(min(ce, est + span), 3), "how": "estimated"}
                h.update(cue=i, word=word, n=n, group=gid, text=line)
                self._keep_choice(h, old.get((line, word.lower(), n)))
                hits.append(h)
            for j, (a, b, ww, gid) in enumerate(matches):   # heard but not in the subtitle line
                if j in used or not (cs - 0.3 <= a <= ce + 0.3):
                    continue
                h = {"start": round(a, 3), "end": round(b, 3), "how": "extra", "heard": ww, "cue": i,
                     "word": ww.strip(" ,.!?\"'"), "n": 100 + j, "group": gid, "text": line}
                self._keep_choice(h, old.get((line, h["word"].lower(), h["n"])))
                hits.append(h)
            self.current["done"] = k + 1
        # The same heard word can be picked up from two neighbouring lines' windows.
        hits.sort(key=lambda h: h["start"])
        deduped = []
        for h in hits:
            if deduped and h["how"] != "estimated" and deduped[-1]["how"] != "estimated" \
                    and abs(h["start"] - deduped[-1]["start"]) < 0.3:
                continue
            deduped.append(h)
        with self.lock:
            never = {*self.never, *self.state(item_id).get("never", [])}
        for h in deduped:
            if not h["by_hand"] and norm_word(h["word"]) in never:
                h["mute"], h["never"] = False, True
        est = sum(h["how"] == "estimated" for h in deduped)
        self.update(item_id, hits=deduped, processed_at=time.time(), processed_version=w.get("version", 0), processed_file=sig,
                    processed_groups=[g["id"] for g in groups], error=None, duration=p.get("duration"),
                    model=model.stem.replace("ggml-", ""))
        self.note(f"Word filter: {it['name']}: {len(deduped)} words found in {len(flagged)} lines"
                  f"{f', {est} placed by estimate' if est else ''}"
                  f"{f', {failed} lines unreadable' if failed else ''} ({time.time() - t_start:.0f}s)", item_id)

    @staticmethod
    def _keep_choice(h, prev):
        """A word's choices made by hand (keep or mute, and times set by hand) survive processing again."""
        h["mute"], h["by_hand"] = True, False
        if prev and prev.get("by_hand"):
            h["mute"], h["by_hand"] = prev["mute"], True
            if prev.get("never"):
                h["never"] = True
            if prev.get("how") == "by hand":
                h["start"], h["end"], h["how"] = prev["start"], prev["end"], "by hand"

    def set_hit(self, item_id, idx, mute=None, start=None, end=None):
        with self.lock:
            hits = self.state(item_id).get("hits") or []
            if not 0 <= idx < len(hits):
                raise ValueError("No such word")
            h = hits[idx]
            if mute is not None:
                h["mute"] = bool(mute)
                h.pop("never", None)
            if start is not None and end is not None and not 0 <= start < end:
                raise ValueError("The end must be after the start")
            if start is not None and end is not None and 0 <= start < end:
                h["start"], h["end"], h["how"] = round(start, 3), round(end, 3), "by hand"
            h["by_hand"] = True
            self.movies[item_id]["changed_at"] = time.time()
        self._save_movies()
        return h

    # ---------------------------------------------------------- mutes and the .mcf file
    def word_ranges(self, item_id):
        """Mutes for the words found here that are switched on: [[start, end, [words]]]."""
        out = []
        for h in self.state(item_id).get("hits") or []:
            if not h.get("mute"):
                continue
            if h["how"] == "estimated":
                s, e = h["start"], h["end"]
            else:
                s, e = h["start"] - PAD_BEFORE, h["end"] + PAD_AFTER
            if e - s < MIN_MUTE:
                mid = (s + e) / 2
                s, e = mid - MIN_MUTE / 2, mid + MIN_MUTE / 2
            out.append((round(max(0.0, s), 3), round(e, 3), h["word"].lower()))
        return merge_ranges(out)

    def mute_ranges(self, item_id):
        """Every mute that is switched on: the words found here and the other mutes in the filter."""
        other = [(o["start"], o["end"], o["label"]) for o in self.state(item_id).get("other") or [] if o["on"]]
        return merge_ranges([(s, e, w) for s, e, ws in self.word_ranges(item_id) for w in ws] + other)

    def filter_file(self, it) -> Path:
        return self.filters_dir / (Path(it["file"]).stem + ".mcf")

    def _parsed(self, it):
        f = self.filter_file(it)
        try:
            return parse_mcf(read_text(f)), f.stat().st_mtime
        except (OSError, ValueError):
            return None, None

    def sync_other(self, it):
        """The filter's mutes that weren't made from this movie's word list (by the family-filter skill, by
        hand, or by Curator before), each with its own on/off switch. Read from the file whenever something
        other than this Curator wrote it last; after Curator publishes, its own list is the record, so
        mutes switched off (and left out of the file) can be switched on again."""
        st = self.state(it["id"])
        parsed, mtime = self._parsed(it)
        if mtime is None or mtime == st.get("published_mtime"):
            return st.get("other") or []
        mine = {(round(a, 3), round(b, 3)) for a, b, _ in self.word_ranges(it["id"])}
        off = {o["key"] for o in st.get("other") or [] if not o["on"]}
        other = []
        for c in parsed["cues"]:
            if not c["mute"] or (round(c["start"], 3), round(c["end"], 3)) in mine:
                continue
            key = f"{c['start']:.3f}-{c['end']:.3f}"
            notes = [x.split("#", 1)[1].strip() for x in c["lines"] if "#" in x]
            label = (notes[0] if notes else c["lines"][0].split("=")[0]).replace(OURS, "").strip()
            other.append({"key": key, "start": round(c["start"], 3), "end": round(c["end"], 3),
                          "label": label or "mute", "on": key not in off, "curator": c["ours"]})
        with self.lock:
            st["other"] = other
        self._save_movies()
        return other

    def set_mutes(self, item_id, changes):
        """Switch mutes on or off: [{"kind": "word" | "other", "index": n (words) / "key": k (others), "on": bool}]."""
        with self.lock:
            st = self.state(item_id)
            hits, other = st.get("hits") or [], {o["key"]: o for o in st.get("other") or []}
            for c in changes:
                if c.get("kind") == "word" and 0 <= int(c.get("index", -1)) < len(hits):
                    h = hits[int(c["index"])]
                    h["mute"], h["by_hand"] = bool(c.get("on")), True
                    h.pop("never", None)          # this one was decided by hand
                elif c.get("kind") == "other" and c.get("key") in other:
                    other[c["key"]]["on"] = bool(c.get("on"))
                else:
                    raise ValueError("No such mute")
            st["changed_at"] = time.time()
        self._save_movies()

    def sync_skips(self, it):
        """The filter's scene skips, each with its own on/off switch, read from the file whenever something
        other than this Curator wrote it last (the family-filter skill, say). Skips switched off here, and so
        left out of the file, stay listed as off."""
        st = self.state(it["id"])
        parsed, mtime = self._parsed(it)
        if "skips" in st and mtime in (st.get("published_mtime"), st.get("skips_mtime")):
            return st["skips"]      # the file hasn't changed since Curator wrote or last read it
        old = st.get("skips") or []
        by_time = {(round(x["start"], 3), round(x["end"], 3)): x for x in old}
        skips = []
        for c in (parsed or {}).get("cues", []):
            if c["mute"]:
                continue
            sk = skip_from_cue(c)
            if not sk:
                continue
            prev = by_time.get((sk["start"], sk["end"]))
            if prev:
                sk["id"] = prev["id"]
            skips.append(sk)
        have = {x["id"] for x in skips}
        skips += [x for x in old if not x["on"] and x["id"] not in have]
        skips.sort(key=lambda x: x["start"])
        with self.lock:
            st["skips"] = skips
            st["skips_mtime"] = mtime
        self._save_movies()
        return skips

    def set_skips(self, it, skips, duration=None):
        """Replace the movie's scene skips with an edited list (each {"id"?, "start", "end", "spans", "on"})."""
        clean = []
        for x in skips:
            try:
                start, end = round(float(x["start"]), 3), round(float(x["end"]), 3)
            except (KeyError, TypeError, ValueError):
                raise ValueError("Every skip needs a start and an end")
            if not 0 <= start < end:
                raise ValueError(f"The skip at {stamp(start)}: the end must be after the start")
            if duration and end > duration + 1:
                raise ValueError(f"The skip at {stamp(start)} ends after the movie does ({stamp(duration)})")
            spans = []
            for sp in x.get("spans") or []:
                cat, sev, ch, note = (list(sp) + ["", "", "", ""])[:4]
                cat, note = str(cat).strip(), re.sub(r"\s+", " ", str(note)).replace("-->", "→").strip()
                if not re.fullmatch(r"[A-Za-z][A-Za-z0-9]*", cat):
                    raise ValueError(f"The skip at {stamp(start)}: “{cat}” isn't a category")
                spans.append([cat, sev if sev in SEVERITIES else "high", ch if ch in CHANNELS else "both", note[:200]])
            if not spans:
                raise ValueError(f"The skip at {stamp(start)} needs a category")
            sid = str(x.get("id") or "")
            clean.append({"id": sid if re.fullmatch(r"[0-9a-f]{8}", sid) else secrets.token_hex(4),
                          "start": start, "end": end, "spans": spans, "on": bool(x.get("on", True))})
        clean.sort(key=lambda x: x["start"])
        with self.lock:
            st = self.state(it["id"])
            st["skips"] = clean
            st["changed_at"] = time.time()
        self._save_movies()
        return clean

    def dismiss_hint(self, item_id, key, dismissed=True):
        with self.lock:
            st = self.state(item_id)
            keys = set(st.get("dismissed_hints") or [])
            (keys.add if dismissed else keys.discard)(key)
            st["dismissed_hints"] = sorted(keys)
        self._save_movies()

    def hints(self, it, skips):
        """scene_hints for the working subtitles, marked dismissed, or covered when a skip already overlaps."""
        w = self.working(it["id"])
        if not w:
            return None, False
        found, has_tags = scene_hints(w["cues"])
        gone = set(self.state(it["id"]).get("dismissed_hints") or [])
        for h in found:
            h["dismissed"] = h["key"] in gone
            h["covered"] = any(x["on"] and x["start"] < h["end"] and h["start"] < x["end"] for x in skips)
        return found, has_tags

    def frame(self, it, t, width=240):
        """One frame of the movie at t seconds, as JPEG bytes (cached)."""
        f = self.video(it)
        width = max(80, min(int(width), 1280))
        st = f.stat()
        key = hashlib.sha1(f"{f}|{st.st_mtime_ns}|{t:.3f}|{width}".encode()).hexdigest()
        out = self.frames_dir / f"{key}.jpg"
        if out.exists():
            return out.read_bytes()
        r = self._ffmpeg_read(f, ["ffmpeg", "-loglevel", "error", "-nostdin", "-ss", f"{max(0.0, t):.3f}", "-i", str(f),
                                  "-frames:v", "1", "-vf", f"scale={width}:-2", "-q:v", "5", "-f", "image2",
                                  "-c:v", "mjpeg", "pipe:1"], FRAME_TIMEOUT)
        if r.returncode or not r.stdout:
            raise ValueError("ffmpeg couldn't read a frame there")
        self.frames_dir.mkdir(parents=True, exist_ok=True)
        tmp = out.with_suffix(".tmp")
        tmp.write_bytes(r.stdout)
        tmp.replace(out)
        self._prune_frames()
        return r.stdout

    def _ffmpeg_read(self, f: Path, cmd, timeout, text=False):
        """Run ffmpeg on part of a movie, a couple at a time. A file that times out is remembered, so the
        rest of a frame strip fails at once with the reason instead of each frame waiting it out."""
        key = (str(f), f.stat().st_mtime_ns)
        if key in self._slow:
            raise ValueError(SLOW_FILE)
        if not FRAME_JOBS.acquire(timeout=120):
            raise ValueError("Curator is busy reading other frames; try again in a minute")
        try:
            if key in self._slow:            # found out while this one waited its turn
                raise ValueError(SLOW_FILE)
            try:
                return subprocess.run(NICE + cmd, capture_output=True, text=text, timeout=timeout)
            except subprocess.TimeoutExpired:
                self._slow.add(key)
                log.warning("Frames time out for %s", f)
                raise ValueError(SLOW_FILE)
        finally:
            FRAME_JOBS.release()

    def _prune_frames(self, keep=3000):
        try:
            files = sorted(self.frames_dir.glob("*.jpg"), key=lambda p: p.stat().st_mtime)
        except OSError:
            return
        for p in files[:max(0, len(files) - keep)]:
            p.unlink(missing_ok=True)

    def shots(self, it, t0, t1):
        """Times of the shot changes (cuts) between t0 and t1 (at most 20 s), for starting a skip on one."""
        t0 = max(0.0, t0)
        t1 = min(t1, t0 + 20)
        if t1 <= t0:
            return []
        f = self.video(it)
        r = self._ffmpeg_read(f, ["ffmpeg", "-nostdin", "-hide_banner", "-ss", f"{t0:.3f}", "-t", f"{t1 - t0:.3f}",
                                  "-i", str(f), "-map", "0:v:0", "-an",
                                  "-vf", "scale=320:-2,select='gt(scene,0.3)',showinfo", "-f", "null", "-"],
                              90, text=True)
        cuts = [round(t0 + float(m.group(1)), 3) for m in re.finditer(r"pts_time:\s*([0-9.]+)", r.stderr or "")]
        return sorted(set(cuts))

    def existing(self, it):
        parsed, _ = self._parsed(it)
        f = self.filter_file(it)
        if parsed is None:
            return {"file": f.name, "unreadable": True} if f.exists() else None
        c = parsed["cues"]
        return {"file": f.name, "start": parsed["start"], "end": parsed["end"],
                "skips": [{"start": x["start"], "end": x["end"],
                           "label": " · ".join(l.split("#", 1)[-1].strip() for l in x["lines"])} for x in c if not x["mute"]],
                "mutes": sum(x["mute"] for x in c)}

    def publish(self, it, keep_other=True):
        """Write the filter: its scene skips, the other mutes switched on, and the words switched on."""
        item_id = it["id"]
        p = self.probe(it) or {}
        dur = p.get("duration")
        if not dur:
            raise ValueError("Couldn't read the movie's length")
        other = self.sync_other(it)
        skips = self.sync_skips(it)
        parsed, _ = self._parsed(it)
        parsed = parsed or {"start": None, "end": None, "cues": []}
        cues = [(x["start"], min(x["end"], dur), skip_lines(x)) for x in skips if x["on"] and x["start"] < dur]
        n_skips = len(cues)
        cues += [(o["start"], o["end"], [f"swearing=high=audio # {o['label']}"]) for o in other if o["on"] and keep_other]
        ranges = self.word_ranges(item_id)
        for s, e, words in ranges:
            e = min(e, dur)
            if s < e:
                cues.append((s, e, [f"swearing=high=audio # {', '.join(words)} {OURS}"]))
        f = self.filter_file(it)
        mutes = len(cues) - n_skips
        if not cues:
            f.unlink(missing_ok=True)       # nothing left to skip or mute: no filter
            mtime = None
        else:
            start = parsed["start"] if parsed["start"] is not None else 0.0
            end = parsed["end"] if parsed["end"] and parsed["end"] <= dur + 1 else dur
            meta = {**self.movie_meta(it), "release": Path(it["file"]).name}
            atomic_write(f, build_mcf(meta, start, end, cues))
            mtime = f.stat().st_mtime
        self.update(item_id, published_at=time.time(), published_mtime=mtime, published_mutes=mutes, error=None)
        self.note(f"Word filter: {it['name']}: published {mutes} mutes and {n_skips} scene skips to filters/{f.name}"
                  if cues else f"Word filter: {it['name']}: every mute and skip is off, so filters/{f.name} was removed", item_id)
        return {"file": f.name if cues else None, "mutes": mutes, "skips": n_skips, "cues": len(cues)}

    def publish_many(self, items):
        """Publish the filters of several movies. One that would only take a filter file away is left alone."""
        out = {"published": 0, "mutes": 0, "nothing": 0, "failed": []}
        for it in items:
            st = self.state(it["id"])
            try:
                if self.job_of(it["id"]):
                    raise ValueError("being worked on")
                on = bool(self.word_ranges(it["id"])) or any(o["on"] for o in self.sync_other(it)) or any(x["on"] for x in self.sync_skips(it))
                if not on and (st.get("hits") is None or self.filter_file(it).exists()):
                    out["nothing"] += 1
                    continue
                out["mutes"] += self.publish(it)["mutes"]
                out["published" if on else "nothing"] += 1
            except (ValueError, OSError, RuntimeError) as e:
                out["failed"].append(f"{it['name']}: {e}")
        return out

    def clip(self, it, start, end, muted):
        """An mp3 of part of the movie's audio, optionally with the mutes applied."""
        start, end = max(0.0, start), min(end, start + 30)
        stream = self._audio_stream(self.probe(it))
        if not stream:
            raise ValueError("No audio")
        af = ["-ac", "2"]
        if muted:
            parts = [f"between(t,{max(0, s - start):.3f},{e - start:.3f})" for s, e, _ in self.mute_ranges(it["id"])
                     if e > start and s < end]
            if parts:
                af = ["-ac", "2", "-af", f"volume=enable='{'+'.join(parts)}':volume=0"]
        r = subprocess.run(["ffmpeg", "-loglevel", "error", "-nostdin", "-ss", f"{start:.3f}", "-i", str(self.video(it)),
                            "-t", f"{end - start:.3f}", "-map", f"0:{stream['index']}", *af,
                            "-c:a", "libmp3lame", "-b:a", "128k", "-f", "mp3", "pipe:1"],
                           capture_output=True, timeout=120)
        if r.returncode:
            raise ValueError("ffmpeg couldn't cut that audio")
        return r.stdout

    # ---------------------------------------------------------- Bazarr
    def bazarr(self, method, path, params=None):
        url, key = (self.setting("bazarr_url") or "").rstrip("/"), self.setting("bazarr_key") or ""
        if not url or not key:
            raise ValueError("Add Bazarr's address and API key in Settings first")
        q = f"?{urllib.parse.urlencode(params)}" if params else ""
        req = urllib.request.Request(f"{url}/api/{path}{q}", method=method, headers={"X-API-KEY": key})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                body = r.read()
        except urllib.error.HTTPError as e:
            raise ValueError(f"Bazarr said {e.code}" + (" (wrong API key?)" if e.code in (401, 403) else ""))
        except (urllib.error.URLError, OSError) as e:
            raise ValueError(f"Bazarr didn't answer at {url} ({e})")
        return json.loads(body) if body else None

    def bazarr_search(self, it):
        """Ask Bazarr to search for this movie's missing subtitles. Bazarr sees the movie at
        /<path under the Movies share> (the same mounts as Radarr)."""
        want = "/" + it["file"]
        rid = self._bazarr_ids.get(want)
        if rid is None:
            data = self.bazarr("GET", "movies", {"start": 0, "length": -1}) or {}
            self._bazarr_ids = {m.get("path"): m.get("radarrId") for m in data.get("data", [])}
            rid = self._bazarr_ids.get(want)
        if rid is None:
            raise ValueError("Bazarr doesn't have this movie (is it in Radarr?)")
        self.bazarr("PATCH", "movies", {"radarrid": rid, "action": "search-missing"})
        return rid

    # ---------------------------------------------------------- views
    def row(self, it, filters):
        st = self.movies.get(it["id"]) or {}
        hits = st.get("hits")
        job = self.job_of(it["id"])
        published = st.get("published_at")
        changed = max(st.get("processed_at") or 0, st.get("changed_at") or 0)
        state = ("working" if job and not job.get("queued") else "queued" if job else "error" if st.get("error")
                 else "published" if published and published >= changed
                 else "ready" if hits is not None or st.get("changed_at") else "new")
        other = st.get("other") or []
        skips = st.get("skips") or []
        return {"id": it["id"], "name": it["name"], "category": it["category"], "file": it["file"],
                "subs": self.subs_summary(it), "state": state, "error": st.get("error"),
                "hits": None if hits is None else sum(1 for h in hits if h.get("mute")),
                "estimated": sum(1 for h in hits or [] if h["how"] == "estimated" and h.get("mute")),
                "other_on": sum(o["on"] for o in other), "other_off": sum(not o["on"] for o in other), "skips_on": sum(x["on"] for x in skips),
                "waiting": bool(st.get("auto")) and not job, "has_filter": Path(it["file"]).stem + ".mcf" in filters}

    def rows(self, items):
        try:
            filters = set(os.listdir(self.filters_dir))
        except OSError:
            filters = set()
        with self.lock:
            return [self.row(it, filters) for it in items]

    def detail(self, it, fresh=False):
        st = self.state(it["id"])
        w = self.working(it["id"])
        groups = self.groups_for(it["id"])
        flags = {}
        if w:
            for i, c in enumerate(w["cues"]):
                f = find_words(c[2], groups)
                if f:
                    flags[i] = [[a, b, g] for a, b, g in f]
        other = self.sync_other(it)
        skips = self.sync_skips(it)
        hints, hint_tags = self.hints(it, skips)
        old = self.existing(it)
        p = self.probe(it) or {}
        audio = self._audio_stream(p)
        return {"row": self.rows([it])[0], "sources": self.sources(it, fresh), "working": w, "flags": flags,
                "hits": st.get("hits"), "groups": st.get("groups"), "never": st.get("never") or [], "never_all": list(self.never), "processed_at": st.get("processed_at"),
                "processed_groups": st.get("processed_groups"), "model": st.get("model"),
                "stale": bool(w and st.get("hits") is not None and st.get("processed_version") != w.get("version")),
                "published_at": st.get("published_at"), "existing": old, "job": self.job_of(it["id"]),
                "duration": p.get("duration"), "centre": bool(audio and audio["channels"] >= 6),
                "other": other, "mutes": [[s, e, ws] for s, e, ws in self.mute_ranges(it["id"])],
                "skips": skips, "skip_cats": SKIP_CATS, "hints": hints, "hint_tags": hint_tags,
                "unpublished": bool(st.get("changed_at") and (st.get("published_at") or 0) < st["changed_at"])}
