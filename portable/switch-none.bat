@echo off
rem vhotseat portable launcher: config.yaml next to vhotseat.exe is picked up
rem automatically. No environment variables are set for vhotseat itself.
rem Free the GPU / stop managed services.
"%~dp0vhotseat.exe" switch none
pause
