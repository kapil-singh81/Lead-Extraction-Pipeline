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

if /i "%~1"=="setup" goto cli_setup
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
    if "!EXIT_CODE!"=="0" (echo Setup is complete! Run 'run.bat' anytime to launch.) else (echo [ERROR] Setup failed ^(exit code !EXIT_CODE!^).)
    pause
)
popd
exit /b %EXIT_CODE%

:cli_dispatch
call :check_venv
if errorlevel 1 (
    call :prompt_setup_if_missing
    if errorlevel 1 (popd & exit /b 1)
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
for %%C in (qa start pipeline reaudit 30day test-30day) do if /i "%CLI_CMD%"=="%%C" goto prep_shifted_args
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
if /i "%CLI_CMD%"=="reaudit" goto run_reaudit_cli
if /i "%CLI_CMD%"=="30day" goto run_30day_test_cli
if /i "%CLI_CMD%"=="test-30day" goto run_30day_test_cli

:run_30day_test_cli
"%VENV_PY%" -m core.test_30day_runner %REST_ARGS%
set "EXIT_CODE=!errorlevel!"
popd
exit /b !EXIT_CODE!

:run_qa_cli
"%VENV_PY%" -m core.qa_runner %REST_ARGS%
set "EXIT_CODE=!errorlevel!"
popd
exit /b !EXIT_CODE!

:run_pipeline_args
if not defined REST_ARGS goto interactive_pipeline_cli
"%VENV_PY%" main.py %REST_ARGS%
set "EXIT_CODE=!errorlevel!"
popd
exit /b !EXIT_CODE!

:menu
call :check_venv
if errorlevel 1 (set "ENV_STATUS_LINE=[WARN] Environment Status: NOT READY (select [9] to repair inside existing venv)") else (set "ENV_STATUS_LINE=[+] Environment Status: READY")
cls
echo === LEAD EXTRACTION PIPELINE - MAIN LAUNCHER ===
echo [i] Project directory: %CD%
echo !ENV_STATUS_LINE!
echo.
echo   [1] Normal Extraction ^(main.py - Normal workspace^)
echo   [2] 30-Day Test Batch ^(core.test_30day_runner - enabled industries^)
echo   [3] Real-World Testing QA ^(core.qa_runner - temp/saved DBs^)
echo   [4] Open Unified Dashboard ^(http://127.0.0.1:8000 - all workspaces^)
echo   [5] Setup / Modify Basic Settings ^(config.json ^& .env^)
echo   [6] Test System, DB, NANPA, API Keys, Gmail ^& Playwright Health
echo   [7] Run Automated Test Suite ^(pytest^)
echo   [8] Re-Audit / Upgrade Existing Leads
echo   [9] Setup / Repair Environment ^(existing venv, Playwright, DB, NANPA^)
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
if "%RUN_CHOICE%"=="10" (popd & exit /b 0)
goto menu

:menu_setup
set "NON_INTERACTIVE=0"
set "SEED_NANPA=1"
call :do_setup
if errorlevel 1 echo [ERROR] Option [9] setup/repair failed. Review errors above.
pause
goto menu

:menu_scraper
call :ensure_venv_for_menu || goto menu
set "FROM_MENU=1"
goto prompt_query

:menu_dashboard
call :ensure_venv_for_menu || goto menu
set "FROM_MENU=1"
goto do_launch_dashboard

:menu_real_world_test
call :ensure_venv_for_menu || goto menu
cls
"%VENV_PY%" -m core.qa_runner
pause
goto menu

:menu_health
call :ensure_venv_for_menu || goto menu
call :do_health_check
pause
goto menu

:menu_tests
call :ensure_venv_for_menu || goto menu
echo [*] Running pytest verification suite...
"%VENV_PY%" -m pytest tests/ -v
pause
goto menu

:menu_reaudit
call :ensure_venv_for_menu || goto menu
cls
echo === RE-AUDIT / UPGRADE EXISTING LEADS ===
echo   [1] Normal Extraction ^(normal^)
echo   [2] 30-Day Test ^(test_30day^)
echo   [0] Back to Main Menu
set "REAUDIT_WS_CHOICE="
set /p "REAUDIT_WS_CHOICE=Select live workspace [1/2/0]: "
if defined REAUDIT_WS_CHOICE set "REAUDIT_WS_CHOICE=!REAUDIT_WS_CHOICE: =!"
if "!REAUDIT_WS_CHOICE!"=="0" goto menu
set "REAUDIT_WS="
if "!REAUDIT_WS_CHOICE!"=="1" set "REAUDIT_WS=normal"
if "!REAUDIT_WS_CHOICE!"=="2" set "REAUDIT_WS=test_30day"
if not defined REAUDIT_WS (
    echo [WARN] Invalid workspace selection.
    pause
    goto menu
)
"%VENV_PY%" -c "from core import auditor, database, workspaces; cfg=database.get_default_config(); ws=workspaces.resolve_workspace('!REAUDIT_WS!', cfg); c=auditor.count_bulk_reaudit_leads(ws['db_path']); print(f'  Workspace: {ws[\"id\"]} ({ws[\"db_path\"]})'); print(f'  Preview -> Eligible: {c[\"eligible\"]} (Sites: {c[\"with_sites\"]}, No-Site: {c[\"no_site\"]}) | Protected Contacted: {c[\"contacted_protected\"]}')"
if errorlevel 1 echo [WARN] Could not load DB preview counts.
set "REAUDIT_LIMIT="
set /p "REAUDIT_LIMIT=Max leads to re-audit (Enter for ALL eligible): "
if defined REAUDIT_LIMIT set "REAUDIT_LIMIT=!REAUDIT_LIMIT: =!"
set "REAUDIT_CONFIRM="
set /p "REAUDIT_CONFIRM=Proceed with bulk re-audit on !REAUDIT_WS!? [Y/n]: "
if defined REAUDIT_CONFIRM set "REAUDIT_CONFIRM=!REAUDIT_CONFIRM: =!"
if /i "!REAUDIT_CONFIRM!"=="N" goto menu
if /i "!REAUDIT_CONFIRM!"=="NO" goto menu
set "REAUDIT_ARGS=--reaudit-all --workspace !REAUDIT_WS!"
if defined REAUDIT_LIMIT if not "!REAUDIT_LIMIT!"=="" set "REAUDIT_ARGS=!REAUDIT_ARGS! --limit !REAUDIT_LIMIT!"
echo [*] Running: python -m core.auditor !REAUDIT_ARGS!
"%VENV_PY%" -m core.auditor !REAUDIT_ARGS!
if errorlevel 1 echo [ERROR] Re-audit exited with code !errorlevel!.
pause
goto menu

:menu_30day_test
call :ensure_venv_for_menu || goto menu
cls
"%VENV_PY%" -m core.test_30day_runner
pause
goto menu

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
"%VENV_PY%" -m pytest tests/ -v
set "EXIT_CODE=!errorlevel!"
popd
exit /b !EXIT_CODE!

:run_reaudit_cli
"%VENV_PY%" -m core.auditor --reaudit-all %REST_ARGS%
set "EXIT_CODE=!errorlevel!"
popd
exit /b !EXIT_CODE!

:prompt_query
cls
echo === LEAD EXTRACTION PIPELINE - NORMAL EXTRACTION ===
set "USER_QUERY="
set /p "USER_QUERY=Search Query (or Enter for config.json default): "
set "USER_CITY="
set /p "USER_CITY=Target City (optional, e.g. Austin TX): "
set "USER_COUNTRY=US"
set /p "USER_COUNTRY=Target Country Code [US]: "
if "!USER_COUNTRY!"=="" set "USER_COUNTRY=US"
set "PIPE_ARGS=--country "!USER_COUNTRY!""
if not "!USER_QUERY!"=="" set "PIPE_ARGS=!PIPE_ARGS! --query "!USER_QUERY!""
if not "!USER_CITY!"=="" set "PIPE_ARGS=!PIPE_ARGS! --location "!USER_CITY!""
"%VENV_PY%" main.py !PIPE_ARGS!
set "PIPE_EXIT=!errorlevel!"
if not "!PIPE_EXIT!"=="0" (
    echo [ERROR] Pipeline exited with code !PIPE_EXIT!.
    pause
)
if "%FROM_MENU%"=="1" goto menu
popd
exit /b !PIPE_EXIT!

:do_launch_dashboard
if not defined DASHBOARD_HOST (
    for /f "usebackq delims=" %%H in (`"%VENV_PY%" -c "import json; c=json.load(open('config.json', encoding='utf-8')); print((c.get('multi_user') or {}).get('host') or '0.0.0.0')" 2^>nul`) do set "DASHBOARD_HOST=%%H"
)
if not defined DASHBOARD_HOST set "DASHBOARD_HOST=0.0.0.0"
if not defined DASHBOARD_PORT (
    for /f "usebackq delims=" %%P in (`"%VENV_PY%" -c "import json; c=json.load(open('config.json', encoding='utf-8')); print((c.get('multi_user') or {}).get('port') or 8000)" 2^>nul`) do set "DASHBOARD_PORT=%%P"
)
if not defined DASHBOARD_PORT set "DASHBOARD_PORT=8000"
set "BROWSER_HOST=%DASHBOARD_HOST%"
if "%BROWSER_HOST%"=="0.0.0.0" set "BROWSER_HOST=127.0.0.1"
cls
echo === UNIFIED DASHBOARD: http://%BROWSER_HOST%:%DASHBOARD_PORT% (bind=%DASHBOARD_HOST%, Ctrl+C to stop) ===
start "" "http://%BROWSER_HOST%:%DASHBOARD_PORT%/" >nul 2>&1
"%VENV_PY%" -c "import os, uvicorn; uvicorn.main(['dashboard:app', '--host', os.environ.get('DASHBOARD_HOST', '0.0.0.0'), '--port', os.environ.get('DASHBOARD_PORT', '8000'), '--reload', '--reload-exclude', 'data/*', '--reload-exclude', '*.db*', '--reload-exclude', 'venv/*', '--reload-exclude', 'tests/*', '--reload-exclude', '.git/*'], standalone_mode=True, windows_expand_args=False)"
set "DASH_EXIT=!errorlevel!"
if not "!DASH_EXIT!"=="0" (echo [ERROR] Dashboard exited with code !DASH_EXIT!. & pause)
if "%FROM_MENU%"=="1" goto menu
popd
exit /b !DASH_EXIT!

:menu_config_wizard
call :ensure_venv_for_menu || goto menu
cls
"%VENV_PY%" scripts\config_and_health.py --wizard
pause
goto menu

:do_health_check
echo [*] Running system, DB, NANPA, API key, SMTP, and Playwright health checks...
"%VENV_PY%" scripts\config_and_health.py --health
exit /b !errorlevel!

:check_venv
if not exist "%VENV_PY%" exit /b 1
if not exist "venv\Scripts\activate.bat" exit /b 1
"%VENV_PY%" -c "import os, pathlib, sys; v=pathlib.Path('venv'); act=pathlib.Path('venv/Scripts/activate.bat').read_text(encoding='utf-8', errors='ignore'); ok=os.path.samefile(sys.prefix, v) and (os.path.normcase(os.path.abspath(v)) in os.path.normcase(act)); import fastapi, uvicorn, jinja2, playwright, PIL, dns; raise SystemExit(0 if ok else 1)" >nul 2>&1
exit /b %errorlevel%

:ensure_venv_for_menu
call :check_venv
if not errorlevel 1 (
    call "venv\Scripts\activate.bat"
    exit /b 0
)
call :prompt_setup_if_missing
exit /b 1

:prompt_setup_if_missing
echo [ERROR] Existing virtual environment 'venv' is missing or incomplete. Run Option [9] ^(or 'run.bat setup'^) to repair dependencies.
exit /b 1

:do_setup
echo === LEAD EXTRACTION PIPELINE - IN-PLACE ENV SETUP ^& REPAIR ===
if not exist "requirements.txt" (echo [ERROR] Missing requirements.txt & exit /b 1)
if not exist "config.json" (echo [ERROR] Missing config.json & exit /b 1)
if not exist "%VENV_PY%" (
    echo [*] Virtual environment 'venv' not found; creating fresh venv at "%VENV_DIR%"...
    where py >nul 2>&1 && (
        py -3 -m venv "%VENV_DIR%"
    ) || (
        python -m venv "%VENV_DIR%"
    )
    if errorlevel 1 (echo [ERROR] Failed to create virtual environment at "%VENV_DIR%". Ensure Python 3 is installed. & exit /b 1)
)
if not exist "%VENV_PY%" (echo [ERROR] Missing "%VENV_PY%" after venv creation. & exit /b 1)
if not exist "venv\Scripts\activate.bat" (echo [ERROR] Missing venv\Scripts\activate.bat & exit /b 1)
"%VENV_PY%" -c "import os, pathlib, sys; v=pathlib.Path('venv'); act=pathlib.Path('venv/Scripts/activate.bat').read_text(encoding='utf-8', errors='ignore'); ok=os.path.samefile(sys.prefix, v) and (os.path.normcase(os.path.abspath(v)) in os.path.normcase(act)); raise SystemExit(0 if ok else 1)" >nul 2>&1
if errorlevel 1 (echo [ERROR] Existing 'venv' points to another directory/device. Repair aborted. & exit /b 1)
"%VENV_PY%" -m pip --version >nul 2>&1
if errorlevel 1 (echo [ERROR] pip is unavailable inside existing 'venv'. Repair aborted. & exit /b 1)

call "venv\Scripts\activate.bat"
echo [*] Upgrading pip and installing requirements.txt...
"%VENV_PY%" -m pip install --upgrade pip --quiet --disable-pip-version-check
if errorlevel 1 echo [WARN] pip self-upgrade failed; continuing with existing pip.
"%VENV_PY%" -m pip install -r requirements.txt --disable-pip-version-check
if errorlevel 1 (echo [ERROR] Failed to install packages from requirements.txt. & exit /b 1)
echo [*] Installing Playwright Chromium browser binary...
"%VENV_PY%" -m playwright install chromium
if errorlevel 1 (echo [ERROR] Failed to install Playwright Chromium. & exit /b 1)

for %%D in ("data\screenshots" "data\backups") do if not exist %%D mkdir %%D >nul 2>&1
if not exist ".env" if exist ".env.example" (copy /Y ".env.example" ".env" >nul & echo [+] Created .env from .env.example.)
echo [*] Initializing SQLite database...
"%VENV_PY%" -c "import json; from core import database; cfg=json.load(open('config.json', encoding='utf-8')); db=cfg.get('app', {}).get('db_path', 'data/lead_pipeline.db'); database.init_db(db); print(f'[+] SQLite database ready: {db}')"
if errorlevel 1 (echo [ERROR] Failed to initialize SQLite database. & exit /b 1)

set "NANPA_FAILED=0"
if "%SEED_NANPA%"=="1" (
    echo [*] Seeding offline FCC/NANPA phone prefix table...
    "%VENV_PY%" scripts\seed_nanpa.py
    if errorlevel 1 (set "NANPA_FAILED=1" & echo [ERROR] NANPA phone prefix seeding FAILED! Check internet/firewall and re-run Option [9].)
)
"%VENV_PY%" -c "import json; from core import database; cfg=json.load(open('config.json', encoding='utf-8')); conn=database.get_connection(cfg.get('app', {}).get('db_path')); n=conn.execute('SELECT COUNT(*) FROM phone_prefixes').fetchone()[0]; conn.close(); print('[WARN] Offline NANPA phone prefix table is empty.' if n == 0 else f'[+] Offline NANPA phone prefix table loaded ({n} prefixes).')"
if "!NANPA_FAILED!"=="1" (echo [ERROR] SETUP FAILED: NANPA seeding failed. Re-run Option [9]. & exit /b 1)
echo [+] SETUP COMPLETED SUCCESSFULLY
exit /b 0
