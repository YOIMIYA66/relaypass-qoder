@echo off
setlocal
set "NoDefaultCurrentDirectoryInExePath=1"
set "PYTHONUTF8=1"
python -P -X utf8 -m relaypass_qoder.cli %*
exit /b %ERRORLEVEL%
