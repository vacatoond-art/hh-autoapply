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
REM optional: built-in AI model engine (needs Visual Studio C++ build tools to compile)
set CMAKE_ARGS=-DGGML_NATIVE=OFF -DGGML_AVX2=ON -DGGML_FMA=ON -DGGML_F16C=ON
pip install -r requirements-llm.txt || echo llama-cpp-python not installed - built-in AI model will be unavailable
set LLM=
python -c "import llama_cpp" 2>nul && set LLM=--collect-all llama_cpp
if not exist version.txt (echo 1.0.0-local> version.txt)

pyinstaller --noconfirm --clean --windowed ^
  --name HHAutoApply ^
  --icon icon.ico ^
  --add-data "icon.ico;." ^
  --add-data "version.txt;." ^
  --collect-all playwright %LLM% ^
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
