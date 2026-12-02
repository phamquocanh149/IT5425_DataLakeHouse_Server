@echo off
rem ---------------------------------------------------------------------------
rem Windows entry point for MinIO provisioning.
rem
rem The provisioning logic is scripts/ops/minio-init.sh. Compose mounts it
rem read-only into the Linux `mc` (MinIO client) container and runs it with
rem /bin/sh, so it is never run natively on the host. This wrapper does not
rem re-implement the mc commands either.
rem
rem It delegates to scripts/ops/minio-init.ps1 (same checks as the .sh, then
rem `docker compose run --rm minio-init`) so both Windows entry points share one
rem implementation. Works from cmd.exe and Git Bash without MSYS path rewrites.
rem
rem Usage (from anywhere):
rem     scripts\ops\minio-init.bat
rem
rem Requires: Docker Desktop with Linux containers and Docker Compose v2.
rem ---------------------------------------------------------------------------
setlocal enableextensions

where powershell >nul 2>nul
if errorlevel 1 (
    echo [minio-init] Windows PowerShell is required but was not found. 1>&2
    endlocal
    exit /b 1
)

powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0minio-init.ps1" %*
set "CODE=%ERRORLEVEL%"

endlocal & exit /b %CODE%
