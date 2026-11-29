"""Proton Drive Backup: a small web UI + scheduler around the official proton-drive CLI.

Push only: new files are uploaded, changed files get a new revision (or another
strategy you pick), unchanged files are skipped. Nothing is ever deleted remotely.
"""
from __future__ import annotations

import base64
import hmac
import json
import fcntl
import os
import pty
import re
import shlex
import shutil
import signal
import subprocess
import struct
import sys
import termios
import threading
import time
import uuid
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cron  # noqa: E402
import progress  # noqa: E402
import sizes  # noqa: E402

DATA_ROOT = Path(os.environ.get("DATA_ROOT", "/data")).resolve()
CONFIG_DIR = Path(os.environ.get("CONFIG_DIR", "/config"))
PORT = int(os.environ.get("PORT", "8080"))
UI_PASSWORD = os.environ.get("UI_PASSWORD", "")
KEEP_RUNS = int(os.environ.get("KEEP_RUNS", "100"))
PD = os.environ.get("PROTON_DRIVE_BIN", "proton-drive")
STATIC = Path(__file__).resolve().parent / "static"

REMOTE_ROOT = "/my-files"
FILE_STRATEGIES = ["create-new-revision", "skip", "replace", "rename"]

CONFIG_FILE = CONFIG_DIR / "config.json"
RUNS_DIR = CONFIG_DIR / "runs"
RUNS_INDEX = RUNS_DIR / "index.json"

state_lock = threading.RLock()


def log(msg: str) -> None:
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


# ---------------------------------------------------------------- storage

def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return default
    except json.JSONDecodeError:
        log(f"warning: {path} is not valid JSON; keeping a copy and starting fresh")
        shutil.copy(path, path.with_suffix(".corrupt"))
        return default


def _write_json(path: Path, data) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    tmp.replace(path)


class Store:
    def __init__(self) -> None:
        RUNS_DIR.mkdir(parents=True, exist_ok=True)
        self.config = _read_json(CONFIG_FILE, {"jobs": []})
        self.runs: list[dict] = _read_json(RUNS_INDEX, [])
        # Runs that were active when the container stopped never finished.
        for r in self.runs:
            if r["status"] in ("queued", "running"):
                r["status"] = "interrupted"
                r.setdefault("ended", now_iso())
        self.save_runs()

    def save_config(self) -> None:
        _write_json(CONFIG_FILE, self.config)

    def save_runs(self) -> None:
        if len(self.runs) > KEEP_RUNS:
            for old in self.runs[:-KEEP_RUNS]:
                (RUNS_DIR / f"{old['id']}.log").unlink(missing_ok=True)
            self.runs = self.runs[-KEEP_RUNS:]
        _write_json(RUNS_INDEX, self.runs)

    def jobs(self) -> list[dict]:
        return self.config["jobs"]

    def job(self, job_id: str) -> dict | None:
        return next((j for j in self.jobs() if j["id"] == job_id), None)

    def run(self, run_id: str) -> dict | None:
        return next((r for r in self.runs if r["id"] == run_id), None)


store: Store


# ---------------------------------------------------------------- validation

class BadRequest(Exception):
    pass


def resolve_local(path: str) -> Path:
    """Resolve a path the UI sent and make sure it stays inside DATA_ROOT."""
    p = Path(path)
    if not p.is_absolute():
        p = DATA_ROOT / p
    p = p.resolve()
    if p != DATA_ROOT and DATA_ROOT not in p.parents:
        raise BadRequest(f"path is outside {DATA_ROOT}: {path}")
    return p


def normalize_remote(path: str) -> str:
    path = "/" + path.strip().strip("/")
    path = re.sub(r"/+", "/", path)
    if path != REMOTE_ROOT and not path.startswith(REMOTE_ROOT + "/"):
        raise BadRequest(f"destination must be {REMOTE_ROOT} or a folder inside it")
    if any(part in (".", "..") for part in path.split("/")):
        raise BadRequest("destination may not contain . or ..")
    return path


def clean_job(data: dict, existing: dict | None = None) -> dict:
    name = str(data.get("name", "")).strip()
    if not name:
        raise BadRequest("give the job a name")
    sources = data.get("sources") or []
    if not isinstance(sources, list) or not sources:
        raise BadRequest("pick at least one folder or file to back up")
    clean_sources = []
    for s in sources:
        p = resolve_local(str(s))
        if p == DATA_ROOT:
            raise BadRequest(f"pick folders inside {DATA_ROOT}, not {DATA_ROOT} itself")
        if not p.exists():
            raise BadRequest(f"does not exist: {p}")
        clean_sources.append(str(p))
    clean_sources = sorted(set(clean_sources))
    names = [Path(s).name for s in clean_sources]
    dupes = sorted({n for n in names if names.count(n) > 1})
    if dupes:
        raise BadRequest("these sources share a name and would land in the same remote folder: "
                         + ", ".join(dupes) + ". Put them in separate jobs.")
    for a in clean_sources:
        for b in clean_sources:
            if a != b and b.startswith(a + "/"):
                raise BadRequest(f"{b} is already inside {a}; pick only one of them")
    schedule = str(data.get("schedule", "")).strip()
    if schedule:
        err = cron.validate(schedule)
        if err:
            raise BadRequest(f"schedule: {err}")
    strategy = data.get("file_strategy", "create-new-revision")
    if strategy not in FILE_STRATEGIES:
        raise BadRequest(f"unknown file strategy: {strategy}")
    return {
        "id": existing["id"] if existing else uuid.uuid4().hex[:12],
        "name": name,
        "sources": clean_sources,
        "remote": normalize_remote(str(data.get("remote", REMOTE_ROOT))),
        "schedule": schedule,
        "enabled": bool(data.get("enabled", True)),
        "file_strategy": strategy,
        "skip_thumbnails": bool(data.get("skip_thumbnails", True)),
        "created": existing["created"] if existing else now_iso(),
    }


def next_run(job: dict) -> str | None:
    if not job.get("enabled") or not job.get("schedule"):
        return None
    nxt = cron.Cron.parse(job["schedule"]).next_after(datetime.now())
    return nxt.astimezone().isoformat(timespec="seconds") if nxt else None


# ---------------------------------------------------------------- CLI helpers

def pd(*args: str, timeout: float = 120) -> subprocess.CompletedProcess:
    return subprocess.run([PD, *args], capture_output=True, text=True, timeout=timeout,
                          stdin=subprocess.DEVNULL)


_status_cache: dict = {"at": 0.0, "value": None}


def account_status(force: bool = False) -> dict:
    with state_lock:
        if not force and _status_cache["value"] and time.time() - _status_cache["at"] < 60:
            return _status_cache["value"]
    try:
        r = pd("fs", "info", "--json", REMOTE_ROOT, timeout=60)
        if r.returncode == 0:
            info = json.loads(r.stdout)
            value = {"logged_in": True, "email": (info.get("ownedBy") or {}).get("email")}
        else:
            value = {"logged_in": False, "error": (r.stderr or r.stdout).strip()[-500:]}
    except (subprocess.TimeoutExpired, json.JSONDecodeError, OSError) as e:
        value = {"logged_in": False, "error": str(e)}
    with state_lock:
        _status_cache.update(at=time.time(), value=value)
    return value


def cli_version() -> str:
    try:
        out = pd("--version", timeout=30).stdout
        m = re.search(r"cli-drive@([\w.+-]+)", out)
        return m.group(1) if m else out.strip().splitlines()[0]
    except Exception as e:  # noqa: BLE001
        return f"unknown ({e})"


def list_remote_folders(path: str) -> list[str]:
    r = pd("fs", "list", "-t", "folder", "--json", path, timeout=90)
    if r.returncode != 0:
        raise BadRequest((r.stderr or r.stdout).strip() or "could not list remote folder")
    names = []
    for node in json.loads(r.stdout or "[]"):
        name = node.get("name") or {}
        if isinstance(name, dict) and name.get("ok"):
            names.append(name["value"])
    return sorted(names, key=str.lower)


# ---------------------------------------------------------------- login

class Login:
    def __init__(self) -> None:
        self.proc: subprocess.Popen | None = None
        self.output = ""
        self.exit_code: int | None = None

    def start(self) -> None:
        with state_lock:
            if self.proc and self.proc.poll() is None:
                return
            self.output, self.exit_code = "", None
            self.proc = subprocess.Popen([PD, "auth", "login"], stdout=subprocess.PIPE,
                                         stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                         text=True, bufsize=1, env={**os.environ, "BROWSER": "true"})
        threading.Thread(target=self._pump, args=(self.proc,), daemon=True).start()

    def _pump(self, proc: subprocess.Popen) -> None:
        assert proc.stdout
        for line in proc.stdout:
            with state_lock:
                self.output += line
        code = proc.wait()
        with state_lock:
            self.exit_code = code
            _status_cache["at"] = 0
        log(f"login finished with exit code {code}")

    def cancel(self) -> None:
        with state_lock:
            if self.proc and self.proc.poll() is None:
                self.proc.terminate()

    def view(self) -> dict:
        with state_lock:
            running = bool(self.proc and self.proc.poll() is None)
            return {"running": running, "output": self.output[-8000:], "exit_code": self.exit_code}


login = Login()


# ---------------------------------------------------------------- runner

class Runner:
    """Runs one job at a time from a FIFO queue."""

    def __init__(self) -> None:
        self.cond = threading.Condition(state_lock)
        self.queue: list[str] = []  # run ids
        self.current: subprocess.Popen | None = None
        self.current_run: str | None = None
        self.cancelled: set[str] = set()
        self.trackers: dict[str, progress.Tracker] = {}
        threading.Thread(target=self._loop, daemon=True, name="runner").start()

    def enqueue(self, job_id: str, trigger: str) -> dict:
        with self.cond:
            job = store.job(job_id)
            if not job:
                raise BadRequest("no such job")
            for r in store.runs:
                if r["job_id"] == job_id and r["status"] in ("queued", "running"):
                    return r  # already pending; don't stack runs
            run = {"id": uuid.uuid4().hex[:12], "job_id": job_id, "job_name": job["name"],
                   "trigger": trigger, "status": "queued", "queued": now_iso(),
                   "started": None, "ended": None, "exit_code": None, "summary": []}
            store.runs.append(run)
            store.save_runs()
            self.queue.append(run["id"])
            self.cond.notify()
            log(f"queued {job['name']} ({trigger})")
            return run

    def cancel(self, run_id: str) -> None:
        with self.cond:
            run = store.run(run_id)
            if not run:
                raise BadRequest("no such run")
            if run["status"] == "queued":
                self.queue.remove(run_id)
                run.update(status="cancelled", ended=now_iso())
                store.save_runs()
            elif run["status"] == "running" and self.current_run == run_id and self.current:
                self.cancelled.add(run_id)
                self.current.send_signal(signal.SIGINT)
                threading.Timer(15, self._kill_if_alive, args=(self.current,)).start()

    @staticmethod
    def _kill_if_alive(proc: subprocess.Popen) -> None:
        if proc.poll() is None:
            proc.kill()

    def _loop(self) -> None:
        while True:
            with self.cond:
                while not self.queue:
                    self.cond.wait()
                run_id = self.queue.pop(0)
                run = store.run(run_id)
                job = store.job(run["job_id"]) if run else None
                if not run:
                    continue
                if not job:
                    run.update(status="failed", ended=now_iso(), summary=["job was deleted"])
                    store.save_runs()
                    continue
                job = dict(job)
                run.update(status="running", started=now_iso())
                store.save_runs()
            try:
                code = self._execute(run_id, job)
            except Exception as e:  # noqa: BLE001
                self._append(run_id, f"\nerror: {e}\n")
                code = -1
            with self.cond:
                if run_id in self.cancelled:
                    status = "cancelled"
                    self.cancelled.discard(run_id)
                else:
                    status = "ok" if code == 0 else "failed"
                tracker = self.trackers.pop(run_id, None)
                stats = tracker.snapshot() if tracker else {}
                run.update(status=status, ended=now_iso(), exit_code=code,
                           summary=summarize(read_log(run_id)),
                           total_bytes=stats.get("total_bytes"), total_files=stats.get("total_files"))
                self.current, self.current_run = None, None
                store.save_runs()
            log(f"{job['name']}: {status} (exit {code})")

    def _append(self, run_id: str, text: str) -> None:
        with open(RUNS_DIR / f"{run_id}.log", "a") as f:
            f.write(text)

    def _execute(self, run_id: str, job: dict) -> int:
        say = lambda s: self._append(run_id, f"[{datetime.now():%H:%M:%S}] {s}\n")  # noqa: E731
        say(f"job: {job['name']}")
        sources = []
        for s in job["sources"]:
            if Path(s).exists():
                sources.append(s)
            else:
                say(f"warning: source missing, skipping: {s}")
        if not sources:
            say("nothing to upload: no source exists")
            return 2

        # Make sure every folder in the destination exists.
        current = REMOTE_ROOT
        for name in [p for p in job["remote"][len(REMOTE_ROOT):].split("/") if p]:
            if run_id in self.cancelled:
                return 130
            path = f"{current}/{name}"
            if pd("fs", "info", path).returncode != 0:
                say(f"creating remote folder {path}")
                r = pd("fs", "create-folder", current, name)
                if r.returncode != 0:
                    say(f"could not create {path}: {(r.stderr or r.stdout).strip()}")
                    return r.returncode
            current = path

        cmd = [PD, "fs", "upload", "-f", job["file_strategy"], "-d", "merge"]
        if job.get("skip_thumbnails", True):
            cmd.append("-t")
        cmd += [*sources, job["remote"]]
        say("uploading " + ", ".join(sources) + f" -> {job['remote']}")
        tracker = progress.Tracker()
        with self.cond:
            self.trackers[run_id] = tracker
        threading.Thread(target=scan_totals, args=(sources, tracker), daemon=True).start()
        tracker.note("$ " + shlex.join(["proton-drive", *cmd[1:]]))

        # Run the CLI in a pseudo-terminal: that's the only way it shows live progress.
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 50, 1000, 0, 0))
        try:
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=slave, stderr=slave,
                                    close_fds=True, env={**os.environ, "TERM": "xterm-256color"})
        finally:
            os.close(slave)
        with self.cond:
            self.current, self.current_run = proc, run_id
        with open(RUNS_DIR / f"{run_id}.log", "a") as f, os.fdopen(master, "rb", buffering=0) as m:
            while True:
                try:
                    chunk = m.read(65536)
                except OSError:  # EIO: the CLI exited and closed the terminal
                    break
                if not chunk:
                    break
                text = tracker.feed(chunk.decode("utf-8", errors="replace"))
                if text:
                    f.write(text)
                    f.flush()
        code = proc.wait()
        if code == 0:
            tracker.finish()
        say(f"finished with exit code {code}")
        return code


def scan_totals(sources: list[str], tracker: "progress.Tracker") -> None:
    """Add up what the job covers, so progress can be shown as a share of the total.
    The per-source numbers also refresh the sizes shown in the job list."""
    total_bytes = total_files = 0
    for src in sources:
        totals = sizes.measure(src)
        if not totals.get("missing"):
            size_cache.store(src, totals)
        total_bytes += totals["bytes"]
        total_files += totals["files"]
    tracker.set_totals(total_bytes, total_files)


def all_sources() -> set[str]:
    with state_lock:
        return {s for j in store.jobs() for s in j["sources"]}


def job_sizes(job: dict) -> dict:
    """Cached size of each source plus a total, for the job list."""
    per = {s: size_cache.get(s) for s in job["sources"]}
    known = [e for e in per.values() if "bytes" in e]
    total = None
    if len(known) == len(per):
        total = {k: sum(e.get(k, 0) for e in known) for k in ("bytes", "disk", "files", "folders")}
        total["measured"] = min(e["measured"] for e in known)
    return {"sources": per, "total": total, "measuring": any(e.get("measuring") for e in per.values())}


def read_log(run_id: str, tail: int | None = None) -> str:
    try:
        text = (RUNS_DIR / f"{run_id}.log").read_text(errors="replace")
    except FileNotFoundError:
        return ""
    return text[-tail:] if tail else text


def summarize(text: str) -> list[str]:
    """Pull the 'Uploaded: N items' style lines out of the CLI's transfer summary."""
    lines = []
    for line in text.splitlines():
        m = re.match(r"^\s{1,4}([A-Z][\w ]*): (\d+ items?.*)$", line)
        if m:
            lines.append(f"{m.group(1)}: {m.group(2)}")
    return lines[-6:]


runner: Runner
size_cache: "sizes.SizeCache"


def with_progress(run: dict) -> dict:
    """A copy of a run with live progress attached while it is running."""
    tracker = runner.trackers.get(run["id"]) if run.get("status") == "running" else None
    return dict(run, progress=tracker.snapshot()) if tracker else run


# ---------------------------------------------------------------- scheduler

def scheduler_loop() -> None:
    due: dict[str, datetime] = {}
    last_size_check = 0.0
    while True:
        now = datetime.now()
        if time.time() - last_size_check > 3600:  # re-measure sizes older than a day
            size_cache.request(sorted(all_sources()))
            last_size_check = time.time()
        with state_lock:
            jobs = [dict(j) for j in store.jobs()]
        live = set()
        for job in jobs:
            if not job["enabled"] or not job["schedule"]:
                continue
            key = f"{job['id']}|{job['schedule']}"
            live.add(key)
            if key not in due:
                due[key] = cron.Cron.parse(job["schedule"]).next_after(now)
            elif due[key] and now >= due[key]:
                try:
                    runner.enqueue(job["id"], "schedule")
                except BadRequest:
                    pass
                due[key] = cron.Cron.parse(job["schedule"]).next_after(now)
        for key in list(due):
            if key not in live:
                del due[key]
        time.sleep(20)


# ---------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    server_version = "ProtonDriveBackup"

    def log_message(self, fmt, *args):  # quieter access log: only errors
        if args and str(args[1]).startswith(("4", "5")):
            log(f"{self.address_string()} {fmt % args}")

    # -- plumbing
    def _send(self, status: int, body: bytes, ctype: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, data, status: int = 200) -> None:
        self._send(status, json.dumps(data).encode(), "application/json")

    def _authorized(self) -> bool:
        if not UI_PASSWORD:
            return True
        header = self.headers.get("Authorization", "")
        if header.startswith("Basic "):
            try:
                _, _, pw = base64.b64decode(header[6:]).decode().partition(":")
                if hmac.compare_digest(pw.encode(), UI_PASSWORD.encode()):
                    return True
            except Exception:  # noqa: BLE001
                pass
        self.send_response(HTTPStatus.UNAUTHORIZED)
        self.send_header("WWW-Authenticate", 'Basic realm="Proton Drive Backup"')
        self.send_header("Content-Length", "0")
        self.end_headers()
        return False

    def _body(self) -> dict:
        # Requiring this header blocks cross-site form posts (CSRF): browsers only
        # send custom headers cross-origin after a CORS preflight, which we never allow.
        if self.headers.get("X-Requested-With") != "pdb":
            raise BadRequest("missing X-Requested-With header")
        length = int(self.headers.get("Content-Length") or 0)
        if length > 1_000_000:
            raise BadRequest("request too large")
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            raise BadRequest("body is not JSON")
        if not isinstance(data, dict):
            raise BadRequest("body must be a JSON object")
        return data

    def _dispatch(self, method: str) -> None:
        if not self._authorized():
            return
        url = urlparse(self.path)
        parts = [p for p in url.path.split("/") if p]
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        try:
            if parts[:1] == ["api"]:
                self._api(method, parts[1:], query)
            elif method == "GET":
                self._static(url.path)
            else:
                self._json({"error": "not found"}, 404)
        except BadRequest as e:
            self._json({"error": str(e)}, 400)
        except subprocess.TimeoutExpired:
            self._json({"error": "Proton Drive did not answer in time; try again"}, 504)
        except Exception as e:  # noqa: BLE001
            log(f"error handling {method} {self.path}: {e!r}")
            self._json({"error": f"internal error: {e}"}, 500)

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def _static(self, path: str) -> None:
        files = {"/": ("index.html", "text/html; charset=utf-8")}
        if path not in files:
            return self._json({"error": "not found"}, 404)
        name, ctype = files[path]
        self._send(200, (STATIC / name).read_bytes(), ctype)

    # -- API
    def _api(self, method: str, p: list[str], q: dict) -> None:
        route = (method, *p)

        if route == ("GET", "status"):
            force = q.get("refresh") == "1"
            with state_lock:
                running = next((r for r in store.runs if r["status"] == "running"), None)
                queued = sum(1 for r in store.runs if r["status"] == "queued")
            return self._json({"account": account_status(force), "cli_version": CLI_VERSION,
                               "data_root": str(DATA_ROOT), "remote_root": REMOTE_ROOT,
                               "running": running, "queued": queued,
                               "file_strategies": FILE_STRATEGIES, "time": now_iso(),
                               "timezone": time.strftime("%Z")})

        if route == ("GET", "local"):
            base = resolve_local(q.get("path", str(DATA_ROOT)))
            if not base.is_dir():
                raise BadRequest(f"not a folder: {base}")
            entries = []
            try:
                for child in sorted(base.iterdir(), key=lambda c: c.name.lower()):
                    try:
                        is_dir = child.is_dir()
                    except OSError:
                        continue
                    entry = {"name": child.name, "path": str(child), "dir": is_dir}
                    if is_dir:
                        entry["readable"] = os.access(child, os.R_OK | os.X_OK)
                    entries.append(entry)
            except PermissionError:
                raise BadRequest(f"no permission to read {base}")
            return self._json({"path": str(base), "entries": entries[:2000]})

        if route == ("GET", "remote"):
            path = normalize_remote(q.get("path", REMOTE_ROOT))
            return self._json({"path": path, "folders": list_remote_folders(path)})

        if route == ("GET", "jobs"):
            with state_lock:
                jobs = [dict(j, next_run=next_run(j), last_run=self._last_run(j["id"]), sizes=job_sizes(j))
                        for j in store.jobs()]
            return self._json({"jobs": jobs})

        if route == ("POST", "jobs"):
            job = clean_job(self._body())
            with state_lock:
                store.jobs().append(job)
                store.save_config()
            size_cache.request(job["sources"])
            return self._json(job, 201)

        if len(p) >= 2 and p[0] == "jobs":
            with state_lock:
                job = store.job(p[1])
            if not job:
                return self._json({"error": "no such job"}, 404)
            if route == ("PUT", "jobs", p[1]):
                new = clean_job(self._body(), existing=job)
                with state_lock:
                    store.config["jobs"] = [new if j["id"] == job["id"] else j for j in store.jobs()]
                    store.save_config()
                size_cache.request(new["sources"])
                size_cache.forget_except(all_sources())
                return self._json(new)
            if route == ("DELETE", "jobs", p[1]):
                self._body()
                with state_lock:
                    store.config["jobs"] = [j for j in store.jobs() if j["id"] != job["id"]]
                    store.save_config()
                size_cache.forget_except(all_sources())
                return self._json({"ok": True})
            if route == ("POST", "jobs", p[1], "measure"):
                self._body()
                size_cache.request(job["sources"], force=True)
                return self._json(job_sizes(job), 202)
            if route == ("POST", "jobs", p[1], "run"):
                self._body()
                return self._json(runner.enqueue(job["id"], "manual"), 202)

        if route == ("GET", "runs"):
            job_id = q.get("job")
            with state_lock:
                runs = [r for r in store.runs if not job_id or r["job_id"] == job_id]
                runs = list(reversed(runs))[:int(q.get("limit", 50))]
                return self._json({"runs": [with_progress(r) for r in runs]})

        if len(p) == 3 and p[0] == "runs":
            if route == ("GET", "runs", p[1], "log"):
                with state_lock:
                    run = store.run(p[1])
                if not run:
                    return self._json({"error": "no such run"}, 404)
                return self._json({"run": with_progress(run), "log": read_log(p[1], tail=200_000)})
            if route == ("POST", "runs", p[1], "cancel"):
                self._body()
                runner.cancel(p[1])
                return self._json({"ok": True})

        if route == ("GET", "login"):
            return self._json(login.view())
        if route == ("POST", "login"):
            self._body()
            login.start()
            return self._json(login.view(), 202)
        if route == ("POST", "login", "cancel"):
            self._body()
            login.cancel()
            return self._json(login.view())
        if route == ("POST", "logout"):
            self._body()
            r = pd("auth", "logout", timeout=60)
            account_status(force=True)
            return self._json({"ok": r.returncode == 0, "output": (r.stdout + r.stderr).strip()})

        self._json({"error": "not found"}, 404)

    @staticmethod
    def _last_run(job_id: str) -> dict | None:
        run = next((r for r in reversed(store.runs) if r["job_id"] == job_id), None)
        return with_progress(run) if run else None


CLI_VERSION = "unknown"


def main() -> None:
    global store, runner, size_cache, CLI_VERSION
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    store = Store()
    size_cache = sizes.SizeCache(CONFIG_DIR / "sizes.json")
    runner = Runner()
    CLI_VERSION = cli_version()
    threading.Thread(target=scheduler_loop, daemon=True, name="scheduler").start()
    httpd = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    httpd.daemon_threads = True

    def stop(*_):
        log("shutting down")
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    log(f"Proton Drive Backup on port {PORT}; data root {DATA_ROOT}; CLI {CLI_VERSION}"
        + ("; UI password set" if UI_PASSWORD else "; no UI password set"))
    httpd.serve_forever()
    with state_lock:
        if runner.current and runner.current.poll() is None:
            runner.current.send_signal(signal.SIGINT)


if __name__ == "__main__":
    main()
