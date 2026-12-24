#!/usr/bin/env python3
"""Bayto control API (backs the Services page of the Bayto UI): start/stop the dev stack and drive sessions/sandboxes from one local page.

Run from anywhere:  python3 scripts/bayto-control.py
It starts the web dev server itself; the controls live in the Bayto UI at http://localhost:5173/services
(this process only serves the API behind it on 127.0.0.1:8787).
Stdlib only. Binds to 127.0.0.1. The API key typed into the page is kept in this process's
memory only (never written to disk, never logged) and is passed to the orchestrator's environment.
"""
from __future__ import annotations

import collections
import json
import os
import re
import shutil
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PORT = int(os.environ.get("BAYTO_CONTROL_PORT", "8787"))
ORCH = "http://127.0.0.1:8000"
PG_NAME = "bayto-pg"
# Observability: Jaeger all-in-one. Audit events and traces arrive over OTLP (gRPC, 4317) and are browsed on 16686.
# Both ports are published on 127.0.0.1 only. Data is kept on a named volume so the audit trail survives a restart.
OBS_NAME = "bayto-jaeger"
OBS_IMAGE = "jaegertracing/all-in-one:1.62.0"
OBS_OTLP_PORT = 4317
OBS_UI_PORT = 16686
OBS_VOLUME = "bayto-jaeger-data"
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$")
UUID_RE = re.compile(r"^[0-9a-fA-F-]{36}$")

# The same defaults as scripts/bayto-up.sh, so it does not matter which one started Bayto.
CONFIG = {
    "streaming": True,
    "summary_model": os.environ.get("BAYTO_SUMMARY_MODEL", "claude-sonnet-5-5"),
    "synthesis_model": os.environ.get("BAYTO_SYNTHESIS_MODEL", "claude-sonnet-5-5"),
    "hand_raise_model": os.environ.get("BAYTO_HAND_RAISE_MODEL", "claude-sonnet-5-5"),
    "api_key": os.environ.get("ANTHROPIC_API_KEY", ""),
    # "subscription": moderator calls run through `claude -p` with your login (no key needed); "api": use the key.
    "llm_backend": "api" if os.environ.get("ANTHROPIC_API_KEY") else "subscription",
}


class Proc:
    """A child process in its own process group, with a rolling log."""

    def __init__(self, name, argv, cwd, env_fn=None, pre=None, port=None):
        self.port = port
        self.name, self.argv, self.cwd, self.env_fn, self.pre = name, argv, cwd, env_fn, pre
        self.p: subprocess.Popen | None = None
        self.log = collections.deque(maxlen=3000)
        self.launching = False

    def running(self):
        return self.launching or (self.p is not None and self.p.poll() is None)

    def outside(self):
        """Something this panel did not start (for example scripts/bayto-up.sh) already serves the port."""
        return self.port is not None and not self.running() and (port_open(self.port) or port_open(self.port, "::1"))

    def start(self):
        if self.running():
            return "already running"
        if self.outside():
            return f"already running on port {self.port}, started outside this panel"
        if shutil.which(self.argv[0]) is None:
            return f"{self.argv[0]} not found on PATH"
        env = dict(os.environ)
        env.pop("VIRTUAL_ENV", None)
        if self.env_fn:
            env.update(self.env_fn())
        self.launching = True
        threading.Thread(target=self._launch, args=(env,), daemon=True).start()
        return "starting (see the log)"

    def _launch(self, env):
        try:
            self._launch_inner(env)
        finally:
            self.launching = False

    def _launch_inner(self, env):
        # Runs off the request thread: `pre` (for example `uv sync`) can take a while.
        if self.pre:
            self.log.append(f"--- preparing: {' '.join(self.pre)}")
            r = subprocess.run(self.pre, cwd=self.cwd, env=env, capture_output=True, text=True)
            self.log.extend((r.stdout + r.stderr).strip().splitlines()[-15:])
            if r.returncode:
                self.log.append(f"--- preparation failed with code {r.returncode}; not starting")
                return
        self.log.append(f"--- starting {' '.join(self.argv)} in {self.cwd}")
        self.p = subprocess.Popen(self.argv, cwd=self.cwd, env=env, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, text=True, start_new_session=True)
        self.launching = False
        self._pump(self.p)

    def _pump(self, p):
        for line in p.stdout:
            self.log.append(line.rstrip("\n"))
        self.log.append(f"--- exited with code {p.wait()}")

    def stop(self):
        if self.outside():
            return "started outside this panel, so it cannot be stopped here: press Ctrl+C in the terminal that runs it"
        if not self.running():
            return "not running"
        if self.p is None or self.p.poll() is not None:
            return "still preparing; try again in a moment"
        pgid = os.getpgid(self.p.pid)
        os.killpg(pgid, signal.SIGTERM)
        for _ in range(50):
            if self.p.poll() is not None:
                return "stopped"
            time.sleep(0.1)
        os.killpg(pgid, signal.SIGKILL)
        return "killed"

    def status(self):
        return "running" if self.running() or self.outside() else "stopped"


def run(argv, timeout=60):
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout + r.stderr).strip()
    except FileNotFoundError:
        return 127, f"{argv[0]} not found on PATH"
    except subprocess.TimeoutExpired:
        return 124, "timed out"


def in_icloud(path: Path) -> bool:
    """True when `path` is in a folder macOS may sync to iCloud (Desktop, Documents, iCloud Drive). iCloud swaps files there
    for placeholders that cannot be read ("Resource deadlock avoided"), which breaks .venv, node_modules and .git."""
    if sys.platform != "darwin":
        return False
    home = Path.home()
    p = str(path.resolve())
    if ".nosync" in p:  # a folder (or parent) named *.nosync is skipped by iCloud
        return False
    return any(p == str(d) or p.startswith(str(d) + os.sep) for d in (home / "Desktop", home / "Documents")) \
        or "Mobile Documents" in p


def orch_env():
    # `src` on the path is a safety net for an editable install that went missing from the venv.
    e = {"PYTHONPATH": str(ROOT / "orchestrator" / "src") + os.pathsep + str(ROOT / "agent-comms" / "src"),
         "BAYTO_SUMMARY_MODEL": CONFIG["summary_model"], "BAYTO_SYNTHESIS_MODEL": CONFIG["synthesis_model"],
         "BAYTO_HAND_RAISE_MODEL": CONFIG["hand_raise_model"]}
    # Keep the Python environment outside any folder iCloud syncs. An explicit UV_PROJECT_ENVIRONMENT still wins.
    if not os.environ.get("UV_PROJECT_ENVIRONMENT"):
        e["UV_PROJECT_ENVIRONMENT"] = str(Path.home() / ".venvs" / "bayto-orchestrator")
    if CONFIG["streaming"]:
        e["BAYTO_STREAMING_TURNS"] = "1"
    if CONFIG["llm_backend"] == "api":
        e["BAYTO_LLM_BACKEND"] = "api"
        if CONFIG["api_key"]:
            e["ANTHROPIC_API_KEY"] = CONFIG["api_key"]
    else:
        e["BAYTO_LLM_BACKEND"] = "cli"
    if port_open(OBS_OTLP_PORT):
        # Observability is up: send traces and the audit trail to it. (Started later? restart the orchestrator.)
        e["OTEL_EXPORTER_OTLP_ENDPOINT"] = f"http://127.0.0.1:{OBS_OTLP_PORT}"
    return e


ORCH_PROC = Proc("orchestrator", ["uv", "run", "--all-extras", "uvicorn", "orchestrator.app:app", "--port", "8000"],
                 str(ROOT / "orchestrator"), orch_env,
                 # Same as scripts/bayto-up.sh: bring the database schema up to date (and seed) before every start, so a
                 # new release's migrations never leave the API answering 500. Needs Postgres to be running first.
                 pre=["sh", "-c", "uv sync --all-extras && uv run --all-extras alembic upgrade head"
                                  " && uv run --all-extras python -m orchestrator.seed"], port=8000)
# Before every start, check that Vite can actually be loaded. If node_modules is missing, half-synced (iCloud turns files
# in ~/Desktop into placeholders that cannot be read) or BAYTO_REINSTALL_WEB=1 is set, delete it and `npm install`.
WEB_PROC = Proc("web", ["npm", "run", "dev"], str(ROOT / "web"),
                pre=["sh", "-c",
                     'if [ -n "$BAYTO_REINSTALL_WEB" ] || ! node -e "require(\'vite/package.json\')" >/dev/null 2>&1; then '
                     'echo "reinstalling web dependencies"; rm -rf node_modules && npm install; fi'], port=5173)


def port_open(port, host="127.0.0.1"):
    try:
        with socket.create_connection((host, port), timeout=1):
            return True
    except OSError:
        return False


def container_status(name, port):
    # Anything listening on the port counts, including one started outside this panel (another container, brew).
    if port_open(port):
        return "running"
    code, out = run(["docker", "inspect", "--type", "container", "-f", "{{.State.Running}}", name], 15)
    if code != 0:
        if code == 127:
            return "docker missing"
        # "No such container" is checked first: Docker words it "Error response from daemon: No such container: x",
        # which must not be mistaken for a daemon that is not running.
        if "No such" in out:
            return "absent"
        if "Cannot connect" in out or "docker.sock" in out or "daemon running" in out:
            return "docker not running"
        return "stopped"
    return "running" if out.strip() == "true" else "stopped"


def container_start(name, port, run_args, image):
    st = container_status(name, port)
    if st == "running":
        return "already running"
    if st in ("docker missing", "docker not running"):
        return ("Docker is not installed or on PATH." if st == "docker missing"
                else "Docker is not running. Open Docker Desktop, wait for it to start, then try again.")
    if st != "absent":
        code, out = run(["docker", "start", name], 60)
        if code == 0:
            return "started"
        if "No such" not in out:
            return out
        # The status check said it exists but Docker has no such container: create it.
    code, out = run(["docker", "run", "-d", "--name", name, *run_args, image], 180)
    return out if code else "started"


def container_stop(name):
    code, out = run(["docker", "stop", name], 60)
    return out if code else "stopped"


def pg_status():
    return container_status(PG_NAME, 5432)


def pg_start():
    return container_start(PG_NAME, 5432, [
        "-e", "POSTGRES_USER=bayto", "-e", "POSTGRES_PASSWORD=bayto", "-e", "POSTGRES_DB=bayto", "-p", "5432:5432"],
        "postgres:16-alpine")


def pg_stop():
    return container_stop(PG_NAME)


def obs_status():
    return container_status(OBS_NAME, OBS_OTLP_PORT)


def obs_start():
    out = container_start(OBS_NAME, OBS_OTLP_PORT, [
        "--user", "root",
        "-p", f"127.0.0.1:{OBS_UI_PORT}:16686", "-p", f"127.0.0.1:{OBS_OTLP_PORT}:4317",
        "-e", "SPAN_STORAGE_TYPE=badger", "-e", "BADGER_EPHEMERAL=false",
        "-e", "BADGER_DIRECTORY_VALUE=/badger/data", "-e", "BADGER_DIRECTORY_KEY=/badger/key",
        "-v", f"{OBS_VOLUME}:/badger"], OBS_IMAGE)
    if out in ("started", "already running"):
        return f"{out}. Viewer: http://localhost:{OBS_UI_PORT}. Restart the orchestrator so it sends its events here."
    return out


def obs_stop():
    return container_stop(OBS_NAME)


def orch_call(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(ORCH + path, data=data, method=method,
                                 headers={"content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            raw = r.read().decode()
            return r.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        raw = e.read().decode()
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, {"error": raw[:300]}
    except Exception as e:
        return 0, {"error": f"orchestrator unreachable: {e}"}


def sessions_list():
    """One GET /tasks plus one GET per task's last session. Slow, so the page asks for it on demand, not on its 3s poll."""
    code, tasks = orch_call("GET", "/tasks")
    out = []
    if code == 200:
        for t in tasks:
            sid = t.get("last_session_id")
            if sid:
                c, s = orch_call("GET", f"/sessions/{sid}")
                out.append({"task": t["title"], "id": sid,
                            "status": (s.get("session") or s).get("status") if c == 200 else f"error {c}"})
    return out


def state():
    """Cheap: process/container status and config only (no orchestrator calls)."""
    return {
        "services": {"postgres": pg_status(), "observability": obs_status(), "orchestrator": ORCH_PROC.status(),
                     "web": WEB_PROC.status()},
        "config": {**CONFIG, "api_key": "set" if CONFIG["api_key"] else ""},
    }


def wait_until(check, timeout, every=1.0):
    end = time.time() + timeout
    while time.time() < end:
        if check():
            return True
        time.sleep(every)
    return check()


def start_all(waiter=wait_until):
    """Start the stack in dependency order, waiting for each part to be healthy. Idempotent: running parts are left alone.
    Returns {"ok": bool, "steps": [{name, ok, detail}], "failed": name|None, "log": [last lines of the failed process]}."""
    steps = []

    def finish(name, ok, detail, log=None):
        steps.append({"name": name, "ok": ok, "detail": detail})
        if ok:
            return None
        return {"ok": False, "steps": steps, "failed": name, "log": log or []}

    def docker_step(name, status, start, port, timeout):
        if status() == "running":
            return finish(name, True, "already running")
        out = start()
        ok = waiter(lambda: status() == "running" and port_open(port), timeout)
        return finish(name, ok, out if ok else f"did not become ready in {timeout}s: {out}",
                      None if ok else run(["docker", "logs", "--tail", "20", PG_NAME if name == "postgres" else OBS_NAME], 15)[1].splitlines())

    def proc_step(name, proc, ready, timeout):
        if proc.running() and ready():
            return finish(name, True, "already running")
        out = proc.start() if not proc.running() else "starting"
        ok = waiter(ready, timeout)
        return finish(name, ok, out if ok else f"not healthy after {timeout}s: {out}", None if ok else list(proc.log)[-20:])

    def orch_ready():
        code, _ = orch_call("GET", "/healthz")
        return code == 200

    for step in (
        lambda: docker_step("postgres", pg_status, pg_start, 5432, 60),
        lambda: docker_step("observability", obs_status, obs_start, OBS_OTLP_PORT, 60),
        lambda: proc_step("orchestrator", ORCH_PROC, orch_ready, 120),
        lambda: proc_step("web", WEB_PROC, lambda: port_open(5173) or port_open(5173, "::1"), 120),
    ):
        failed = step()
        if failed:
            return failed
    return {"ok": True, "steps": steps, "failed": None, "log": []}


def restart(stopper, starter):
    """Stop (if running), wait until it has really stopped, then start. Returns the start result with what stop said."""
    stopped = stopper()
    time.sleep(1)
    started = starter()
    return f"restart: {stopped}; then {started}"


def do_action(a):
    kind = a.get("action")
    if kind == "service":
        name, op = a.get("name"), a.get("op")
        if op not in ("start", "stop", "restart"):
            return "bad request"
        if name == "web" and op in ("stop", "restart") and a.get("from_web"):
            return "the web server serves this page; stop it from the terminal running bayto-control.py (Ctrl+C)"
        if name == "postgres":
            starter, stopper = pg_start, pg_stop
        elif name == "observability":
            starter, stopper = obs_start, obs_stop
        else:
            proc = {"orchestrator": ORCH_PROC, "web": WEB_PROC}.get(name)
            if proc is None:
                return "bad request"
            starter, stopper = proc.start, proc.stop
        if op == "start":
            return starter()
        if op == "stop":
            return stopper()
        return restart(stopper, starter)
    if kind == "start_all":
        return json.dumps(start_all())
    if kind == "config":
        for k in ("summary_model", "synthesis_model", "hand_raise_model"):
            if isinstance(a.get(k), str) and NAME_RE.match(a[k]):
                CONFIG[k] = a[k]
        if isinstance(a.get("streaming"), bool):
            CONFIG["streaming"] = a["streaming"]
        if a.get("llm_backend") in ("subscription", "api"):
            CONFIG["llm_backend"] = a["llm_backend"]
        if isinstance(a.get("api_key"), str) and a["api_key"]:
            CONFIG["api_key"] = a["api_key"].strip()
        return "saved (restart the orchestrator to apply)"
    if kind == "session":
        sid, op = a.get("id", ""), a.get("op")
        if not UUID_RE.match(sid) or op not in ("start", "pause", "resume", "stop"):
            return "bad request"
        # /stop requires a JSON body (omitting it is a 422); stopping from this page skips the paid write-up.
        code, body = orch_call("POST", f"/sessions/{sid}/{op}", {"synthesize": False} if op == "stop" else None)
        return f"{op}: HTTP {code} {json.dumps(body)[:300]}"
    if kind == "sbx":
        op, name = a.get("op"), a.get("name", "")
        if op == "ls":
            return run(["sbx", "ls"], 30)[1]
        if op in ("stop",) and NAME_RE.match(name):
            return run(["sbx", op, name], 120)[1] or f"sbx {op} {name}: done"  # unverified subcommand
        return "bad request"
    return "bad request"


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _ok_host(self):
        return self.headers.get("Host", "").split(":")[0] in ("127.0.0.1", "localhost")

    def _send(self, code, body, ctype="application/json"):
        b = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("content-type", ctype)
        self.send_header("content-length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        if not self._ok_host():
            return self._send(403, "bad host", "text/plain")
        if self.path == "/":
            return self._send(200, "Bayto control API. The UI is the Services page: http://localhost:5173/services", "text/plain; charset=utf-8")
        if self.path == "/api/state":
            return self._send(200, json.dumps(state()))
        if self.path == "/api/sessions":
            return self._send(200, json.dumps(sessions_list()))
        if self.path.startswith("/api/log"):
            name = self.path.split("name=")[-1]
            if name in ("postgres", "observability"):
                code, out = run(["docker", "logs", "--tail", "300", PG_NAME if name == "postgres" else OBS_NAME], 15)
                return self._send(200, out if code == 0 or out else "No container output (is Docker running and the service started?)",
                                  "text/plain; charset=utf-8")
            proc = {"orchestrator": ORCH_PROC, "web": WEB_PROC}.get(name, ORCH_PROC)
            return self._send(200, "\n".join(proc.log), "text/plain; charset=utf-8")
        self._send(404, "not found", "text/plain")

    def do_POST(self):
        if not self._ok_host() or self.headers.get("x-bayto-control") != "1":
            return self._send(403, "forbidden", "text/plain")
        n = int(self.headers.get("content-length") or 0)
        try:
            a = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return self._send(400, "bad json", "text/plain")
        if self.path == "/api/action":
            return self._send(200, do_action(a), "text/plain; charset=utf-8")
        self._send(404, "not found", "text/plain")


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):
        # HTTPServer.server_bind also looks up this computer's name, which can take half a minute on a Mac. Until it is
        # done the port is taken but does not answer, so the Services page just hangs. Nothing here uses the name.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


def main():
    if in_icloud(ROOT):
        print("WARNING: this repository is in a folder iCloud syncs (Desktop or Documents). iCloud can replace files with\n"
              "         placeholders that cannot be read, which breaks git, .venv and node_modules. Move it, for example:\n"
              f"         mv '{ROOT}' ~/dev/bayto\n"
              "         The Python environment is already kept in ~/.venvs/bayto-orchestrator.")
    srv = Server(("127.0.0.1", PORT), H)
    print(WEB_PROC.start() and "web dev server: " + WEB_PROC.status())
    print(f"Bayto control on http://127.0.0.1:{PORT}  (Ctrl+C stops this panel and the services it started)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        for p in (WEB_PROC, ORCH_PROC):
            p.stop()


if __name__ == "__main__":
    main()
