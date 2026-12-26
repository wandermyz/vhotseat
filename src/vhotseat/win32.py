"""Windows equivalents of the /proc and cgroup reads the Linux code uses.

Everything here is ctypes against documented Win32 APIs, no extra dependency:
Toolhelp32 for the process list, NtQueryInformationProcess for a command line,
GetProcessMemoryInfo for a process's memory, GlobalMemoryStatusEx for the
machine's RAM, and PDH (\\GPU Process Memory(*)\\Dedicated Usage) for
per-process VRAM, which NVML/nvidia-smi cannot report under WDDM.

Every function degrades to empty/None on failure (a process that exited, a
counter that doesn't exist): callers treat "can't tell" as they do on Linux.
Nothing here is imported on Linux except IS_WINDOWS.
"""

import ctypes
import os
import re
import sys

IS_WINDOWS = sys.platform == "win32"


def _dll(name):
    return ctypes.WinDLL(name, use_last_error=True)


# --- machine RAM ---------------------------------------------------------------

class _MemoryStatusEx(ctypes.Structure):
    _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]


def machine_ram() -> dict:
    """Machine RAM and page file (MiB). `available_mib` is ullAvailPhys: what a
    new process can get without paging, the MemAvailable analogue."""
    out = {"total_mib": None, "available_mib": None, "swap_total_mib": None, "swap_used_mib": None}
    try:
        st = _MemoryStatusEx()
        st.dwLength = ctypes.sizeof(st)
        if not _dll("kernel32").GlobalMemoryStatusEx(ctypes.byref(st)):
            raise OSError(f"GlobalMemoryStatusEx failed ({ctypes.get_last_error()})")
        mib = 2**20
        # Page file figures include physical RAM in ullTotalPageFile; report the
        # page-file-only part as "swap" so the numbers mean what they do on Linux.
        swap_total = max(0, st.ullTotalPageFile - st.ullTotalPhys)
        swap_avail = max(0, st.ullAvailPageFile - st.ullAvailPhys)
        out.update(total_mib=st.ullTotalPhys // mib, available_mib=st.ullAvailPhys // mib,
                   swap_total_mib=swap_total // mib, swap_used_mib=(swap_total - swap_avail) // mib)
    except Exception as e:  # noqa: BLE001 - reported, never decided on blindly
        out["error"] = f"GlobalMemoryStatusEx: {e}"
    return out


# --- processes -----------------------------------------------------------------

_TH32CS_SNAPPROCESS = 0x00000002
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_PROCESS_VM_READ = 0x0010
_PROCESS_TERMINATE = 0x0001
_INVALID_HANDLE = ctypes.c_void_p(-1).value


class _ProcessEntry32W(ctypes.Structure):
    _fields_ = [("dwSize", ctypes.c_ulong), ("cntUsage", ctypes.c_ulong),
                ("th32ProcessID", ctypes.c_ulong), ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
                ("th32ModuleID", ctypes.c_ulong), ("cntThreads", ctypes.c_ulong),
                ("th32ParentProcessID", ctypes.c_ulong), ("pcPriClassBase", ctypes.c_long),
                ("dwFlags", ctypes.c_ulong), ("szExeFile", ctypes.c_wchar * 260)]


def processes() -> list[tuple[int, int, str]]:
    """(pid, parent pid, exe name) for every process, [] if the snapshot fails."""
    try:
        k32 = _dll("kernel32")
        snap = k32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
        if snap == _INVALID_HANDLE:
            return []
        try:
            entry = _ProcessEntry32W()
            entry.dwSize = ctypes.sizeof(entry)
            out = []
            ok = k32.Process32FirstW(snap, ctypes.byref(entry))
            while ok:
                out.append((entry.th32ProcessID, entry.th32ParentProcessID, entry.szExeFile))
                ok = k32.Process32NextW(snap, ctypes.byref(entry))
            return out
        finally:
            k32.CloseHandle(snap)
    except Exception:  # noqa: BLE001
        return []


def _open(pid: int, access: int):
    return _dll("kernel32").OpenProcess(access, False, pid)


def command_line(pid: int) -> str:
    """A process's command line via NtQueryInformationProcess(ProcessCommandLine,
    class 60, Windows 8.1+). "" if it can't be read (gone, protected, ...)."""
    try:
        k32 = _dll("kernel32")
        handle = _open(pid, _PROCESS_QUERY_LIMITED_INFORMATION | _PROCESS_VM_READ)
        if not handle:
            return ""
        try:
            ntdll = _dll("ntdll")
            size = ctypes.c_ulong(0)
            # First call sizes the buffer (STATUS_INFO_LENGTH_MISMATCH expected).
            ntdll.NtQueryInformationProcess(handle, 60, None, 0, ctypes.byref(size))
            if not size.value:
                return ""
            buf = ctypes.create_string_buffer(size.value)
            status = ntdll.NtQueryInformationProcess(handle, 60, buf, size.value, ctypes.byref(size))
            if status != 0:
                return ""
            # UNICODE_STRING { USHORT Length; USHORT MaximumLength; PWSTR Buffer; }
            length = ctypes.c_ushort.from_buffer(buf, 0).value
            ptr = ctypes.c_void_p.from_buffer(buf, 8).value
            if not ptr or not length:
                return ""
            # The string lives in the buffer we were handed, after the header;
            # ptr points into it. Read `length` bytes of UTF-16 from that offset.
            offset = ptr - ctypes.addressof(buf)
            if not 0 <= offset < size.value:
                return ""
            return buf.raw[offset:offset + length].decode("utf-16-le", errors="replace")
        finally:
            k32.CloseHandle(handle)
    except Exception:  # noqa: BLE001
        return ""


class _ProcessMemoryCountersEx(ctypes.Structure):
    _fields_ = [("cb", ctypes.c_ulong), ("PageFaultCount", ctypes.c_ulong),
                ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t),
                ("PrivateUsage", ctypes.c_size_t)]


def process_memory_mib(pid: int) -> int | None:
    """Private committed memory (MiB) — the closest analogue of cgroup anon."""
    try:
        k32 = _dll("kernel32")
        handle = _open(pid, _PROCESS_QUERY_LIMITED_INFORMATION | _PROCESS_VM_READ)
        if not handle:
            return None
        try:
            counters = _ProcessMemoryCountersEx()
            counters.cb = ctypes.sizeof(counters)
            if not _dll("psapi").GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
                return None
            return counters.PrivateUsage // 2**20
        finally:
            k32.CloseHandle(handle)
    except Exception:  # noqa: BLE001
        return None


def descendants(pid: int, procs: list[tuple[int, int, str]] | None = None) -> list[int]:
    """All descendant pids of `pid` (children first), from one snapshot."""
    children: dict[int, list[int]] = {}
    for child, parent, _exe in (procs if procs is not None else processes()):
        children.setdefault(parent, []).append(child)
    out, stack = [], [pid]
    while stack:
        for child in children.get(stack.pop(), []):
            out.append(child)
            stack.append(child)
    return out[::-1]  # deepest last-found first: leaves before their parents


def terminate_tree(pid: int) -> None:
    """Terminate a process and its descendants (children first). Best effort:
    already-exited processes are fine."""
    try:
        k32 = _dll("kernel32")
    except Exception:  # noqa: BLE001
        return
    for target in [*descendants(pid), pid]:
        handle = _open(target, _PROCESS_TERMINATE)
        if handle:
            try:
                k32.TerminateProcess(handle, 1)
            finally:
                k32.CloseHandle(handle)


def pid_alive(pid: int) -> bool:
    try:
        k32 = _dll("kernel32")
        handle = _open(pid, _PROCESS_QUERY_LIMITED_INFORMATION)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong(0)
            return bool(k32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259  # STILL_ACTIVE
        finally:
            k32.CloseHandle(handle)
    except Exception:  # noqa: BLE001
        return False


# --- per-process VRAM via PDH ----------------------------------------------------

class _PdhCounterValue(ctypes.Structure):
    _fields_ = [("CStatus", ctypes.c_ulong), ("largeValue", ctypes.c_longlong)]


class _PdhFmtCounterValueItemW(ctypes.Structure):
    _fields_ = [("szName", ctypes.c_wchar_p), ("FmtValue", _PdhCounterValue)]


_PID_IN_INSTANCE = re.compile(r"pid_(\d+)")


def parse_gpu_process_instances(items) -> dict[int, int]:
    """{pid: MiB} from PDH instance names like
    'pid_1234_luid_0x00000000_0x0000ABCD_phys_0' and byte values. A pid can
    appear once per adapter; sum them."""
    out: dict[int, int] = {}
    for name, nbytes in items:
        m = _PID_IN_INSTANCE.search(name or "")
        if m and nbytes:
            pid = int(m.group(1))
            out[pid] = out.get(pid, 0) + int(nbytes) // 2**20
    return out


def gpu_process_vram_mib() -> dict[int, int]:
    """{pid: dedicated VRAM MiB} from the GPU Process Memory performance
    counters — what Task Manager shows. {} if PDH or the counter set is
    unavailable. NVML reports usedGpuMemory as unavailable under WDDM, so
    this is the only per-process VRAM source on Windows."""
    try:
        pdh = _dll("pdh")
        query = ctypes.c_void_p()
        if pdh.PdhOpenQueryW(None, 0, ctypes.byref(query)) != 0:
            return {}
        try:
            counter = ctypes.c_void_p()
            path = r"\GPU Process Memory(*)\Dedicated Usage"
            # English counter names work on any UI language.
            if pdh.PdhAddEnglishCounterW(query, path, 0, ctypes.byref(counter)) != 0:
                return {}
            if pdh.PdhCollectQueryData(query) != 0:
                return {}
            size, count = ctypes.c_ulong(0), ctypes.c_ulong(0)
            # PDH_FMT_LARGE = 0x400; first call sizes the array.
            pdh.PdhGetFormattedCounterArrayW(counter, 0x400, ctypes.byref(size),
                                             ctypes.byref(count), None)
            if not size.value:
                return {}
            buf = ctypes.create_string_buffer(size.value)
            if pdh.PdhGetFormattedCounterArrayW(counter, 0x400, ctypes.byref(size),
                                                ctypes.byref(count), buf) != 0:
                return {}
            items = []
            for i in range(count.value):
                item = _PdhFmtCounterValueItemW.from_buffer(
                    buf, i * ctypes.sizeof(_PdhFmtCounterValueItemW))
                if item.FmtValue.CStatus <= 1:  # PDH_CSTATUS_VALID_DATA / NEW_DATA
                    items.append((item.szName, item.FmtValue.largeValue))
            return parse_gpu_process_instances(items)
        finally:
            pdh.PdhCloseQuery(query)
    except Exception:  # noqa: BLE001
        return {}


def creation_flags() -> int:
    """Flags for starting a workload detached in its own process group, so it
    can be signalled/terminated as a tree and outlives the vhotseat command
    that started it."""
    import subprocess
    return subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS


def default_config_path(env) -> "os.PathLike":
    from pathlib import Path
    base = env.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    return Path(base) / "vhotseat" / "config.yaml"


def default_state_dir(env) -> "os.PathLike":
    from pathlib import Path
    base = env.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / "vhotseat"
