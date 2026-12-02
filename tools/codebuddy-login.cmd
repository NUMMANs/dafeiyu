@echo off
chcp 65001 >nul
title CodeBuddy CLI - one-time login
cd /d "%~dp0.."

set "CBC=C:\Users\CfLks\.codebuddy-cli\codebuddy.cmd"

rem 2026-12-02: 在 WorkBuddy 里唤起窗口时会继承桌面端注入的 ACC_PRODUCT_CONFIG*
rem 与 CODEBUDDY_FORCE_*_BUNDLE，CLI 会按 workbuddy 产品身份去找凭证，导致
rem 「明明登录过还是 401」。这里先清干净，登录态才落默认产品（codebuddy.cn），
rem 与 dsh_worker_runner._CBC_STRIP_ENV_KEYS 的剥法保持一致。
set "ACC_PRODUCT_CONFIG="
set "ACC_PRODUCT_CONFIG_V2="
set "ACC_PRODUCT_CONFIG_V3="
set "ACC_PRODUCT_CONFIG_PATH="
set "CODEBUDDY_FORCE_LITE_WB_BUNDLE="
set "CODEBUDDY_FORCE_HEADLESS_BUNDLE="

if not exist "%CBC%" (
  echo [ERROR] Official CodeBuddy CLI not found at:
  echo         %CBC%
  echo         Install it first:
  echo         npm install -g --prefix "C:/Users/CfLks/.codebuddy-cli" @tencent-ai/codebuddy-code
  pause
  exit /b 1
)

echo ============================================================
echo  CodeBuddy CLI login helper
echo ------------------------------------------------------------
echo  1) Type  /login  and press Enter
echo  2) Finish authorization in the browser, it returns here
echo  3) Back here, type  /exit  (or Ctrl+C twice)
echo ============================================================
echo.

call "%CBC%" %*

echo.
echo ============================================================
echo  Verifying credentials (one quick -p call)...
echo ============================================================
call "%CBC%" -p "reply with exactly: OK" --output-format json
echo.
echo  ^>^> If you see "OK" above, login is good.
echo  ^>^> If you see 401 / Authentication required, run this again.
echo.
echo [exited]
pause
