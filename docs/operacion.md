# Operación y actualización de GeoVic

## Antes de desplegar

1. Conserva el check actual de disponibilidad en `config/ping_url.txt`. El programador solo envía ahí la señal de vida.
2. Crea un **segundo check** para incidencias en Healthchecks. Activa su integración de correo, prueba la entrega y guarda la URL base HTTPS, sin sufijos ni parámetros, en `config/ping_incidencias.txt` en el servidor. También admite `GEOVICTORIA_INCIDENCIAS_URL`. No compartas las URL ni las incluyas en el paquete. Si falta el segundo check, los fallos quedan registrados localmente y el monitor lo advierte.
3. Comprueba que el monitor tenga token. Las acciones de revisión y cierre requieren acceso local autenticado. Si no existe, usa `python scripts/monitor.py --crear-token` en el servidor antes de iniciar el monitor.
4. Instala desde una carpeta de actualización independiente, fuera de los turnos y sus verificaciones. Usa el paquete completo. La interfaz ahora necesita los tres archivos de `scripts/monitor_web/`.
5. Confirma una instancia, latido reciente, tick del scheduler y ambos checks. Si el equipo se reinicia, alguien debe iniciar sesión en Windows.

## Incidencias

La primera incidencia abierta pone el segundo check en fallo. Las siguientes se agrupan bajo el mismo estado externo. Mientras quede alguna abierta, se renueva el fallo cada dos minutos. El cierre de la última genera la recuperación. El segundo check también puede caer por ausencia de señales si el proceso se detiene. Consulta el monitor para distinguir las causas.

En **Incidencias**, pulsa **Revisar**, comprueba lo sucedido en el portal y elige verificado, corregido o descartado. Pulsa **Resolver** para cerrar el caso. Estas acciones solo actualizan el seguimiento. No escriben en el portal. Una incidencia inconclusa tras dos consultas requiere comprobación manual.

La base local `src/logs/incidencias.sqlite3` contiene identificadores, motivos, fechas de apertura, revisión y cierre, y la cola de cambios de estado. Protege la carpeta con las mismas ACL que los registros. No borres la base al reiniciar. Los reintentos de entrega son ordenados, con esperas de 5 a 120 segundos. Tras una interrupción se pueden repetir peticiones o entregar transiciones antiguas. La entrega HTTP no garantiza la recepción del correo. La página muestra todos los pendientes y los últimos 20 casos cerrados.

## Opciones de ejecución

- `GEOVICTORIA_SANDBOX=1` solicita explícitamente el sandbox de Playwright. Validar en una consola nueva del servidor con un único login autorizado y visible mediante `scripts\probar_login.bat`. La validación previa a este cambio no acreditaba el aislamiento. El panel muestra la opción solicitada, no una inspección del navegador.
- `GEOVICTORIA_CONCILIACION_DIARIA=1` habilita la lectura de Mi Jornada a las 19:00 de Bogotá, excepto domingos y festivos. Revisa que ese horario sea adecuado. Omite ausentes, empleados ocupados y horarios cercanos a marcajes. No corrige marcas. La opción está apagada de forma predeterminada.
- Las variables deben existir en el entorno que lanza los procesos. Reinicia programador y monitor fuera de los turnos después de cambiar la configuración.
- En **Historial**, las estadísticas y el CSV usan los eventos disponibles. El porcentaje se calcula sobre los intentos verificados, incluidas las consultas inconclusas en el denominador. Los eventos antiguos sin ID se cuentan por consulta.

## Actualización y recuperación

`actualizar_servidor.bat` valida los archivos requeridos y la sintaxis Python antes de detener los procesos. El instalador guarda el código reemplazado y el manifiesto en `.geovic-respaldos/<fecha-hora>/`. Comprueba el contenido copiado con SHA-256. La huella de paquete que aparece en el monitor identifica el último paquete verificado y no acredita la autenticidad del origen. La configuración propia, los logs y el entorno virtual quedan fuera del respaldo de código.

Si la copia o la verificación falla, intenta revertir los archivos ya aplicados y deja el servicio detenido. Si la restauración queda incompleta, consulta los nombres indicados y el manifiesto. Ante un corte de energía o un fallo posterior de dependencias o arranque, comprueba los procesos antes de restaurar. Con ambos detenidos, recupera los archivos reemplazados desde el respaldo y revisa la lista de nuevos antes de retirarlos. No sustituyas datos de producción. Comprueba las dependencias y reinicia una sola vez. El control de arranque espera hasta 90 segundos, un arranque lento puede necesitar más tiempo.

## Desarrollo

Ejecuta la suite con `python -m pytest -q`. El ensayo prolongado `python tests/e2e_portal_falso.py` usa un portal local con datos ficticios. La verificación del índice Git con `python scripts/verificar_secretos.py` detecta archivos privados y algunos patrones conocidos. El hook de `.githooks/` es opcional. El flujo de GitHub Actions también verifica el índice, ejecuta las pruebas en Windows y audita las dependencias.
