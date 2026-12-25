"""comfy-render: run a batch of ComfyUI workflows and report what came out.

Queues every job up front, waits until all of them have finished, and prints
one line per job: the files it produced, or ComfyUI's own error. It never
crashes on a bad workflow; a job that fails is reported and the rest still run.

    comfy-render JOBS.json [--url URL] [--comfy-dir DIR] [--timeout SECONDS] [--json] [--verbose]
                           [--hold [NAME]] [--hold-wait SECONDS]

There is no limit on how long a batch may take: --timeout (default 1800) is how
long it may go with no sign of progress (no job finishing, no node or sampler
step starting, no change in ComfyUI's queue) before it gives up.

JOBS.json is either
  - one workflow:      {"1": {"class_type": ..., "inputs": {...}}, ...}
  - a list of them:    [ {workflow}, {workflow}, ... ]
  - a base + variants: {"base": {workflow},
                        "jobs": [{"5.inputs.seed": 1}, {"5.inputs.seed": 2}]}
    where each variant overrides "NODE.inputs.NAME" paths in a copy of base.

Workflows are ComfyUI's API format (what "Export (API)" saves, and what
POST /prompt takes). If the GPU is shared with an LLM through vhotseat, its
guard node hands the GPU over before each job; nothing here needs to know.
With --hold, the whole batch runs under `vhotseat hold NAME` (NAME defaults to
comfy), so a request to the LLM between two jobs is refused instead of costing
two handovers. That needs the `vhotseat` command (else $VHOTSEAT_BIN); without
--hold, comfy-render works with ComfyUI alone.

ComfyUI is at --url, else $COMFY_URL, else http://127.0.0.1:8188. Saved files
are printed as absolute paths under --comfy-dir (else $COMFY_DIR, else the
folder ComfyUI reports for its models); if neither is known, as paths relative
to ComfyUI's folder (output/...).

Exit codes: 0 every job produced output · 1 at least one job was rejected or
failed · 2 bad input file or ComfyUI unreachable · 3 timed out · 4 the user
cancelled at least one job (it outranks 1 and 3: ask them why before re-running).
On a timeout the unfinished jobs are left in ComfyUI.
"""

import argparse
import base64
import copy
import json
import os
import shutil
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

COMFY_URL = os.environ.get("COMFY_URL", "http://127.0.0.1:8188")
COMFY_DIR: Path | None = Path(os.environ["COMFY_DIR"]) if os.environ.get("COMFY_DIR") else None
POLL_S = 2.0
# Live progress: at most one line per job this often, unless the running node changes.
PROGRESS_EVERY_S = 10.0
# Give up after this long with no progress at all. Not a limit on the whole batch: a
# batch of long videos runs for hours, and giving up while jobs are still queued makes
# the caller's next request to an LLM sharing the GPU fail, since ComfyUI keeps the GPU
# until they're done.
STALL_TIMEOUT_S = 1800

EXIT_OK, EXIT_FAILED, EXIT_USAGE, EXIT_TIMEOUT, EXIT_CANCELLED = 0, 1, 2, 3, 4

# Set by `vhotseat hold` in its command's environment.
HOLD_ENV = "VHOTSEAT_HOLD"

# Nothing interrupts or dequeues a job except a person: ComfyUI's own page, a
# dashboard, `comfy jobs cancel`. The vhotseat guard fails a job with an error instead.
CANCELLED_BY = "cancelled by the user (ComfyUI or another client)"


# Programs that hold back or cut off the live progress lines when stdout is piped to them.
BUFFERING_READERS = {"tail", "head", "grep", "egrep", "fgrep", "rg", "sort", "uniq", "less", "more"}
SHELLS = {"sh", "bash", "zsh", "dash", "fish"}


class UsageError(Exception):
    pass


def stdout_reader() -> str | None:
    """The name of the program reading our stdout, if it's a pipe and that's knowable.
    Best effort, Linux only. Right after the shell forks a pipeline, the reader may
    not have exec'd yet and still be named after the shell, so look again briefly."""
    for _ in range(10):
        reader = _pipe_reader()
        if reader not in SHELLS:
            return reader
        time.sleep(0.05)
    return reader


def _pipe_reader() -> str | None:
    """The other process with our stdout pipe open for reading, found in /proc
    (which only shows the caller's own processes, as a pipeline's are)."""
    try:
        st = os.fstat(sys.stdout.fileno())
    except (OSError, ValueError):
        return None
    if not stat.S_ISFIFO(st.st_mode) or not os.path.isdir("/proc"):
        return None
    pipe = f"pipe:[{st.st_ino}]"
    for pid in filter(str.isdigit, os.listdir("/proc")):
        if int(pid) == os.getpid():
            continue
        try:
            for fd in os.listdir(f"/proc/{pid}/fd"):
                if os.readlink(f"/proc/{pid}/fd/{fd}") != pipe:
                    continue
                with open(f"/proc/{pid}/fdinfo/{fd}") as f:
                    flags = next(int(line.split()[1], 8) for line in f if line.startswith("flags:"))
                if flags & os.O_ACCMODE == os.O_RDONLY:
                    return Path(f"/proc/{pid}/comm").read_text(encoding="utf-8").strip()
        except (OSError, StopIteration, ValueError):
            continue
    return None


# --- input --------------------------------------------------------------------


def _is_workflow(obj) -> bool:
    return isinstance(obj, dict) and bool(obj) and all(
        isinstance(v, dict) and "class_type" in v for v in obj.values()
    )


def _apply(workflow: dict, overrides: dict) -> dict:
    out = copy.deepcopy(workflow)
    for path, value in overrides.items():
        parts = path.split(".")
        if len(parts) != 3 or parts[1] != "inputs":
            raise UsageError(f"override {path!r}: expected NODE.inputs.NAME")
        node, _, name = parts
        if node not in out:
            raise UsageError(f"override {path!r}: no node {node!r} in base")
        out[node].setdefault("inputs", {})[name] = value
    return out


def load_jobs(path: str) -> list[dict]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise UsageError(f"{path}: no such file") from None
    except json.JSONDecodeError as e:
        raise UsageError(f"{path}: not valid JSON ({e})") from None

    if _is_workflow(data):
        return [data]
    if isinstance(data, list) and data and all(_is_workflow(w) for w in data):
        return data
    if isinstance(data, dict) and "base" in data:
        base, variants = data["base"], data.get("jobs") or [{}]
        if not _is_workflow(base):
            raise UsageError(f"{path}: 'base' is not an API-format workflow")
        if not isinstance(variants, list) or not all(isinstance(v, dict) for v in variants):
            raise UsageError(f"{path}: 'jobs' must be a list of override objects")
        return [_apply(base, v) for v in variants]
    raise UsageError(
        f"{path}: expected an API-format workflow, a list of them, or "
        '{"base": workflow, "jobs": [overrides]}. A UI-format export (with '
        '"nodes" and "links") won\'t work; use "Export (API)".'
    )


# --- ComfyUI ------------------------------------------------------------------


def _request(method: str, path: str, body=None, timeout: float = 30):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        COMFY_URL + path, data=data, method=method, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw)
        except json.JSONDecodeError:
            return e.code, raw.decode(errors="replace")


def _validation_errors(body) -> list[str]:
    """Flatten a /prompt 400 into one readable line per problem."""
    if not isinstance(body, dict):
        return [str(body)[:300]]
    lines = []
    for node_id, info in (body.get("node_errors") or {}).items():
        cls = info.get("class_type", "?")
        for err in info.get("errors") or []:
            detail = err.get("details") or ""
            lines.append(f"node {node_id} {cls}: {err.get('message', 'error')}" + (f": {detail}" if detail else ""))
    if not lines:
        err = body.get("error") or {}
        msg = err.get("message") or str(body)[:300]
        detail = err.get("details") or ""
        lines.append(msg + (f" ({detail})" if detail else ""))
    return lines


def comfy_dir() -> Path | None:
    """ComfyUI's folder: --comfy-dir / $COMFY_DIR, else where ComfyUI keeps its
    models (/internal/folder_paths: <dir>/models/checkpoints), else None."""
    global COMFY_DIR
    if COMFY_DIR is None:
        try:
            code, body = _request("GET", "/internal/folder_paths", timeout=5)
            first = Path(body["checkpoints"][0]) if code == 200 else None
        except (urllib.error.URLError, OSError, KeyError, IndexError, TypeError):
            first = None
        if first is not None and first.parts[-2:] == ("models", "checkpoints"):
            COMFY_DIR = first.parent.parent
    return COMFY_DIR


def _files(outputs: dict) -> list[str]:
    """Every saved file, whatever the output key (images, audio, gifs, …)."""
    files = []
    base = COMFY_DIR or Path()
    for node_out in (outputs or {}).values():
        for value in node_out.values():
            if not isinstance(value, list):
                continue
            for item in value:
                if isinstance(item, dict) and "filename" in item:
                    root = "temp" if item.get("type") == "temp" else "output"
                    files.append(str(base / root / item.get("subfolder", "") / item["filename"]))
    return files


def _runtime_error(status: dict, verbose: bool) -> str:
    for kind, data in status.get("messages") or []:
        if kind == "execution_error":
            line = (f"node {data.get('node_id')} {data.get('node_type')}: "
                    f"{data.get('exception_message', '').strip()}")
            if verbose and data.get("traceback"):
                # Library internals end the traceback; the frames that say where
                # in the workflow's nodes it broke are the ones under ComfyUI/.
                frames = [f for f in data["traceback"]
                          if (COMFY_DIR is None or str(COMFY_DIR) in f) and "/.venv/" not in f]
                tail = "".join((frames or data["traceback"])[-3:]).rstrip()
                line += "\n    " + "\n    ".join(tail.splitlines())
            return line
    return status.get("status_str") or "failed"


def _interrupted_at(status: dict) -> str | None:
    """The node a running job was stopped at, if it was cancelled rather than failed."""
    for kind, data in status.get("messages") or []:
        if kind == "execution_interrupted":
            return f"node {data.get('node_id')} {data.get('node_type')}"
    return None


def _queued_ids() -> set[str] | None:
    """Prompt ids ComfyUI still has running or pending, or None if it didn't answer."""
    try:
        code, body = _request("GET", "/queue")
    except (urllib.error.URLError, OSError):
        return None
    if code != 200 or not isinstance(body, dict):
        return None
    return {
        item[1] for key in ("queue_running", "queue_pending")
        for item in body.get(key) or [] if isinstance(item, list) and len(item) > 1
    }


# --- live progress -------------------------------------------------------------
#
# ComfyUI's HTTP API only says queued/running/done; step counts go out over its
# websocket, to the client_id a job was queued with. Python has no websocket
# client in the standard library, but this is a local, unencrypted socket that
# only *receives* small JSON frames, so a minimal reader is enough. Anything
# going wrong here just means no progress lines: /history stays the source of
# truth for when a job is finished. The websocket's record of each job's outcome
# and saved files is the fallback when /history has lost it (ComfyUI restarted).


class ProgressWatcher(threading.Thread):
    """Reads ComfyUI's websocket and keeps the latest node / step per prompt."""

    def __init__(self, client_id: str, class_types: dict[str, dict[str, str]]):
        super().__init__(name="comfy-progress", daemon=True)
        self.client_id = client_id
        self.class_types = class_types  # prompt_id -> {node_id: class_type}
        self.state: dict[str, dict] = {}  # prompt_id -> {"node", "value", "max"}
        self.results: dict[str, dict] = {}  # prompt_id -> {"outputs", "status": /history-shaped}
        self.lock = threading.Lock()
        self.connected = threading.Event()
        self.sock: socket.socket | None = None
        self.last_activity = time.monotonic()  # last node or step event for one of our jobs

    def connect(self, timeout: float = 5.0) -> bool:
        """Open the websocket. Call before submitting jobs so no event is missed."""
        try:
            url = urllib.parse.urlsplit(COMFY_URL)
            sock = socket.create_connection((url.hostname, url.port or 80), timeout=timeout)
            key = base64.b64encode(os.urandom(16)).decode()
            sock.sendall((
                f"GET /ws?clientId={self.client_id} HTTP/1.1\r\nHost: {url.netloc}\r\n"
                "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
            ).encode())
            head = b""
            while b"\r\n\r\n" not in head:
                chunk = sock.recv(1024)
                if not chunk:
                    return False
                head += chunk
            if b" 101 " not in head.split(b"\r\n", 1)[0]:
                return False
            sock.settimeout(None)
            self.sock = sock
            self._buf = head.split(b"\r\n\r\n", 1)[1]
            self.connected.set()
            return True
        except OSError:
            return False

    def _read(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("closed")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def _frames(self):
        """Yield (opcode, payload) for each complete message; server frames aren't masked."""
        parts, first_op = [], None
        while True:
            b0, b1 = self._read(2)
            fin, op = b0 & 0x80, b0 & 0x0F
            n = b1 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._read(8))[0]
            payload = self._read(n)
            if op == 0x8:  # close
                return
            if op in (0x9, 0xA):  # ping / pong: nothing to answer for a reader this short-lived
                continue
            if op != 0x0:
                first_op, parts = op, []
            parts.append(payload)
            if fin:
                yield first_op, b"".join(parts)

    def run(self):
        try:
            for op, payload in self._frames():
                if op != 0x1:  # binary frames are live preview images
                    continue
                try:
                    msg = json.loads(payload)
                except ValueError:
                    continue
                self._on_event(msg.get("type"), msg.get("data") or {})
        except (OSError, ConnectionError, struct.error, ValueError):
            pass

    def _on_event(self, kind: str, data: dict) -> None:
        pid = data.get("prompt_id")
        if not pid:
            return
        with self.lock:
            res = self.results.setdefault(pid, {"outputs": {}, "messages": []})
            if kind == "executed" and isinstance(data.get("output"), dict):
                res["outputs"][str(data.get("node"))] = data["output"]
            elif kind in ("execution_success", "execution_error", "execution_interrupted"):
                res["messages"].append([kind, data])
                res["status_str"] = "success" if kind == "execution_success" else "error"
            st = self.state.setdefault(pid, {})
            if kind == "executing" and data.get("node") is not None:
                st.update(node=str(data["node"]), value=None, max=None)
                self.last_activity = time.monotonic()
            elif kind == "progress":
                st.update(node=str(data.get("node") or st.get("node")),
                          value=data.get("value"), max=data.get("max"))
                self.last_activity = time.monotonic()

    def result(self, pid: str) -> dict | None:
        """The job's outcome as /history would show it, if the websocket saw it end."""
        with self.lock:
            res = self.results.get(pid)
            if not res or "status_str" not in res:
                return None
            return {"outputs": dict(res["outputs"]),
                    "status": {"status_str": res["status_str"], "completed": res["status_str"] == "success",
                               "messages": list(res["messages"])}}

    def describe(self, pid: str) -> tuple[str | None, str | None]:
        """(node_id, a one-line description) of what the job is doing right now."""
        with self.lock:
            st = dict(self.state.get(pid) or {})
        node = st.get("node")
        if not node:
            return None, None
        cls = self.class_types.get(pid, {}).get(node, "")
        text = f"node {node} {cls}".rstrip()
        value, total = st.get("value"), st.get("max")
        if value is not None and total:
            text += f" step {value}/{total} ({100 * value // total}%)"
        return node, text

    def close(self) -> None:
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass


# --- run ----------------------------------------------------------------------


def run(jobs: list[dict], timeout: float, verbose: bool) -> tuple[list[dict], bool]:
    """Submit every job, then wait until all of them finish or nothing has progressed
    for `timeout` seconds. Returns (results, timed_out)."""
    client_id = f"comfy-render-{uuid.uuid4().hex[:8]}"
    watcher = ProgressWatcher(client_id, {})
    if watcher.connect():
        watcher.start()
    results = []
    for i, wf in enumerate(jobs, 1):
        try:
            code, body = _request("POST", "/prompt", {"prompt": wf, "client_id": client_id})
        except (urllib.error.URLError, OSError) as e:
            raise UsageError(f"ComfyUI not reachable at {COMFY_URL}: {getattr(e, 'reason', e)}") from None
        if code == 200 and isinstance(body, dict) and body.get("prompt_id"):
            results.append({"job": i, "prompt_id": body["prompt_id"], "status": "queued"})
            watcher.class_types[body["prompt_id"]] = {
                nid: node.get("class_type", "") for nid, node in wf.items()
            }
        else:
            results.append({"job": i, "status": "rejected", "errors": _validation_errors(body)})
    queued = sum(r["status"] == "queued" for r in results)
    print(f"queued {queued}/{len(jobs)} job(s)", flush=True)
    try:
        return _wait(results, queued, len(jobs), watcher, timeout, verbose)
    finally:
        watcher.close()


def _outcome(entry: dict, status: dict, verbose: bool) -> dict:
    """What a job that reached /history ended as."""
    files = _files(entry.get("outputs"))
    if status.get("status_str") == "error":
        node = _interrupted_at(status)
        if node:
            return {"status": "cancelled", "errors": [f"{CANCELLED_BY} while running {node}"],
                    "files": files}
        return {"status": "failed", "errors": [_runtime_error(status, verbose)]}
    if not files:
        return {"status": "failed", "errors": ["finished but saved no files (no Save* output node?)"]}
    return {"status": "done", "files": files}


def _wait(results, queued, total, watcher, timeout, verbose) -> tuple[list[dict], bool]:
    pending = {r["prompt_id"]: r for r in results if r["status"] == "queued"}
    # Progress is a job finishing, a websocket event for one of ours, or ComfyUI's queue
    # changing (our jobs may be waiting behind someone else's, which send us no events).
    last_progress = time.monotonic()
    last_queue: set[str] | None = None
    last_note = time.monotonic()  # "queued N job(s)" was just printed
    shown: dict[str, tuple[str | None, str | None, float]] = {}  # pid -> (node, text, when)
    while pending:
        if time.monotonic() - max(last_progress, watcher.last_activity) > timeout:
            for r in pending.values():
                r.update(status="timeout", errors=[
                    f"no progress for {timeout:g}s; still queued or running in ComfyUI"])
            return results, True
        # A job leaves the queue and enters /history in one step, so reading
        # /queue before /history means a job in neither was deleted while queued.
        in_queue = _queued_ids()
        if in_queue is not None and in_queue != last_queue:
            last_queue = in_queue
            last_progress = time.monotonic()
        for pid, r in list(pending.items()):
            try:
                _, hist = _request("GET", f"/history/{pid}")
            except (urllib.error.URLError, OSError):
                continue  # transient; try again next round
            entry = hist.get(pid) if isinstance(hist, dict) else None
            if not entry:
                if in_queue is None or pid in in_queue:
                    continue
                # Gone from both: ComfyUI was restarted after it finished (a restart
                # wipes /history), or someone deleted it while it was queued.
                entry = watcher.result(pid)
            if not entry:
                r.update(status="cancelled", errors=[f"{CANCELLED_BY} before it started"])
            else:
                status = entry.get("status") or {}
                if not status.get("completed") and status.get("status_str") != "error":
                    continue
                r.update(**_outcome(entry, status, verbose))
            del pending[pid]
            last_progress = time.monotonic()
            finished = queued - len(pending)
            line = f"job {r['job']}/{total} {r['status']}"
            if r["status"] == "cancelled":
                line += f": {r['errors'][0]}"
            print(f"{line} ({finished} of {queued} queued finished)", flush=True)

        now = time.monotonic()
        for pid, r in pending.items():
            node, text = watcher.describe(pid)
            if not text:
                # No node has started. Either jobs ahead of it are running, or it's
                # ComfyUI's turn but the guard is still taking the GPU from another
                # workload (~1 s) and the model is loading (tens of seconds): say so once.
                if watcher.connected.is_set() and pid not in shown:
                    print(f"job {r['job']}/{total} waiting to start (earlier jobs, or the GPU "
                          "handover and model load)", flush=True)
                    shown[pid] = (None, None, now)
                    last_note = now
                continue
            last_node, last_text, when = shown.get(pid, (None, None, 0.0))
            if text != last_text and (node != last_node or now - when >= PROGRESS_EVERY_S):
                print(f"job {r['job']}/{total} running: {text}", flush=True)
                shown[pid] = (node, text, now)
                last_note = now
        if pending and now - last_note > 60:
            # Keep the caller's idle watchdog fed during long renders.
            print(f"waiting on {len(pending)} job(s)…", flush=True)
            last_note = now
        if pending:
            time.sleep(POLL_S)
    return results, False


def summarize(results: list[dict]) -> str:
    lines = []
    n = len(results)
    for r in results:
        head = f"job {r['job']}/{n}"
        if r["status"] == "done":
            lines.append(f"{head} ok: " + ", ".join(r["files"]))
        else:
            for err in r.get("errors") or [r["status"]]:
                lines.append(f"{head} {r['status']}: {err}")
            if r.get("files"):  # a job cancelled partway may have saved some already
                lines.append(f"{head} saved before it was cancelled: " + ", ".join(r["files"]))
    ok = sum(r["status"] == "done" for r in results)
    files = sum(len(r.get("files", [])) for r in results)
    lines.append(f"{ok}/{n} job(s) succeeded, {files} file(s)")
    cancelled = sum(r["status"] == "cancelled" for r in results)
    if cancelled:
        lines.append(f"{cancelled} job(s) cancelled by the user: ask them why before re-running")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="comfy-render", description=__doc__.split("\n\n")[0])
    p.add_argument("jobs", help="JSON file: a workflow, a list of them, or {base, jobs}")
    p.add_argument("--url", help="ComfyUI's address (default: $COMFY_URL, else http://127.0.0.1:8188)")
    p.add_argument("--comfy-dir", type=Path, metavar="DIR",
                   help="ComfyUI's folder, for absolute output paths (default: $COMFY_DIR, else asked of ComfyUI)")
    p.add_argument("--timeout", type=float, default=STALL_TIMEOUT_S, metavar="SECONDS",
                   help=f"give up after this long with no progress (default {STALL_TIMEOUT_S}); "
                        "a batch that keeps progressing may take any time")
    p.add_argument("--json", action="store_true", help="print the results as JSON")
    p.add_argument("--verbose", action="store_true", help="include traceback tails for runtime errors")
    p.add_argument("--hold", nargs="?", const="comfy", metavar="NAME",
                   help="run the batch under `vhotseat hold NAME` (default comfy): keep the GPU until it's done")
    p.add_argument("--hold-wait", type=float, default=600, metavar="SECONDS",
                   help="with --hold: how long to wait for the GPU's current work to finish (default 600)")
    args = p.parse_args(argv)
    reader = stdout_reader()
    if reader in BUFFERING_READERS:
        print(f"comfy-render: don't pipe its output (to {reader}): its progress lines are how the "
              "user follows a long render live. Run it as `comfy-render JOBS.json`, with no pipe.",
              file=sys.stderr)
        return EXIT_USAGE
    if args.hold and os.environ.get(HOLD_ENV) != args.hold:
        return rerun_under_hold(args.hold, args.hold_wait, sys.argv[1:] if argv is None else argv)
    global COMFY_URL, COMFY_DIR
    if args.url:
        COMFY_URL = args.url.rstrip("/")
    if args.comfy_dir:
        COMFY_DIR = args.comfy_dir.expanduser()

    try:
        jobs = load_jobs(args.jobs)
        comfy_dir()
        results, timed_out = run(jobs, args.timeout, args.verbose)
    except UsageError as e:
        print(f"comfy-render: {e}", file=sys.stderr)
        return EXIT_USAGE

    print(json.dumps(results, indent=1) if args.json else summarize(results))
    if any(r["status"] == "cancelled" for r in results):
        return EXIT_CANCELLED
    if timed_out:
        return EXIT_TIMEOUT
    return EXIT_OK if all(r["status"] == "done" for r in results) else EXIT_FAILED


def rerun_under_hold(name: str, wait: float, argv: list[str]) -> int:
    """Run this same command again as `vhotseat hold NAME -- comfy-render ARGV`. The
    copy inside sees VHOTSEAT_HOLD=NAME and just runs the batch; the hold keeps
    every other workload's gate refusing until it exits, and passes signals on."""
    vhotseat = os.environ.get("VHOTSEAT_BIN") or shutil.which("vhotseat")
    if not vhotseat:
        print("comfy-render: --hold needs the vhotseat command (not on PATH; or set $VHOTSEAT_BIN)",
              file=sys.stderr)
        return EXIT_USAGE
    me = [sys.executable, "-m", "vhotseat.kit.comfy_render"]
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(
        filter(None, [str(Path(__file__).resolve().parents[2]), os.environ.get("PYTHONPATH")]))}
    cmd = [sys.executable, vhotseat] if vhotseat.endswith(".py") else [vhotseat]
    return subprocess.call([*cmd, "hold", name, "--wait", str(wait), "--", *me, *argv], env=env)


if __name__ == "__main__":
    sys.exit(main())
