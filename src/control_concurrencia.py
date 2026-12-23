"""Control de concurrencia: una sola instancia del programador y tope de navegadores simultáneos.

Instancia única: el lock file con PID no basta. Los scripts de reinicio lo borran sin comprobar
que el proceso anterior murió, y entonces conviven varios programadores marcando a los mismos
empleados (en producción llegaron a ser tres a la vez). Aquí la exclusión la da el sistema
operativo (archivo abierto SIN compartir en Windows, flock en POSIX): no se puede saltar borrando
archivos y se libera sola cuando el proceso muere, incluso con un kill o un reinicio del servidor.
Antes era un mutex con nombre global: cualquier cuenta del servidor podía crearlo antes y dejar al
programador legítimo sin arrancar. El archivo guardia vive en src/logs, protegido por la ACL de la
instalación (la misma que protege las credenciales): quien no puede abrirlo no puede ocuparlo.

Cupo de navegadores: cada job abre su propio Chromium. Si coinciden muchos (08:00, 18:00) el
equipo se satura y el login hace timeout; el cupo hace esperar a los demás en vez de fallar.
"""
import contextlib
import logging
import os
import sys
import threading
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

_ERROR_ACCESS_DENIED = 5
_ERROR_SHARING_VIOLATION = 32
_ENABLE_QUICK_EDIT_MODE = 0x0040
_ENABLE_EXTENDED_FLAGS = 0x0080

_recurso_instancia = None  # handle/fd que mantiene la exclusión mientras viva el proceso


class InstanciaYaEnEjecucion(RuntimeError):
    """Otro programador ya tiene la exclusión de instancia única."""


def adquirir_instancia_unica(guard_path: Optional[Path] = None, nombre_mutex: str = "") -> None:
    """Toma la exclusión de instancia única hasta que el proceso termine.

    Lanza InstanciaYaEnEjecucion si otro proceso ya la tiene, y OSError si no se puede usar el archivo guardia
    (p. ej. sin permiso): eso NO es "ya hay un programador" y no debe confundirse con ello.
    `guard_path` es el archivo guardia (no debe borrarse). `nombre_mutex` se conserva solo por compatibilidad:
    ya no se usa ningún mutex.
    """
    global _recurso_instancia
    if guard_path is None:
        raise ValueError("guard_path es obligatorio")
    if sys.platform == "win32":
        _recurso_instancia = _adquirir_archivo_exclusivo_windows(guard_path)
    else:
        _recurso_instancia = _adquirir_flock(guard_path)


def _adquirir_archivo_exclusivo_windows(ruta: Path):
    """Abre el archivo guardia con compartición 0: mientras el handle viva, nadie más puede abrirlo ni borrarlo."""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                     wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel32.CreateFileW.restype = wintypes.HANDLE

    generic_read_write, open_always, atributo_normal = 0xC0000000, 4, 0x80
    Path(ruta).parent.mkdir(parents=True, exist_ok=True)
    handle = kernel32.CreateFileW(str(ruta), generic_read_write, 0, None, open_always, atributo_normal, None)
    if handle in (None, 0, ctypes.c_void_p(-1).value):
        error = ctypes.get_last_error()
        if error == _ERROR_SHARING_VIOLATION:
            raise InstanciaYaEnEjecucion(str(ruta))
        if error == _ERROR_ACCESS_DENIED:
            raise OSError(error, f"Sin permiso para usar el archivo guardia '{ruta}': revisa la ACL de la carpeta "
                                 "(no se asume que ya haya un programador en marcha)")
        raise OSError(error, f"No se pudo abrir el archivo guardia '{ruta}'")
    return handle


def _adquirir_flock(guard_path: Path):
    import fcntl

    guard_path.parent.mkdir(parents=True, exist_ok=True)
    archivo = open(guard_path, "a+")
    try:
        fcntl.flock(archivo, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        archivo.close()
        raise InstanciaYaEnEjecucion(str(guard_path))
    return archivo


_local = threading.local()


@contextlib.contextmanager
def reserva_empleado(directorio: Path, empleado_id: str, espera: float = 0):
    """Exclusión entre procesos, reentrante en el hilo del job. No borrar los guardias."""
    import hashlib
    import time
    clave = hashlib.sha256(empleado_id.encode()).hexdigest()
    ruta = Path(directorio).resolve() / ("persona_" + clave + ".guard")
    if not hasattr(_local, "reservas"):
        _local.reservas = set()
    if ruta in _local.reservas:
        yield
        return
    fin = time.monotonic() + espera
    while True:
        try:
            recurso = (_adquirir_archivo_exclusivo_windows(ruta) if sys.platform == "win32"
                       else _adquirir_flock(ruta))
            break
        except InstanciaYaEnEjecucion:
            restante = fin - time.monotonic()
            if restante <= 0:
                raise
            time.sleep(min(restante, 0.2))
    _local.reservas.add(ruta)
    try:
        yield
    finally:
        _local.reservas.remove(ruta)
        if sys.platform == "win32":
            import ctypes
            ctypes.WinDLL("kernel32").CloseHandle(ctypes.c_void_p(recurso))
        else:
            recurso.close()


def desactivar_seleccion_consola() -> bool:
    """Desactiva la "selección rápida" de la consola de Windows; True si quedó desactivada.

    Con ella activa, un clic dentro de la ventana (título "Seleccionar ...") congela el proceso en
    cuanto intenta escribir en la consola, y un programador congelado no marca. Sin consola
    (proceso redirigido, otro sistema operativo) no hace nada y devuelve False. Nunca lanza.
    """
    if sys.platform != "win32":
        return False
    try:
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetStdHandle.restype = ctypes.c_void_p
        kernel32.GetStdHandle.argtypes = [ctypes.c_ulong]
        kernel32.GetConsoleMode.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
        kernel32.SetConsoleMode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]

        entrada = kernel32.GetStdHandle(ctypes.c_ulong(-10).value)  # STD_INPUT_HANDLE
        modo = ctypes.c_ulong()
        if not entrada or not kernel32.GetConsoleMode(entrada, ctypes.byref(modo)):
            return False
        nuevo = (modo.value & ~_ENABLE_QUICK_EDIT_MODE) | _ENABLE_EXTENDED_FLAGS
        return bool(kernel32.SetConsoleMode(entrada, nuevo))
    except Exception:
        logger.debug("No se pudo desactivar la selección rápida de la consola", exc_info=True)
        return False


def maximo_navegadores_desde_entorno(defecto: int = 3) -> int:
    """Lee GEOVICTORIA_MAX_NAVEGADORES; un valor ausente o inválido usa el defecto."""
    try:
        return max(1, int(os.getenv("GEOVICTORIA_MAX_NAVEGADORES", defecto)))
    except ValueError:
        return defecto


class CupoNavegador:
    """Limita cuántos navegadores corren a la vez dentro del proceso."""

    def __init__(self, maximo: int):
        self.maximo = max(1, maximo)
        self._semaforo = threading.BoundedSemaphore(self.maximo)

    @contextlib.asynccontextmanager
    async def reservar(self, tag: str = ""):
        # Bloquea el hilo en vez de esperar con await: cada job corre su propio asyncio.run en
        # su propio hilo, así que solo se detiene ese job. Un acquire en executor podría
        # perder el cupo si la corrutina se cancela mientras espera.
        if not self._semaforo.acquire(blocking=False):
            logger.info(f"{tag}⏳ Esperando cupo de navegador (máx. {self.maximo} simultáneos)...")
            self._semaforo.acquire()
        try:
            yield
        finally:
            self._semaforo.release()
