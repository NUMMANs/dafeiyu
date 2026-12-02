@echo off
setlocal
title CodeBuddy CLI - one-time login
cd /d "%~dp0.."

rem ---------------------------------------------------------------
rem ASCII ONLY. cmd.exe parses .cmd in the OEM codepage (936 on zh-CN),
rem so any UTF-8 Chinese in this file corrupts the parser: rem lines get
rem executed, SET lines get lost and %CBC% ends up empty. Keep it ASCII.
rem Chinese notes live in docs/ and .workbuddy/memory/.
rem ---------------------------------------------------------------

rem WorkBuddy injects ACC_PRODUCT_CONFIG* and CODEBUDDY_FORCE_*_BUNDLE.
rem With them set, the CLI looks for credentials under the workbuddy
rem product identity and reports 401 even right after a successful login.
rem Strip them the same way dsh_worker_runner._CBC_STRIP_ENV_KEYS does.
set "ACC_PRODUCT_CONFIG="
set "ACC_PRODUCT_CONFIG_V2="
set "ACC_PRODUCT_CONFIG_V3="
set "ACC_PRODUCT_CONFIG_PATH="
set "CODEBUDDY_FORCE_LITE_WB_BUNDLE="
set "CODEBUDDY_FORCE_HEADLESS_BUNDLE="

set "CBC=C:\Users\CfLks\.codebuddy-cli\codebuddy.cmd"
if not exist "%CBC%" set "CBC=C:\Users\CfLks\.codebuddy-cli\cbc.cmd"

if not exist "%CBC%" (
  echo [ERROR] CodeBuddy CLI launcher not found. Looked for:
  echo         C:\Users\CfLks\.codebuddy-cli\codebuddy.cmd
  echo         C:\Users\CfLks\.codebuddy-cli\cbc.cmd
  echo         Install it with:
  echo         npm install -g --prefix "C:/Users/CfLks/.codebuddy-cli" @tencent-ai/codebuddy-code
  echo.
  pause
  exit /b 1
)

echo ============================================================
echo  CodeBuddy CLI login helper
echo  launcher: %CBC%
echo  cwd     : %CD%
echo ------------------------------------------------------------
echo  1^) Type   /login      and press Enter
echo  2^) Finish authorization in the browser, then come back
echo  3^) Type   /exit       ^(or press Ctrl+C twice^)
echo ------------------------------------------------------------
echo  ACC_PRODUCT_CONFIG* and CODEBUDDY_FORCE_*_BUNDLE are cleared
echo  for this window only. Nothing outside is changed.
echo ============================================================
echo.

call "%CBC%" %*
set "RC=%ERRORLEVEL%"

rem When called with arguments ^(e.g. -p "hi"^) this is a scripted run:
rem do not block on the verification step below.
if not "%~1"=="" (
  endlocal & exit /b %RC%
)

echo.
echo ============================================================
echo  Verifying credentials (one quick -p call, ~30s)...
echo ============================================================
call "%CBC%" -p "reply with exactly: OK" --output-format json
echo.
echo  ^>^> "OK" above means login is good.
echo  ^>^> 401 / Authentication required means run this again.
echo.
echo [exited]
pause
endlocal
