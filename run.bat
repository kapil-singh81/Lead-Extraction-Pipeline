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
set "SEED_NANPA=1"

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
if /i "%~1"=="--skip-nanpa" set "SEED_NANPA=0"
if /i "%~1"=="--no-nanpa" set "SEED_NANPA=0"
shift
goto parse_setup_flags

:run_cli_setup
call :do_setup
set "EXIT_CODE=%errorlevel%"
if "%NON_INTERACTIVE%"=="0" (
    if "!EXIT_CODE!"=="0" (
        echo.
        echo Setup is complete! Run 'run.bat' anytime to launch the pipeline, dashboard, or tests.
    ) else (
        echo.
        echo [ERROR] Setup failed or completed with errors ^(exit code !EXIT_CODE!^). Review the errors above.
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
if /i "%~1"=="test" goto run_tests_cli
if /i "%~1"=="tests" goto run_tests_cli
if /i "%~1"=="inspect" goto run_inspect_cli
if /i "%~1"=="config" goto run_config_wizard_cli
if /i "%~1"=="configure" goto run_config_wizard_cli
if /i "%~1"=="health" goto run_health_cli

set "CLI_CMD=%~1"
if /i "%CLI_CMD%"=="qa" goto prep_shifted_args
if /i "%CLI_CMD%"=="start" goto prep_shifted_args
if /i "%CLI_CMD%"=="pipeline" goto prep_shifted_args
if /i "%CLI_CMD%"=="real-test" goto prep_shifted_args
if /i "%CLI_CMD%"=="live-test" goto prep_shifted_args
if /i "%CLI_CMD%"=="test-query" goto prep_shifted_args
if /i "%CLI_CMD%"=="reaudit" goto prep_shifted_args
if /i "%CLI_CMD%"=="30day" goto prep_shifted_args
if /i "%CLI_CMD%"=="test-30day" goto prep_shifted_args

"%VENV_PY%" main.py %*
set "EXIT_CODE=!errorlevel!"
popd
exit /b !EXIT_CODE!

:prep_shifted_args
shift
set "REST_ARGS="
:collect_rest_args
if "%~1"=="" goto dispatch_shifted_cmd
if defined REST_ARGS goto append_rest_arg
set REST_ARGS=%1
shift
goto collect_rest_args
:append_rest_arg
set REST_ARGS=%REST_ARGS% %1
shift
goto collect_rest_args

:dispatch_shifted_cmd
if /i "%CLI_CMD%"=="qa" goto run_qa_cli
if /i "%CLI_CMD%"=="start" goto run_pipeline_args
if /i "%CLI_CMD%"=="pipeline" goto run_pipeline_args
if /i "%CLI_CMD%"=="real-test" goto run_real_test_cli
if /i "%CLI_CMD%"=="live-test" goto run_real_test_cli
if /i "%CLI_CMD%"=="test-query" goto run_real_test_cli
if /i "%CLI_CMD%"=="reaudit" goto run_reaudit_cli
if /i "%CLI_CMD%"=="30day" goto run_30day_test_cli
if /i "%CLI_CMD%"=="test-30day" goto run_30day_test_cli

:run_30day_test_cli
:: Invokes core.test_30day_runner via scripts\run_30day_test.py
"%VENV_PY%" scripts\run_30day_test.py %REST_ARGS%
set "EXIT_CODE=!errorlevel!"
popd
exit /b !EXIT_CODE!

:run_qa_cli
"%VENV_PY%" -m core.qa_runner %REST_ARGS%
set "EXIT_CODE=!errorlevel!"
popd
exit /b !EXIT_CODE!

:run_real_test_cli
"%VENV_PY%" scripts\real_world_test.py %REST_ARGS%
set "EXIT_CODE=!errorlevel!"
popd
exit /b !EXIT_CODE!

:run_pipeline_args
if not defined REST_ARGS goto interactive_pipeline_cli
"%VENV_PY%" main.py %REST_ARGS%
set "EXIT_CODE=!errorlevel!"
popd
exit /b !EXIT_CODE!

:: ==============================================================================
:: INTERACTIVE MAIN MENU
:: ==============================================================================
:menu
call :check_venv
if errorlevel 1 (
    set "ENV_STATUS_LINE=[WARN] Environment Status: NOT SET UP (select [1] to install venv, Playwright, DB, and NANPA)"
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
echo   [1] Normal Extraction ^(main.py - config lead count, Normal workspace^)
echo   [2] 30-Day Test Batch ^(core.test_30day_runner - enabled industries, Top-10^)
echo   [3] Real-World Testing QA ^(core.qa_runner - terminal lead count, temp/saved DBs^)
echo   [4] Open Unified Dashboard ^(http://127.0.0.1:8000 - all workspaces^)
echo   [5] Setup / Modify Basic Settings ^(config.json ^& .env^)
echo   [6] Test System, DB, NANPA, API Keys, Gmail ^& Playwright Health
echo   [7] Run Automated Test Suite ^(pytest^)
echo   [8] Re-Audit / Upgrade Existing Leads to Latest Auditor
echo   [9] Setup / Repair Environment ^(Python, venv, Playwright, DB, NANPA^)
echo  [10] Exit
echo.
set "RUN_CHOICE="
set /p "RUN_CHOICE=Enter your choice (1-10): "
if defined RUN_CHOICE set "RUN_CHOICE=!RUN_CHOICE: =!"

if "%RUN_CHOICE%"=="1" goto menu_scraper
if "%RUN_CHOICE%"=="2" goto menu_30day_test
if "%RUN_CHOICE%"=="3" goto menu_real_world_test
if "%RUN_CHOICE%"=="4" goto menu_dashboard
if "%RUN_CHOICE%"=="5" goto menu_config_wizard
if "%RUN_CHOICE%"=="6" goto menu_health
if "%RUN_CHOICE%"=="7" goto menu_tests
if "%RUN_CHOICE%"=="8" goto menu_reaudit
if "%RUN_CHOICE%"=="9" goto menu_setup
if "%RUN_CHOICE%"=="10" goto exit_clean
goto menu

:exit_clean
popd
exit /b 0

:menu_setup
set "NON_INTERACTIVE=0"
set "SEED_NANPA=1"
call :do_setup
if errorlevel 1 (
    echo.
    echo [ERROR] Option [1] setup failed. Review the error messages above before continuing.
)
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
"%VENV_PY%" -m core.qa_runner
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

:menu_reaudit
call :ensure_venv_for_menu
if errorlevel 1 goto menu
call "venv\Scripts\activate.bat"
cls
echo ==============================================================================
echo        RE-AUDIT / UPGRADE EXISTING LEADS TO LATEST AUDITOR
echo ==============================================================================
echo.
echo Upgrades uncontacted leads from ANY prior version to the latest Auditor:
echo   - Eligible  : outreach_ready, missing_info, and deferred leads
echo   - No-Website: upgraded straight in DB ^(no Playwright audit needed^)
echo   - Untouched : disqualified and all contacted / CRM leads
echo.
"%VENV_PY%" -c "import json; from core import database; cfg=json.load(open('config.json', encoding='utf-8')); db=cfg.get('app',{}).get('db_path','data/lead_pipeline.db'); c=database.get_version_upgrade_counts(db); print('  Current DB Preview -> Outreach Ready:', c['outreach_ready'], '| Missing Info:', c['missing_info'], '| Deferred:', c['deferred'], '| Total Eligible:', c['total_eligible']); print('  Protected/Untouched -> Disqualified:', c['disqualified_skipped'], '| Contacted/CRM:', c['contacted_protected'])"
if errorlevel 1 (
    echo [WARN] Could not load DB preview counts.
)
echo.
set "REAUDIT_LIMIT="
set /p "REAUDIT_LIMIT=Max leads to upgrade (press Enter for ALL eligible leads): "
if defined REAUDIT_LIMIT set "REAUDIT_LIMIT=!REAUDIT_LIMIT: =!"

set "REAUDIT_CONFIRM="
set /p "REAUDIT_CONFIRM=Proceed with upgrading eligible leads? [Y/n]: "
if defined REAUDIT_CONFIRM set "REAUDIT_CONFIRM=!REAUDIT_CONFIRM: =!"
if /i "!REAUDIT_CONFIRM!"=="N" goto menu
if /i "!REAUDIT_CONFIRM!"=="NO" goto menu

set "REAUDIT_ARGS=--reaudit-upgrade"
if defined REAUDIT_LIMIT (
    if not "!REAUDIT_LIMIT!"=="" set "REAUDIT_ARGS=!REAUDIT_ARGS! --limit !REAUDIT_LIMIT!"
)

echo.
echo [*] Running: python -m core.auditor !REAUDIT_ARGS!
"%VENV_PY%" -m core.auditor !REAUDIT_ARGS!
if errorlevel 1 (
    echo.
    echo [ERROR] Re-audit exited with code !errorlevel!. Check logs above for details.
)
echo.
pause
goto menu

:menu_30day_test
call :ensure_venv_for_menu
if errorlevel 1 goto menu
call "venv\Scripts\activate.bat"
cls
"%VENV_PY%" scripts\run_30day_test.py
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

:run_inspect_cli
"%VENV_PY%" scripts\inspect_db.py
set "EXIT_CODE=!errorlevel!"
popd
exit /b !EXIT_CODE!

:run_config_wizard_cli
"%VENV_PY%" scripts\config_and_health.py --wizard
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

:run_reaudit_cli
echo [*] Upgrading eligible leads (outreach_ready, missing_info, deferred) to latest Auditor...
"%VENV_PY%" -m core.auditor --reaudit-upgrade %REST_ARGS%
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
echo                LEAD EXTRACTION PIPELINE - UNIFIED DASHBOARD
echo ==============================================================================
echo.
echo Launching unified Verification Cockpit on http://%DASHBOARD_HOST%:%DASHBOARD_PORT%
echo Switch between Normal, 30-Day Test, and Sandbox workspaces in the header.
echo.
echo Press Ctrl+C in this terminal when you want to stop the server.
echo ==============================================================================
echo.

start "" "http://%DASHBOARD_HOST%:%DASHBOARD_PORT%/" >nul 2>&1
"%VENV_PY%" -m uvicorn dashboard:app --host "%DASHBOARD_HOST%" --port "%DASHBOARD_PORT%"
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
:: BASIC CONFIG WIZARD & HEALTH CHECK
:: ==============================================================================
:menu_config_wizard
call :ensure_venv_for_menu
if errorlevel 1 goto menu
call "venv\Scripts\activate.bat"
cls
"%VENV_PY%" scripts\config_and_health.py --wizard
echo.
pause
goto menu

:do_health_check
echo.
echo [*] Running system, database, NANPA, v4 schema, API key, SMTP, and Playwright health checks...
"%VENV_PY%" scripts\config_and_health.py --health
set "HEALTH_ERR=!errorlevel!"
echo.
exit /b !HEALTH_ERR!

:: ==============================================================================
:: VENV VALIDATION & SETUP SUBROUTINES
:: ==============================================================================
:check_venv
if not exist "%VENV_PY%" exit /b 1
if not exist "venv\Scripts\activate.bat" exit /b 1
"%VENV_PY%" -c "import os, pathlib, sys; v=pathlib.Path('venv'); act=pathlib.Path('venv/Scripts/activate.bat').read_text(encoding='utf-8', errors='ignore'); ok=os.path.samefile(sys.prefix, v) and (os.path.normcase(os.path.abspath(v)) in os.path.normcase(act)); import fastapi, uvicorn, jinja2, playwright, PIL, dns; raise SystemExit(0 if ok else 1)" >nul 2>&1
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

if not exist "data\screenshots" (
    mkdir "data\screenshots" >nul 2>&1
    echo [+] Created screenshots directory: data\screenshots
)
if not exist "data\backups" (
    mkdir "data\backups" >nul 2>&1
    echo [+] Created backups directory: data\backups
)

if not exist ".env" (
    if exist ".env.example" (
        copy /Y ".env.example" ".env" >nul
        echo [+] Created .env from .env.example. Open .env to fill in GEMINI_API_KEYS and SMTP_* settings.
    )
) else (
    echo [+] Existing .env configuration preserved.
)

echo [*] Initializing local SQLite database...
"%VENV_PY%" -c "import json; from core import database; cfg=json.load(open('config.json', encoding='utf-8')); db=cfg.get('app', {}).get('db_path', 'data/lead_pipeline.db'); database.init_db(db); print(f'[+] SQLite database ready: {db}')"
if errorlevel 1 (
    echo [ERROR] Failed to initialize SQLite database.
    exit /b 1
)

set "NANPA_FAILED=0"
if "%SEED_NANPA%"=="1" (
    echo [*] Seeding offline FCC/NANPA phone prefix table...
    "%VENV_PY%" scripts\seed_nanpa.py
    if errorlevel 1 (
        set "NANPA_FAILED=1"
        echo.
        echo [ERROR] NANPA phone prefix seeding FAILED!
        echo         Offline US Mobile/Landline detection was NOT updated/seeded.
        echo         Check your internet connection or firewall and re-run option [1].
    )
)

"%VENV_PY%" -c "import json; from core import database; cfg=json.load(open('config.json', encoding='utf-8')); conn=database.get_connection(cfg.get('app', {}).get('db_path')); n=conn.execute('SELECT COUNT(*) FROM phone_prefixes').fetchone()[0]; conn.close(); print('[WARN] Offline NANPA phone prefix table is empty (0 rows). Re-run option [1] to download & install.' if n == 0 else f'[+] Offline NANPA phone prefix table loaded ({n} prefixes).')"

echo.
if "!NANPA_FAILED!"=="1" (
    echo ==============================================================================
    echo              SETUP FAILED: NANPA PHONE PREFIX SEEDING FAILED
    echo ==============================================================================
    echo [ERROR] Core setup finished, but NANPA database seeding failed above.
    echo         Re-run option [1] ^(Setup / Repair Environment^) once resolved.
    exit /b 1
)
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
