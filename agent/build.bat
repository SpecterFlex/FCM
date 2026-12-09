@echo off
rem Build CrossMarketAgent.exe (PyInstaller, one file, console).
rem
rem Prerequisites (on the build machine):
rem   * Python 3.9+ on PATH
rem   * pip install pyinstaller
rem
rem Output: dist\CrossMarketAgent.exe
setlocal
cd /d "%~dp0"

python -m PyInstaller --onefile --console --name CrossMarketAgent ^
  --distpath dist --workpath build --specpath build agent.py
if errorlevel 1 (
    echo Build FAILED.
    exit /b 1
)

echo.
echo Built: dist\CrossMarketAgent.exe
endlocal