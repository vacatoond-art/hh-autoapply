@echo off
REM Build HHAutoApply.exe. Requires Python 3.10+ from python.org ("Add python.exe to PATH").
cd /d "%~dp0"

if not exist .venv (
    python -m venv .venv || goto :err
)
call .venv\Scripts\activate.bat

python -m pip install --upgrade pip
pip install -r requirements.txt pyinstaller pillow || goto :err
python make_icon.py || goto :err

pyinstaller --noconfirm --clean --windowed ^
  --name HHAutoApply ^
  --icon icon.ico ^
  --add-data "icon.ico;." ^
  --collect-all playwright ^
  app.py || goto :err

echo.
echo DONE: dist\HHAutoApply\HHAutoApply.exe
echo Copy the whole dist\HHAutoApply folder anywhere you like.
pause
exit /b 0

:err
echo.
echo BUILD FAILED - see messages above.
pause
exit /b 1
