@echo off
REM Schema Diff build script (run on a Windows PC with internet access)
REM
REM Double-click this file to:
REM   1) install the packages listed in requirements.txt (pyodbc, pymysql, cryptography, openpyxl, pyinstaller)
REM   2) build dist\SchemaDiff.exe with pyinstaller
REM   3) copy config.ini into the dist folder too (it must sit next to the exe to be used)
REM
REM After the build finishes, copy dist\SchemaDiff.exe (+ config.ini) to the VDI.
REM
REM NOTE: this file is plain ASCII on purpose (no Korean text) - Windows cmd.exe uses
REM the system's active code page (often CP949 on a Korean Windows install, not UTF-8)
REM to read .bat files, so any non-ASCII text here could show up garbled or even break
REM command parsing depending on the machine's locale. Keeping this script ASCII-only
REM avoids that regardless of the PC's locale settings.

chcp 65001 >nul
setlocal

REM Always run from the folder this .bat file is in (the project root), no matter
REM where it was double-clicked from or what the current directory happens to be.
cd /d "%~dp0"

echo ============================================
echo  Schema Diff build script
echo ============================================
echo.

where python >nul 2>nul
if errorlevel 1 (
    echo [ERROR] python was not found on PATH. Please check your Python installation.
    pause
    exit /b 1
)

echo [1/2] Installing required packages (pip install -r requirements.txt)...
python -m pip install -r requirements.txt
if errorlevel 1 (
    echo.
    echo [ERROR] pip install failed. See the log above for details.
    pause
    exit /b 1
)

echo.
echo [2/2] Building the exe with pyinstaller...
pyinstaller --onefile --console --collect-all openpyxl --hidden-import pymysql main.py --name SchemaDiff
if errorlevel 1 (
    echo.
    echo [ERROR] pyinstaller build failed. See the log above for details.
    pause
    exit /b 1
)

echo.
if exist "dist\SchemaDiff.exe" (
    echo Build finished: dist\SchemaDiff.exe

    if exist "config.ini" (
        copy /y "config.ini" "dist\config.ini" >nul
        echo config.ini was also copied into the dist folder.
    )

    echo.
    echo Copy dist\SchemaDiff.exe (and config.ini) to the VDI to use it there.
) else (
    echo [WARNING] dist\SchemaDiff.exe was not found. Check the log above.
)

echo.
pause
