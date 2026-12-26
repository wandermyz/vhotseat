@echo off
rem vhotseat portable launcher: config.yaml next to vhotseat.exe is picked up
rem automatically. No environment variables are set for vhotseat itself.
rem Show who owns the GPU.
"%~dp0vhotseat.exe" status
pause
