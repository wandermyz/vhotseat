@echo off
rem vhotseat portable launcher: config.yaml next to vhotseat.exe is picked up
rem automatically. No environment variables are set for vhotseat itself.
rem Explicit switch: frees the other workload, then starts Strata.
"%~dp0vhotseat.exe" switch strata
pause
