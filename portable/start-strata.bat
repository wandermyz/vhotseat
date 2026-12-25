@echo off
rem Start Strata only. This does NOT unload ComfyUI: VRAM eviction happens
rem at Strata model load, via the before_load gate.
rem EDIT: set STRATA_CMD to your Strata launch command and STRATA_PORT to
rem its port, and CUDA_VISIBLE_DEVICES to the index nvidia-smi reports for
rem your target GPU on this machine (measure it; do not assume).
set "STRATA_CMD=C:\path\to\start-strata.cmd"
set STRATA_PORT=8096
set CUDA_DEVICE_ORDER=PCI_BUS_ID
set CUDA_VISIBLE_DEVICES=1
rem Double-launch guard: if Strata already answers, do not start another.
curl.exe -s -o NUL --max-time 2 http://127.0.0.1:%STRATA_PORT%/
if %ERRORLEVEL%==0 (
  echo Strata already running at http://127.0.0.1:%STRATA_PORT%/
  pause
  exit /b 0
)
rem Visible log console (cmd /k keeps the window open with the log).
start "Strata (vhotseat)" cmd /k "call %STRATA_CMD%"
