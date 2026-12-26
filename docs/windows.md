# vhotseat on Windows

English | [日本語](windows.ja.md)

Windows support is **experimental**. It does the same job as on Linux: a local
LLM (Strata, say) and ComfyUI take turns on one GPU's VRAM and RAM. Queueing a
render unloads the LLM, and asking the LLM something frees ComfyUI. Work that's
already running (an answer being generated, a render) is never interrupted.

Tested on: Windows 10/11, one RTX 4060 Ti 16 GB, 32 GB RAM, Strata (Qwen4) +
ComfyUI portable.

## Prerequisites

- Python 3.10 or later. With the [python.org](https://www.python.org/downloads/windows/)
  installer, tick "Add python.exe to PATH".
- An NVIDIA driver, with `nvidia-smi` working in a command prompt.
- Strata and ComfyUI each starting fine on their own.

## Install

From the root of a checkout:

```powershell
py -m pip install .
vhotseat --help
```

If `vhotseat` isn't found, Python's `Scripts` folder isn't on PATH. Check where
`py -m pip install --user .` put it, or run it by its full path. The ComfyUI
guard node looks for `vhotseat` on PATH. If it can't find it there, set
`VHOTSEAT_BIN` to the full path of `vhotseat.exe`.

## Configure

1. Copy [`config.example.windows.yaml`](../config.example.windows.yaml) to
   `%APPDATA%\vhotseat\config.yaml`. To create the folder, type
   `%APPDATA%\vhotseat` into Explorer's address bar.
2. Change the start command for Strata and ComfyUI (`service.command`), their
   working folders (`cwd`) and the strings that identify their processes
   (`vram.process`) to match your machine. The safest choice is the command
   you already use to start each one by hand.
3. Add the gate hook to Strata's `strata.json`:

   ```json
   "lazy_load": true,
   "before_load": ["vhotseat", "gate", "strata"],
   "before_load_strict": true,
   "before_load_timeout_s": 90
   ```

4. Install the ComfyUI guard node: in ComfyUI-Manager, install
   "vhotseat guard" from the Registry. Or copy the
   `integrations\comfyui\vhotseat_guard` folder into ComfyUI's `custom_nodes`
   folder. Then restart ComfyUI. If ComfyUI's startup log shows
   `vhotseat_guard: on`, the guard is active.
5. Check that it works:

   ```powershell
   vhotseat doctor
   vhotseat switch strata   # load Strata's model
   vhotseat switch comfy    # unload Strata, hand the GPU to ComfyUI
   vhotseat status
   ```

## How it differs from Linux

- **Services.** Windows has no systemd, so you give a start command:
  `service: {command: [...], cwd: ..., process: ...}`. vhotseat records the pid
  of each process it starts in `%LOCALAPPDATA%\vhotseat\<name>.pid`. To restart
  a workload, it ends the whole process tree and starts the command again. It
  also finds processes you started by hand, by the `process` substring, so it
  can restart those too. The same `command:` service works on Linux.
- **Finding processes.** There are no cgroups, so `vram: {process: SUBSTRING}`
  is required. Command lines are read with `NtQueryInformationProcess`.
- **VRAM per process.** Under WDDM, NVML and nvidia-smi can't report how much
  VRAM each process uses. vhotseat reads it from the
  `\GPU Process Memory(*)\Dedicated Usage` performance counter instead, the
  same figure Task Manager shows.
- **RAM.** It comes from `GlobalMemoryStatusEx`, and `min_available_ram_mib` is
  compared against available physical memory. On a 32 GB machine, start from
  the example's 24000. Then adjust it after watching how much free RAM drops
  when your model loads.
- **The lock.** A byte-range lock (`msvcrt.locking`). A process can't read
  bytes another process has locked on Windows. So the note saying who holds
  the lock goes in a `.holder` file next to the lock file.
- **Paths.** By default, the config is `%APPDATA%\vhotseat\config.yaml`. State
  (lock, pid files, events, telemetry) goes in `%LOCALAPPDATA%\vhotseat\`. A
  `config.yaml` next to the exe switches on portable mode (below).
  `VHOTSEAT_CONFIG`, `XDG_CONFIG_HOME` and `XDG_STATE_HOME` still override these
  locations.

## Portable mode

Portable mode keeps everything in one folder and needs no environment
variables. Put a `config.yaml` next to `vhotseat.exe`, and that folder becomes
the portable home. No marker file or extra folder level is needed: the
`config.yaml` being there is what turns it on.

```
<portable folder>\
  vhotseat.exe
  config.yaml
  state\              switch.lock, <name>.pid, events.jsonl, telemetry.db
  vhotseat.bat        generic wrapper ("%~dp0vhotseat.exe" %*)
  switch-comfy.bat    explicit switch: free the other workload, then ComfyUI
  switch-strata.bat   explicit switch: free the other workload, then Strata
  switch-none.bat     free the GPU
  vhotseat-status.bat show status
  start-comfy.bat     start ComfyUI only (doesn't unload Strata)
  start-strata.bat    start Strata only (doesn't free ComfyUI)
```

The batch file templates are in [`portable\`](../portable/). Copy them all
into the portable folder itself.

- The switch and status files set no environment variables. They just call
  `"%~dp0vhotseat.exe" ...`.
- The start files launch the server directly and don't free VRAM themselves.
  That happens later: the guard does it just before a ComfyUI job, and
  `before_load` does it when Strata loads a model.
- The start files check whether the server's port already answers, so a
  second launch is refused. They also keep the server's log console visible
  (`cmd /k`) and pin it to one GPU with `CUDA_DEVICE_ORDER=PCI_BUS_ID` and
  `CUDA_VISIBLE_DEVICES`.

The template's `CUDA_VISIBLE_DEVICES` value is a placeholder. Set it to the
target GPU's index, as `nvidia-smi` reports it on your machine. Edit the
ComfyUI and Strata paths and ports too.

Where vhotseat looks for its config, in order:

1. Explicit overrides: `VHOTSEAT_CONFIG`, `XDG_CONFIG_HOME`, `XDG_STATE_HOME`.
2. A `config.yaml` next to the exe.
3. `VHOTSEAT_HOME`, for setups that can't put a config next to the exe.
4. The default `%APPDATA%` and `%LOCALAPPDATA%` locations.

Only Windows checks for a config next to the exe. Path resolution on Linux
hasn't changed.

The `vhotseat.exe` that pip installs is a thin launcher for the Python
package. Copying it alone doesn't make a self-contained folder, because it
still needs Python. To carry the whole folder around, put a single-file build
(PyInstaller or similar) there instead; frozen builds find a config next to
the exe too. If you stay with the pip build, don't put `config.yaml` in the
`Scripts` folder. Instead, either:

- write the exe's full path in the portable folder's config: the guard's
  `vhotseat-bin.txt` and Strata's `before_load`, or
- use `VHOTSEAT_HOME`.

### Moving an existing setup

1. Stop ComfyUI, Strata and anything using vhotseat, so you don't copy a lock
   or pid file that's still in use.
2. Put `vhotseat.exe` (preferably a single-file build) and the batch files in
   the portable folder. Copy `%APPDATA%\vhotseat\config.yaml` into the same
   folder.
3. To keep your history, copy `%LOCALAPPDATA%\vhotseat\events.jsonl` and
   `telemetry.db` into `state\`. This is optional. Don't copy `switch.lock` or
   `*.pid`.
4. Point the ComfyUI guard's `vhotseat-bin.txt` and Strata's `before_load` at
   the exe's full path in the portable folder. Run `vhotseat doctor` and
   `vhotseat status` to check that they now use the new paths.
5. Once everything works, you can delete the old `%APPDATA%\vhotseat` and
   `%LOCALAPPDATA%\vhotseat`. To go back, delete the `config.yaml` next to the
   exe.

## Caveats

Windows support is experimental. It has only been tested on real hardware in
one setup (one GPU, Strata + ComfyUI portable). Check these on your own
machine in particular:

- **Per-process VRAM from the PDH counter.** If `vhotseat status` shows 0 for
  every workload, vhotseat can't confirm that a workload has freed the GPU.
  Switching to `gpu.backend: nvidia-smi` won't help, so please open an issue.
- **Strata's `before_load` hook.** Check that the Windows build of Strata
  takes the same format.
- **The guard in ComfyUI portable.** Check that it finds `vhotseat.exe`. If it
  doesn't, set `VHOTSEAT_BIN`.
- **Restarts.** Check that ending the process tree really stops ComfyUI and
  Strata. If a process survives, make its `process` string more specific.

Mock tests for the Windows code paths are in
[`tests/test_windows_port.py`](../tests/test_windows_port.py).
