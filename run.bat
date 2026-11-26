@echo off
setlocal EnableExtensions EnableDelayedExpansion
title Lead Extraction Pipeline - Unified Launcher

pushd "%~dp0" >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Could not switch working directory to "%~dp0".
    pause
    exit /b 1
)

set "VENV_DIR=%CD%\venv"
set "VENV_PY=%VENV_DIR%\Scripts\python.exe"
set "NON_INTERACTIVE=0"
set "SEED_NANPA=0"

:: Fast CLI dispatch for setup
if /i "%~1"=="setup" goto cli_setup

:: If CLI args were passed for non-setup actions, validate env then route
if not "%~1"=="" goto cli_dispatch
goto menu

:cli_setup
shift
:parse_setup_flags
if "%~1"=="" goto run_cli_setup
if /i "%~1"=="--non-interactive" set "NON_INTERACTIVE=1"
if /i "%~1"=="--ci" set "NON_INTERACTIVE=1"
if /i "%~1"=="-y" set "NON_INTERACTIVE=1"
if /i "%~1"=="--seed-nanpa" set "SEED_NANPA=1"
shift
goto parse_setup_flags

:run_cli_setup
call :do_setup
set "EXIT_CODE=%errorlevel%"
if "%NON_INTERACTIVE%"=="0" (
    if "!EXIT_CODE!"=="0" (
        echo.
        echo Setup is complete! Run 'run.bat' anytime to launch the pipeline, dashboard, or tests.
    )
    pause
)
popd
exit /b %EXIT_CODE%

:cli_dispatch
call :check_venv
if errorlevel 1 (
    call :prompt_setup_if_missing
    if errorlevel 1 (
        popd
        exit /b 1
    )
)
call "venv\Scripts\activate.bat"

if /i "%~1"=="dashboard" goto launch_dashboard_cli
if /i "%~1"=="start" (
    shift
    goto run_pipeline_args
)
if /i "%~1"=="pipeline" (
    shift
    goto run_pipeline_args
)
if /i "%~1"=="test" goto run_tests_cli
if /i "%~1"=="tests" goto run_tests_cli
if /i "%~1"=="real-test" (
    shift
    goto run_real_test_cli
)
if /i "%~1"=="live-test" (
    shift
    goto run_real_test_cli
)
if /i "%~1"=="test-query" (
    shift
    goto run_real_test_cli
)
if /i "%~1"=="nanpa" goto run_nanpa_cli
if /i "%~1"=="inspect" goto run_inspect_cli
if /i "%~1"=="health" goto run_health_cli

"%VENV_PY%" main.py %*
set "EXIT_CODE=!errorlevel!"
popd
exit /b !EXIT_CODE!

:run_real_test_cli
"%VENV_PY%" scripts\real_world_test.py %*
set "EXIT_CODE=!errorlevel!"
popd
exit /b !EXIT_CODE!

:run_pipeline_args
if "%~1"=="" goto interactive_pipeline_cli
"%VENV_PY%" main.py %*
set "EXIT_CODE=!errorlevel!"
popd
exit /b !EXIT_CODE!

:: ==============================================================================
:: INTERACTIVE MAIN MENU
:: ==============================================================================
:menu
call :check_venv
if errorlevel 1 (
    set "ENV_STATUS_LINE=[WARN] Environment Status: NOT SET UP (select [1] to install venv, Playwright, and DB)"
) else (
    set "ENV_STATUS_LINE=[+] Environment Status: READY (local venv and dependencies verified)"
)

cls
echo ==============================================================================
echo                   LEAD EXTRACTION PIPELINE - MAIN LAUNCHER
echo ==============================================================================
echo [i] Project directory: %CD%
echo !ENV_STATUS_LINE!
echo.
echo Select an option:
echo   [1] Setup / Repair Environment ^(Python, venv, Playwright, DB^)
echo   [2] Run Lead Scraper ^& Auditor ^(interactive query prompt^)
echo   [3] Open Verification Cockpit Dashboard ^(http://127.0.0.1:8000^)
echo   [4] Real-World Test ^(Query ^& Location, Temporary Session^)
echo   [5] Seed Offline FCC/NANPA Phone Prefix Database ^(requires internet^)
echo   [6] View Plain-English Guide to config.json Settings
echo   [7] Test System, Database ^& Playwright Health
echo   [8] Run Automated Test Suite ^(pytest^)
echo   [9] Exit
echo.
set "RUN_CHOICE="
set /p "RUN_CHOICE=Enter your choice (1-9): "
if defined RUN_CHOICE set "RUN_CHOICE=!RUN_CHOICE: =!"

if "%RUN_CHOICE%"=="1" goto menu_setup
if "%RUN_CHOICE%"=="2" goto menu_scraper
if "%RUN_CHOICE%"=="3" goto menu_dashboard
if "%RUN_CHOICE%"=="4" goto menu_real_world_test
if "%RUN_CHOICE%"=="5" goto menu_nanpa
if "%RUN_CHOICE%"=="6" goto explain_config
if "%RUN_CHOICE%"=="7" goto menu_health
if "%RUN_CHOICE%"=="8" goto menu_tests
if "%RUN_CHOICE%"=="9" goto exit_clean
goto menu

:exit_clean
popd
exit /b 0

:menu_setup
set "NON_INTERACTIVE=0"
set "SEED_NANPA=0"
call :do_setup
echo.
pause
goto menu

:menu_scraper
call :ensure_venv_for_menu
if errorlevel 1 goto menu
call "venv\Scripts\activate.bat"
set "FROM_MENU=1"
goto prompt_query

:menu_dashboard
call :ensure_venv_for_menu
if errorlevel 1 goto menu
call "venv\Scripts\activate.bat"
set "FROM_MENU=1"
goto do_launch_dashboard

:menu_real_world_test
call :ensure_venv_for_menu
if errorlevel 1 goto menu
call "venv\Scripts\activate.bat"
cls
"%VENV_PY%" scripts\real_world_test.py
echo.
pause
goto menu

:menu_nanpa
call :ensure_venv_for_menu
if errorlevel 1 goto menu
call "venv\Scripts\activate.bat"
echo.
echo [*] Downloading and seeding FCC/NANPA phone prefix table...
"%VENV_PY%" scripts\seed_nanpa.py
echo.
pause
goto menu

:menu_health
call :ensure_venv_for_menu
if errorlevel 1 goto menu
call "venv\Scripts\activate.bat"
call :do_health_check
pause
goto menu

:menu_tests
call :ensure_venv_for_menu
if errorlevel 1 goto menu
call "venv\Scripts\activate.bat"
echo.
echo [*] Running pytest verification suite...
"%VENV_PY%" -m pytest tests/ -v
echo.
pause
goto menu

:: ==============================================================================
:: CLI SUBCOMMAND HANDLERS
:: ==============================================================================
:interactive_pipeline_cli
set "FROM_MENU=0"
goto prompt_query

:launch_dashboard_cli
set "FROM_MENU=0"
goto do_launch_dashboard

:run_nanpa_cli
echo [*] Seeding FCC/NANPA phone prefixes...
"%VENV_PY%" scripts\seed_nanpa.py
set "EXIT_CODE=!errorlevel!"
popd
exit /b !EXIT_CODE!

:run_inspect_cli
"%VENV_PY%" scripts\inspect_db.py
set "EXIT_CODE=!errorlevel!"
popd
exit /b !EXIT_CODE!

:run_health_cli
call :do_health_check
set "EXIT_CODE=!errorlevel!"
popd
exit /b !EXIT_CODE!

:run_tests_cli
echo [*] Running pytest verification suite...
"%VENV_PY%" -m pytest tests/ -v
set "EXIT_CODE=!errorlevel!"
popd
exit /b !EXIT_CODE!

:: ==============================================================================
:: SCRAPER & AUDITOR RUNNER
:: ==============================================================================
:prompt_query
cls
echo ==============================================================================
echo                    LEAD EXTRACTION PIPELINE - RUNNER
echo ==============================================================================
echo.
echo Enter the Google Maps search query you want to harvest.
echo Examples:
echo   - commercial roofer Dallas TX
echo   - cosmetic dentist Miami FL
echo   - family lawyer Austin TX
echo.
set "USER_QUERY="
set /p "USER_QUERY=Search Query (or press Enter to use queries from config.json): "

if "!USER_QUERY!"=="" (
    echo.
    echo [i] No custom query entered. The pipeline will run default queries from config.json.
    set "RUN_CUSTOM=0"
) else (
    set "RUN_CUSTOM=1"
    echo.
    set "USER_COUNTRY=US"
    set /p "USER_COUNTRY=Target Country Code [Press Enter for default: US]: "
    if "!USER_COUNTRY!"=="" set "USER_COUNTRY=US"
)

echo.
echo ==============================================================================
if "!RUN_CUSTOM!"=="1" (
    echo  Target Query   : !USER_QUERY!
    echo  Target Country : !USER_COUNTRY!
) else (
    echo  Target Mode    : Using default query list from config.json
)
echo ==============================================================================
echo.
echo Starting pipeline in 3 seconds... Press Ctrl+C to cancel.
timeout /t 3 >nul

if "!RUN_CUSTOM!"=="1" (
    "%VENV_PY%" main.py --query "!USER_QUERY!" --country "!USER_COUNTRY!"
) else (
    "%VENV_PY%" main.py
)
set "PIPE_EXIT=!errorlevel!"

echo.
if not "!PIPE_EXIT!"=="0" (
    echo [ERROR] Pipeline exited with code !PIPE_EXIT!. Check logs above for details.
)
echo ==============================================================================
echo                        PIPELINE EXECUTION FINISHED
echo ==============================================================================
echo.
pause
if "%FROM_MENU%"=="1" goto menu
popd
exit /b !PIPE_EXIT!

:: ==============================================================================
:: VERIFICATION COCKPIT DASHBOARD LAUNCHER
:: ==============================================================================
:do_launch_dashboard
if not defined DASHBOARD_HOST set "DASHBOARD_HOST=127.0.0.1"
if not defined DASHBOARD_PORT set "DASHBOARD_PORT=8000"
set "DASHBOARD_RELOAD=0"

cls
echo ==============================================================================
echo                LEAD EXTRACTION PIPELINE - VERIFICATION COCKPIT
echo ==============================================================================
echo.
echo Launching local FastAPI + HTMX micro-CRM on http://%DASHBOARD_HOST%:%DASHBOARD_PORT%
echo Inspect today's top-ranked leads, verify websites, and log outreach.
echo Browser will open automatically once the server is ready.
echo.
echo Press Ctrl+C in this terminal when you want to stop the server.
echo ==============================================================================
echo.

"%VENV_PY%" dashboard.py --host "%DASHBOARD_HOST%" --port "%DASHBOARD_PORT%" --open-browser --no-reload
set "DASH_EXIT=!errorlevel!"
if not "!DASH_EXIT!"=="0" (
    echo.
    echo [ERROR] Dashboard exited with code !DASH_EXIT!.
    pause
)
if "%FROM_MENU%"=="1" goto menu
popd
exit /b !DASH_EXIT!

:: ==============================================================================
:: CONFIG GUIDE & HEALTH CHECK
:: ==============================================================================
:explain_config
cls
echo ==============================================================================
echo             PLAIN-ENGLISH GUIDE TO ALL 'config.json' SETTINGS
echo ==============================================================================
echo.
echo 1. [app]
echo    - "db_path" ^(Default: data/lead_pipeline.db^):
echo        Local SQLite WAL database storing scraped businesses, deduplication
echo        hashes, audit telemetry, and outreach logs. Runs 100%% locally.
echo    - "target_country" ^(Default: "US"^):
echo        Default country code used to format phone numbers and parse queries.
echo    - "log_level" ^(Default: "INFO"^):
echo        Terminal logging verbosity ^(DEBUG or INFO^).
echo.
echo 2. [scraper_c1] ^(Google Maps Harvester^)
echo    - "browser_channel": Uses local Google Chrome if installed, or
echo      automatically falls back to Playwright's bundled Chromium on devices
echo      without Chrome.
echo    - "headless": true/false ^(false opens a visible browser window^).
echo    - "user_data_dir" ^(Default: data/chrome_lead_profile^):
echo        Local browser profile directory ^(created per device, git-ignored^).
echo    - "target_queries": Default list of Google Maps search terms.
echo    - "max_results_per_query" ^(Default: 50^): Max listings per query.
echo.
echo 3. [auditor] ^(Mobile Website Auditor ^& Contact Finder^)
echo    - "concurrency_limit" ^(Default: 2^): Parallel headless mobile audit tabs.
echo    - "page_timeout_ms" ^(Default: 25000 / 25 seconds^): Page load timeout.
echo    - "thresholds":
echo        * "max_load_time_seconds" ^(Default: 6.0^): Sites slower than 6.0s fail.
echo        * "max_ttfb_ms" ^(Default: 2500^): Server response over 2.5s fails.
echo        * "max_page_weight_mb" ^(Default: 5.0^): Heavy sites over 5MB fail.
echo        * "max_dom_nodes" ^(Default: 1800^): Bloated DOM ^(^>1800 nodes^) fails.
echo    - "mobile_viewport": iPhone viewport ^(390x844^) for overflow/tap checks.
echo.
echo 4. [queue] ^(Daily Verification Queue ^& Ranking^)
echo    - "daily_queue_size" ^(Default: 35^): Max leads surfaced in daily queue.
echo    - "ranking_weights": Priority weights for detected flaws and contacts.
echo.
echo ==============================================================================
pause
goto menu

:do_health_check
echo.
echo [*] Running system, database, and Playwright checks...
"%VENV_PY%" -c "import json, fastapi, uvicorn, jinja2, httpx, playwright; from core import database; cfg=json.load(open('config.json', encoding='utf-8')); db=cfg.get('app', {}).get('db_path', 'data/lead_pipeline.db'); conn=database.get_connection(db); leads_n=conn.execute('SELECT COUNT(*) FROM leads').fetchone()[0]; nanpa_n=conn.execute('SELECT COUNT(*) FROM phone_prefixes').fetchone()[0]; conn.close(); print(f'[DB] Connected to {db} | Leads: {leads_n} | NANPA prefixes: {nanpa_n}'); print('[PKG] FastAPI, Uvicorn, Jinja2, HTTPX, Playwright imports OK.')"
echo.
exit /b %errorlevel%

:: ==============================================================================
:: VENV VALIDATION & SETUP SUBROUTINES
:: ==============================================================================
:check_venv
if not exist "%VENV_PY%" exit /b 1
if not exist "venv\Scripts\activate.bat" exit /b 1
"%VENV_PY%" -c "import os, pathlib, sys; v=pathlib.Path('venv'); act=pathlib.Path('venv/Scripts/activate.bat').read_text(encoding='utf-8', errors='ignore'); ok=os.path.samefile(sys.prefix, v) and (os.path.normcase(os.path.abspath(v)) in os.path.normcase(act)); import fastapi, uvicorn, jinja2, playwright; raise SystemExit(0 if ok else 1)" >nul 2>&1
exit /b %errorlevel%

:ensure_venv_for_menu
call :check_venv
if not errorlevel 1 exit /b 0
call :prompt_setup_if_missing
exit /b %errorlevel%

:prompt_setup_if_missing
echo.
echo [ERROR] Virtual environment 'venv' is missing or not configured for this device.
echo Please run option [1] Setup ^(or 'run.bat setup'^) first to initialize the environment.
echo.
set "AUTO_SETUP="
set /p "AUTO_SETUP=Run Setup automatically right now? (Y/N): "
if /i "!AUTO_SETUP!"=="Y" goto run_auto_setup
if /i "!AUTO_SETUP!"=="YES" goto run_auto_setup
exit /b 1

:run_auto_setup
set "NON_INTERACTIVE=1"
call :do_setup
exit /b %errorlevel%

:do_setup
echo.
echo ==============================================================================
echo              LEAD EXTRACTION PIPELINE - SYSTEM SETUP ^& CONFIG
echo ==============================================================================
echo [i] Project directory: %CD%
echo.

if not exist "requirements.txt" goto setup_missing_files
if not exist "config.json" goto setup_missing_files
goto setup_find_python

:setup_missing_files
echo [ERROR] Missing requirements.txt or config.json in "%CD%".
echo Please ensure you extracted or cloned the complete repository.
exit /b 1

:setup_find_python
echo [*] Checking Python 3.10+ installation...
set "PY_EXE="
set "PY_VER="
set "OLD_PY_VER="

call :probe_python py -3
if defined PY_EXE goto setup_python_found

call :probe_python python
if defined PY_EXE goto setup_python_found

call :probe_python python3
if defined PY_EXE goto setup_python_found

for /d %%D in ("%LocalAppData%\Programs\Python\Python3*") do (
    if exist "%%~fD\python.exe" (
        call :probe_python "%%~fD\python.exe"
        if defined PY_EXE goto setup_python_found
    )
)
for /d %%D in ("%ProgramFiles%\Python3*") do (
    if exist "%%~fD\python.exe" (
        call :probe_python "%%~fD\python.exe"
        if defined PY_EXE goto setup_python_found
    )
)

echo [ERROR] Python 3.10+ was not found on this device.
if defined OLD_PY_VER echo [WARN] Detected incompatible Python version: !OLD_PY_VER! ^(Python 3.10 or newer is required^).
echo Please install Python 3.10+ ^(recommended: 3.12^) from https://www.python.org/downloads/
echo During installation, check "Add python.exe to PATH" ^(or install the py launcher^).
exit /b 1

:setup_python_found
echo [+] Found Python !PY_VER! at: !PY_EXE!

if not exist "%VENV_PY%" goto setup_check_partial_venv

"%VENV_PY%" -c "import os, pathlib, sys; v=pathlib.Path('venv'); act=pathlib.Path('venv/Scripts/activate.bat').read_text(encoding='utf-8', errors='ignore'); ok=os.path.samefile(sys.prefix, v) and (os.path.normcase(os.path.abspath(v)) in os.path.normcase(act)); raise SystemExit(0 if ok else 1)" >nul 2>&1
if errorlevel 1 goto setup_rebuild_stale_venv

"%VENV_PY%" -m pip --version >nul 2>&1
if errorlevel 1 goto setup_rebuild_stale_venv

echo [+] Valid local virtual environment already exists.
goto setup_venv_ready

:setup_check_partial_venv
if not exist "%VENV_DIR%" goto setup_create_venv
echo [WARN] Incomplete 'venv' folder detected. Recreating clean virtual environment...
rmdir /s /q "%VENV_DIR%"
goto setup_create_venv

:setup_rebuild_stale_venv
echo [WARN] Existing 'venv' belongs to another device/path or is corrupted.
echo [*] Removing stale 'venv' and creating a fresh one for this device...
rmdir /s /q "%VENV_DIR%"
if not exist "%VENV_DIR%" goto setup_create_venv
echo [ERROR] Could not remove old 'venv'. Close any terminals or Python processes using it and retry.
exit /b 1

:setup_create_venv
echo [*] Creating virtual environment...
"%PY_EXE%" -m venv "%VENV_DIR%"
if errorlevel 1 (
    echo [ERROR] Failed to create virtual environment.
    exit /b 1
)
echo [+] Virtual environment created at: %VENV_DIR%

:setup_venv_ready
if not exist "venv\Scripts\activate.bat" (
    echo [ERROR] Virtual environment activation script is missing after creation.
    exit /b 1
)

echo [*] Activating virtual environment...
call "venv\Scripts\activate.bat"

echo [*] Upgrading pip...
"%VENV_PY%" -m pip install --upgrade pip --quiet --disable-pip-version-check
if errorlevel 1 echo [WARN] pip self-upgrade skipped or failed; continuing with existing pip.

echo [*] Installing requirements from requirements.txt...
"%VENV_PY%" -m pip install -r requirements.txt --disable-pip-version-check
if errorlevel 1 (
    echo [ERROR] Failed to install packages from requirements.txt.
    echo Check your internet connection or proxy settings and retry.
    exit /b 1
)
echo [+] Dependencies installed successfully.

echo [*] Installing/verifying Playwright Chromium browser binary...
"%VENV_PY%" -m playwright install chromium
if errorlevel 1 (
    echo [ERROR] Failed to install Playwright Chromium browser.
    echo Check your internet connection or firewall and retry.
    exit /b 1
)
echo [+] Playwright Chromium ready.

echo [*] Initializing local SQLite database...
"%VENV_PY%" -c "import json; from core import database; cfg=json.load(open('config.json', encoding='utf-8')); db=cfg.get('app', {}).get('db_path', 'data/lead_pipeline.db'); database.init_db(db); print(f'[+] SQLite database ready: {db}')"
if errorlevel 1 (
    echo [ERROR] Failed to initialize SQLite database.
    exit /b 1
)

if "%SEED_NANPA%"=="1" (
    echo [*] Seeding offline FCC/NANPA phone prefix table...
    "%VENV_PY%" scripts\seed_nanpa.py
)

"%VENV_PY%" -c "import json; from core import database; cfg=json.load(open('config.json', encoding='utf-8')); conn=database.get_connection(cfg.get('app', {}).get('db_path')); n=conn.execute('SELECT COUNT(*) FROM phone_prefixes').fetchone()[0]; conn.close(); print('[i] Offline NANPA phone prefix table is empty (0 rows).\n    You can seed Mobile/Landline detection anytime via option [5] in run.bat or run.bat nanpa.' if n == 0 else f'[+] Offline NANPA phone prefix table loaded ({n} prefixes).')"

echo.
echo ==============================================================================
echo                         SETUP COMPLETED SUCCESSFULLY
echo ==============================================================================
exit /b 0

:: --- Helper Subroutine: Probe a Python executable or launcher ---
:probe_python
set "CAND=%~1"
set "CAND_ARG=%~2"
set "PROBE_OUT=%TEMP%\lep_py_probe_%RANDOM%.txt"
if not defined CAND_ARG goto probe_single

%CAND% %CAND_ARG% -c "import sys; raise SystemExit(0 if (sys.version_info >= (3, 10) and 'WindowsApps' not in sys.executable) else 1)" >nul 2>&1
if errorlevel 1 goto probe_multi_old
%CAND% %CAND_ARG% -c "import sys; print('PY_EXE=' + sys.executable); print('PY_VER=' + '.'.join(map(str, sys.version_info[:3])))" > "%PROBE_OUT%" 2>nul
for /f "usebackq tokens=1* delims==" %%a in ("%PROBE_OUT%") do set "%%a=%%b"
del "%PROBE_OUT%" >nul 2>&1
exit /b 0

:probe_multi_old
%CAND% %CAND_ARG% -c "import sys; print('' if 'WindowsApps' in sys.executable else '.'.join(map(str, sys.version_info[:3])))" > "%PROBE_OUT%" 2>nul
if exist "%PROBE_OUT%" (
    for /f "usebackq delims=" %%v in ("%PROBE_OUT%") do if not defined OLD_PY_VER set "OLD_PY_VER=%%v"
    del "%PROBE_OUT%" >nul 2>&1
)
exit /b 0

:probe_single
"%CAND%" -c "import sys; raise SystemExit(0 if (sys.version_info >= (3, 10) and 'WindowsApps' not in sys.executable) else 1)" >nul 2>&1
if errorlevel 1 goto probe_single_old
"%CAND%" -c "import sys; print('PY_EXE=' + sys.executable); print('PY_VER=' + '.'.join(map(str, sys.version_info[:3])))" > "%PROBE_OUT%" 2>nul
for /f "usebackq tokens=1* delims==" %%a in ("%PROBE_OUT%") do set "%%a=%%b"
del "%PROBE_OUT%" >nul 2>&1
exit /b 0

:probe_single_old
"%CAND%" -c "import sys; print('' if 'WindowsApps' in sys.executable else '.'.join(map(str, sys.version_info[:3])))" > "%PROBE_OUT%" 2>nul
if exist "%PROBE_OUT%" (
    for /f "usebackq delims=" %%v in ("%PROBE_OUT%") do if not defined OLD_PY_VER set "OLD_PY_VER=%%v"
    del "%PROBE_OUT%" >nul 2>&1
)
exit /b 0
