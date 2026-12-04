"""Vigilante opcional del programador: lo vuelve a arrancar si se detiene SOLO (cierre abrupto, caída del proceso).

Vive en el proceso del monitor y está APAGADO por defecto. Se activa con GEOVICTORIA_AUTOREINICIO=1 o creando el archivo
config/autoreinicio.txt, y solo actúa cuando TODO esto se cumple:
  - el latido (src/logs/latido.json) lleva más de GRACIA_S sin actualizarse (el programador lo escribe cada 20 s);
  - no hay ningún proceso del programador (si hay uno sin latido está colgado: se avisa, no se mata);
  - nadie lo detuvo a propósito: el botón "Detener" del monitor y detener_programador.bat dejan un archivo bandera
    (parada_manual.flag). La bandera solo vale si es MÁS NUEVA que el arranque del último programador, así que un
    arranque posterior (manual o del propio vigilante) la deja sin efecto sin tener que borrarla;
  - no se han hecho ya MAX_POR_HORA reinicios en la última hora (evita un bucle si falla al arrancar).
Cerrar la consola del programador A MANO con el monitor abierto cuenta como caída: se reinicia a los GRACIA_S s. Para
parar a propósito usa "Detener" o detener_programador.bat (o cierra también el monitor).
Cada decisión relevante queda en la bitácora como evento "vigilante".
"""
import os
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

GRACIA_S = 180        # latido más viejo que esto = el programador murió (se escribe cada 20 s)
MAX_POR_HORA = 2
INTERVALO_S = 30
NOMBRE_BANDERA = "parada_manual.flag"
VAR_ENTORNO = "GEOVICTORIA_AUTOREINICIO"


def activo(raiz: Path, entorno=None) -> bool:
    entorno = os.environ if entorno is None else entorno
    return str(entorno.get(VAR_ENTORNO, "")).strip().lower() in ("1", "true", "yes") or (Path(raiz) / "config" / "autoreinicio.txt").exists()


def ruta_bandera(log_dir: Path) -> Path:
    return Path(log_dir) / NOMBRE_BANDERA


def marcar_parada_manual(log_dir: Path) -> None:
    """Deja constancia de que alguien detuvo el programador a propósito. Nunca lanza: parar no debe fallar por esto."""
    try:
        ruta = ruta_bandera(log_dir)
        ruta.parent.mkdir(parents=True, exist_ok=True)
        ruta.touch()
        os.utime(ruta, None)
    except OSError:
        pass


def _fecha(valor) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(str(valor))
    except ValueError:
        return None


def decidir(latido: Optional[Dict], ahora: datetime, procesos: int, bandera_mtime: Optional[float],
            reinicios: List[float], ahora_ts: float) -> Tuple[bool, str]:
    """Decisión pura: (reiniciar, motivo)."""
    ts, inicio = _fecha((latido or {}).get("ts")), _fecha((latido or {}).get("inicio"))
    if ts is None or inicio is None:
        return False, "sin latido previo: no hay con qué comparar"
    edad = (ahora - ts).total_seconds()
    if edad < GRACIA_S:
        return False, "latido reciente"
    if procesos > 0:
        return False, f"hay un proceso del programador sin latido desde hace {edad:.0f} s (¿colgado?): no se toca"
    if bandera_mtime is not None and bandera_mtime >= inicio.timestamp():
        return False, "parada manual"
    if len([t for t in reinicios if ahora_ts - t < 3600]) >= MAX_POR_HORA:
        return False, f"ya hubo {MAX_POR_HORA} reinicios automáticos en la última hora"
    return True, f"sin latido desde hace {edad:.0f} s y sin proceso"


class Vigilante(threading.Thread):
    """Comprueba cada `intervalo` s y reinicia si procede. Todas las dependencias se inyectan (probable sin procesos reales)."""

    def __init__(self, raiz: Path, log_dir: Path, leer_latido: Callable[[], Optional[Dict]], contar_procesos: Callable[[], int],
                 arrancar: Callable[[Path], object], registrar: Callable[..., None], ahora: Callable[[], datetime] = datetime.now,
                 reloj: Callable[[], float] = time.time, intervalo: float = INTERVALO_S):
        super().__init__(daemon=True, name="vigilante")
        self.raiz, self.log_dir, self.intervalo = Path(raiz), Path(log_dir), intervalo
        self._leer_latido, self._contar, self._arrancar, self._registrar = leer_latido, contar_procesos, arrancar, registrar
        self._ahora, self._reloj = ahora, reloj
        self.reinicios: List[float] = []
        self._ultimo_motivo_sin_accion: Optional[str] = None
        self._parar = threading.Event()

    def paso(self) -> Optional[str]:
        """Una comprobación. Devuelve el motivo si reinició, None si no."""
        ruta = ruta_bandera(self.log_dir)
        try:
            mtime = ruta.stat().st_mtime
        except OSError:
            mtime = None
        reiniciar, motivo = decidir(self._leer_latido(), self._ahora(), self._contar(), mtime, self.reinicios, self._reloj())
        if not reiniciar:
            # Solo se deja constancia de lo que merece atención (colgado o tope de reinicios), una vez por motivo
            clave = motivo.split(" desde")[0]
            if ("colgado" in motivo or "reinicios automáticos" in motivo) and clave != self._ultimo_motivo_sin_accion:
                self._ultimo_motivo_sin_accion = clave
                self._registrar("vigilante", accion="sin_accion", motivo=motivo)
            return None
        self._ultimo_motivo_sin_accion = None
        self.reinicios.append(self._reloj())
        try:
            self._arrancar(self.raiz)
            self._registrar("vigilante", accion="reinicio_automatico", motivo=motivo, reinicios_en_la_hora=len(self.reinicios))
        except Exception as e:
            self._registrar("vigilante", accion="fallo_al_reiniciar", motivo=motivo, error=str(e))
        return motivo

    def run(self) -> None:
        while not self._parar.wait(self.intervalo):
            try:
                self.paso()
            except Exception as e:                      # el vigilante nunca debe morir ni tumbar al monitor
                try:
                    self._registrar("vigilante", accion="error", error=str(e))
                except Exception:
                    pass

    def parar(self) -> None:
        self._parar.set()
