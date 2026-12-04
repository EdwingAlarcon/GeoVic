@echo off
chcp 65001 >nul
REM Busca DONDE muestra el portal la hora de los marcajes (solo lectura: no marca nada).
REM Uso: explorar_horas_portal.bat emp7            (por id o parte del nombre)
REM      explorar_horas_portal.bat emp7 --captura  (ademas guarda una captura de pantalla)
REM Ejecutalo EN EL SERVIDOR y envia el archivo src\logs\exploracion_horas_*.json que genera.

cd /d "%~dp0.."

if exist ".venv\Scripts\python.exe" (
    set "PYTHON=.venv\Scripts\python.exe"
) else (
    set "PYTHON=python"
    echo [WARN] Entorno virtual no encontrado, usando Python del sistema
)

echo ================================================
echo   EXPLORAR HORAS EN EL PORTAL (no marca nada)
echo ================================================

%PYTHON% scripts\explorar_horas_portal.py %*

echo.
pause
