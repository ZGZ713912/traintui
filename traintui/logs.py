"""Bounded log windows, incremental reads, and rolling RSL statistics."""

from __future__ import annotations

import math
import os
import re
import statistics
from collections import deque
from pathlib import Path

from .session import RUNNING, regular

WINDOW = 512 * 1024
MAX_LINES = 6000
ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")
CONTROLS = re.compile(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")
METRIC = re.compile(
    r"^\s*(Iteration time|Computation|Mean reward|Mean episode length|Mean value_function loss|Mean surrogate loss|Mean action noise std|value_function|surrogate):\s*([-+0-9.eE]+)"
)


def clean(line):
    return CONTROLS.sub("", ANSI.sub("", line).replace("\t", "    "))


class Tail:
    def __init__(self):
        self.path = None
        self.identity = None
        self.offset = 0
        self.lines = deque(maxlen=MAX_LINES)
        self.series = {}
        self.partial = b""
        self.error = ""
        self.skipped = False
        self.chars = 0

    def poll(self, path: Path | None):
        if path != self.path:
            self.__init__()
            self.path = path
        if not path:
            return
        try:
            with regular(path) as f:
                info = os.fstat(f.fileno())
                key = (info.st_dev, info.st_ino)
                if (
                    self.identity != key
                    or info.st_size < self.offset
                    or info.st_size - self.offset > WINDOW
                ):
                    self.__init__()
                    self.path, self.identity = path, key
                    self.offset = max(0, info.st_size - WINDOW)
                    self.skipped = bool(self.offset)
                    if self.offset:
                        f.seek(self.offset - 1)
                        if f.read(1) != b"\n":
                            self.offset += len(f.readline(WINDOW))
                self.error = ""
                if info.st_size == self.offset:
                    return
                f.seek(self.offset)
                chunk = f.read(WINDOW)
                self.offset += len(chunk)
        except (OSError, ValueError) as exc:
            self.error = str(exc)
            return
        parts = (self.partial + chunk).split(b"\n")
        self.partial = parts.pop()[-4096:]
        for raw in parts:
            line = clean(raw[:4096].decode("utf-8", "replace"))
            while len(self.lines) == MAX_LINES or self.chars + len(line) > 2 * WINDOW:
                self.skipped = True
                self.chars -= len(self.lines.popleft())
            self.chars += len(line)
            self.lines.append(line)
            match = METRIC.match(line)
            if match:
                try:
                    value = float(match[2])
                except ValueError:
                    continue
                if math.isfinite(value) and abs(value) < 1e20:
                    name = match[1]
                    if name in ("surrogate", "value_function"):
                        name = f"Mean {name} loss"
                    self.series.setdefault(name, deque(maxlen=60)).append(value)

    def view(self, query=""):
        result = list(self.lines)
        if self.partial:
            result.append(clean(self.partial.decode("utf-8", "replace")))
        if query:
            key = query.casefold()
            result = [line for line in result if key in line.casefold()]
        return result

    def estimate(self, state):
        recent = [s for s in self.series.get("Iteration time", ()) if 0 < s < 86400][-20:]
        rate = statistics.median(recent) if recent else None
        if rate is None and state.update and state.active_s:
            rate = state.active_s / state.update
        eta = None
        if rate and state.phase in RUNNING and not state.stale and not state.requested:
            eta = rate * (state.target - state.update)
        return rate, eta, len(recent)
