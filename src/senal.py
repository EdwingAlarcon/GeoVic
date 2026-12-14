"""Señal de vida hacia un servicio EXTERNO ("dead man's switch", p. ej. Healthchecks.io).

Si el servidor se reinicia y nadie inicia sesión no corre nada de GeoVic, así que ningún aviso puede salir de él:
el programador envía una petición vacía cada INTERVALO_S y es el servicio externo el que avisa cuando deja de llegar.

Está APAGADA hasta que exista config/ping_url.txt (o la variable GEOVICTORIA_PING_URL) con una URL https. La URL
es un secreto: no se versiona, no se exporta y no se escribe en los logs. No se envía ningún dato (ni nombres ni
horarios). Para probarla: python src/senal.py
"""
import os
import ssl
import threading
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional, Tuple

VAR_ENTORNO = "GEOVICTORIA_PING_URL"
NOMBRE_ARCHIVO = "ping_url.txt"
INTERVALO_S = 120
TIMEOUT_S = 10
FALLO_ESPERA_S = 300     # separación mínima entre dos avisos de fallo
TICK_MAXIMO_S = 120      # el scheduler marca un tick cada 20 s
ARRANQUE_MAXIMO_S = 900  # al arrancar revisa pendientes antes de activar el scheduler


def diagnosticar(raiz: Path, entorno=None) -> Tuple[Optional[str], Optional[str]]:
    """Devuelve (url, problema). Sin URL y sin problema = la señal está apagada a propósito (no hay archivo).

    `problema` nunca contiene la URL, solo dice qué está mal: una URL mal escrita no debe apagar en silencio
    el aviso externo.
    """
    entorno = os.environ if entorno is None else entorno
    origen = f"la variable {VAR_ENTORNO}"
    url = str(entorno.get(VAR_ENTORNO, "")).strip()
    if not url:
        origen = f"config/{NOMBRE_ARCHIVO}"
        try:
            url = (Path(raiz) / "config" / NOMBRE_ARCHIVO).read_text(encoding="utf-8-sig").strip()
        except FileNotFoundError:
            return None, None
        except (OSError, UnicodeError):
            return None, f"no se pudo leer {origen}"
        if not url:
            return None, f"{origen} está vacío"
    if not url.startswith("https://"):
        return None, f"{origen} no contiene una URL que empiece por https://"
    return url, None


def leer_url(raiz: Path, entorno=None) -> Optional[str]:
    return diagnosticar(raiz, entorno)[0]


def programador_sano(fase: str, ultimo_tick: Optional[str], inicio: str, ahora: datetime) -> bool:
    """Un proceso vivo no basta: si el scheduler está colgado hay que dejar de enviar para que salte el aviso."""
    referencia, maximo = (ultimo_tick, TICK_MAXIMO_S) if fase == "activo" else (inicio, ARRANQUE_MAXIMO_S)
    if not referencia:
        return False
    return (ahora - datetime.fromisoformat(referencia)).total_seconds() < maximo


def _contexto_tls() -> ssl.SSLContext:
    """truststore valida con el motor de Windows: en el servidor, Python solo no completa la cadena del certificado."""
    try:
        import truststore
        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except ImportError:
        return ssl.create_default_context()


def enviar(url: str, abrir: Callable = urllib.request.urlopen) -> Optional[str]:
    """Envía una señal. Devuelve None si llegó, o el tipo de error (sin la URL). Nunca lanza."""
    try:
        with abrir(url, timeout=TIMEOUT_S, context=_contexto_tls()):
            return None
    except Exception as e:
        codigo = getattr(e, "code", None)
        causa = getattr(e, "reason", None)
        detalle = codigo or (type(causa).__name__ if isinstance(causa, BaseException) else None)
        return f"{type(e).__name__} ({detalle})" if detalle else type(e).__name__


def url_fallo(url: str) -> str:
    """Dirección de "fallo" de un check de Healthchecks: la misma URL con /fail (sin query ni barra final)."""
    return url.split("?")[0].rstrip("/") + "/fail"


_bloqueo_fallo = threading.Lock()
_ultimo_fallo: Optional[float] = None


def avisar_fallo(url: str, enviar_fn: Callable[[str], Optional[str]] = enviar,
                 ahora: Callable[[], float] = time.monotonic) -> Optional[str]:
    """Marca el check como FALLIDO en el servicio externo: un marcaje no se pudo completar ni con reintentos.

    El servicio manda su aviso de inmediato, sin esperar los 15 min de gracia. La señal de vida normal vuelve a
    ponerlo en verde en el siguiente latido (<=2 min), así que llega un aviso de caída y otro de recuperación.
    No envía ningún dato (ni nombre ni horario): el detalle está en el monitor. Como mucho una vez cada
    FALLO_ESPERA_S, para que varios fallos seguidos (p. ej. el portal caído) no inunden. Devuelve el tipo de
    error o None. Nunca lanza.
    """
    global _ultimo_fallo
    try:
        with _bloqueo_fallo:
            ahora_s = ahora()
            if _ultimo_fallo is not None and ahora_s - _ultimo_fallo < FALLO_ESPERA_S:
                return None
            _ultimo_fallo = ahora_s
        return enviar_fn(url_fallo(url))
    except Exception as e:
        return type(e).__name__


def avisar_fallo_en_hilo(url: str) -> None:
    """Igual que avisar_fallo pero sin bloquear al que llama (una red lenta no debe retrasar un marcaje)."""
    threading.Thread(target=avisar_fallo, args=(url,), name="senal-fallo", daemon=True).start()


class Emisor(threading.Thread):
    """Hilo propio: una red lenta no debe retrasar el latido local ni ningún marcaje."""

    def __init__(self, url: str, sano: Callable[[], bool], avisar: Callable[[bool, str], None],
                 enviar_fn: Callable[[str], Optional[str]] = enviar, intervalo: float = INTERVALO_S):
        super().__init__(daemon=True, name="senal")
        self.url, self.intervalo = url, intervalo
        self._sano, self._avisar, self._enviar = sano, avisar, enviar_fn
        self._ultimo_ok: Optional[bool] = None

    def paso(self) -> None:
        if not self._sano():
            return
        error = self._enviar(self.url)
        ok = error is None
        if ok != self._ultimo_ok:  # solo los cambios, para no llenar el log
            self._ultimo_ok = ok
            self._avisar(ok, error or "")

    def run(self) -> None:
        espera = threading.Event()
        while True:
            try:
                self.paso()
            except Exception:  # la señal nunca debe tumbar nada
                pass
            espera.wait(self.intervalo)


def main() -> int:
    url = leer_url(Path(__file__).resolve().parent.parent)
    if not url:
        print(f"No hay URL: crea config\\{NOMBRE_ARCHIVO} con la dirección https de tu check (una sola línea).")
        return 1
    error = enviar(url)
    print("Señal enviada correctamente." if error is None else f"No se pudo enviar la señal: {error}")
    return 0 if error is None else 1


if __name__ == "__main__":
    raise SystemExit(main())
