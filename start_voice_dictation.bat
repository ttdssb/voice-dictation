@echo off
chcp 65001 >nul
setlocal

cd /d "%~dp0"

if exist "D:\CACHE\" (
    if "%HF_HOME%"=="" set "HF_HOME=D:\CACHE\huggingface"
    if "%MODELSCOPE_CACHE%"=="" set "MODELSCOPE_CACHE=D:\CACHE\modelscope"
    if "%TORCH_HOME%"=="" set "TORCH_HOME=D:\CACHE\torch"
    if "%HF_ENDPOINT%"=="" set "HF_ENDPOINT=https://hf-mirror.com"
)
set "PYTHONUTF8=1"

set "PYTHON_EXE=%~dp0.venv\Scripts\python.exe"
if not exist "%PYTHON_EXE%" (
    echo [ERROR] Virtual environment not found: "%PYTHON_EXE%"
    echo Please run "uv sync --python 3.12" in "%~dp0" first.
    pause
    exit /b 1
)

echo [Voice Dictation] Starting with console logging...
"%PYTHON_EXE%" -m voice_dictation %*
set "EXIT_CODE=%ERRORLEVEL%"

if not "%EXIT_CODE%"=="0" (
    echo.
    echo [ERROR] Voice Dictation exited with code %EXIT_CODE%.
    echo Check logs\app.log for details.
    pause
)

exit /b %EXIT_CODE%
