"""How big each backup source is: measured in the background and cached in /config.

Walking a big dataset can take a while, so sizes are never measured inside a web request.
A single worker thread measures one path at a time; the UI shows the cached value (and a
running count while a path is being measured). Upload runs measure their sources anyway
(for the progress bar), and they store what they find here too.
"""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Callable

STALE_AFTER = 24 * 3600  # re-measure sources whose numbers are older than this


def measure(path: str, on_progress: Callable[[dict], None] | None = None) -> dict:
    """Total size of a file or folder tree. Symlinks are not followed.

    bytes: what gets uploaded (file sizes added up)
    disk:  space the files take on this filesystem (after ZFS compression etc.)
    """
    totals = {"bytes": 0, "disk": 0, "files": 0, "folders": 0, "errors": 0}
    last_report = time.monotonic()

    def add(st: os.stat_result) -> None:
        totals["bytes"] += st.st_size
        totals["disk"] += getattr(st, "st_blocks", 0) * 512
        totals["files"] += 1

    try:
        st = os.stat(path, follow_symlinks=False)
    except OSError:
        return dict(totals, errors=1, missing=True)
    if not os.path.isdir(path) or os.path.islink(path):
        add(st)
        return totals

    stack = [path]
    while stack:
        current = stack.pop()
        totals["folders"] += 1
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            add(entry.stat(follow_symlinks=False))
                    except OSError:
                        totals["errors"] += 1
        except OSError:
            totals["errors"] += 1
        if on_progress and time.monotonic() - last_report > 0.5:
            on_progress(dict(totals))
            last_report = time.monotonic()
    return totals


class SizeCache:
    def __init__(self, file: Path) -> None:
        self.file = file
        self.lock = threading.Lock()
        self.wake = threading.Condition(self.lock)
        self.entries: dict[str, dict] = {}
        self.queue: list[str] = []
        self.partial: dict[str, dict] = {}  # path -> running totals while being measured
        try:
            self.entries = json.loads(file.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            pass
        threading.Thread(target=self._worker, daemon=True, name="sizes").start()

    def _save(self) -> None:
        tmp = self.file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.entries, indent=1))
        tmp.replace(self.file)

    def request(self, paths: list[str], force: bool = False) -> None:
        """Queue paths for measuring: always if force, else only if unknown or stale."""
        now = time.time()
        with self.wake:
            for p in paths:
                e = self.entries.get(p)
                fresh = e and now - e.get("measured_ts", 0) < STALE_AFTER
                if (force or not fresh) and p not in self.queue and p not in self.partial:
                    self.queue.append(p)
            self.wake.notify()

    def store(self, path: str, totals: dict) -> None:
        with self.lock:
            self.entries[path] = dict(totals, measured=datetime.now().astimezone().isoformat(timespec="seconds"),
                                      measured_ts=time.time())
            self._save()

    def get(self, path: str) -> dict:
        with self.lock:
            e = dict(self.entries.get(path) or {})
            if path in self.partial:
                e["measuring"] = True
                e["so_far"] = dict(self.partial[path])
            elif path in self.queue:
                e["measuring"] = True
            return e

    def forget_except(self, keep: set[str]) -> None:
        with self.lock:
            for p in list(self.entries):
                if p not in keep:
                    del self.entries[p]
            self._save()

    def _worker(self) -> None:
        while True:
            with self.wake:
                while not self.queue:
                    self.wake.wait()
                path = self.queue.pop(0)
                self.partial[path] = {"bytes": 0, "disk": 0, "files": 0, "folders": 0, "errors": 0}

            def progress(t: dict, path=path) -> None:
                with self.lock:
                    self.partial[path] = t

            try:
                totals = measure(path, progress)
                self.store(path, totals)
            finally:
                with self.lock:
                    self.partial.pop(path, None)
