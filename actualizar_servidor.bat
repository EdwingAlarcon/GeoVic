@echo off
chcp 65001 >nul
REM Actualiza una instalacion existente de GeoVic en el servidor.
REM
REM USO: extraer GeoVic-Portable.zip en una carpeta temporal y dar doble clic a ESTE archivo.
REM Pregunta la carpeta del proyecto instalado (la recuerda: la proxima vez basta con Enter),
REM copia el codigo nuevo encima, limpia restos de versiones anteriores y reinicia el programador
REM y el monitor web (ventana "Monitor GeoVictoria", http://127.0.0.1:8765).
REM
REM Conserva: .env, config\employees.json, config\festivos_adicionales.json, config\novedades.json, config\nombres.json, src\logs, .venv
REM No requiere Administrador: el programador queda en una ventana de TU sesion (navegador visible).

set "TASK=GeoVictoria Programador"

echo.
echo ================================================
echo   ACTUALIZAR GEOVICTORIA (servidor)
echo ================================================
echo.

REM --- Origen: carpeta donde esta este script (el zip extraido) ---
set "SRC=%~dp0"
if "%SRC:~-1%"=="\" set "SRC=%SRC:~0,-1%"

if not exist "%SRC%\src\programador.py" (
    echo [ERROR] No encuentro src\programador.py junto a este script.
    echo         Ejecutalo desde la carpeta donde extrajiste GeoVic-Portable.zip.
    echo.
    pause
    exit /b 1
)

REM --- Destino: carpeta del proyecto instalado (se recuerda la ultima usada: basta con Enter) ---
echo Origen (zip extraido): %SRC%
echo.
set "DESTFILE=%LOCALAPPDATA%\GeoVic\destino.txt"
set "DEFAULT="
if exist "%DESTFILE%" set /p DEFAULT=<"%DESTFILE%"
set "TARGET="
if defined DEFAULT (
    set /p "TARGET=Carpeta del proyecto instalado [%DEFAULT%] - Enter para usarla: "
) else (
    set /p "TARGET=Carpeta del proyecto instalado (ej: C:\GeoVic): "
)
if defined TARGET set "TARGET=%TARGET:"=%"
if not defined TARGET set "TARGET=%DEFAULT%"
if not defined TARGET (
    echo [ERROR] No indicaste ninguna ruta.
    echo.
    pause
    exit /b 1
)
for %%I in ("%TARGET%") do set "TARGET=%%~fI"
if "%TARGET:~-1%"=="\" set "TARGET=%TARGET:~0,-1%"

if /I "%SRC%"=="%TARGET%" (
    echo [ERROR] El origen y el destino son la misma carpeta.
    echo         Extrae el zip en una carpeta temporal y ejecuta el script desde ahi.
    echo.
    pause
    exit /b 1
)
if not exist "%TARGET%\src\programador.py" (
    echo [ERROR] "%TARGET%" no parece un proyecto GeoVic instalado ^(falta src\programador.py^).
    echo         Si es una instalacion nueva, usa setup.bat en lugar de este script.
    echo.
    pause
    exit /b 1
)

if not exist "%LOCALAPPDATA%\GeoVic" mkdir "%LOCALAPPDATA%\GeoVic" >nul 2>&1
>"%DESTFILE%" echo %TARGET%

echo.
echo Destino: %TARGET%
echo Se conservan: .env, config\employees.json, config\festivos_adicionales.json, config\novedades.json, config\nombres.json, src\logs, .venv
echo.
if exist "%TARGET%\.venv\Scripts\python.exe" (
    set "PYTHON=%TARGET%\.venv\Scripts\python.exe"
) else (
    set "PYTHON=python"
    echo       [WARN] No hay .venv en el destino; se usa el Python del sistema
)
REM Validar antes de interrumpir el servicio.
set "ACT=%SRC%\scripts\actualizacion.py"
"%PYTHON%" -I "%ACT%" validar "%TARGET%"
if errorlevel 1 (
    echo [ERROR] Paquete invalido. No se han detenido los procesos.
    pause
    exit /b 1
)
echo [1/5] Cerrando el programador y el monitor en marcha, con sus ventanas...
schtasks /end /tn "%TASK%" >nul 2>&1
REM Se cierran los procesos python Y las ventanas de consola (cmd) que los envuelven: si solo se mata el
REM python, la ventana "cmd /k" queda abierta y vacia y se acumula una mas en cada actualizacion. Tambien
REM las ventanas viejas ya acumuladas y la de "Log en vivo". Solo toca procesos del proyecto (por su linea de
REM comandos); no toca otros python ni este mismo actualizador.
powershell -NoProfile -Command "$yo = $PID; Get-CimInstance Win32_Process | Where-Object { $_.ProcessId -ne $yo -and ( ($_.Name -match '^(python|pythonw|cmd)(\.exe)?$' -and $_.CommandLine -match 'programador\.py|monitor\.py|\\monitor\.bat|\\iniciar_programador\.bat|\\ver_log_en_vivo\.bat') -or ($_.Name -match '^(powershell|pwsh)(\.exe)?$' -and $_.CommandLine -match 'programador_\*\.log') ) } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue; Write-Host ('      cerrado: ' + $_.Name + ' PID ' + $_.ProcessId) }"
ping -n 4 127.0.0.1 >nul
powershell -NoProfile -Command "$ErrorActionPreference='Stop'; if (Get-CimInstance Win32_Process | Where-Object { $_.Name -match '^pythonw?(\.exe)?$' -and $_.CommandLine -match '(programador|monitor)\.py' }) { exit 1 }"
if errorlevel 1 (
    echo [ERROR] No se pudo confirmar la parada. Se cancela la copia.
    pause
    exit /b 1
)
if exist "%TARGET%\src\logs\programador.lock" del /F /Q "%TARGET%\src\logs\programador.lock"

REM Limpieza automatica de la tarea "arranque sin sesion" (S4U) que instalo una version anterior:
REM correria el navegador sin escritorio (no abre ventana) y chocaria con el programador de esta ventana.
schtasks /query /tn "%TASK%" /xml 2>nul | findstr /C:"BootTrigger" >nul
if not errorlevel 1 (
    echo       Quitando la tarea de arranque sin sesion de una version anterior ^(pedira permiso de Administrador^)...
    powershell -NoProfile -Command "Start-Process schtasks -ArgumentList '/delete','/tn','%TASK%','/f' -Verb RunAs -Wait" >nul 2>&1
    schtasks /query /tn "%TASK%" >nul 2>&1
    if not errorlevel 1 echo       [AVISO] No se pudo quitar la tarea. Ejecuta scripts\eliminar_tarea_programada.bat como Administrador.
)
REM Scripts y docs retirados en versiones anteriores. robocopy no borra nada del destino, asi que
REM se eliminan aqui por nombre exacto: sobre todo los que mataban todos los python.exe
REM (detener_todas_instancias, corregir_problema_completo) no deben quedar en el servidor.
for %%F in (
    instalar_tarea_servidor.bat instalar_tarea_servidor.ps1 servicio_programador.bat
    configurar_tarea_windows.bat configurar_tarea_windows.ps1 ejecutar_tarea_programada.bat
    estado_tarea_programada.bat instalar_autoarranque.bat instalar_autoarranque.ps1
    desinstalar_autoarranque.bat detener_tarea_programada.bat detener_todas_instancias.bat
    corregir_problema_completo.bat diagnostico_completo.bat diagnostico_estado.bat
    diagnostico_estado_completo.py verificar_lock_obsoleto.bat verificar_lock_obsoleto.py
    validar_optimizaciones.py prueba_verificacion_estado.py marcar_salida_ahora.py
    instalar_psutil.bat instalar_dependencias.bat iniciar_programador_vigilado.bat
    SOLUCION_HOY.bat habilitar_tareas.bat iniciar_sin_reiniciar.bat
    reiniciar_con_correcciones.bat reiniciar_optimizado.bat ver_estado_detallado.bat
    modo_oculto.bat iniciar_oculto.bat
) do (
    if exist "%TARGET%\scripts\%%F" (
        del /F /Q "%TARGET%\scripts\%%F"
        echo       eliminado scripts\%%F
    )
)
REM El modo oculto se retiro: se borra su marcador para que no quede configuracion muerta.
if exist "%TARGET%\config\modo_oculto.flag" (
    del /F /Q "%TARGET%\config\modo_oculto.flag"
    echo       eliminado config\modo_oculto.flag
)
for %%F in (CONFIGURAR_TAREA_WINDOWS.md INICIAR_SIN_REINICIAR.md INSTALACION.md) do (
    if exist "%TARGET%\docs\%%F" (
        del /F /Q "%TARGET%\docs\%%F"
        echo       eliminado docs\%%F
    )
)
echo       OK

echo [2/5] Copiando codigo...
REM Lista permitida: de config solo selectors.json. Nunca se copian secretos ni logs.
"%PYTHON%" -I "%ACT%" copiar "%TARGET%"
if errorlevel 1 goto :err_copia
echo       OK

echo [3/5] Instalando dependencias...
"%PYTHON%" -m pip install -r "%TARGET%\requirements.txt" --quiet
if errorlevel 1 (
    echo       [WARN] Algunas dependencias no se pudieron instalar.
    echo              Revisa manualmente: "%PYTHON%" -m pip install -r requirements.txt
) else (
    echo       OK
)

echo [4/5] Iniciando el programador y el monitor en ventanas nuevas ^(navegador visible^)...
REM Una ventana de consola por proceso, con el navegador visible en tu sesion. No se crea ninguna Tarea
REM Programada. El monitor abre solo la pagina de monitoreo en el navegador: http://127.0.0.1:8765
start "Programador GeoVictoria" /D "%TARGET%" cmd /k ""%PYTHON%" src\programador.py"
start "Monitor GeoVictoria" /D "%TARGET%" cmd /k ""%PYTHON%" scripts\monitor.py --abrir"
ping -n 8 127.0.0.1 >nul

echo [5/5] Verificando latido y monitor...
"%PYTHON%" -I "%ACT%" latido "%TARGET%"
if errorlevel 1 (
    echo [AVISO] Sin latido activo verificado en 90 s. Revisa el monitor y los logs.
    echo No se restaura automaticamente mientras pueda haber procesos activos.
    pause
    exit /b 1
)
powershell -NoProfile -Command "$ErrorActionPreference='Stop'; if (-not (Get-CimInstance Win32_Process | Where-Object { $_.Name -like 'python*' -and $_.CommandLine -match 'monitor\.py' })) { exit 1 }"
if errorlevel 1 (
    echo [AVISO] Programador activo, monitor no detectado. Revisa scripts\monitor.bat.
    pause
    exit /b 1
)
echo.
echo ================================================
echo   ACTUALIZACION COMPLETADA
echo ================================================
echo.
echo Deja abiertas las ventanas "Programador GeoVictoria" y "Monitor GeoVictoria" ^(puedes minimizarlas, no cerrarlas^).
echo Monitor en vivo ^(con botones para reiniciar/detener^): http://127.0.0.1:8765
echo Verifica con: %TARGET%\scripts\ver_estado.bat
echo.
pause
exit /b 0

:err_copia
echo.
echo [ERROR] Actualizacion detenida. Revisa el resultado de restauracion y el respaldo.
echo El programador no se reinicio. Comprueba el codigo antes de iniciarlo.
pause
exit /b 1
