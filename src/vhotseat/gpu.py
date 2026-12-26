"""GPU backends: what the card has free, and how much VRAM each workload holds.

A backend reads the card's totals and its compute processes (pid, MiB). Each
process is then attributed to a workload by its systemd unit (the cgroup it
runs in) or by a substring of its command line; the rest is "other".
"""

import ctypes
import subprocess
import sys
from pathlib import Path

from . import win32


class GpuError(Exception):
    pass


def read_proc(pid: int) -> tuple[str, str]:
    """(cgroup path, command line) of a process, empty strings if it's gone.
    On Windows there is no cgroup; the command line comes from the process
    itself, so workloads are matched by {process: SUBSTRING} there."""
    if sys.platform == "win32":
        return "", win32.command_line(pid)
    try:
        cgroup = Path(f"/proc/{pid}/cgroup").read_text(encoding="utf-8").split("::", 1)[-1].strip()
    except OSError:
        cgroup = ""
    try:
        cmd = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
    except OSError:
        cmd = ""
    return cgroup, cmd


def attribute(total: int, free: int, procs: list[tuple[int, int | None, str]],
              selectors: dict[str, tuple[str, str] | None], procinfo=read_proc,
              pdh: dict | None = None) -> dict:
    """Snapshot keyed "<workload>_mib", plus total_mib, free_mib, other_mib.

    selectors: workload -> ("unit", "comfyui.service") or ("process", "ComfyUI/main.py").
    procs: (pid, MiB or None if the driver can't say, name nvidia-smi reports)."""
    out = {"total_mib": total, "free_mib": free, **{f"{n}_mib": 0 for n in selectors}, "other_mib": 0}
    if sys.platform == "win32":
        # WDDM can omit processes entirely from NVML's compute list.
        # Include PDH-only processes matching a configured workload.
        if pdh is None:
            pdh = win32.gpu_process_vram_mib()
        procs = [(pid, pdh.get(pid) if mib is None else mib, name) for pid, mib, name in procs]
        seen = {pid for pid, _mib, _name in procs}
        process_selectors = [sel[1] for sel in selectors.values() if sel and sel[0] == "process"]
        for pid, mib in pdh.items():
            if pid not in seen and process_selectors:
                _cgroup, cmd = procinfo(pid)
                if any(selector in cmd for selector in process_selectors):
                    procs.append((pid, mib, ""))
    for pid, mib, name in procs:
        if mib is None:
            continue
        cgroup, cmd = procinfo(pid)
        units = cgroup.split("/")
        key = "other_mib"
        for n, sel in selectors.items():
            if sel and ((sel[0] == "unit" and sel[1] in units) or (sel[0] == "process" and sel[1] in (cmd or name))):
                key = f"{n}_mib"
                break
        out[key] += mib
    return out


class NvidiaSmi:
    name = "nvidia-smi"

    def __init__(self, index: int = 0):
        self.index = index

    def _query(self, what: str) -> str:
        return subprocess.run(
            ["nvidia-smi", "-i", str(self.index), f"--query-{what}", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=10, check=True,
        ).stdout

    def health(self) -> dict:
        try:
            line = self._query("gpu=name,utilization.gpu,temperature.gpu,power.draw,power.limit").splitlines()[0]
        except (OSError, subprocess.SubprocessError, IndexError) as e:
            return {"error": f"nvidia-smi failed: {e}"}
        name, *values = (x.strip() for x in line.split(","))

        def num(v):
            try:
                return round(float(v), 1)
            except ValueError:
                return None  # "[N/A]"
        return dict(zip(HEALTH_KEYS, [name, *map(num, values)], strict=False))

    def read(self) -> tuple[int, int, list]:
        try:
            total, free = (int(x) for x in self._query("gpu=memory.total,memory.free").splitlines()[0].split(","))
            apps = self._query("compute-apps=pid,process_name,used_memory")
        except (OSError, subprocess.SubprocessError, IndexError, ValueError) as e:
            raise GpuError(f"nvidia-smi failed: {e}") from None
        procs = []
        for line in apps.splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) == 3 and parts[0].isdigit():
                procs.append((int(parts[0]), int(parts[2]) if parts[2].isdigit() else None, parts[1]))
        return total, free, procs


# What health() reports, each None when the card can't say.
HEALTH_KEYS = ("name", "util_pct", "temp_c", "power_w", "power_limit_w")


class _Utilization(ctypes.Structure):
    _fields_ = [("gpu", ctypes.c_uint), ("memory", ctypes.c_uint)]


class _Memory(ctypes.Structure):
    _fields_ = [("total", ctypes.c_ulonglong), ("free", ctypes.c_ulonglong), ("used", ctypes.c_ulonglong)]


class _Process(ctypes.Structure):  # nvmlProcessInfo_t (v2/v3 layout)
    _fields_ = [("pid", ctypes.c_uint), ("used", ctypes.c_ulonglong),
                ("gpu_instance", ctypes.c_uint), ("compute_instance", ctypes.c_uint)]


class _ProcessV1(ctypes.Structure):
    _fields_ = [("pid", ctypes.c_uint), ("used", ctypes.c_ulonglong)]


NVML_ERROR_INSUFFICIENT_SIZE = 7
NOT_AVAILABLE = 2**64 - 1  # usedGpuMemory under WDDM


class Nvml:
    """NVIDIA's management library, called directly: no nvidia-smi process per read."""

    name = "nvml"

    def __init__(self, index: int = 0):
        names = ("nvml.dll", r"C:\Windows\System32\nvml.dll",
                 r"C:\Program Files\NVIDIA Corporation\NVSMI\nvml.dll") \
            if sys.platform == "win32" else ("libnvidia-ml.so.1",)
        self.lib = None
        for name in names:
            try:
                self.lib = ctypes.CDLL(name)
                break
            except OSError as e:
                last = e
        if self.lib is None:
            raise GpuError(f"NVML not available: {last}") from None
        self._check(self.lib.nvmlInit_v2(), "nvmlInit")
        self.handle = ctypes.c_void_p()
        self._check(self.lib.nvmlDeviceGetHandleByIndex_v2(index, ctypes.byref(self.handle)),
                    f"no GPU {index}")
        for fn, struct in (("nvmlDeviceGetComputeRunningProcesses_v3", _Process),
                           ("nvmlDeviceGetComputeRunningProcesses_v2", _Process),
                           ("nvmlDeviceGetComputeRunningProcesses", _ProcessV1)):
            if hasattr(self.lib, fn):
                self._procs, self._struct = getattr(self.lib, fn), struct
                break

    def _check(self, rc: int, what: str) -> None:
        if rc != 0:
            raise GpuError(f"NVML {what} failed (error {rc})")

    def driver_version(self) -> str:
        buf = ctypes.create_string_buffer(80)
        self.lib.nvmlSystemGetDriverVersion(buf, 80)
        return buf.value.decode()

    def health(self) -> dict:
        """The card's model, load (%), temperature (°C), power draw and limit (W)."""
        def call(fn, *args) -> bool:
            f = getattr(self.lib, fn, None)
            return f is not None and f(self.handle, *args) == 0

        out = dict.fromkeys(HEALTH_KEYS)
        buf = ctypes.create_string_buffer(96)
        if call("nvmlDeviceGetName", buf, 96):
            out["name"] = buf.value.decode(errors="replace")
        util = _Utilization()
        if call("nvmlDeviceGetUtilizationRates", ctypes.byref(util)):
            out["util_pct"] = util.gpu
        v = ctypes.c_uint()
        if call("nvmlDeviceGetTemperature", 0, ctypes.byref(v)):  # 0: the GPU die
            out["temp_c"] = v.value
        if call("nvmlDeviceGetPowerUsage", ctypes.byref(v)):     # mW
            out["power_w"] = round(v.value / 1000, 1)
        if call("nvmlDeviceGetEnforcedPowerLimit", ctypes.byref(v)):
            out["power_limit_w"] = round(v.value / 1000, 1)
        return out

    def read(self) -> tuple[int, int, list]:
        mem = _Memory()
        self._check(self.lib.nvmlDeviceGetMemoryInfo(self.handle, ctypes.byref(mem)), "memory info")
        size = 16
        while True:
            arr = (self._struct * size)()
            n = ctypes.c_uint(size)
            rc = self._procs(self.handle, ctypes.byref(n), arr)
            if rc != NVML_ERROR_INSUFFICIENT_SIZE:
                break
            size = n.value + 16
        self._check(rc, "process list")
        procs = [(p.pid, None if p.used == NOT_AVAILABLE else p.used // 2**20, "") for p in arr[:n.value]]
        return mem.total // 2**20, mem.free // 2**20, procs


class Backend:
    """A GPU backend plus attribution: what the arbiter calls."""

    def __init__(self, reader, procinfo=read_proc):
        self.reader = reader
        self.name = reader.name
        self.procinfo = procinfo

    def snapshot(self, selectors: dict) -> dict:
        try:
            total, free, procs = self.reader.read()
        except GpuError as e:
            return {"total_mib": None, "free_mib": None, **{f"{n}_mib": 0 for n in selectors},
                    "other_mib": 0, "error": str(e)}
        return attribute(total, free, procs, selectors, self.procinfo)

    def health(self) -> dict:
        """Model, load, temperature and power, for the dashboard; {} if the backend can't say."""
        try:
            return self.reader.health() if hasattr(self.reader, "health") else {}
        except Exception as e:  # noqa: BLE001 - only ever shown, never decided on
            return {"error": str(e)}


def open_backend(kind: str = "auto", index: int = 0) -> Backend:
    """nvml, nvidia-smi, or auto (NVML, falling back to nvidia-smi)."""
    if kind in ("auto", "nvml"):
        try:
            return Backend(Nvml(index))
        except GpuError:
            if kind == "nvml":
                raise
    return Backend(NvidiaSmi(index))
