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
if not exist version.txt (echo 1.0.0-local> version.txt)

pyinstaller --noconfirm --clean --windowed ^
  --name HHAutoApply ^
  --icon icon.ico ^
  --add-data "icon.ico;." ^
  --add-data "version.txt;." ^
  --collect-all playwright ^
  app.py || goto :err

set ISCC="%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe"
if exist %ISCC% (
    %ISCC% installer.iss || goto :err
    echo.
    echo DONE: Output\HHAutoApply-Setup.exe  ^(installer^)
) else (
    echo.
    echo Inno Setup 6 not found - installer skipped. Get it at https://jrsoftware.org/isdl.php
)
echo DONE: dist\HHAutoApply\HHAutoApply.exe  ^(portable folder^)
pause
exit /b 0

:err
echo.
echo BUILD FAILED - see messages above.
pause
exit /b 1
