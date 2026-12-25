"""config.yaml: which workloads share the GPU, and how to talk to each.

Resolution order: explicit overrides ($VHOTSEAT_CONFIG,
$XDG_CONFIG_HOME/$XDG_STATE_HOME) first; then portable mode — on Windows,
a config.yaml sitting next to the executable makes that folder the
portable home (config.yaml and state\\ side by side, no environment
variables needed), with $VHOTSEAT_HOME as a fallback; otherwise the
legacy locations ($XDG_CONFIG_HOME/vhotseat/config.yaml,
~/.config/vhotseat/config.yaml; on Windows
%APPDATA%\\vhotseat\\config.yaml and %LOCALAPPDATA%\\vhotseat). See
config.example.yaml for every key. Validated when loaded: a mistake is
reported with its key path, and nothing runs.
"""

import os
import shutil
import sys
from pathlib import Path

from .drivers.base import Context, Workload
from .drivers.comfyui import ComfyUI
from .drivers.http import HttpWorkload
from . import win32
from .host import service


class ConfigError(Exception):
    pass


def _exe_dir() -> Path | None:
    """Directory of the running executable, for portable detection.

    Windows only; Linux path resolution is unchanged. Frozen
    (PyInstaller-style) builds use sys.executable. Otherwise argv[0]:
    with a path it is used as-is, bare (`vhotseat` found via PATH) it is
    resolved through PATH as a fallback.
    """
    if sys.platform != "win32":
        return None
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    argv0 = sys.argv[0] if sys.argv else ""
    if not argv0:
        return None
    if "/" in argv0 or "\\" in argv0:
        return Path(argv0).resolve().parent
    if found := shutil.which(argv0):
        return Path(found).resolve().parent
    return None


def portable_home(env=os.environ, exe_dir: Path | None = None) -> Path | None:
    """Portable mode: config and state live in one folder, no env vars.

    Main form (Windows only): a config.yaml next to the executable makes
    the executable's own folder the portable home — config.yaml and
    state\\ sit directly in it, no marker file and no nested folder.
    The presence of that config.yaml is itself the opt-in.

    $VHOTSEAT_HOME remains as a fallback for setups that cannot put a
    config.yaml next to the executable. Returns None when not portable.
    """
    d = exe_dir if exe_dir is not None else _exe_dir()
    if d is not None and sys.platform == "win32" and (d / "config.yaml").is_file():
        return d
    if p := env.get("VHOTSEAT_HOME"):
        return Path(p).expanduser()
    return None


def default_path(env=os.environ, exe_dir: Path | None = None) -> Path:
    if p := env.get("VHOTSEAT_CONFIG"):
        return Path(p).expanduser()
    if env.get("XDG_CONFIG_HOME"):
        return Path(env["XDG_CONFIG_HOME"]) / "vhotseat" / "config.yaml"
    if home := portable_home(env, exe_dir):
        return home / "config.yaml"
    if sys.platform == "win32":
        return win32.default_config_path(env)  # %APPDATA%\vhotseat\config.yaml
    return Path.home() / ".config" / "vhotseat" / "config.yaml"


def state_dir(env=os.environ, exe_dir: Path | None = None) -> Path:
    # Lock, pid files, events.jsonl and telemetry.db all live here.
    if env.get("XDG_STATE_HOME"):
        return Path(env["XDG_STATE_HOME"]) / "vhotseat"
    if home := portable_home(env, exe_dir):
        return home / "state"
    if sys.platform == "win32":
        return win32.default_state_dir(env)  # %LOCALAPPDATA%\vhotseat
    return Path.home() / ".local/state" / "vhotseat"


# --- validation ----------------------------------------------------------------

GATE_KINDS = ("hook", "plugin", "proxy", "hold")
SERVICE_KINDS = ("systemd-user", "systemd", "command")
COMMON = {"driver", "label", "url", "service", "vram", "idle_vram_mib", "gate", "admission",
          "allow_restart", "restart_timeout_s"}
GATE_KEYS = {"kind", "timeout", "config", "custom_nodes", "status"}
DRIVER_KEYS = {
    "http": {"resident", "busy", "release", "confirm", "load", "model"},
    "comfyui": {"restart_above_ram_mib", "history_settle_s"},
}


def _check(cond, where: str, msg: str):
    if not cond:
        raise ConfigError(f"{where}: {msg}")


def _int(d: dict, key: str, where: str, minimum: int = 0):
    if key in d:
        _check(isinstance(d[key], int) and not isinstance(d[key], bool) and d[key] >= minimum,
               f"{where}.{key}", f"expected a whole number ≥ {minimum}, got {d[key]!r}")


def _request(d, where: str, needs_path=False):
    _check(isinstance(d, dict), where, "expected a mapping with `get:` or `post:`")
    _check(("get" in d) != ("post" in d), where, "needs exactly one of `get:` or `post:`")
    url = d.get("get") or d.get("post")
    _check(isinstance(url, str) and url.startswith(("/", "http://", "https://")), where,
           f"the path must start with / (or be a full http:// URL), got {url!r}")
    if needs_path:
        _check(isinstance(d.get("path"), str), where, "needs `path:`, the JSON field to read")


def _rules(rules, where: str):
    _check(isinstance(rules, list), where, "expected a list of rules like {status: 409} or {path: x, in: [...]}")
    for i, r in enumerate(rules):
        _check(isinstance(r, dict) and ({"status", "path"} & set(r)), f"{where}[{i}]",
               "a rule needs `status:` and/or `path:`")


def validate(raw) -> dict:
    _check(isinstance(raw, dict), "config", "expected a mapping at the top level")
    unknown = set(raw) - {"gpu", "workloads", "events", "telemetry", "patches"}
    _check(not unknown, "config", f"unknown key(s): {', '.join(sorted(unknown))}")
    gpu = raw.get("gpu") or {}
    _check(isinstance(gpu, dict), "gpu", "expected a mapping")
    _check(gpu.get("backend", "auto") in ("auto", "nvml", "nvidia-smi"), "gpu.backend",
           "expected auto, nvml or nvidia-smi")
    _int(gpu, "index", "gpu")
    events = raw.get("events") or {}
    _check(isinstance(events, dict), "events", "expected a mapping")
    _int(events, "keep", "events", 10)
    tel = raw.get("telemetry") or {}
    _check(isinstance(tel, dict), "telemetry", "expected a mapping")
    unknown = set(tel) - {"enabled", "retention_hours", "interval_s"}
    _check(not unknown, "telemetry", f"unknown key(s): {', '.join(sorted(unknown))}")
    _check(isinstance(tel.get("enabled", True), bool), "telemetry.enabled", "expected true or false")
    for k, minimum in (("retention_hours", 0.1), ("interval_s", 1)):
        if k in tel:
            v = tel[k]
            _check(isinstance(v, (int, float)) and not isinstance(v, bool) and v >= minimum,
                   f"telemetry.{k}", f"expected a number ≥ {minimum:g}, got {v!r}")

    patches = raw.get("patches") or []
    _check(isinstance(patches, list), "patches", "expected a list of {name, file, marker}")
    for i, p in enumerate(patches):
        where = f"patches[{i}]"
        _check(isinstance(p, dict), where, "expected a mapping")
        unknown = set(p) - {"name", "file", "marker", "doc", "fixed_upstream_in"}
        _check(not unknown, where, f"unknown key(s): {', '.join(sorted(unknown))}")
        for k in ("name", "file", "marker"):
            _check(isinstance(p.get(k), str) and p[k], f"{where}.{k}", "expected text")
        fixed = p.get("fixed_upstream_in")
        if fixed is not None:
            _check(isinstance(fixed, dict) and isinstance(fixed.get("version"), str)
                   and isinstance(fixed.get("version_file"), str), f"{where}.fixed_upstream_in",
                   "expected {version: X.Y.Z, version_file: PATH} (a file with `version = \"…\"`)")

    wls = raw.get("workloads")
    _check(isinstance(wls, dict) and wls, "workloads", "expected at least one workload")
    for name, w in wls.items():
        where = f"workloads.{name}"
        _check(isinstance(name, str) and name.replace("-", "").replace("_", "").isalnum() and name != "none",
               where, "a workload name must be letters, digits, - or _ (and not 'none')")
        _check(isinstance(w, dict), where, "expected a mapping")
        driver = w.get("driver")
        _check(driver in DRIVER_KEYS, f"{where}.driver", f"expected one of {', '.join(DRIVER_KEYS)}, got {driver!r}")
        unknown = set(w) - COMMON - DRIVER_KEYS[driver]
        _check(not unknown, where, f"unknown key(s) for driver {driver}: {', '.join(sorted(unknown))}")
        _check(isinstance(w.get("url"), str) and w["url"].startswith(("http://", "https://")),
               f"{where}.url", "expected an http:// URL")
        svc = w.get("service")
        if svc is not None:
            _check(isinstance(svc, dict) and svc, f"{where}.service",
                   "expected {systemd-user: UNIT}, {systemd: UNIT} or {command: [...]}")
            if "command" in svc:
                unknown = set(svc) - {"command", "cwd", "process"}
                _check(not unknown, f"{where}.service",
                       f"unknown key(s) for a command service: {', '.join(sorted(unknown))}")
                cmd = svc["command"]
                _check((isinstance(cmd, str) and cmd) or
                       (isinstance(cmd, list) and cmd and all(isinstance(x, str) and x for x in cmd)),
                       f"{where}.service.command", "expected a command string or a list of arguments")
                for k in ("cwd", "process"):
                    _check(k not in svc or isinstance(svc[k], str), f"{where}.service.{k}",
                           "expected text")
            else:
                _check(len(svc) == 1 and next(iter(svc)) in SERVICE_KINDS,
                       f"{where}.service", "expected {systemd-user: UNIT} or {systemd: UNIT}")
        vram = w.get("vram")
        if vram is not None:
            _check(isinstance(vram, dict) and len(vram) == 1 and next(iter(vram)) in ("unit", "process"),
                   f"{where}.vram", "expected {unit: NAME.service} or {process: SUBSTRING}")
        _check(vram is not None or (svc is not None and "command" not in svc), f"{where}.vram",
               "needed with no service or a command service: how to find its processes "
               "on the GPU, e.g. {process: main.py}")
        _int(w, "idle_vram_mib", where)
        _int(w, "restart_timeout_s", where, 1)
        _check(isinstance(w.get("allow_restart", False), bool), f"{where}.allow_restart", "expected true or false")
        _check(not w.get("allow_restart") or svc is not None, f"{where}.allow_restart",
               "needs a `service:` to restart")
        adm = w.get("admission") or {}
        _check(isinstance(adm, dict), f"{where}.admission", "expected a mapping")
        limits = {"min_available_ram_mib", "min_free_vram_mib"}
        unknown = set(adm) - limits - {"by_model"}
        _check(not unknown, f"{where}.admission", f"unknown key(s): {', '.join(sorted(unknown))}")
        for k in limits & set(adm):
            _int(adm, k, f"{where}.admission")
        per = adm.get("by_model")
        if per is not None:
            _check(isinstance(per, dict) and per, f"{where}.admission.by_model",
                   "expected a mapping of model name to {min_available_ram_mib, min_free_vram_mib}")
            _check(driver == "http" and "model" in w, f"{where}.admission.by_model",
                   "needs `model:`, the request that says which model it serves")
            for m, lim in per.items():
                _check(isinstance(lim, dict) and set(lim) <= limits and lim,
                       f"{where}.admission.by_model.{m}", f"expected some of {', '.join(sorted(limits))}")
                for k in lim:
                    _int(lim, k, f"{where}.admission.by_model.{m}")
        gate = w.get("gate")
        _check(isinstance(gate, dict) and gate.get("kind") in GATE_KINDS, f"{where}.gate",
               f"expected {{kind: {' | '.join(GATE_KINDS)}}}: how this workload asks for the GPU")
        _int(gate, "timeout", f"{where}.gate", 1)
        unknown = set(gate) - GATE_KEYS
        _check(not unknown, f"{where}.gate", f"unknown key(s): {', '.join(sorted(unknown))}")
        if "status" in gate:
            _check(isinstance(gate["status"], str) and gate["status"].startswith(("http://", "https://")),
                   f"{where}.gate.status", "expected the proxy's http://…/_vhotseat/status URL")
        if driver == "http":
            _request(w.get("resident"), f"{where}.resident", needs_path=True)
            if "busy" in w:
                _request(w["busy"], f"{where}.busy", needs_path=True)
            rel = w.get("release")
            _request(rel, f"{where}.release")
            if "pre" in rel:
                _request(rel["pre"], f"{where}.release.pre")
            for k in ("busy_when", "ok_when"):
                if k in rel:
                    _rules(rel[k], f"{where}.release.{k}")
            if "load" in w:
                _request(w["load"], f"{where}.load")
            if "model" in w:
                _request(w["model"], f"{where}.model", needs_path=True)
            conf = w.get("confirm") or {}
            _check(isinstance(conf, dict), f"{where}.confirm", "expected a mapping")
            _int(conf, "vram_at_most", f"{where}.confirm")
        if driver == "comfyui":
            _int(w, "restart_above_ram_mib", where)
    return raw


def parse(text: str) -> dict:
    import yaml
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise ConfigError(f"not valid YAML: {e}") from None
    return validate(raw)


def load(path: Path) -> dict:
    try:
        return parse(path.read_text(encoding="utf-8"))
    except OSError as e:
        raise ConfigError(f"{path}: {e.strerror}") from None
    except ConfigError as e:
        raise ConfigError(f"{path}: {e}") from None


# --- building -------------------------------------------------------------------


def workloads(cfg: dict, ctx: Context, state: Path | None = None) -> list[Workload]:
    out = []
    for name, w in cfg["workloads"].items():
        svc_spec = w.get("service") or {}
        if "command" in svc_spec:
            process = (w.get("vram") or {}).get("process")
            svc = service("command", svc_spec, name=name, process=process,
                          state_dir=state or state_dir())
        else:
            svc_kind, unit = next(iter(svc_spec.items())) if svc_spec else (None, None)
            svc = service(svc_kind, unit)
        if w.get("vram"):
            selector = next(iter(w["vram"].items()))
        else:
            selector = ("unit", svc.unit)
        common = dict(
            name=name, label=w.get("label") or name, url=w["url"].rstrip("/"), service=svc, ctx=ctx,
            vram_selector=selector, gate=w["gate"], admission=w.get("admission") or {},
            allow_restart=w.get("allow_restart", False),
        )
        for k in ("idle_vram_mib", "restart_timeout_s"):
            if k in w:
                common[k] = w[k]
        if w["driver"] == "comfyui":
            extra = {k: w[k] for k in ("restart_above_ram_mib", "history_settle_s") if k in w}
            out.append(ComfyUI(**common, **extra))
        else:
            out.append(HttpWorkload(**common, spec={k: w[k] for k in DRIVER_KEYS["http"] if k in w}))
    return out
