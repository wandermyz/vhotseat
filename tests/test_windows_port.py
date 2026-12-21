"""Windows-port branches, exercised on Linux with fakes where the real Win32
APIs can't run. The command service and config validation run for real."""

import sys
import types

import pytest

from vhotseat import config as cfgmod
from vhotseat import gpu, host, lock, win32


def test_windows_paths(monkeypatch):
    monkeypatch.setattr(cfgmod.sys, "platform", "win32")
    env = {"APPDATA": r"C:\Users\t\AppData\Roaming", "LOCALAPPDATA": r"C:\Users\t\AppData\Local"}
    assert str(cfgmod.default_path(env)).endswith(r"vhotseat\config.yaml") or \
        "vhotseat" in str(cfgmod.default_path(env))
    assert "vhotseat" in str(cfgmod.state_dir(env))
    # Overrides still win.
    assert str(cfgmod.default_path({**env, "VHOTSEAT_CONFIG": "/tmp/x.yaml"})) == "/tmp/x.yaml"
    assert str(cfgmod.state_dir({**env, "XDG_STATE_HOME": "/tmp/state"})).endswith("vhotseat")


WINDOWS_CFG = """
workloads:
  comfy:
    driver: comfyui
    url: http://127.0.0.1:8188
    service: {command: ["python.exe", "main.py"], cwd: "C:\\\\ComfyUI"}
    vram: {process: main.py}
    gate: {kind: plugin, custom_nodes: "C:\\\\ComfyUI\\\\custom_nodes"}
    allow_restart: true
"""


def test_command_service_config_validates():
    cfg = cfgmod.parse(WINDOWS_CFG)
    assert cfg["workloads"]["comfy"]["service"]["command"] == ["python.exe", "main.py"]


def test_command_service_needs_vram_selector():
    bad = WINDOWS_CFG.replace("    vram: {process: main.py}\n", "")
    with pytest.raises(cfgmod.ConfigError, match="vram"):
        cfgmod.parse(bad)


def test_command_service_rejects_unknown_keys():
    bad = WINDOWS_CFG.replace('cwd: "C:\\\\ComfyUI"', 'bogus: 1')
    with pytest.raises(cfgmod.ConfigError, match="unknown"):
        cfgmod.parse(bad)


def test_lock_windows_branch(tmp_path, monkeypatch):
    """msvcrt locking + sidecar note: second taker sees the holder's note."""
    locked = set()

    def fake_locking(fd, mode, nbytes):
        if fd in locked:
            raise OSError("locked")
        locked.add(fd)

    fake = types.SimpleNamespace(lock=fake_locking, LK_NBLCK=2)
    fake.locking = fake_locking
    monkeypatch.setattr(lock.sys, "platform", "win32")
    monkeypatch.setattr(lock, "msvcrt", fake, raising=False)
    gl = lock.GpuLock(tmp_path / "switch.lock")
    held = gl.try_take("switch comfy")
    assert isinstance(held, lock.Held)
    assert gl.holder() == "switch comfy"  # read from the sidecar, not the lock file
    # A second open in the same process conflicts on Windows too; simulate by
    # making every further locking call fail while held.
    fake.locking = lambda fd, mode, n: (_ for _ in ()).throw(OSError("locked"))
    assert gl.try_take("switch strata") == "switch comfy"
    held.__exit__()
    assert gl.holder() == ""


def test_parse_gpu_process_instances():
    items = [("pid_1234_luid_0x00000000_0x0000ABCD_phys_0", 12 * 2**30),
             ("pid_1234_luid_0x00000000_0x0000EF01_phys_0", 1 * 2**30),
             ("pid_99_luid_0x0_phys_0", 512 * 2**20),
             ("not-a-pid", 5 * 2**30)]
    assert win32.parse_gpu_process_instances(items) == {1234: 13 * 1024, 99: 512}


def test_descendants_children_first():
    procs = [(1, 0, "a"), (2, 1, "b"), (3, 2, "c"), (4, 1, "d"), (5, 0, "e")]
    got = win32.descendants(1, procs)
    assert set(got) == {2, 3, 4}
    assert got.index(3) < got.index(2)  # leaf before its parent


def test_attribute_fills_vram_from_pdh_on_windows(monkeypatch):
    monkeypatch.setattr(gpu.sys, "platform", "win32")
    monkeypatch.setattr(win32, "gpu_process_vram_mib", lambda: {10: 12000, 11: 500})
    snap = gpu.attribute(16384, 3000, [(10, None, "python.exe"), (11, None, "strata.exe")],
                         {"comfy": ("process", "main.py"), "strata": ("process", "strata.exe")},
                         procinfo=lambda pid: ("", "python main.py" if pid == 10 else "strata.exe serve"))
    assert snap["comfy_mib"] == 12000
    assert snap["strata_mib"] == 500
    assert snap["other_mib"] == 0


def test_machine_ram_shape():
    ram = host.machine_ram()
    assert {"total_mib", "available_mib", "swap_total_mib", "swap_used_mib"} <= set(ram)


@pytest.mark.skipif(sys.platform == "win32", reason="uses a POSIX sleep command")
def test_command_service_lifecycle(tmp_path):
    svc = host.Command({"command": [sys.executable, "-c", "import time; time.sleep(60)"]},
                       name="sleeper", process="vhotseat-test-sleeper-marker", state_dir=tmp_path)
    assert not svc.is_active()
    svc.start()
    try:
        assert svc.is_active()
        assert svc.memory()["ram_mib"] is not None
        first = svc.pids()
        svc.restart()
        assert svc.is_active()
        assert svc.pids() != first
    finally:
        for pid in svc.pids():
            host._posix_terminate_tree(pid)
