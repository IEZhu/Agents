@echo off
REM
REM Agents Repository Initialization Script (Windows)
REM ==================================================
REM This script sets up the development environment after cloning.
REM
REM Usage:
REM   scripts\init_repo.bat [--yes] [--skip-env] [--skip-index] [--skip-mcp]
REM                          [--force-claude-code-mcp]
REM   py -3 scripts\install_instructions.py [--clients codex,claude]
REM     Update only client instructions, without running MCP or dependency setup.
REM
REM Flags:
REM   --yes, -y      Accept hooks, shared daemon and cooperation, and do not ask
REM                  whether to set up sync between machines (also
REM                  AGENTS_ASSUME_YES=1). The other prompts still ask; without a
REM                  console on stdin they take their defaults.
REM   --skip-env     Skip .env file creation (useful if already configured)
REM   --skip-index   Skip embedding model download and index pre-build
REM   --skip-mcp     Skip MCP configuration and also the client instruction updates
REM                  (the routing section in Claude Code's CLAUDE.md and the Codex
REM                  AGENTS.md). With the agents-core Claude Code plugin installed
REM                  and enabled, setup skips only Claude Code's Agents-Core entry.
REM   --force-claude-code-mcp
REM                  Register Agents-Core for Claude Code even when the agents-core
REM                  plugin is installed and enabled (also
REM                  AGENTS_FORCE_CLAUDE_CODE_MCP=1). The plugin's start script does
REM                  not run on Windows, so the check never skips the entry here.
REM   --help         Show this help message
REM
REM AGENTS_BRANCH: a new .env, or one without AGENTS_AUTO_UPDATE_BRANCH, gets this
REM branch as the update branch; an existing .env that names another branch keeps
REM it, with a warning (README, "Update channel").

setlocal enabledelayedexpansion
REM cmd cannot keep a variable from its children, so a GitHub token for sync setup
REM (AGENTS_GITHUB_TOKEN) is cleared before any of them runs and never passed on. On
REM Windows only a separate `python -m src.user_sync setup --from-env` reads it.
set "_SYNC_TOKEN_GIVEN=false"
if defined AGENTS_GITHUB_TOKEN set "_SYNC_TOKEN_GIVEN=true"
set "AGENTS_GITHUB_TOKEN="
chcp 65001 >nul 2>&1

REM Where users should report unexpected script failures (see :fatal_exit at end).
REM Override via AGENTS_ISSUES_URL for divergent forks / GHE mirrors.
set "REPO_URL_ISSUES=https://github.com/IEZhu/Agents/issues"
if defined AGENTS_ISSUES_URL set "REPO_URL_ISSUES=%AGENTS_ISSUES_URL%"

REM ============== ANSI Colors ==============
REM Generate ESC character (0x1B) for ANSI codes (Windows 10+)
REM Using PowerShell to reliably emit the ESC char
for /f %%E in ('powershell -noprofile -command "[char]27"') do set "ESC=%%E"
set "RED=%ESC%[31m"
set "GREEN=%ESC%[32m"
set "YELLOW=%ESC%[33m"
set "BLUE=%ESC%[34m"
set "CYAN=%ESC%[36m"
set "NC=%ESC%[0m"

REM ============== Configuration ==============
set "SCRIPT_DIR=%~dp0"
REM Remove trailing backslash
if "%SCRIPT_DIR:~-1%"=="\" set "SCRIPT_DIR=%SCRIPT_DIR:~0,-1%"
for %%I in ("%SCRIPT_DIR%\..") do set "REPO_ROOT=%%~fI"
set "VENV_PATH=%REPO_ROOT%\.venv"
set "VENV_PYTHON=%VENV_PATH%\Scripts\python.exe"
set "HELPERS=%SCRIPT_DIR%\_helpers"

REM ============== Parse Arguments ==============
set "SKIP_ENV=false"
set "SKIP_INDEX=false"
set "SKIP_MCP=false"
set "SKIP_HOOKS=false"
set "SKIP_READINESS=false"
set "SKIP_THREAD_STATUS=false"
set "SKIP_HUMAN_GATE=false"
set "SKIP_MERGE_GUARD=false"
set "SKIP_DAEMON=false"
set "SKIP_COOPERATION=false"
REM As in init_repo.sh: AGENTS_ASSUME_YES=1, true or yes counts as --yes.
set "ASSUME_YES=false"
if "!AGENTS_ASSUME_YES!"=="1" set "ASSUME_YES=true"
if "!AGENTS_ASSUME_YES!"=="true" set "ASSUME_YES=true"
if "!AGENTS_ASSUME_YES!"=="yes" set "ASSUME_YES=true"

:parse_args
if "%~1"=="" goto :args_done

if /I "%~1"=="--skip-env"    set "SKIP_ENV=true"
if /I "%~1"=="--skip-index"  set "SKIP_INDEX=true"
if /I "%~1"=="--skip-mcp"    set "SKIP_MCP=true"
if /I "%~1"=="--skip-hooks" set "SKIP_HOOKS=true"
if /I "%~1"=="--skip-readiness" set "SKIP_READINESS=true"
if /I "%~1"=="--skip-thread-status" set "SKIP_THREAD_STATUS=true"
if /I "%~1"=="--skip-human-gate" set "SKIP_HUMAN_GATE=true"
if /I "%~1"=="--skip-merge-guard" set "SKIP_MERGE_GUARD=true"
if /I "%~1"=="--skip-daemon" set "SKIP_DAEMON=true"
if /I "%~1"=="--skip-cooperation" set "SKIP_COOPERATION=true"
REM The plugin check (scripts\_helpers\claude_code_plugin.py) reads the variable.
if /I "%~1"=="--force-claude-code-mcp" set "AGENTS_FORCE_CLAUDE_CODE_MCP=1"
if /I "%~1"=="--yes"         set "ASSUME_YES=true"
if /I "%~1"=="-y"            set "ASSUME_YES=true"
if /I "%~1"=="--help" goto :show_help
if /I "%~1"=="-h"     goto :show_help
shift
goto :parse_args

:show_help
echo Agents Repository Initialization Script (Windows)
echo(
echo Usage:
echo   scripts\init_repo.bat [--yes] [--skip-env] [--skip-index] [--skip-mcp]
echo                          [--force-claude-code-mcp]
echo   py -3 scripts\install_instructions.py [--clients codex,claude]
echo     Update only client instructions, without running MCP or dependency setup.
echo(
echo Flags:
echo   --yes, -y      Accept hooks, shared daemon and cooperation; do not ask about sync
echo                  (also AGENTS_ASSUME_YES=1); the other prompts still ask
echo   --skip-env     Skip .env file creation
echo   --skip-index   Skip embedding model download and index pre-build
echo   --skip-mcp     Skip MCP, instructions, hooks, daemon and cooperation
echo   --skip-hooks   Skip hooks; keep daemon and cooperation choices
echo   --skip-readiness / --skip-thread-status / --skip-human-gate / --skip-merge-guard
echo                  Skip one hook option
echo   --skip-daemon / --skip-cooperation  Skip one shared-runtime option
echo   --force-claude-code-mcp
echo                  Register Agents-Core for Claude Code even when the agents-core
echo                  plugin is installed and enabled (AGENTS_FORCE_CLAUDE_CODE_MCP=1)
echo   --help         Show this help message
exit /b 0

:args_done

set "ROUTING_TEMPLATE=%REPO_ROOT%\scripts\templates\routing-protocol-core.md"

REM ============== Pre-flight Checks & Python Selection ==============

echo(
echo %CYAN%===============================%NC%
echo %BLUE%  Pre-flight Checks%NC%
echo %CYAN%===============================%NC%

REM The Python versions that setup accepts. onnxruntime, a required package, decides the newest: it has
REM no source package, so pip fails on a Python it publishes no build for. When it supports the next
REM one, raise the maximum here, in install.sh and in scripts\_helpers\python_bootstrap.sh.
set "PYTHON_MIN_VERSION=3.11"
set "PYTHON_MAX_VERSION=3.14"

set "SELECTED_PYTHON="
set "PY_VER="
set "PYTHON_PROBLEM="
set "PYCHECK=%HELPERS%\check_version.py"
if not exist "%PYCHECK%" goto :no_helpers

REM An activated environment of this installation is no candidate, because setup may have to remove it:
REM take its Scripts directory off this script's own PATH, so that python is the next one there.
for %%E in ("!VIRTUAL_ENV!") do for %%O in ("%VENV_PATH%" "%REPO_ROOT%\.venvs\%%~nxE") do if /i "%%~E"=="%%~O" set "PATH=!PATH:%%~E\Scripts;=!"
REM With one of these set, the py launcher downloads a version that it does not find.
set "PYLAUNCHER_ALLOW_INSTALL="
set "PYLAUNCHER_ALWAYS_INSTALL="

echo   %GREEN%^>%NC% Looking for Python %PYTHON_MIN_VERSION% to %PYTHON_MAX_VERSION%...
REM First the py launcher, from the newest supported version down (:~2 is the part after "3.").
REM `py -3` alone takes the newest Python there is, supported or not, so it comes after them, where
REM it can only name a version that does not fit.
for /l %%V in (%PYTHON_MAX_VERSION:~2%,-1,%PYTHON_MIN_VERSION:~2%) do call :try_python py -3.%%V
for %%P in ("py -3" python python3) do call :try_python %%~P
if not defined PYTHON_PROBLEM set "PYTHON_PROBLEM=none was found that runs"

REM The existing environment. FOR /F invokes cmd /c, which strips the outer quote pair: keep another
REM pair around the complete command so the executable path retains its own quotes. That leaves the
REM paths unquoted for this parser, so they are expanded late: one with a parenthesis cannot end IN.
set "VENV_PY_STATE="
set "VENV_PY_VER=unknown"
if exist "%VENV_PYTHON%" for /f "tokens=1,2" %%A in ('""!VENV_PYTHON!" "!PYCHECK!" %PYTHON_MIN_VERSION% %PYTHON_MAX_VERSION%" 2^>nul') do (
    set "VENV_PY_STATE=%%A"
    set "VENV_PY_VER=%%B"
)

if defined SELECTED_PYTHON goto :python_found
if not "%VENV_PY_STATE%"=="ok" goto :no_python
REM A rerun that keeps a working environment needs no other Python.
echo   %YELLOW%WARNING:%NC% No other usable Python: %PYTHON_PROBLEM%
set SELECTED_PYTHON="%VENV_PYTHON%"
set "PY_VER=%VENV_PY_VER%"
goto :python_found

:try_python
REM Selects the command given as arguments if its Python is supported; otherwise keeps the first reason
REM why none is. A command that is missing or does not run prints nothing.
if defined SELECTED_PYTHON exit /b 0
for /f "tokens=1,2" %%A in ('%* "%PYCHECK%" %PYTHON_MIN_VERSION% %PYTHON_MAX_VERSION% 2^>nul') do (
    if "%%A"=="ok" (
        set "SELECTED_PYTHON=%*"
        set "PY_VER=%%B"
    )
    if "%%A"=="version" if not defined PYTHON_PROBLEM set "PYTHON_PROBLEM=%* is Python %%B, not %PYTHON_MIN_VERSION% to %PYTHON_MAX_VERSION%"
)
exit /b 0

:no_helpers
echo   %RED%x%NC% Setup did not find its own file !PYCHECK!
echo        If the path of this folder has an exclamation mark, which this script cannot read,
echo        rename the folder or move it, then rerun setup.
exit /b 1

:no_python
echo   %RED%x%NC% No usable Python: %PYTHON_PROBLEM%
echo        onnxruntime, a required package, has no build for other versions.
echo        Install Python %PYTHON_MAX_VERSION%; a Python that is already there can stay:
echo          winget install --id Python.Python.%PYTHON_MAX_VERSION% --exact
echo        or download it from https://www.python.org/downloads/windows/
echo        Then open a new terminal and rerun setup.
exit /b 1

:python_found
echo   %GREEN%+%NC% Found suitable Python: %SELECTED_PYTHON% (%PY_VER%)

REM ============== Environment Configuration ==============

echo(
echo %CYAN%===============================%NC%
echo %BLUE%  Environment Configuration%NC%
echo %CYAN%===============================%NC%

set "ENV_FILE=%REPO_ROOT%\.env"
set "ENV_EXAMPLE=%REPO_ROOT%\env.example"

if "%SKIP_ENV%"=="true" (
    echo   %GREEN%^>%NC% Skipping .env configuration --skip-env
    goto :env_done
)

if exist "%ENV_FILE%" goto :env_exists
if exist "%ENV_EXAMPLE%" goto :env_create
echo   %RED%x%NC% env.example not found
goto :env_done

:env_create
echo   %GREEN%^>%NC% Creating .env from env.example...
copy /Y "%ENV_EXAMPLE%" "%ENV_FILE%" >nul
if !errorlevel! neq 0 (
    set "_FATAL_EC=!errorlevel!"
    set "_FATAL_CTX=Failed to create .env from env.example (copy)"
    goto :fatal_exit
)
REM The updaters follow the branch that was installed (AGENTS_BRANCH), not env.example's main (#381).
REM AGENTS_BRANCH is expanded late (delayed expansion), after cmd has parsed quotes and operators.
if defined AGENTS_BRANCH %SELECTED_PYTHON% "%HELPERS%\env_branch.py" "%ENV_FILE%" "!AGENTS_BRANCH!" --created
echo   %GREEN%+%NC% .env created successfully
echo(
echo   %YELLOW%Required configuration:%NC%
echo     * LANGFUSE_PUBLIC_KEY - LangFuse public key (optional)
echo     * LANGFUSE_SECRET_KEY - LangFuse secret key (optional)
echo     * ANTHROPIC_API_KEY   - For document OCR (optional)
echo(
goto :env_done

:env_exists
echo   %YELLOW%WARNING:%NC% .env file already exists
REM A missing update branch is set to AGENTS_BRANCH, another one warned about (#381).
if defined AGENTS_BRANCH %SELECTED_PYTHON% "%HELPERS%\env_branch.py" "%ENV_FILE%" "!AGENTS_BRANCH!"
echo   %GREEN%^>%NC% Checking for missing keys...
%SELECTED_PYTHON% "%HELPERS%\merge_env.py" "%ENV_FILE%" "%ENV_EXAMPLE%"

:env_done

REM ============== Virtual Environment & Dependencies ==============

echo(
echo %CYAN%===============================%NC%
echo %BLUE%  Virtual Environment and Dependencies%NC%
echo %CYAN%===============================%NC%

set "SKIP_INSTALL=false"

REM It stands in the environment from its creation until its packages are complete, so the next setup
REM finishes them even when it keeps the environment.
set "PACKAGES_PENDING=%VENV_PATH%\packages-pending"

if exist "%VENV_PYTHON%" goto :venv_exists
REM Auto-update makes .venv a junction to the active environment in .venvs
REM (src\environments.py). One whose environment is gone would stop venv:
REM rmdir without /S removes a junction, never its target, or an empty directory.
rmdir "%VENV_PATH%" 2>nul
echo   %GREEN%^>%NC% Creating virtual environment using %SELECTED_PYTHON%...
goto :venv_create

:venv_exists
echo   %GREEN%+%NC% Virtual environment exists (%VENV_PY_VER%)
if not defined VENV_PY_STATE echo   %YELLOW%WARNING:%NC% Could not verify existing virtual environment Python version
if "%VENV_PY_STATE%"=="version" echo   %YELLOW%WARNING:%NC% Its Python %VENV_PY_VER% is not %PYTHON_MIN_VERSION% to %PYTHON_MAX_VERSION%
if "%VENV_PY_STATE%"=="ok" if not "%VENV_PY_VER%"=="%PY_VER%" echo   %YELLOW%WARNING:%NC% Venv python version (%VENV_PY_VER%) differs from selected (%PY_VER%)
if not exist "%VENV_PATH%\Scripts\activate.bat" echo   %YELLOW%WARNING:%NC% It is incomplete: an earlier setup stopped while it was being made

echo(
echo   %YELLOW%WARNING:%NC% Do you want to recreate it and reinstall all packages?
set "REPLY=N"
set /p "REPLY=  Reinstall? [y/N]: "
if /I "!REPLY!"=="y" goto :venv_recreate
if not "%VENV_PY_STATE%"=="ok" goto :venv_unsupported
REM venv writes this file last: without it an earlier setup stopped while it made the environment.
if not exist "%VENV_PATH%\Scripts\activate.bat" goto :venv_incomplete
echo   %GREEN%^>%NC% Using existing virtual environment
if exist "%PACKAGES_PENDING%" (
    echo   %YELLOW%WARNING:%NC% An earlier setup did not finish its packages, so this one installs them
) else set "SKIP_INSTALL=true"
goto :venv_activate

:venv_incomplete
echo   %RED%x%NC% Existing virtual environment is incomplete: an earlier setup stopped while it was being made; rerun setup and choose to recreate it
exit /b 1

:venv_unsupported
REM Exit outside a nested block so cmd /c preserves the nonzero process status.
echo   %RED%x%NC% Existing virtual environment requires Python %PYTHON_MIN_VERSION% to %PYTHON_MAX_VERSION%; rerun setup and choose to recreate it
exit /b 1

:venv_recreate
REM The Python that makes the new environment must not be the old one's, which setup takes when no
REM other fits. Exit code 3 means that it is; any other failure also leaves the environment alone.
%SELECTED_PYTHON% -c "import os, sys; sys.exit(3 if os.path.samefile(sys.prefix, sys.argv[1]) else 0)" "%VENV_PATH%"
set "_FATAL_EC=!errorlevel!"
if "!_FATAL_EC!"=="3" (
    echo   %YELLOW%WARNING:%NC% The virtual environment stays: it holds the only usable Python
    goto :no_python
)
if not "!_FATAL_EC!"=="0" (
    set "_FATAL_CTX=Could not check which Python .venv belongs to; nothing was removed"
    goto :fatal_exit
)
set "_FATAL_EC="
echo   %GREEN%^>%NC% Removing existing venv...
REM A junction to the active environment goes without /S, keeping its target in .venvs.
rmdir "%VENV_PATH%" 2>nul
if exist "%VENV_PATH%" rmdir /S /Q "%VENV_PATH%"
echo   %GREEN%^>%NC% Creating fresh virtual environment using %SELECTED_PYTHON%...

:venv_create
%SELECTED_PYTHON% -m venv "%VENV_PATH%"
if !errorlevel! neq 0 (
    set "_FATAL_EC=!errorlevel!"
    set "_FATAL_CTX=Failed to create the virtual environment"
    goto :fatal_exit
)
type nul > "%PACKAGES_PENDING%"

:venv_activate
if not exist "%VENV_PATH%\Scripts\python.exe" (
    set "_FATAL_EC=1"
    set "_FATAL_CTX=Venv python not found after creation: %VENV_PATH%\Scripts\python.exe"
    goto :fatal_exit
)
echo   %GREEN%^>%NC% Activating virtual environment...
call "%VENV_PATH%\Scripts\activate.bat" 2>nul
if errorlevel 1 (
    echo   %YELLOW%WARNING:%NC% Venv activation failed — falling back to absolute paths
) else (
    echo   %GREEN%+%NC% Activated: %VENV_PATH%\Scripts\python.exe
)

if "!SKIP_INSTALL!"=="true" goto :skip_deps

echo(
echo %CYAN%===============================%NC%
echo %BLUE%  Installing Dependencies%NC%
echo %CYAN%===============================%NC%

echo   %GREEN%^>%NC% Upgrading pip...
"%VENV_PATH%\Scripts\python.exe" -c "import pip" 2>nul || "%VENV_PATH%\Scripts\python.exe" -m ensurepip --default-pip >nul 2>nul
"%VENV_PATH%\Scripts\python.exe" -m pip install --upgrade pip
if !errorlevel! neq 0 (
    set "_FATAL_EC=!errorlevel!"
    set "_FATAL_CTX=Failed to upgrade pip"
    goto :fatal_exit
)
echo(

echo   %GREEN%^>%NC% Installing requirements (this may take a few minutes)...
"%VENV_PATH%\Scripts\python.exe" -m pip install -r "%REPO_ROOT%\requirements.txt"
if !errorlevel! neq 0 (
    set "_FATAL_EC=!errorlevel!"
    set "_FATAL_CTX=Failed to install requirements (pip install -r requirements.txt)"
    goto :fatal_exit
)
echo(

del /q "%PACKAGES_PENDING%" 2>nul
echo   %GREEN%+%NC% All dependencies installed

:skip_deps

REM ============== Embedding Model Selection & Pre-indexing ==============

REM An earlier install pinned the default of its time: move it to the current
REM default once (src\model_migration.py); a model chosen after that stays.
REM Runs with --skip-index too, so the server's next start re-embeds.
if exist "%ENV_FILE%" (
    pushd "%REPO_ROOT%"
    "%VENV_PATH%\Scripts\python.exe" -m src.model_migration "%ENV_FILE%"
    if errorlevel 1 echo   %YELLOW%WARNING:%NC% Embedding model migration failed, keeping the configured model
    popd
)

if "%SKIP_INDEX%"=="true" (
    echo(
    echo   %GREEN%^>%NC% Skipping pre-indexing --skip-index
    goto :index_done
)

echo(
echo %CYAN%===============================%NC%
echo %BLUE%  Embedding Model Selection and Pre-indexing%NC%
echo %CYAN%===============================%NC%

REM Check if model is already configured in .env: every assignment form
REM python-dotenv reads (export, quoted key), the last one wins.
set "CURRENT_MODEL="
if exist "%ENV_FILE%" (
    pushd "%REPO_ROOT%"
    for /f "delims=" %%M in ('""%VENV_PATH%\Scripts\python.exe" -m src.model_migration --print-model "%ENV_FILE%"" 2^>nul') do set "CURRENT_MODEL=%%M"
    popd
)

if defined CURRENT_MODEL (
    echo   %GREEN%+%NC% Embedding model already configured: !CURRENT_MODEL!
    goto :model_selected
)

REM One model for every machine: multilingual, ~1.1 GB download, ~0.9 GB loaded.
set "CURRENT_MODEL=microsoft/harrier-oss-v1-270m"

REM Write model to .env
set "_TMPPY=%TEMP%\agents_set_model_%RANDOM%.py"
(
    echo import os, sys
    echo sys.path.insert(0, os.environ['REPO_ROOT']^)
    echo from src.model_migration import GENERATION, GENERATION_KEY
    echo env_path = os.environ['ENV_FILE']
    echo new_model = os.environ['NEW_MODEL']
    echo lines = []
    echo if os.path.exists(env_path^):
    echo     with open(env_path, encoding='utf-8'^) as f:
    echo         lines = [l for l in f.readlines(^) if not l.startswith(('EMBEDDING_MODEL=', GENERATION_KEY + '='^)^)]
    echo if lines and not lines[-1].endswith('\n'^):
    echo     lines[-1] += '\n'
    echo lines.append(f'EMBEDDING_MODEL={new_model}\n'^)
    echo lines.append(f'{GENERATION_KEY}={GENERATION}\n'^)
    echo with open(env_path, 'w', encoding='utf-8'^) as f:
    echo     f.writelines(lines^)
) > "!_TMPPY!"
set "ENV_FILE=%ENV_FILE%"
set "NEW_MODEL=!CURRENT_MODEL!"
"%VENV_PATH%\Scripts\python.exe" "!_TMPPY!"
if !errorlevel! neq 0 (
    set "_FATAL_EC=!errorlevel!"
    set "_FATAL_CTX=Failed to write EMBEDDING_MODEL to .env"
    del /Q "!_TMPPY!" 2>nul
    goto :fatal_exit
)
del /Q "!_TMPPY!" 2>nul
echo   %GREEN%+%NC% Embedding model: !CURRENT_MODEL!

:model_selected

echo   %GREEN%^>%NC% Pre-downloading model and indexing skills/implants...
echo   %GREEN%^>%NC% (the first run downloads about 1.1 GB and then takes several minutes on a slow computer)

set "EMBEDDING_MODEL=!CURRENT_MODEL!"
set "_TMPIDX=%TEMP%\agents_preindex_%RANDOM%.py"
(
    echo import sys, os
    echo sys.path.insert(0, os.environ['REPO_ROOT']^)
    echo os.environ.setdefault('EMBEDDING_MODEL', os.environ.get('EMBEDDING_MODEL', ''^)^)
    echo.
    echo from dotenv import load_dotenv
    echo load_dotenv(os.path.join(os.environ['REPO_ROOT'], '.env'^)^)
    echo.
    echo # 1. Download/cache the embedding model (with corrupt cache recovery^)
    echo from src.engine.embedder import embed_texts, show_progress
    echo MAX_RETRIES = 2
    echo for attempt in range(MAX_RETRIES^):
    echo     try:
    echo         embed_texts(['warmup']^)
    echo         print('Embedding model ready', flush=True^)
    echo         break
    echo     except Exception as e:
    echo         if attempt ^< MAX_RETRIES - 1:
    echo             print(f'Model load failed: {e}', flush=True^)
    echo             print('Clearing corrupted model cache and retrying...', flush=True^)
    echo             from src.engine.embedder import clear_model_cache, reset_model
    echo             clear_model_cache(os.environ.get('EMBEDDING_MODEL', ''^)^)
    echo             reset_model(^)
    echo         else:
    echo             raise
    echo.
    echo # 2. Pre-index skills and implants
    echo print('Indexing skills...', flush=True^)
    echo show_progress('skills'^)
    echo from src.engine.skills import SkillRetriever
    echo sr = SkillRetriever(^)
    echo print(f'Skills indexed: {sr.store.count(^)} entries', flush=True^)
    echo.
    echo print('Indexing implants...', flush=True^)
    echo show_progress('implants'^)
    echo from src.engine.implants import ImplantRetriever
    echo ir = ImplantRetriever(^)
    echo print(f'Implants indexed: {ir.store.count(^)} entries', flush=True^)
) > "!_TMPIDX!"
set "REPO_ROOT=%REPO_ROOT%"
"%VENV_PATH%\Scripts\python.exe" "!_TMPIDX!"
if !errorlevel! equ 0 (
    echo   %GREEN%+%NC% Embedding model cached, skills and implants indexed
) else (
    echo   %YELLOW%WARNING:%NC% Pre-indexing failed - it will run on first MCP server start
)
del /Q "!_TMPIDX!" 2>nul

:index_done

REM ============== MCP Environment Detection & Configuration ==============

echo(
echo %CYAN%===============================%NC%
echo %BLUE%  MCP Environment Detection and Configuration%NC%
echo %CYAN%===============================%NC%

set "PYTHON_ABS=%VENV_PATH%\Scripts\python.exe"
set "SERVER_ABS=%REPO_ROOT%\src\server.py"

REM Count agents, skills, implants
set "AGENTS_BASE=%REPO_ROOT%\agents"
if not exist "%AGENTS_BASE%" (
    echo   %RED%x%NC% Agents directory not found
    goto :agents_count_done
)
echo   %GREEN%+%NC% Agents directory found: %AGENTS_BASE%
for /f %%N in ('"%PYTHON_ABS%" -c "import os,glob;p=os.environ.get('AGENTS_BASE','');print(len(glob.glob(os.path.join(p,'**','system_prompt.mdc'),recursive=True)))"') do echo     * %CYAN%%%N%NC% agents
for /f %%N in ('"%PYTHON_ABS%" -c "import os,glob;p=os.environ.get('REPO_ROOT','');print(len(glob.glob(os.path.join(p,'skills','*.mdc'))))"') do echo     * %CYAN%%%N%NC% skills
for /f %%N in ('"%PYTHON_ABS%" -c "import os,glob;p=os.environ.get('REPO_ROOT','');print(len(glob.glob(os.path.join(p,'implants','*.mdc'))))"') do echo     * %CYAN%%%N%NC% implants
:agents_count_done

if "%SKIP_MCP%"=="true" (
    echo   %GREEN%^>%NC% Skipping MCP configuration --skip-mcp
    goto :mcp_done
)

set "CONFIGURED_ENVS="
set "CLAUDE_CODE_PLUGIN=false"

echo(
echo   %GREEN%^>%NC% Detecting IDE environments...
echo(

REM Resolve the same effective client paths used by migration and audit.
REM Capture literal exclamation marks before restoring runtime expansion.
setlocal DisableDelayedExpansion
set "MCP_SETTINGS_FILE="
set "CLAUDE_DESKTOP_CONFIG="
set "CLAUDE_CODE_DIR="
set "CLAUDE_CODE_MCP="
set "CLAUDE_CODE_SETTINGS="
set "ANTIGRAVITY_CONFIG="
for /f "tokens=1,* delims==" %%K in ('""%PYTHON_ABS%" "%HELPERS%\client_config_paths.py""') do set "%%K=%%L"
if not defined MCP_SETTINGS_FILE (
    endlocal
    set "_FATAL_EC=1"
    set "_FATAL_CTX=Failed to resolve MCP_SETTINGS_FILE"
    goto :fatal_exit
)
if not defined CLAUDE_DESKTOP_CONFIG (
    endlocal
    set "_FATAL_EC=1"
    set "_FATAL_CTX=Failed to resolve CLAUDE_DESKTOP_CONFIG"
    goto :fatal_exit
)
if not defined CLAUDE_CODE_DIR (
    endlocal
    set "_FATAL_EC=1"
    set "_FATAL_CTX=Failed to resolve CLAUDE_CODE_DIR"
    goto :fatal_exit
)
if not defined CLAUDE_CODE_MCP (
    endlocal
    set "_FATAL_EC=1"
    set "_FATAL_CTX=Failed to resolve CLAUDE_CODE_MCP"
    goto :fatal_exit
)
if not defined CLAUDE_CODE_SETTINGS (
    endlocal
    set "_FATAL_EC=1"
    set "_FATAL_CTX=Failed to resolve CLAUDE_CODE_SETTINGS"
    goto :fatal_exit
)
if not defined ANTIGRAVITY_CONFIG (
    endlocal
    set "_FATAL_EC=1"
    set "_FATAL_CTX=Failed to resolve ANTIGRAVITY_CONFIG"
    goto :fatal_exit
)
for %%I in ("%MCP_SETTINGS_FILE%") do set "CURSOR_DIR=%%~dpI"
for %%I in ("%CLAUDE_DESKTOP_CONFIG%") do set "CLAUDE_DESKTOP_DIR=%%~dpI"
for %%I in ("%ANTIGRAVITY_CONFIG%") do set "ANTIGRAVITY_DIR=%%~dpI"
setlocal EnableDelayedExpansion

REM --- Detect Cursor ---
set "CURSOR_DETECTED=false"
if defined AGENTS_CURSOR_MCP_CONFIG set "CURSOR_DETECTED=true"
if exist "!CURSOR_DIR!" set "CURSOR_DETECTED=true"
if not "!CURSOR_DETECTED!"=="true" (
    echo   %GREEN%^>%NC% Cursor IDE not detected
    goto :detect_claude_desktop
)
echo   %GREEN%+%NC% Cursor IDE detected

:detect_claude_desktop
REM --- Detect Claude Desktop ---
set "CLAUDE_DESKTOP_DETECTED=false"
if defined AGENTS_CLAUDE_DESKTOP_CONFIG set "CLAUDE_DESKTOP_DETECTED=true"
if exist "!CLAUDE_DESKTOP_DIR!" set "CLAUDE_DESKTOP_DETECTED=true"
if not "!CLAUDE_DESKTOP_DETECTED!"=="true" (
    echo   %GREEN%^>%NC% Claude Desktop not detected
    goto :detect_claude_code
)
echo   %GREEN%+%NC% Claude Desktop detected

:detect_claude_code
REM --- Detect Claude Code ---
set "CLAUDE_CODE_DETECTED=false"
REM Tracks whether the routing section was successfully injected into Claude Code's
REM global CLAUDE.md — gates the final fallback "LLM Instructions Block".
set "CLAUDE_MD_CONFIGURED=false"
where claude >nul 2>&1
if !errorlevel! equ 0 set "CLAUDE_CODE_DETECTED=true"
if defined CLAUDE_CONFIG_DIR set "CLAUDE_CODE_DETECTED=true"
if exist "!CLAUDE_CODE_MCP!" set "CLAUDE_CODE_DETECTED=true"
if exist "!CLAUDE_CODE_DIR!" set "CLAUDE_CODE_DETECTED=true"

if "!CLAUDE_CODE_DETECTED!"=="true" (
    echo   %GREEN%+%NC% Claude Code detected
) else if "!CLAUDE_DESKTOP_DETECTED!"=="true" (
    REM The desktop app's Code tab runs Claude Code with this profile (#231).
    set "CLAUDE_CODE_DETECTED=true"
    echo   %GREEN%+%NC% Claude Code not installed; configuring it for the Code tab of Claude Desktop
) else (
    echo   %GREEN%^>%NC% Claude Code not detected
)

REM --- Detect Antigravity ---
set "ANTIGRAVITY_DETECTED=false"
if defined AGENTS_ANTIGRAVITY_MCP_CONFIG set "ANTIGRAVITY_DETECTED=true"
if exist "!ANTIGRAVITY_DIR!" set "ANTIGRAVITY_DETECTED=true"
where agy >nul 2>&1
if !errorlevel! equ 0 set "ANTIGRAVITY_DETECTED=true"
if "!ANTIGRAVITY_DETECTED!"=="true" (
    echo   %GREEN%+%NC% Antigravity detected
) else (
    echo   %GREEN%^>%NC% Antigravity not detected
)

echo(

REM --- Configure Cursor ---
if not "!CURSOR_DETECTED!"=="true" goto :skip_cursor
echo   %GREEN%^>%NC% Configuring Cursor MCP...
if not exist "!CURSOR_DIR!" mkdir "!CURSOR_DIR!"
if not exist "!MCP_SETTINGS_FILE!" echo { "mcpServers": {} } > "!MCP_SETTINGS_FILE!"

REM Backup before modifying
"%PYTHON_ABS%" "%HELPERS%\backup_file.py" "!MCP_SETTINGS_FILE!" >nul
if !errorlevel! neq 0 (
    echo   %RED%x%NC% Failed to back up Cursor config; leaving it unchanged
    goto :skip_cursor
)

"%PYTHON_ABS%" "%HELPERS%\inject_mcp.py" "!MCP_SETTINGS_FILE!" "%PYTHON_ABS%" "%SERVER_ABS%"
if !errorlevel! equ 0 (
    echo   %GREEN%+%NC% Agents-Core added to Cursor mcp.json
    set "CONFIGURED_ENVS=!CONFIGURED_ENVS! Cursor"
) else (
    echo   %RED%x%NC% Failed to update Cursor mcp.json
)
:skip_cursor

REM --- Configure Claude Desktop ---
if not "!CLAUDE_DESKTOP_DETECTED!"=="true" goto :skip_claude_desktop
echo   %GREEN%^>%NC% Configuring Claude Desktop MCP...
if not exist "!CLAUDE_DESKTOP_DIR!" mkdir "!CLAUDE_DESKTOP_DIR!"
if not exist "!CLAUDE_DESKTOP_CONFIG!" echo {} > "!CLAUDE_DESKTOP_CONFIG!"

REM Backup before modifying
"%PYTHON_ABS%" "%HELPERS%\backup_file.py" "!CLAUDE_DESKTOP_CONFIG!" >nul
if !errorlevel! neq 0 (
    echo   %RED%x%NC% Failed to back up Claude Desktop config; leaving it unchanged
    goto :skip_claude_desktop
)

REM Its own name, which Claude Code denies below: the app injects its servers into the Code-tab
REM sessions it launches, and those must use Claude Code's per-project Agents-Core (#231).
"%PYTHON_ABS%" "%HELPERS%\inject_mcp.py" "!CLAUDE_DESKTOP_CONFIG!" "%PYTHON_ABS%" "%SERVER_ABS%" --desktop
if !errorlevel! equ 0 (
    echo   %GREEN%+%NC% Agents-Core-Desktop added to Claude Desktop config
    set "CONFIGURED_ENVS=!CONFIGURED_ENVS! Claude-Desktop"
) else (
    echo   %RED%x%NC% Failed to update Claude Desktop config
)
:skip_claude_desktop

REM --- Configure Claude Code ---
if not "!CLAUDE_CODE_DETECTED!"=="true" goto :skip_claude_code
if not exist "!CLAUDE_CODE_DIR!" mkdir "!CLAUDE_CODE_DIR!"

REM 1. MCP server in the selected profile's user-scope registry, unless the agents-core
REM    plugin is installed and enabled and starts its own server (#367).
set "CLAUDE_CODE_PLUGIN=false"
set "_PLUGIN_REASON="
for /f "delims=" %%R in ('""%PYTHON_ABS%" "%HELPERS%\claude_code_plugin.py" 2^>nul"') do set "_PLUGIN_REASON=%%R"
if defined _PLUGIN_REASON (
    set "CLAUDE_CODE_PLUGIN=true"
    echo   %GREEN%^>%NC% Skipping the Claude Code MCP entry: !_PLUGIN_REASON!
    goto :claude_code_mcp_done
)
echo   %GREEN%^>%NC% Configuring Claude Code MCP (!CLAUDE_CODE_MCP!)...
if not exist "!CLAUDE_CODE_MCP!" echo {} > "!CLAUDE_CODE_MCP!"

REM Backup before modifying
"%PYTHON_ABS%" "%HELPERS%\backup_file.py" "!CLAUDE_CODE_MCP!" >nul
if !errorlevel! neq 0 (
    echo   %RED%x%NC% Failed to back up Claude Code config; leaving it unchanged
    goto :skip_claude_code
)

"%PYTHON_ABS%" "%HELPERS%\inject_mcp.py" "!CLAUDE_CODE_MCP!" "%PYTHON_ABS%" "%SERVER_ABS%"
if !errorlevel! equ 0 (
    echo   %GREEN%+%NC% Agents-Core added to Claude Code !CLAUDE_CODE_MCP!
    set "CONFIGURED_ENVS=!CONFIGURED_ENVS! Claude-Code"
) else (
    echo   %RED%x%NC% Failed to update Claude Code config
)
:claude_code_mcp_done
REM The desktop app's entry stays out of Claude Code, its Code tab included (#231).
set "_DESKTOP_DENIED=false"
if "!CLAUDE_DESKTOP_DETECTED!"=="true" (
    if exist "!CLAUDE_CODE_SETTINGS!" (
        "%PYTHON_ABS%" "%HELPERS%\backup_file.py" "!CLAUDE_CODE_SETTINGS!" >nul
        if !errorlevel! neq 0 (
            echo   %RED%x%NC% Failed to back up Claude Code settings; leaving them unchanged
            goto :skip_claude_code
        )
    )
    "%PYTHON_ABS%" "%HELPERS%\deny_desktop_mcp.py" "!CLAUDE_CODE_SETTINGS!" >nul
    if !errorlevel! equ 0 (
        set "_DESKTOP_DENIED=true"
        echo   %GREEN%+%NC% Agents-Core-Desktop denied in Claude Code !CLAUDE_CODE_SETTINGS!
    ) else (
        echo   %RED%x%NC% Failed to deny Agents-Core-Desktop in Claude Code settings
    )
)

REM 2. Global CLAUDE.md with routing instructions
set "CLAUDE_CODE_MD=!CLAUDE_CODE_DIR!\CLAUDE.md"
set "CLAUDE_MD_SRC=%ROUTING_TEMPLATE%"

echo(
echo   %CYAN%Agents-Core wants to add routing instructions to:%NC%
echo     !CLAUDE_CODE_MD!
echo(
REM Default to Y so an empty Enter (or an inherited env var) doesn't flip the
REM decision — set /p leaves the variable unchanged on empty input.
set "_ALLOW_MD=Y"
set /p "_ALLOW_MD=  Allow? [Y/n]: "
REM Accept any input starting with n/N as denial ("n", "no", "NO", "No", etc.).
if /i "!_ALLOW_MD:~0,1!"=="n" (
    echo   %YELLOW%WARNING:%NC% Skipped CLAUDE.md injection — instructions will be printed at the end
    goto :skip_claude_code
)

if not exist "%CLAUDE_MD_SRC%" (
    echo   %YELLOW%WARNING:%NC% Template not found at %CLAUDE_MD_SRC%, skipping
    goto :skip_claude_code
)

"%PYTHON_ABS%" "%HELPERS%\inject_claude_md.py" "!CLAUDE_CODE_MD!" "%CLAUDE_MD_SRC%"
if !errorlevel! equ 0 (
    echo   %GREEN%+%NC% Global CLAUDE.md configured
    set "CLAUDE_MD_CONFIGURED=true"
) else (
    echo   %RED%x%NC% Failed to configure CLAUDE.md
)
REM Windows never created routing memory. Migrate an existing known file only.
if "!CLAUDE_MD_CONFIGURED!"=="true" (
    "%PYTHON_ABS%" "%HELPERS%\migrate_routing_memory.py" "!CLAUDE_CODE_DIR!\memory" --existing-only
    if !errorlevel! neq 0 echo   %RED%x%NC% Memory migration failed; inspect !CLAUDE_CODE_DIR!\memory manually
    echo   Check project instructions and memory for conflicting unconditional route_and_load requirements.
    echo   User-edited reminders and unrelated project memory are preserved.
)
:skip_claude_code

REM --- Configure Antigravity ---
if not "!ANTIGRAVITY_DETECTED!"=="true" goto :skip_antigravity
echo   %GREEN%^>%NC% Configuring Antigravity MCP (!ANTIGRAVITY_CONFIG!)...
if not exist "!ANTIGRAVITY_DIR!" mkdir "!ANTIGRAVITY_DIR!"

REM Preserve the existing file before the helper updates only the managed entry.
if exist "!ANTIGRAVITY_CONFIG!" (
    "%PYTHON_ABS%" "%HELPERS%\backup_file.py" "!ANTIGRAVITY_CONFIG!" >nul
    if !errorlevel! neq 0 (
        echo   %RED%x%NC% Failed to back up Antigravity config; leaving it unchanged
        goto :skip_antigravity
    )
)
"%PYTHON_ABS%" "%HELPERS%\inject_mcp.py" "!ANTIGRAVITY_CONFIG!" "%PYTHON_ABS%" "%SERVER_ABS%"
if !errorlevel! equ 0 (
    "%PYTHON_ABS%" "%HELPERS%\install_antigravity_workspace.py" "%PYTHON_ABS%" "%SERVER_ABS%" "!ANTIGRAVITY_CONFIG!"
    if !errorlevel! neq 0 exit /b 1
    echo   %GREEN%+%NC% Agents-Core added to Antigravity config
    set "CONFIGURED_ENVS=!CONFIGURED_ENVS! Antigravity"
) else (
    echo   %RED%x%NC% Failed to update Antigravity config
)
:skip_antigravity

REM --- Configure Codex instructions ---
REM Instructions and MCP use the same detected Codex profile.
echo   %GREEN%^>%NC% Checking Codex global instructions...
"%PYTHON_ABS%" "%HELPERS%\install_codex_instructions.py" "%ROUTING_TEMPLATE%"
if !errorlevel! neq 0 echo   %RED%x%NC% Failed to configure Codex instructions - inspect the reported path

"%PYTHON_ABS%" "%HELPERS%\install_codex_mcp.py" "%PYTHON_ABS%" "%SERVER_ABS%"
set "CODEX_MCP_STATUS=!errorlevel!"
if "!CODEX_MCP_STATUS!"=="0" set "CONFIGURED_ENVS=!CONFIGURED_ENVS! Codex"
if not "!CODEX_MCP_STATUS!"=="0" if not "!CODEX_MCP_STATUS!"=="2" (
    echo   %RED%x%NC% Failed to configure Codex MCP
    exit /b 1
)

"%PYTHON_ABS%" "%HELPERS%\ensure_workspace_bindings.py" "%SERVER_ABS%"
if !errorlevel! neq 0 exit /b 1

REM --- MCP Summary ---
echo(
if defined CONFIGURED_ENVS (
    echo   %GREEN%+%NC% MCP configured for:%CONFIGURED_ENVS%
) else (
    echo   %YELLOW%WARNING:%NC% No MCP client registrations were configured
    echo   %GREEN%^>%NC% You can configure MCP manually later
)
if "!CLAUDE_CODE_PLUGIN!"=="true" echo   %GREEN%+%NC% Claude Code: served by the agents-core plugin, no separate Agents-Core entry

REM Claude Desktop (its Code tab included) also reads the Claude Code registry.
set "_BOTH_CLIENTS=false"
echo !CONFIGURED_ENVS! | findstr /C:"Claude-Desktop" >nul 2>&1
if not errorlevel 1 (
    echo !CONFIGURED_ENVS! | findstr /C:"Claude-Code" >nul 2>&1
    if not errorlevel 1 set "_BOTH_CLIENTS=true"
)
if "!_BOTH_CLIENTS!"=="true" call :note_desktop_registration

:mcp_done

REM ============== Client Lifecycle Hooks ==============
set "SETUP_OPTIONS_FAILED=false"
if "!SKIP_MCP!"=="true" goto :hooks_done
set "_HOOK_FLAGS="
if "!ASSUME_YES!"=="true" set "_HOOK_FLAGS=!_HOOK_FLAGS! --yes"
if "!SKIP_HOOKS!"=="true" set "_HOOK_FLAGS=!_HOOK_FLAGS! --skip-hooks"
if "!SKIP_DAEMON!"=="true" set "_HOOK_FLAGS=!_HOOK_FLAGS! --skip-daemon"
if "!SKIP_COOPERATION!"=="true" set "_HOOK_FLAGS=!_HOOK_FLAGS! --skip-cooperation"
if "!AGENTS_FORCE_CLAUDE_CODE_MCP!"=="1" set "_HOOK_FLAGS=!_HOOK_FLAGS! --force-claude-code-mcp"
if "!SKIP_READINESS!"=="true" set "_HOOK_FLAGS=!_HOOK_FLAGS! --skip-readiness"
if "!SKIP_THREAD_STATUS!"=="true" set "_HOOK_FLAGS=!_HOOK_FLAGS! --skip-thread-status"
if "!SKIP_HUMAN_GATE!"=="true" set "_HOOK_FLAGS=!_HOOK_FLAGS! --skip-human-gate"
if "!SKIP_MERGE_GUARD!"=="true" set "_HOOK_FLAGS=!_HOOK_FLAGS! --skip-merge-guard"
"%PYTHON_ABS%" "%REPO_ROOT%\scripts\install_setup_options.py" !_HOOK_FLAGS!
if errorlevel 1 (
    set "SETUP_OPTIONS_FAILED=true"
    echo   %YELLOW%WARNING:%NC% Some setup options failed; continuing to sync, summary and health checks.
)
:hooks_done

REM ============== Sync Between Machines ==============
REM The personal library gets local Git version history on every installation,
REM including --yes and offline, then can sync through a private remote
REM (docs\user-sync.md). The step is src\user_sync\installer.py, as in init_repo.sh:
REM with a terminal and without --yes it asks once about remote sync; --yes never
REM asks; AGENTS_USER_SYNC_REPO or AGENTS_USER_SYNC_REMOTE in the environment (never
REM from .env) set sync up without a question, without the GitHub token here. Managed
REM Git history is migrated and reused; foreign repositories stay untouched. A
REM failure here never fails the remaining setup.

echo(
echo %CYAN%===============================%NC%
echo %BLUE%  Sync Between Machines%NC%
echo %CYAN%===============================%NC%
set "_SYNC_FLAG="
if "!ASSUME_YES!"=="true" set "_SYNC_FLAG=--yes"
if "!_SYNC_TOKEN_GIVEN!"=="true" echo   AGENTS_GITHUB_TOKEN is not used here: on Windows only a separate `python -m src.user_sync setup --from-env` reads it. See docs\user-sync.md
pushd "%REPO_ROOT%"
"%PYTHON_ABS%" -m src.user_sync installer !_SYNC_FLAG!
if errorlevel 1 echo   %YELLOW%WARNING:%NC% The sync step did not finish; setup continues. See docs\user-sync.md
popd

REM ============== Final Summary ==============

echo(
echo %CYAN%===============================%NC%
if "!SETUP_OPTIONS_FAILED!"=="true" (
    echo %YELLOW%  Initialization finished with setup warnings%NC%
) else (
    echo %BLUE%  Initialization Complete%NC%
)
echo %CYAN%===============================%NC%
echo(
echo   %GREEN%Next steps:%NC%
echo(
echo   1. Configure API keys in .env (if you haven't yet):
echo      %CYAN%notepad %ENV_FILE%%NC%
echo(

if defined CONFIGURED_ENVS (
    echo !CONFIGURED_ENVS! | findstr /C:"Cursor" >nul 2>&1 && echo   2. Restart Cursor IDE to activate MCP servers && echo(
    echo !CONFIGURED_ENVS! | findstr /C:"Claude-Desktop" >nul 2>&1 && echo   3. Restart Claude Desktop to activate MCP servers && echo(
    echo !CONFIGURED_ENVS! | findstr /C:"Claude-Code" >nul 2>&1 && echo   4. Claude Code is configured globally - start it in any directory: && echo      %CYAN%claude%NC% && echo(
    echo !CONFIGURED_ENVS! | findstr /C:"Antigravity" >nul 2>&1 && echo   5. Restart Antigravity to activate MCP servers && echo(
)

echo   Test with a command:
echo      %CYAN%/route%NC% - check available agents
echo(

REM ============== Health Check ==============
REM Check for missing, empty, or placeholder ANTHROPIC_API_KEY (strip quotes/comments)
set "_API_KEY_OK=false"
if exist "%ENV_FILE%" (
    for /f "tokens=1,* delims==" %%A in ('findstr /B /L "ANTHROPIC_API_KEY=" "%ENV_FILE%" 2^>nul') do (
        set "_API_VAL=%%B"
        if defined _API_VAL (
            REM Strip quotes and inline comments
            set "_API_VAL=!_API_VAL:"=!"
            for /f "tokens=1 delims=#" %%X in ("!_API_VAL!") do set "_API_VAL=%%X"
            for /l %%i in (1,1,5) do if "!_API_VAL:~-1!"==" " set "_API_VAL=!_API_VAL:~0,-1!"
            if defined _API_VAL if not "!_API_VAL!"=="sk-ant-..." set "_API_KEY_OK=true"
        )
    )
)
if "!_API_KEY_OK!"=="false" echo   %YELLOW%WARNING:%NC% ANTHROPIC_API_KEY not configured - document OCR will be unavailable

echo   Project memory and history are linked automatically from the client folder:
echo      Empty folders are supported. For an optional overview, call %CYAN%describe_repo()%NC%.
echo      It loads an existing overview or asks the model to prepare one for the repo's CLAUDE.md
echo      (managed section -- not the global %%USERPROFILE%%\.claude\CLAUDE.md^).
echo      If MCP sampling is unavailable it returns %CYAN%status="needs_summary"%NC%
echo      and you finalize the write with %CYAN%write_repo_summary(...)%NC%.
echo      History is appended to history.md each turn via log_interaction(...) (called by Claude per the routing protocol).
echo(

REM Sync between machines: its state, background sync and how to turn either on
REM (src\user_sync\installer.py).
pushd "%REPO_ROOT%"
"%PYTHON_ABS%" -m src.user_sync installer --summary 2>nul
popd

REM ============== LLM Instructions Block ==============
REM Printed only as a fallback — when the routing section could not be injected
REM into Claude Code's global CLAUDE.md (Claude Code not detected, consent denied,
REM template missing, or injection failed). When injection succeeded, the user
REM already has these instructions in place and does not need to paste them manually.
set "TEMPLATE_FILE=%ROUTING_TEMPLATE%"
if not "!CLAUDE_MD_CONFIGURED!"=="true" if exist "%TEMPLATE_FILE%" (
    echo %CYAN%=========================================%NC%
    echo(
    echo   %GREEN%Add the following block to your LLM's instruction file%NC%
    echo   (CLAUDE.md for Claude, .cursorrules for Cursor, etc.^).
    echo   %YELLOW%Keep the BEGIN/END marker lines intact%NC% so a later script
    echo   run can replace the section instead of appending a duplicate.
    echo(
    echo %CYAN%-----------------------------------------%NC%
    REM Markers must match scripts\_helpers\inject_claude_md.py (MARKER_BEGIN/MARKER_END).
    echo # ^>^>^> Agents-Core Routing Protocol (managed by init_repo) ^>^>^>
    echo(
    type "%TEMPLATE_FILE%"
    echo(
    echo # ^<^<^< Agents-Core Routing Protocol (managed by init_repo) ^<^<^<
    echo %CYAN%-----------------------------------------%NC%
    echo(
)

REM ============== Setup Option Result ==============
if "!SETUP_OPTIONS_FAILED!"=="true" (
    echo   %YELLOW%WARNING:%NC% Setup finished with failed options. Completed steps were retained; fix the reported problem and rerun.
    exit /b 1
)
echo %GREEN%Happy coding%NC%
echo(
exit /b 0

REM ============== Fatal Error Handler ==============
REM Reachable only via `goto :fatal_exit`. Normal completion falls through
REM `exit /b 0` above and never reaches this label.
:fatal_exit
if not defined _FATAL_EC  set "_FATAL_EC=1"
if not defined _FATAL_CTX set "_FATAL_CTX=unknown failure"
echo(
echo %RED%================================================================%NC%
echo %RED%  FATAL: init_repo.bat aborted unexpectedly%NC%
echo %RED%================================================================%NC%
echo(
echo   Exit code : !_FATAL_EC!
echo   Context   : !_FATAL_CTX!
echo(
echo   %CYAN%Please open an issue:%NC% %REPO_URL_ISSUES%/new
echo(
echo   Copy/paste into the issue form:
echo(
echo   -- Title --
echo   [init_repo.bat] !_FATAL_CTX! (exit !_FATAL_EC!)
echo(
echo   -- Body --
echo   ### Environment
for /f "tokens=*" %%V in ('ver') do echo   - Windows: %%V
if defined SELECTED_PYTHON echo   - Python: !SELECTED_PYTHON! ^(!PY_VER!^)
echo(
echo   ### Failure
echo   - Exit code: !_FATAL_EC!
echo   - Context: !_FATAL_CTX!
echo(
echo   ### How to reproduce
echo   ^<steps -- flags passed, context^>
echo(
echo   ### Logs
echo   ^<paste the last ~50 lines of output above^>
echo(
exit /b !_FATAL_EC!

goto :eof

:note_desktop_registration
if not "!_DESKTOP_DENIED!"=="true" (
    echo   %YELLOW%WARNING:%NC% Claude Code does not deny Agents-Core-Desktop, so a Code-tab session of the
    echo     desktop app can reach the app's shared server, started outside any project. Add
    echo     mcp__Agents-Core-Desktop__* to permissions.deny in !CLAUDE_CODE_SETTINGS!.
    goto :eof
)
echo   %GREEN%^>%NC% Claude Desktop runs Agents-Core-Desktop for its chats, outside any project.
echo     Claude Code denies it, so a Code-tab session of the app uses Claude Code's own
echo     Agents-Core for its project instead of the app's shared server. Each still starts
echo     its own process: raise MCP_TIMEOUT ^(milliseconds^) for Claude Code if a start is slow.
goto :eof
