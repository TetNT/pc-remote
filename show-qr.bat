@echo off
rem Opens the PC Remote QR code in your browser (the server must be running).
for /f %%p in ('powershell -NoProfile -Command "(Get-Content '%~dp0config.json' | ConvertFrom-Json).port"') do set PORT=%%p
start "" "http://127.0.0.1:%PORT%/qr"
