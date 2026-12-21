"""Find TV intros so the player can offer "Skip intro".

1. Chapter markers: if the file has a chapter called Intro / Opening, use it.
2. Otherwise compare audio fingerprints (Chromaprint, via ffmpeg) of the first
   minutes of episodes in the same season. The theme song is the stretch of
   audio that repeats across episodes, even when it starts at a different time
   because of a cold open.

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
CHAPTER_RE = re.compile(r"\b(intro|opening|op|title sequence|opening credits|theme)\b", re.I)
NICE = ["nice", "-n", "10"] if shutil.which("nice") else []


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
        todo = [p for p in season_paths
                if not (self.results.get(p) and self.results[p].get("mtime") == self._mtime(p))]
        with self.lock:
            todo = [p for p in todo if p not in self.pending]
            if not todo:
                return
            self.pending.update(season_paths)
        self.jobs.put(list(season_paths))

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
            try:
                self._analyse_season(paths)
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

    def _analyse_season(self, paths):
        need_fp = []
        for p in paths:
            ch = chapter_intro(self.resolve(p))
            if ch:
                self._store(p, *ch, source="chapters")
            else:
                need_fp.append(p)
        if not need_fp:
            return
        prints = {p: fingerprint(self.resolve(p)) for p in paths}
        prints = {p: fp for p, fp in prints.items() if fp is not None and len(fp) > 200}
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


def fingerprint(f: Path):
    cmd = NICE + ["ffmpeg", "-v", "error", "-nostdin", "-t", str(SCAN_SECONDS), "-i", str(f),
                  "-map", "0:a:0", "-ac", "2", "-f", "chromaprint", "-fp_format", "raw", "-"]
    try:
        out = subprocess.run(cmd, capture_output=True, timeout=600).stdout
    except (subprocess.SubprocessError, OSError):
        return None
    if len(out) < 4:
        return None
    return np.frombuffer(out[: len(out) // 4 * 4], dtype="<u4")


def shared_segment(a: np.ndarray, b: np.ndarray):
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
    if not (MIN_INTRO <= length <= MAX_INTRO):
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
