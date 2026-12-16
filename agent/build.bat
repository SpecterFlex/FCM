@echo off
rem Build CrossMarketAgent.exe (Go, static console executable).
rem
rem Prerequisites (on the build machine):
rem   * Go 1.22+ on PATH (https://go.dev/dl/)
rem
rem Output: dist\CrossMarketAgent.exe
setlocal
cd /d "%~dp0"

set CGO_ENABLED=0
set GOOS=windows
set GOARCH=amd64
if not exist dist mkdir dist
go build -trimpath -ldflags "-s -w" -o dist\CrossMarketAgent.exe .
if errorlevel 1 (
    echo Build FAILED.
    exit /b 1
)

echo.
echo Built: dist\CrossMarketAgent.exe
endlocal
