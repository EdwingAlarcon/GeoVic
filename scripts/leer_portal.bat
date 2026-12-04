@echo off
chcp 65001 >nul
REM Lee las horas que guardo el PORTAL (Reportes > Mi Jornada) y las compara con lo que marco el programador.
REM Solo lectura: no marca nada. Ejecutalo EN EL SERVIDOR, fuera del horario de marcajes (p. ej. 18:00).
REM Uso: leer_portal.bat                      (todos los activos, ultimos 7 dias)
REM      leer_portal.bat emp7 emp9            (solo esos)
REM      leer_portal.bat --rango "Últimos 30 dias"

cd /d "%~dp0.."

if exist ".venv\Scripts\python.exe" (
    set "PYTHON=.venv\Scripts\python.exe"
) else (
    set "PYTHON=python"
    echo [WARN] Entorno virtual no encontrado, usando Python del sistema
)

echo ================================================
echo   LEER EL PORTAL Y CONCILIAR (no marca nada)
echo ================================================

%PYTHON% scripts\leer_portal.py %*

echo.
pause
