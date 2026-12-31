"""Length check: compare each video file's real duration with TMDB's runtime.

Flags files that are much shorter than they should be (cut off during download,
or the wrong episode), much longer (two episodes under one name, a different
file altogether), or that ffprobe can't read at all.

TMDB's runtimes are rounded to the minute and sometimes nominal (a "60 minute"
network episode is 42 minutes without the ads; a whole series listed at 30 minutes
when its episodes run 10), so only big differences count, and an episode is only
flagged when it is also far off from the other files of its season.
Durations are cached by file size and modification time, so only new or changed
files are probed again.
"""

import json
import logging
import shutil
import subprocess
import threading
from pathlib import Path

log = logging.getLogger("uvicorn.error")
NICE = ["nice", "-n", "10"] if shutil.which("nice") else []

SHORT = 0.70                       # shorter than 70% of TMDB's runtime
LONG = {"episode": 1.6, "movie": 1.5}
MIN_EXPECTED = 4 * 60              # ignore runtimes TMDB gives as a few minutes (shorts, webisodes)


def probe(f: Path):
    """Duration in seconds, or None when ffprobe can't read the file."""
    try:
        r = subprocess.run(NICE + ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(f)],
                           capture_output=True, timeout=120)
        return float(r.stdout.strip() or 0) or None
    except (subprocess.SubprocessError, ValueError, OSError):
        return None


class Durations:
    """path -> duration, cached by (size, mtime)."""

    keep_failures = True           # an unreadable file stays unreadable until it changes

    def measure(self, f: Path):
        return probe(f)

    def __init__(self, cache_file: Path):
        self.file = cache_file
        self.lock = threading.Lock()
        self.dirty = 0
        try:
            self.data = json.loads(cache_file.read_text())
        except (OSError, ValueError):
            self.data = {}

    def get(self, f: Path, fresh=False):
        try:
            st = f.stat()
        except OSError:
            return None, False
        key = str(f)
        stamp = [st.st_size, int(st.st_mtime)]
        with self.lock:
            hit = self.data.get(key)
        if hit and hit[:2] == stamp and not fresh:
            return hit[2], True
        d = self.measure(f)
        if d is None and not self.keep_failures:
            with self.lock:        # the old result was for a different version of the file
                self.dirty += self.data.pop(key, None) is not None
            return None, True
        with self.lock:
            self.data[key] = stamp + [d]
            self.dirty += 1
        if self.dirty >= 200:
            self.save()
        return d, True

    def save(self):
        with self.lock:
            if not self.dirty:
                return
            text = json.dumps(self.data)
            self.dirty = 0
        try:
            self.file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.file.with_suffix(".tmp")
            tmp.write_text(text)
            tmp.replace(self.file)
        except OSError as e:
            log.warning("Could not save durations: %s", e)


def verdict(actual, expected, kind: str):
    """'unreadable', 'short', 'long' or None."""
    if actual is None:
        return "unreadable"
    if not expected or expected < MIN_EXPECTED:
        return None
    if actual < expected * SHORT:
        return "short"
    if actual > expected * LONG[kind]:
        return "long"
    return None


def check_movie(durations: Durations, video: Path, rel: str, details: dict) -> list:
    actual, exists = durations.get(video)
    if not exists:
        return []
    expected = (details.get("runtime") or 0) * 60
    v = verdict(actual, expected, "movie")
    return [{"path": rel, "actual": actual, "expected": expected or None, "problem": v}] if v else []


def check_show(durations: Durations, tv_root: Path, episodes: list, seasons: dict, which_episodes) -> list:
    """which_episodes(e, seasons) -> (tmdb episodes, how): the same title-checked matching the writer uses."""
    rows = []
    for e in episodes:
        actual, exists = durations.get(tv_root / e["path"])
        if not exists:
            continue
        found, how = which_episodes(e, seasons)
        expected = None
        if how in ("number", "moved"):
            mins = [x.get("runtime") for x in found]
            if mins and all(mins):
                expected = sum(mins) * 60
        span = (e.get("episode_end") or e["episode"]) - e["episode"] + 1
        rows.append((e, actual, expected, span))
    # The typical length of one episode in each season, from the files themselves.
    def median(xs):
        xs = sorted(xs)
        return xs[len(xs) // 2] if len(xs) >= 4 else None
    typical = {s: median(a / n for e, a, _, n in rows if e["season"] == s and a) for s in {e["season"] for e, *_ in rows}}
    whole = median(a / n for e, a, _, n in rows if a and e["season"] > 0)   # for seasons too small to judge alone
    out = []
    for e, actual, expected, span in rows:
        v = verdict(actual, expected, "episode")
        peer = typical.get(e["season"]) or whole
        if v in ("short", "long") and peer:
            # Also off from its own season? If not, TMDB's runtime is the odd one out.
            if verdict(actual, peer * span, "episode") != v:
                v = None
        if v:
            out.append({"path": e["path"], "actual": actual, "expected": expected, "problem": v})
    return out
