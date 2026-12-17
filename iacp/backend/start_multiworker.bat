@echo off
REM ============================================================
REM IACP 后端 - 多 worker 一键启动脚本 (Windows CMD)
REM
REM 自动完成:
REM   1. 若 Redis 未运行，用项目内便携版 Redis 启动
REM   2. 以 WEB_CONCURRENCY 指定的 worker 数启动后端
REM
REM 用法:
REM   start_multiworker.bat           默认 4 个 worker
REM   set WEB_CONCURRENCY=8 && start_multiworker.bat
REM ============================================================

setlocal EnableDelayedExpansion
cd /d "%~dp0"

REM 1. 检查并启动 Redis
set "REDIS_DIR=%~dp0..\redis"
set "PING_RESULT="
for /f "delims=" %%i in ('"%REDIS_DIR%\redis-cli.exe" ping 2^>nul') do set "PING_RESULT=%%i"
if not "%PING_RESULT%"=="PONG" (
    echo [IACP] Redis 未运行，正在启动便携版 Redis...
    start "IACP-Redis" /min "%REDIS_DIR%\redis-server.exe" "%REDIS_DIR%\redis.conf"
    timeout /t 2 /nobreak >nul
)
set "PING_RESULT="
for /f "delims=" %%i in ('"%REDIS_DIR%\redis-cli.exe" ping 2^>nul') do set "PING_RESULT=%%i"
if not "%PING_RESULT%"=="PONG" (
    echo [IACP] 错误: Redis 启动失败，请检查 %REDIS_DIR%\redis.conf
    exit /b 1
)
echo [IACP] Redis 状态: OK

REM 2. 启动多 worker 后端（优先使用虚拟环境）
set "PY=python"
if exist "%~dp0venv\Scripts\python.exe" set "PY=%~dp0venv\Scripts\python.exe"
if "%WEB_CONCURRENCY%"=="" set WEB_CONCURRENCY=4
echo [IACP] 启动后端: %WEB_CONCURRENCY% workers
"%PY%" -m uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers %WEB_CONCURRENCY%
