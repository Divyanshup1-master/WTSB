@echo off
setlocal EnableDelayedExpansion
cd /d "%~dp0"
title WTSB - WhatsApp Vault Builder (CLI)

set "PY_EXE="
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -c "import PIL, vobject, wa_crypt_tools, keyring" >nul 2>nul
    if !ERRORLEVEL! EQU 0 (
        set "PY_EXE=.venv\Scripts\python.exe"
    ) else (
        echo [WTSB] Existing .venv is missing required packages - repairing it now...
    )
)

if not defined PY_EXE (
    if not exist ".venv\Scripts\python.exe" (
        echo [WTSB] First-time setup: creating Python virtual environment...
        where py >nul 2>nul
        if !ERRORLEVEL! EQU 0 (
            py -3.12 -m venv .venv >nul 2>nul
            if !ERRORLEVEL! NEQ 0 py -3 -m venv .venv
        ) else (
            where python >nul 2>nul
            if !ERRORLEVEL! NEQ 0 (
                echo [ERROR] Python 3.11+ not found. Install Python from https://www.python.org/downloads/ and check "Add to PATH".
                pause
                exit /b 1
            )
            python -m venv .venv
        )
        if !ERRORLEVEL! NEQ 0 (
            echo [ERROR] Could not create Python virtual environment. Make sure Python 3.11+ is installed.
            pause
            exit /b 1
        )
    )
    echo [WTSB] Installing required packages from requirements.txt...
    ".venv\Scripts\python.exe" -m pip install --upgrade pip
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt
    if !ERRORLEVEL! NEQ 0 (
        echo [ERROR] Package installation failed. Check internet connection and retry.
        pause
        exit /b 1
    )
    set "PY_EXE=.venv\Scripts\python.exe"
)

"%PY_EXE%" -m vault_builder %*
set "RC=!ERRORLEVEL!"
if !RC! NEQ 0 (
    echo.
    pause
    exit /b !RC!
)
