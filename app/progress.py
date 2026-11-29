"""Live upload progress, read from the proton-drive CLI's terminal display.

When its output is a terminal, the CLI redraws a small status block many times a second.
Each redraw is wrapped in hide-cursor / show-cursor escapes:

    ESC[?25l ... ℹ Uploaded 2 | Skipped 1 | Queued 3
                 ⠋ 26.67% f2.bin (15.00 MiB)
                 ⠋ 0.00% s.txt (6 B)        ESC[?25h

Every file passes through that list while the CLI works on it, including files it ends up
skipping. When a file leaves the list it is finished, so its size counts as done.
Text outside the redraw blocks (the transfer summary, errors) is passed through for the log.
"""
from __future__ import annotations

import re
import threading
import time
from collections import Counter, deque

FRAME_RE = re.compile(r"\x1b\[\?25l(.*?)\x1b\[\?25h", re.S)
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
FILE_RE = re.compile(r"^\S\s+(\d+(?:\.\d+)?)% (.+) \((\d+(?:\.\d+)?) (B|KiB|MiB|GiB|TiB|PiB)\)$")
COUNT_RE = re.compile(r"([A-Z][a-z]+) (\d+)")
UNITS = {"B": 1, "KiB": 1024, "MiB": 1024**2, "GiB": 1024**3, "TiB": 1024**4, "PiB": 1024**5}
FRAME_START = "\x1b[?25l"
TERMINAL_LINES = 40  # lines of plain output kept above the live block


def clean_frame(raw: str) -> str:
    """One redraw as plain text, the way it looks on screen (spinner included)."""
    lines = ANSI_RE.sub("", raw).replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return "\n".join(line.rstrip() for line in lines if line.strip())


def parse_frame(raw: str) -> tuple[dict[str, int], list[tuple[str, float, int]]]:
    """Return ({'Uploaded': n, ...}, [(name, percent, size_bytes), ...]) for one redraw."""
    counts: dict[str, int] = {}
    files: list[tuple[str, float, int]] = []
    for line in ANSI_RE.sub("", raw).replace("\r", "\n").split("\n"):
        line = line.strip()
        if not line:
            continue
        m = FILE_RE.match(line)
        if m:
            files.append((m.group(2), float(m.group(1)), int(float(m.group(3)) * UNITS[m.group(4)])))
        elif "|" in line or COUNT_RE.search(line):
            counts.update({k: int(v) for k, v in COUNT_RE.findall(line)})
    return counts, files


class Tracker:
    """Feed it raw terminal output; read `snapshot()` for progress and `log_text` for the log."""

    RATE_WINDOW = 20.0  # seconds of history used for the transfer rate

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.buf = ""
        self.counts: dict[str, int] = {}
        self.active: Counter = Counter()          # (name, size) -> how many in flight
        self.active_pct: dict[tuple, float] = {}  # (name, size) -> latest percent
        self.active_list: list[tuple[str, float, int]] = []
        self.finished_keys: Counter = Counter()  # files counted as done...
        self.finished_sent: Counter = Counter()  # ...and which of those counted as uploaded
        self.done_bytes = 0          # finished files, uploaded or skipped
        self.sent_bytes = 0          # finished files that were actually uploaded
        self.files_done = 0
        self.total_bytes: int | None = None
        self.total_files: int | None = None
        self.started = time.monotonic()
        self.history: deque = deque()
        self.finished = False
        # What the terminal currently shows: recent plain output, then the live block.
        self.scrollback: deque = deque(maxlen=TERMINAL_LINES)
        self.screen_block = ""

    # -- scanning (run in another thread)
    def set_totals(self, total_bytes: int, total_files: int) -> None:
        with self.lock:
            self.total_bytes, self.total_files = total_bytes, total_files

    # -- terminal output
    def feed(self, chunk: str) -> str:
        """Consume output; return the text that belongs in the log (everything but redraws)."""
        with self.lock:
            self.buf += chunk
            out = []
            while True:
                start = self.buf.find(FRAME_START)
                if start == -1:
                    # Hold back a possible partial escape at the end of the buffer.
                    cut = self.buf.rfind("\x1b")
                    if cut != -1 and len(self.buf) - cut < len(FRAME_START):
                        out.append(self.buf[:cut])
                        self.buf = self.buf[cut:]
                    else:
                        out.append(self.buf)
                        self.buf = ""
                    break
                m = FRAME_RE.match(self.buf, start)
                out.append(self.buf[:start])
                if not m:  # frame not complete yet
                    self.buf = self.buf[start:]
                    break
                self._apply(*parse_frame(m.group(1)))
                self.screen_block = clean_frame(m.group(1))
                self.buf = self.buf[m.end():]
            text = ANSI_RE.sub("", "".join(out)).replace("\r\n", "\n").replace("\r", "")
            if text.strip():
                lines = text.split("\n")
                if lines and lines[-1] == "":
                    lines.pop()
                self.scrollback.extend(lines)
                return text
            return ""

    def _apply(self, counts: dict[str, int], files: list[tuple[str, float, int]]) -> None:
        now = Counter((name, size) for name, _, size in files)
        # A file can leave the list (e.g. after its content check) and come back to upload.
        # If one we counted as finished reappears, take it back out of the totals.
        for key in (now - self.active).elements():
            if self.finished_keys[key] > 0:
                self.finished_keys[key] -= 1
                self.done_bytes -= key[1]
                self.files_done -= 1
                if self.finished_sent[key] > 0:
                    self.finished_sent[key] -= 1
                    self.sent_bytes -= key[1]
        # Files that left the list are finished. Only those we saw moving (above 0%) count
        # as transferred; skipped files and tiny ones never do, which keeps the rate honest.
        for key in (self.active - now).elements():
            self.done_bytes += key[1]
            self.files_done += 1
            self.finished_keys[key] += 1
            if self.active_pct.get(key, 0) > 0:
                self.sent_bytes += key[1]
                self.finished_sent[key] += 1
        self.active = now
        self.active_pct = {(n, s): p for n, p, s in files}
        self.active_list = files
        if counts:
            self.counts = counts
        t = time.monotonic()
        self.history.append((t, self._sent()))
        while self.history and t - self.history[0][0] > self.RATE_WINDOW:
            self.history.popleft()

    def _sent(self) -> int:
        return self.sent_bytes + int(sum(p / 100 * s for _, p, s in self.active_list))

    def note(self, line: str) -> None:
        """Show a line in the terminal view that the CLI didn't print (e.g. the command)."""
        with self.lock:
            self.scrollback.append(line)

    def finish(self) -> None:
        with self.lock:
            self.finished = True
            self.screen_block = ""
            self.active_list = []

    # -- reading
    def snapshot(self) -> dict:
        with self.lock:
            in_flight = int(sum(p / 100 * s for _, p, s in self.active_list))
            done = self.done_bytes + in_flight
            rate = None
            if len(self.history) >= 2:
                (t0, b0), (t1, b1) = self.history[0], self.history[-1]
                if t1 - t0 >= 2:
                    rate = max(0.0, (b1 - b0) / (t1 - t0))
            total = self.total_bytes
            percent = eta = None
            if total is not None:
                done = min(done, total)
                percent = 100.0 if total == 0 else min(99.9, 100 * done / total)
                if self.finished:
                    percent = 100.0
                if rate and rate > 0:
                    eta = int((total - done) / rate)
            return {
                "scanning": total is None,
                "total_bytes": total,
                "total_files": self.total_files,
                "done_bytes": done,
                "files_done": self.files_done,
                "percent": round(percent, 1) if percent is not None else None,
                "rate": int(rate) if rate is not None else None,
                "eta": eta,
                "counts": dict(self.counts),
                "active": [{"name": n, "percent": p, "size": s}
                           for n, p, s in sorted(self.active_list, key=lambda f: -f[1])[:5]],
                "elapsed": int(time.monotonic() - self.started),
                "terminal": "\n".join([*self.scrollback, *([self.screen_block] if self.screen_block else [])]),
            }
