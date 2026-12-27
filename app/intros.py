"""Find TV intros and end credits so the player can offer "Skip intro" and "Skip credits".

1. Chapter markers: if the file has a chapter called Intro / Opening (or Credits /
   Ending / Outro), use it.
2. Otherwise compare audio fingerprints (Chromaprint, via ffmpeg) of the first
   minutes of episodes in the same season. The theme song is the stretch of
   audio that repeats across episodes, even when it starts at a different time
   because of a cold open. Credits work the same way on the last minutes: the
   closing theme repeats from episode to episode. The credits marker ends where
   that repeated audio ends, so a scene after the credits isn't skipped.
3. Credits that roll as text on black (common on streaming shows, which often play a
   different song each week) are found from black frames near the end, using
   keyframes only so it stays quick. "Black" means true digital black, which
   credits use and dark scenes (grainy, a few levels above black) don't. When
   both methods find something, the black frames decide where the credits start,
   because a closing theme often begins over the last scene.

Each season is analysed once, in a background thread, and the results are
saved to a JSON file so it never has to be redone (unless a file changes).
"""

import json
import logging
import queue
import re
import shutil
import subprocess
import threading
from pathlib import Path

import numpy as np

log = logging.getLogger("uvicorn.error")

SCAN_SECONDS = 600          # look for the intro in the first 10 minutes
POINT = 0.1238              # seconds of audio per Chromaprint value
MAX_BIT_ERRORS = 6          # two values "match" if they differ in at most this many of 32 bits
MAX_GAP = 4                 # allow short glitches (in points) inside a matching run
MIN_INTRO, MAX_INTRO = 12.0, 150.0
TAIL_SECONDS = 420          # look for the credits in the last 7 minutes
MIN_CREDITS, MAX_CREDITS = 10.0, 360.0
BLACK_MIN, BLACK_GAP, BLACK_NEAR_END = 30.0, 20.0, 120.0   # a credits block: ≥30 s, gaps ≤20 s, ends ≤2 min before the end
CHAPTER_RE = re.compile(r"\b(intro|opening|op|title sequence|opening credits|theme)\b", re.I)
CREDITS_CHAPTER_RE = re.compile(r"\b(credits|end credits|closing credits|ending|outro|ed|end titles)\b", re.I)
NICE = ["nice", "-n", "10"] if shutil.which("nice") else []


class Stopped(Exception):
    """Someone pressed Stop: the season being analysed is dropped and nothing partial is saved."""


class IntroFinder:
    def __init__(self, cache_file: Path, resolve, on_done=None):
        """resolve(path) -> real Path of an episode. on_done(paths) runs after each season."""
        self.on_done = on_done
        self.cache_file = cache_file
        self.resolve = resolve
        self.results = {}        # episode path -> {"start", "end", "source", "mtime"} or {"source": "none", ...}
        self.pending = set()     # episode paths queued or being analysed
        self.lock = threading.Lock()
        self.jobs = queue.Queue()
        self.stops = 0           # bumped by stop(); a season started before the bump gives up
        self._run = 0
        try:
            self.results = json.loads(cache_file.read_text())
        except (OSError, ValueError):
            pass
        threading.Thread(target=self._worker, daemon=True, name="intro-finder").start()

    # ------------------------------------------------------------ public
    def get(self, ep_path: str, season_paths: list):
        """Known result for an episode, or None after queueing its season for analysis."""
        hit = self.results.get(ep_path)
        if hit and hit.get("mtime") == self._mtime(ep_path):
            return hit
        self.queue_season(season_paths)
        return None

    def queue_season(self, season_paths: list):
        todo = [p for p in season_paths if not self._done(p)]
        with self.lock:
            todo = [p for p in todo if p not in self.pending]
            if not todo:
                return
            self.pending.update(season_paths)
        self.jobs.put(list(season_paths))

    def stop(self) -> int:
        """Drop every queued season and stop the one being analysed at its next file. Returns episodes dropped."""
        dropped = []
        with self.lock:
            self.stops += 1
            while True:
                try:
                    dropped.append(self.jobs.get_nowait())
                except queue.Empty:
                    break
            n = len(self.pending)
            for paths in dropped:
                self.pending.difference_update(paths)
        return n

    def _check(self):
        if self.stops != self._run:
            raise Stopped

    def _done(self, p) -> bool:
        """Intro and credits both looked for since the file last changed."""
        rec = self.results.get(p)
        return bool(rec) and rec.get("mtime") == self._mtime(p) and "credits" in rec

    def is_pending(self, ep_path: str) -> bool:
        return ep_path in self.pending

    # ------------------------------------------------------------ worker
    def _mtime(self, ep_path: str):
        try:
            return int(self.resolve(ep_path).stat().st_mtime)
        except Exception:
            return None

    def _worker(self):
        while True:
            paths = self.jobs.get()
            with self.lock:
                self._run = self.stops
            try:
                self._analyse_season(paths)
            except Stopped:
                log.info("Intro detection stopped")
            except Exception:
                log.exception("Intro detection failed")
            finally:
                with self.lock:
                    self.pending.difference_update(paths)
                self._save()
                if self.on_done:
                    try:
                        self.on_done(paths)
                    except Exception:
                        log.exception("After intro detection")

    def _store(self, path, start=None, end=None, source="none"):
        rec = {"source": source, "mtime": self._mtime(path)}
        if start is not None:
            rec.update(start=round(start, 1), end=round(end, 1))
        self.results[path] = rec

    def _store_credits(self, path, start=None, end=None, source="none"):
        rec = {"source": source}
        if start is not None:
            rec.update(start=round(start, 1), end=round(end, 1))
        self.results.setdefault(path, {"source": "none", "mtime": self._mtime(path)})["credits"] = rec

    def _analyse_season(self, paths):
        # Episodes whose intro result still holds (the file hasn't changed) only need credits.
        fresh = [p for p in paths if not (self.results.get(p) and self.results[p].get("mtime") == self._mtime(p))]
        if fresh:
            self._find_intros(paths, fresh)
        self._find_credits(paths, [p for p in paths if "credits" not in (self.results.get(p) or {})])

    def _find_credits(self, paths, todo):
        if not todo:
            return
        need_fp = []
        for p in todo:
            self._check()
            ch = chapter_credits(self.resolve(p))
            if ch:
                self._store_credits(p, *ch, source="chapters")
            else:
                need_fp.append(p)
        if not need_fp:
            return
        tails = {}
        for p in paths:   # neighbours are needed even when their own credits are known
            self._check()
            dur = duration(self.resolve(p))
            if dur and dur > 300:
                off = max(0.0, dur - TAIL_SECONDS)
                fp = fingerprint(self.resolve(p), start=off)
                if fp is not None and len(fp) > 200:
                    tails[p] = (off, dur, fp)
        best = {}
        ordered = [p for p in paths if p in tails]
        for i, a in enumerate(ordered):
            for b in ordered[i + 1:i + 3]:
                hit = shared_segment(tails[a][2], tails[b][2], MIN_CREDITS, MAX_CREDITS)
                if not hit:
                    continue
                for p, (s, e) in ((a, hit[0]), (b, hit[1])):
                    off, dur = tails[p][0], tails[p][1]
                    seg = (off + s, dur if dur - (off + e) < 5 else off + e)
                    # Keep the longest repeated stretch: the closing theme rather than a short sting.
                    if p not in best or (seg[1] - seg[0]) > (best[p][1] - best[p][0]):
                        best[p] = seg
        blacks = {}
        for p in need_fp:
            self._check()
            dur = tails[p][1] if p in tails else duration(self.resolve(p))
            blacks[p] = (dur, black_spans(self.resolve(p), max(0.0, dur - TAIL_SECONDS)) if dur and dur > 300 else None)
        for p in need_fp:
            seg = best.get(p)
            dur, spans = blacks[p]
            blk = black_credits(spans, dur) if spans is not None else None
            if blk:
                # Credits on true black are the surer sign: a closing theme often starts over the last scene.
                seg = (blk[0], max(blk[1], seg[1]) if seg and seg[1] > blk[0] else blk[1])
            if seg:
                best[p] = seg
                self._store_credits(p, *seg, source="detected")
            else:
                self._store_credits(p)
        log.info("Credits detection: %d of %d episodes have credits", sum(p in best for p in need_fp), len(need_fp))

    def _find_intros(self, paths, fresh):
        need_fp = []
        for p in fresh:
            self._check()
            ch = chapter_intro(self.resolve(p))
            if ch:
                self._store(p, *ch, source="chapters")
            else:
                need_fp.append(p)
        if not need_fp:
            return
        prints = {}
        for p in paths:
            self._check()
            fp = fingerprint(self.resolve(p))
            if fp is not None and len(fp) > 200:
                prints[p] = fp
        best = {}  # path -> (start, end)
        ordered = [p for p in paths if p in prints]
        for i, a in enumerate(ordered):
            # Compare with the next two episodes: enough to find a shared theme.
            for b in ordered[i + 1:i + 3]:
                hit = shared_segment(prints[a], prints[b])
                if not hit:
                    continue
                (sa, ea), (sb, eb) = hit
                for p, seg in ((a, (sa, ea)), (b, (sb, eb))):
                    if p not in best or (seg[1] - seg[0]) > (best[p][1] - best[p][0]):
                        best[p] = seg
        for p in need_fp:
            if p in best:
                self._store(p, *best[p], source="detected")
            else:
                self._store(p)
        log.info("Intro detection: %d of %d episodes have an intro", sum(p in best for p in need_fp), len(need_fp))

    def _save(self):
        try:
            self.cache_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.cache_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.results))
            tmp.replace(self.cache_file)
        except OSError as e:
            log.warning("Could not save intro cache: %s", e)


# ---------------------------------------------------------------- helpers
def chapter_intro(f: Path):
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-show_chapters", "-of", "json", str(f)],
                             capture_output=True, timeout=60).stdout
        chapters = json.loads(out or b"{}").get("chapters", [])
    except (subprocess.SubprocessError, ValueError, OSError):
        return None
    for ch in chapters:
        title = (ch.get("tags") or {}).get("title", "")
        start, end = float(ch.get("start_time", 0)), float(ch.get("end_time", 0))
        if CHAPTER_RE.search(title) and 5 <= end - start <= 300:
            return start, end
    return None


def chapter_credits(f: Path):
    for title, start, end in chapters(f):
        # "Opening Credits" is the intro, not the end credits.
        if CREDITS_CHAPTER_RE.search(title) and not re.search(r"\b(opening|intro|op)\b", title, re.I) and 5 <= end - start <= 900:
            return start, end
    return None


def chapters(f: Path):
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-show_chapters", "-of", "json", str(f)],
                             capture_output=True, timeout=60).stdout
        chs = json.loads(out or b"{}").get("chapters", [])
    except (subprocess.SubprocessError, ValueError, OSError):
        return []
    return [((c.get("tags") or {}).get("title", ""), float(c.get("start_time", 0)), float(c.get("end_time", 0))) for c in chs]


def black_spans(f: Path, start: float) -> list:
    """(start, end) seconds of near-black video from start on. Keyframes only: about 5x faster than
    decoding every frame, and credits last long enough that keyframe spacing doesn't matter."""
    cmd = NICE + ["ffmpeg", "-v", "info", "-nostdin", "-skip_frame", "nokey", "-ss", f"{start:.2f}", "-i", str(f),
                  "-map", "0:v:0", "-vf", "scale=320:-2,blackdetect=d=3:pic_th=0.85:pix_th=0.008", "-an", "-f", "null", "-"]
    try:
        err = subprocess.run(cmd, capture_output=True, timeout=600).stderr.decode(errors="replace")
    except (subprocess.SubprocessError, OSError):
        return []
    return [(start + float(a), start + float(b)) for a, b in re.findall(r"black_start:([\d.]+) black_end:([\d.]+)", err)]


def black_credits(spans: list, dur: float):
    """The block of black stretches (gaps up to BLACK_GAP) that reaches the end of the episode."""
    blocks = []
    for a, b in sorted(spans):
        if blocks and a - blocks[-1][1] <= BLACK_GAP:
            blocks[-1][1] = max(blocks[-1][1], b)
        else:
            blocks.append([a, b])
    for a, b in reversed(blocks):
        if b - a >= BLACK_MIN and b >= dur - BLACK_NEAR_END and b - a <= MAX_CREDITS:
            return a, (dur if dur - b < 5 else b)
    return None


def duration(f: Path):
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(f)],
                             capture_output=True, timeout=60).stdout
        return float(out.strip() or 0) or None
    except (subprocess.SubprocessError, ValueError, OSError):
        return None


def fingerprint(f: Path, start: float = 0.0):
    seek = ["-ss", f"{start:.2f}"] if start else []
    cmd = NICE + ["ffmpeg", "-v", "error", "-nostdin", *seek, "-t", str(SCAN_SECONDS), "-i", str(f),
                  "-map", "0:a:0", "-ac", "2", "-f", "chromaprint", "-fp_format", "raw", "-"]
    try:
        out = subprocess.run(cmd, capture_output=True, timeout=600).stdout
    except (subprocess.SubprocessError, OSError):
        return None
    if len(out) < 4:
        return None
    return np.frombuffer(out[: len(out) // 4 * 4], dtype="<u4")


def shared_segment(a: np.ndarray, b: np.ndarray, lo: float = MIN_INTRO, hi: float = MAX_INTRO):
    """Longest stretch of audio found in both fingerprints: ((startA, endA), (startB, endB)) in seconds."""
    # Candidate alignments: offsets at which identical values occur in both.
    index = {}
    for j, v in enumerate(b.tolist()):
        index.setdefault(v, []).append(j)
    votes = {}
    for i, v in enumerate(a.tolist()):
        for j in index.get(v, ()):
            votes[i - j] = votes.get(i - j, 0) + 1
    if not votes:
        return None
    candidates = sorted(votes, key=votes.get, reverse=True)[:12]

    best = None
    for shift in candidates:  # a[i] lines up with b[i - shift]
        i0, j0 = max(shift, 0), max(-shift, 0)
        n = min(len(a) - i0, len(b) - j0)
        if n <= 0:
            continue
        errors = np.bitwise_count(a[i0:i0 + n] ^ b[j0:j0 + n])
        run = longest_run(errors <= MAX_BIT_ERRORS)
        if run and (best is None or run[1] - run[0] > best[2][1] - best[2][0]):
            best = (i0, j0, run)
    if not best:
        return None
    i0, j0, (s, e) = best
    length = (e - s) * POINT
    if not (lo <= length <= hi):
        return None
    # Fingerprint windows end a little before the audio does: nudge the end forward.
    pad = 0.8
    return ((i0 + s) * POINT, (i0 + e) * POINT + pad), ((j0 + s) * POINT, (j0 + e) * POINT + pad)


def longest_run(ok: np.ndarray):
    """Longest [start, end) of True values, bridging gaps of up to MAX_GAP Falses."""
    best, start, gap = None, None, 0
    for k, v in enumerate(ok.tolist()):
        if v:
            if start is None:
                start = k
            gap, last = 0, k
        elif start is not None:
            gap += 1
            if gap > MAX_GAP:
                if best is None or last + 1 - start > best[1] - best[0]:
                    best = (start, last + 1)
                start, gap = None, 0
    if start is not None and (best is None or last + 1 - start > best[1] - best[0]):
        best = (start, last + 1)
    return best
