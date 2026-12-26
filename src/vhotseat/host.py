"""Service backends: start, check and restart the process behind a workload,
and read its memory. Plus the machine's RAM."""

import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

from . import win32

from .errors import SwitchError

NO_MEMORY = {"ram_mib": None, "swap_mib": None, "file_mib": None}


class Systemd:
    """A systemd unit (`systemctl --user` when user=True). Its memory comes from
    the unit's cgroup."""

    def __init__(self, unit: str, user: bool = True):
        self.name = unit.removesuffix(".service")
        self.unit = f"{self.name}.service"
        self._ctl = ["systemctl", "--user"] if user else ["systemctl"]

    def is_active(self) -> bool:
        return subprocess.run([*self._ctl, "is-active", "--quiet", self.name]).returncode == 0

    def _run(self, verb: str) -> None:
        r = subprocess.run([*self._ctl, verb, self.name], capture_output=True, text=True)
        if r.returncode != 0:
            raise SwitchError(f"{' '.join(self._ctl)} {verb} {self.name} failed: {r.stderr.strip()}")

    def start(self) -> None:
        self._run("start")

    def restart(self) -> None:
        self._run("restart")

    def memory(self) -> dict:
        """The unit's anonymous memory and swap (MiB), from its cgroup. Page cache is left
        out of ram_mib: the kernel drops it under pressure. file_mib (page cache charged
        to the unit) is reported on its own, to see whether that assumption holds."""
        out = dict(NO_MEMORY)
        r = subprocess.run([*self._ctl, "show", self.name, "-p", "ControlGroup", "--value"],
                           capture_output=True, text=True)
        cgroup = r.stdout.strip()
        if not cgroup:
            return out
        base = Path("/sys/fs/cgroup") / cgroup.lstrip("/")
        try:
            for line in (base / "memory.stat").read_text(encoding="utf-8").splitlines():
                key, value = line.split()
                if key in ("anon", "file"):
                    out["ram_mib" if key == "anon" else "file_mib"] = int(value) // 2**20
            out["swap_mib"] = int((base / "memory.swap.current").read_text(encoding="utf-8")) // 2**20
        except (OSError, ValueError):
            pass
        return out


class NoService:
    """A workload vhotseat doesn't start or restart (it runs some other way)."""

    name = None
    unit = None

    def is_active(self) -> bool:
        return True

    def start(self) -> None:
        pass

    def restart(self) -> None:
        raise SwitchError("it has no service configured, so vhotseat can't restart it")

    def memory(self) -> dict:
        return dict(NO_MEMORY)


class Command:
    """A workload started from a configured command line — the Windows service
    backend (also usable on Linux). Config:

        service:
          command: ["C:\\ComfyUI\\python_embeded\\python.exe", "main.py"]  # or one string
          cwd: C:\\ComfyUI          # optional working directory
          process: main.py           # optional: substring identifying its processes
                                     # (defaults to the vram: {process:} selector)

    vhotseat remembers the pid it started in <state>/<name>.pid. is_active,
    memory and restart work off the process list: the remembered pid if it's
    alive, else any process whose command line contains `process` (so a
    workload started by hand is still found and can be restarted). Restart
    terminates the whole process tree, then starts the command again."""

    def __init__(self, spec: dict, *, name: str = "workload", process: str | None = None,
                 state_dir: Path | None = None):
        command = spec["command"]
        self.command = shlex.split(command, posix=(sys.platform != "win32")) if isinstance(command, str) else list(command)
        self.cwd = str(Path(spec["cwd"]).expanduser()) if spec.get("cwd") else None
        self.process = spec.get("process") or process
        self.name = name
        self.unit = f"{name} (command)"  # shown where a systemd unit would be
        self._pidfile = (state_dir / f"{name}.pid") if state_dir else None

    def _remembered_pid(self) -> int | None:
        try:
            pid = int(self._pidfile.read_text(encoding="utf-8")) if self._pidfile else None
        except (OSError, ValueError):
            return None
        alive = win32.pid_alive(pid) if sys.platform == "win32" else _posix_alive(pid)
        if alive and sys.platform == "win32":
            cmd = win32.command_line(pid)
            # A recycled PID must never be treated as our workload.
            wrapper = self.command[-1] if self.command and str(self.command[-1]).lower().endswith((".cmd", ".bat")) else None
            if not cmd or not ((self.process and self.process in cmd) or (wrapper and wrapper in cmd)):
                return None
        return pid if alive else None

    def pids(self, *, include_ancestors: bool = False) -> list[int]:
        """Find workload processes. Ancestors are excluded from termination targets."""
        if pid := self._remembered_pid():
            return [pid]
        if not self.process:
            return []
        if sys.platform == "win32":
            processes = list(win32.processes())
            parents = {pid: ppid for pid, ppid, _exe in processes}
            excluded = set()
            current = os.getpid()
            while current and current not in excluded:
                excluded.add(current)
                current = parents.get(current, 0) if not include_ancestors else 0
            return [pid for pid, _ppid, exe in processes if pid not in excluded
                    and (self.process in exe or self.process in win32.command_line(pid))]
        return [pid for pid in _posix_pids() if self.process in _posix_cmdline(pid)]

    def is_active(self) -> bool:
        # A guard launched by the workload is its descendant. It must see
        # its parent when checking activity, while stop/restart exclude it.
        return bool(self.pids(include_ancestors=True))

    def start(self) -> None:
        kwargs = {"cwd": self.cwd, "stdin": subprocess.DEVNULL,
                  "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
        if sys.platform == "win32":
            kwargs["creationflags"] = win32.creation_flags()
        else:
            kwargs["start_new_session"] = True
        try:
            proc = subprocess.Popen(self.command, **kwargs)
        except OSError as e:
            raise SwitchError(f"could not start {self.command[0]}: {e}") from e
        if self._pidfile:
            self._pidfile.parent.mkdir(parents=True, exist_ok=True)
            self._pidfile.write_text(str(proc.pid), encoding="utf-8")

    def stop(self) -> None:
        """Stop the managed command and its descendants after workloads have drained."""
        pids = self.pids()
        if sys.platform == "win32":
            children = {child for pid in pids for child in win32.descendants(pid)}
            for pid in pids:
                if pid not in children:
                    win32.terminate_tree(pid)
        else:
            for pid in pids:
                _posix_terminate_tree(pid)
        deadline = time.monotonic() + 30
        while self.pids() and time.monotonic() < deadline:
            time.sleep(0.2)
        if self.pids():
            raise SwitchError(f"{self.name} processes did not stop")
        if self._pidfile:
            self._pidfile.unlink(missing_ok=True)

    def restart(self) -> None:
        for pid in self.pids():
            if sys.platform == "win32":
                win32.terminate_tree(pid)
            else:
                _posix_terminate_tree(pid)
        deadline = time.monotonic() + 30
        while self.pids() and time.monotonic() < deadline:
            time.sleep(0.2)
        if self._pidfile:
            self._pidfile.unlink(missing_ok=True)
        self.start()

    def memory(self) -> dict:
        out = dict(NO_MEMORY)
        pids = self.pids()
        if not pids:
            return out
        tree = [pid for root in pids for pid in [root, *(
            win32.descendants(root) if sys.platform == "win32" else _posix_descendants(root))]]
        total = 0
        for pid in tree:
            mib = win32.process_memory_mib(pid) if sys.platform == "win32" else _posix_memory_mib(pid)
            if mib is not None:
                total += mib
        out["ram_mib"] = total
        return out


def _posix_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    try:  # a zombie child of this process still answers kill(pid, 0)
        return Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").rsplit(")", 1)[1].split()[0] != "Z"
    except (OSError, IndexError):
        return True


def _posix_pids() -> list[int]:
    return [int(n) for n in os.listdir("/proc") if n.isdigit()] if os.path.isdir("/proc") else []


def _posix_cmdline(pid: int) -> str:
    try:
        return Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
    except OSError:
        return ""


def _posix_descendants(pid: int) -> list[int]:
    children: dict[int, list[int]] = {}
    for child in _posix_pids():
        try:
            stat = Path(f"/proc/{child}/stat").read_text(encoding="utf-8")
            children.setdefault(int(stat.rsplit(")", 1)[1].split()[1]), []).append(child)
        except (OSError, ValueError, IndexError):
            pass
    out, stack = [], [pid]
    while stack:
        for child in children.get(stack.pop(), []):
            out.append(child)
            stack.append(child)
    return out[::-1]


def _posix_terminate_tree(pid: int) -> None:
    import signal
    for target in [*_posix_descendants(pid), pid]:
        try:
            os.kill(target, signal.SIGTERM)
        except OSError:
            pass


def _posix_memory_mib(pid: int) -> int | None:
    try:
        for line in Path(f"/proc/{pid}/status").read_text(encoding="utf-8").splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def service(kind: str | None, unit=None, *, name: str = "workload",
            process: str | None = None, state_dir: Path | None = None):
    if kind == "systemd-user":
        return Systemd(unit, user=True)
    if kind == "systemd":
        return Systemd(unit, user=False)
    if kind == "command":
        return Command(unit, name=name, process=process, state_dir=state_dir)
    return NoService()


def machine_ram() -> dict:
    """Machine RAM and swap (MiB) from /proc/meminfo. `available_mib` counts page
    cache the kernel can drop, so it's what a new process can actually get."""
    if sys.platform == "win32":
        return win32.machine_ram()
    out = {"total_mib": None, "available_mib": None, "swap_total_mib": None, "swap_used_mib": None}
    try:
        info = {k: int(v.split()[0]) // 1024 for k, v in
                (line.split(":", 1) for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines())}
        out.update(total_mib=info["MemTotal"], available_mib=info["MemAvailable"],
                   swap_total_mib=info["SwapTotal"], swap_used_mib=info["SwapTotal"] - info["SwapFree"])
    except (OSError, KeyError, ValueError) as e:
        out["error"] = f"/proc/meminfo: {e}"
    return out
