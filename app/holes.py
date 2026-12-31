"""Empty-file check: find video files whose contents were never written.

A download that reserves the full size and never finishes, or a copy that fails
partway, leaves a file of the right size that is mostly zeros. It has a normal name,
size and even duration, but playback stops where the data does and skipping hangs.

Compressed video never holds long runs of zeros, so a few small reads spread over the
file are enough to tell: 24 reads of 64 KB per file, and more only when one comes back
empty. Results are cached by file size and modification time. Files are only ever read.
"""

import logging
import os
import time
from pathlib import Path

from .runtime import Durations

log = logging.getLogger("uvicorn.error")

SAMPLES = 24
SAMPLES_CLOSER = 200               # once a sample is empty: enough to say how much of the file is
CHUNK = 64 * 1024
ZEROS = bytes(CHUNK)
MIN_SIZE = 10 * 1024 * 1024        # smaller files aren't worth judging this way
FLAG = 0.02                        # flagged from 2% empty: one odd stretch of padding doesn't count
SETTLE = 10 * 60                   # leave files alone that changed this recently: they may still be copying


def empty_share(fd: int, size: int, samples: int) -> float:
    """The share of evenly spread samples that are nothing but zeros."""
    empty = 0
    for n in range(samples):
        # The middle of each slice, so neither the header nor the very end is what gets judged.
        chunk = os.pread(fd, CHUNK, int((n + 0.5) * size / samples))
        empty += bool(chunk) and chunk == ZEROS[:len(chunk)]
    return empty / samples


def measure(f: Path):
    """The share of the file that is empty (0 to 1), or None when it can't be read right now."""
    try:
        fd = os.open(f, os.O_RDONLY)
    except OSError as e:
        log.warning("Empty-file check: can't open %s: %s", f, e)
        return None
    try:
        size = os.fstat(fd).st_size
        if size < MIN_SIZE:
            return 0.0
        if hasattr(os, "posix_fadvise"):   # scattered reads: don't read ahead
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_RANDOM)
        share = empty_share(fd, size, SAMPLES)
        return empty_share(fd, size, SAMPLES_CLOSER) if share else 0.0
    except OSError as e:
        log.warning("Empty-file check: can't read %s: %s", f, e)
        return None
    finally:
        os.close(fd)


class EmptyShares(Durations):
    """path -> share of the file that is empty, cached like the durations."""

    keep_failures = False          # a read error may be passing: try again next time

    def measure(self, f: Path):
        return measure(f)

    def check(self, f: Path):
        """Measure the file unless its result is known or it is still settling."""
        try:
            if time.time() - f.stat().st_mtime < SETTLE:
                return
        except OSError:
            return
        self.get(f)

    def flagged(self) -> list:
        """Every file on record with parts missing. Kept for a moment: a list of titles asks for each of them."""
        t, out = getattr(self, "_flagged", (0, []))
        if time.time() - t > 2:
            with self.lock:
                out = [p for p, v in self.data.items() if v[2] is not None and v[2] >= FLAG]
            self._flagged = (time.time(), out)
        return out

    def known(self, f: Path):
        """The last result without touching the disk; None when there is none yet."""
        with self.lock:
            hit = self.data.get(str(f))
        return hit[2] if hit else None


def percent(share):
    """Whole percent for a file worth flagging, 0 for a sound one, None when not checked."""
    if share is None:
        return None
    return max(1, round(share * 100)) if share >= FLAG else 0
