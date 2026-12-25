@echo off
rem Start ComfyUI only. This does NOT unload Strata: VRAM eviction happens
rem just before a ComfyUI job, via the vhotseat guard node.
rem EDIT: set COMFYUI_DIR to your ComfyUI folder, and CUDA_VISIBLE_DEVICES
rem to the index nvidia-smi reports for your target GPU on this machine
rem (measure it; do not assume). Settings here override inherited env.
set "COMFYUI_DIR=C:\path\to\ComfyUI_windows_portable"
set CUDA_DEVICE_ORDER=PCI_BUS_ID
set CUDA_VISIBLE_DEVICES=1
rem Double-launch guard: if ComfyUI already answers, do not start another.
curl.exe -s -o NUL --max-time 2 http://127.0.0.1:8188/
if %ERRORLEVEL%==0 (
  echo ComfyUI already running at http://127.0.0.1:8188/
  pause
  exit /b 0
)
rem Visible log console (cmd /k keeps the window open with the log).
start "ComfyUI (vhotseat)" /D "%COMFYUI_DIR%" cmd /k ".\python_embeded\python.exe -s ComfyUI\main.py --windows-standalone-build --disable-pinned-memory --enable-manager"
