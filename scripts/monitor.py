#!/usr/bin/env python3
"""
Monitor web del programador de GeoVictoria: lectura, más botones para iniciar, detener y reiniciar
el programador (solo desde el propio servidor y nunca en mitad de un marcaje sin confirmación).

Uso:
  python scripts/monitor.py                                  # http://127.0.0.1:8765, solo este equipo
  python scripts/monitor.py --abrir                          # además abre el navegador
  python scripts/monitor.py --host 0.0.0.0 --token CLAVE     # accesible por la red, protegido por token
                                                             # (entra con http://SERVIDOR:8765/?t=CLAVE)
  python scripts/monitor.py --crear-token                    # guarda un token en config/monitor_token.txt

Token (opcional en local, obligatorio en red): --token, o la variable GEOVICTORIA_MONITOR_TOKEN, o el archivo
config/monitor_token.txt (en este orden). Con token, "estar en el servidor" ya no basta para detener o reiniciar
el programador: otra cuenta con sesión en el servidor necesita además la clave. Mejor en archivo que en --token,
porque la línea de comandos de un proceso la pueden leer otras cuentas.

Lee archivos (registros, bitácora, latido, alertas) y no abre el portal ni envía usuarios o
contraseñas (los empleados se reducen a id, nombre, activo y horario). Lo único que escribe son
config/nombres.json (nombres completos editados aquí) y
config/novedades.json (vacaciones, desactivar, retiro; sin credenciales), y solo desde este equipo.
Las alertas son locales: banda roja, título de la pestaña y, si lo activas, un sonido en esta página.
"""
import argparse
import hmac
import json
import os
import secrets
import sys
import threading
import time
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Dict, List, Optional
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).parent.parent))

from src import bitacora, conciliacion, control_programador, credenciales, historial, nombres, novedades, vigilante
from src import empleados as empleados_mod
from src.control_concurrencia import desactivar_seleccion_consola
from src import diagnostico_login as dl
from src import estado_monitor
from src.festivos_colombia import es_festivo

PUERTO = 8765
_LOCALES = ("127.0.0.1", "localhost", "::1")


# --- Lectura de datos (todo solo lectura) ------------------------------------

def contar_instancias() -> Optional[int]:
    """Instancias del programador (el lanzador del venv y su intérprete cuentan como una)."""
    try:
        import psutil
    except ImportError:
        return None
    procesos = {}
    usuario = control_programador.usuario_actual()  # un señuelo de otra cuenta no cuenta como instancia
    for p in psutil.process_iter(["pid", "ppid", "name", "cmdline", "username"]):
        try:
            if control_programador._es_programador(p, usuario=usuario):
                procesos[p.info["pid"]] = p.info["ppid"]
        except Exception:
            continue
    return sum(1 for ppid in procesos.values() if ppid not in procesos)


def oyentes_ajenos(puerto: int, conexiones=None, propio: Optional[int] = None) -> List[int]:
    """PIDs de OTROS procesos que escuchan en `puerto` (-1 si no se conoce el PID).

    En Windows, otra cuenta del servidor puede ocupar 127.0.0.1:8765 antes de que arranque el monitor (SO_REUSEADDR
    permite el doble enlace) y quedarse con las peticiones, token incluido, de quien abre la página. Mejor negarse a
    arrancar que seguir. Con `conexiones` se prueba sin red; si psutil no puede listar, devuelve [] (no se sabe).
    """
    propio = os.getpid() if propio is None else propio
    if conexiones is None:
        try:
            import psutil
            conexiones = psutil.net_connections(kind="tcp")
        except Exception:
            return []
    ajenos = []
    for c in conexiones:
        try:
            if c.status == "LISTEN" and c.laddr and c.laddr.port == puerto and c.pid != propio:
                ajenos.append(c.pid if c.pid is not None else -1)
        except Exception:
            continue
    return sorted(set(ajenos))


def _sin_credenciales(empleados: List[Dict]) -> List[Dict]:
    """Solo lo necesario para el monitor: jamás usuario ni contraseña."""
    return [{"id": e.get("id"), "nombre": e.get("nombre"), "activo": e.get("activo", True),
             "horario": e.get("horario") or {}, "ausencias": e.get("ausencias") or []} for e in empleados]


_ULTIMO_BUENO: Dict[str, Dict] = {}


def _leer_registros(empleados: List[Dict]) -> Dict[str, Dict]:
    """El programador escribe el registro sin atomicidad: si se lee a mitad de escritura el JSON queda
    truncado. Se reintenta y, si sigue ilegible, se conserva la última lectura válida (así un registro
    a medio escribir no se confunde con "sin marcaje" ni dispara una alarma falsa)."""
    registros = {}
    for e in empleados:
        ruta = bitacora.LOG_DIR / ("registro_ejecuciones.json" if e["id"] == "default" else f"registro_{e['id']}.json")
        for _ in range(3):
            try:
                _ULTIMO_BUENO[e["id"]] = json.loads(ruta.read_text(encoding="utf-8"))
                break
            except FileNotFoundError:
                _ULTIMO_BUENO[e["id"]] = {}
                break
            except (OSError, ValueError):
                time.sleep(0.05)
        registros[e["id"]] = _ULTIMO_BUENO.get(e["id"], {})
    return registros


def _leer_alertas_hoy(hoy_iso: str) -> List[Dict]:
    alertas = []
    try:
        with open(bitacora.LOG_DIR / "alertas.log", "r", encoding="utf-8", errors="replace") as f:
            for linea in f:
                partes = [p.strip() for p in linea.split("|")]
                if len(partes) >= 4 and partes[0].startswith(hoy_iso):
                    alertas.append({"ts": partes[0], "nombre": partes[2], "tipo": partes[3]})
    except OSError:
        pass
    return alertas


def _ruta_novedades(ruta_empleados: Optional[Path]) -> Path:
    """config/novedades.json, junto al employees.json en uso (en los tests, uno temporal)."""
    return novedades.ruta_novedades(ruta_empleados or empleados_mod.EMPLOYEES_FILE)


def _ruta_nombres(ruta_empleados: Optional[Path]) -> Path:
    """config/nombres.json, junto al employees.json en uso (en los tests, uno temporal)."""
    return nombres.ruta_nombres(ruta_empleados or empleados_mod.EMPLOYEES_FILE)


def _notas_reemplazo(todos: List[Dict], hoy) -> Dict[str, str]:
    """Texto por empleado: "reemplaza a Ana (01/12 → 05/12)" y "cubierto por Pedro (…)" mientras no termine."""
    ids = [e.get("id") for e in todos]
    nombres = {e.get("id"): e.get("nombre") for e in todos}
    notas: Dict[str, str] = {}
    for e in todos:
        r = empleados_mod.reemplazo_de(e, ids)
        if not r or "invalido" in r or r["hasta"] < hoy:
            continue
        rango = f"{r['desde'].strftime('%d/%m/%Y')} → {r['hasta'].strftime('%d/%m/%Y')}"
        notas[e.get("id")] = f"reemplaza a {nombres.get(r['cubre_a'])} ({rango})"
        notas[r["cubre_a"]] = f"cubierto por {e.get('nombre')} ({rango})"
    return notas


def leer_estado(ruta_empleados: Optional[Path] = None, ahora: Optional[datetime] = None) -> Dict:
    """Lee los archivos y calcula el estado del día. Nunca lanza por datos faltantes."""
    ahora = ahora or datetime.now()
    try:
        crudos = dl.leer_empleados(ruta_empleados) if ruta_empleados else dl.leer_empleados()
    except (ValueError, OSError) as e:
        return {"error": f"No se pudo leer la lista de empleados: {e}"}
    # Nombres completos editados desde el monitor: sustituyen al de employees.json (solo es una etiqueta).
    mapa_nombres, error_nom = nombres.leer(_ruta_nombres(ruta_empleados))
    originales = {e.get("id"): e.get("nombre") for e in crudos if e.get("id") in mapa_nombres}
    crudos = nombres.aplicar(crudos, mapa_nombres)
    # Reemplazos temporales: horario de quien cubren + ausencias deducidas (fuera de periodo / cubierto)
    empleados = _sin_credenciales(empleados_mod.resolver_reemplazos(crudos))
    hoy = ahora.date()
    lista_nov, error_nov = novedades.leer(_ruta_novedades(ruta_empleados))
    # Las novedades del monitor cuentan como ausencias: así "Ausentes hoy", VENCIDA y "Marcar pendientes"
    # las respetan igual que las escritas a mano en employees.json.
    con_novedades = [novedades.combinar(e, lista_nov) for e in empleados]
    registros = _leer_registros(empleados)
    estado = estado_monitor.calcular_estado(
        ahora, con_novedades, registros,
        bitacora.leer_eventos(ahora.strftime("%Y%m%d")), bitacora.leer_latido(),
        alertas_hoy=_leer_alertas_hoy(hoy.isoformat()), instancias=contar_instancias(),
        festivo=es_festivo(hoy),
    )
    notas = _notas_reemplazo(crudos, hoy)
    for fila in estado.get("empleados", []):
        fila["novedades"] = novedades.vigentes_o_futuras(lista_nov, fila.get("id"), hoy)
        fila["reemplazo"] = notas.get(fila.get("id"))
        fila["nombre_original"] = originales.get(fila.get("id"))   # solo si su nombre fue editado aquí
    if error_nom:
        estado["mensajes"].append({"nivel": "aviso", "texto": f"{error_nom}. No se pueden editar nombres hasta corregirlo."})
        if estado.get("nivel") == "ok":
            estado["nivel"] = "aviso"
    for emp_mal, motivo in empleados_mod.reemplazos_invalidos(crudos):
        estado["mensajes"].append({"nivel": "aviso", "texto": f"{emp_mal.get('nombre')}: reemplazo mal configurado "
                                                               f"en employees.json ({motivo}); no se le marca"})
        if estado.get("nivel") == "ok":
            estado["nivel"] = "aviso"
    # Marcajes de HOY que se apartan de lo habitual de su empleado (p. ej. un arranque tardío que marcó una hora después)
    raras = historial.marcas_raras_de(historial.construir(registros, empleados, 14, hoy), hoy.isoformat())
    if raras:
        def _dur(s):
            s = abs(s)
            return f"{s} s" if s < 120 else f"{round(s / 60)} min"
        textos = ([f"{r['nombre']}: {r['accion']} a las {r['hora']}, {_dur(r['desvio_s'])} {'después' if r['desvio_s'] > 0 else 'antes'} de lo habitual ({r['mediana']})"
                   for r in raras] if len(raras) <= 3 else
                  [f"{len(raras)} marcajes de hoy se apartan más de {historial.UMBRAL_S} s de lo habitual de cada empleado (ver Historial de marcajes)"])
        for t in textos:
            estado["mensajes"].append({"nivel": "aviso", "texto": t})
        if estado.get("nivel") == "ok":
            estado["nivel"] = "aviso"
    # Diferencias con lo que el PORTAL guardó (lo deja scripts/leer_portal.py en portal_<id>.json): el portal es la verdad
    graves = []
    for e in empleados:
        for x in conciliacion.discrepancias_de(bitacora.LOG_DIR, e["id"], registros.get(e["id"], {}), hoy):
            graves.append({**x, "nombre": e.get("nombre")})
    if graves:
        def _txt(x):
            que = "el portal no tiene la marca" if x["tipo"] == "falta_en_portal" else f"el portal dice {x['portal']}"
            return f"{x['nombre']}: {x['fecha']} {x['accion']}: programador {x['local']}, {que}"
        textos = ([_txt(x) for x in graves] if len(graves) <= 3 else
                  [f"{len(graves)} diferencias entre lo marcado y lo que guardó el portal en los últimos 7 días (ejecuta leer_portal.bat para verlas)"])
        for t in textos:
            estado["mensajes"].append({"nivel": "aviso", "texto": t})
        if estado.get("nivel") == "ok":
            estado["nivel"] = "aviso"
    if error_nov:
        estado["mensajes"].insert(0, {"nivel": "critico", "texto": f"{error_nov}. Si el programador se reinicia así, "
                                                                     "NO aplicará vacaciones ni desactivaciones."})
        estado["nivel"] = "critico"
    return estado


def leer_historial(ruta_empleados: Optional[Path] = None, dias: int = 14, hoy=None) -> Dict:
    """Historial de marcajes de los últimos `dias` días (ver src/historial.py). Solo lectura, sin credenciales."""
    try:
        crudos = dl.leer_empleados(ruta_empleados) if ruta_empleados else dl.leer_empleados()
    except (ValueError, OSError) as e:
        return {"error": f"No se pudo leer la lista de empleados: {e}"}
    mapa_nombres, _ = nombres.leer(_ruta_nombres(ruta_empleados))       # mismos nombres que ve la tabla
    empleados = _sin_credenciales(nombres.aplicar(crudos, mapa_nombres))
    return historial.construir(_leer_registros(empleados), empleados, dias, hoy or datetime.now().date())


_LOGS_VISIBLES = {"programador": "programador", "geovictoria": "geovictoria"}
_COLA_LOG = 256 * 1024  # solo se lee el final del archivo, aunque el log pese varios MB


def _secretos(ruta_empleados: Optional[Path] = None) -> List[str]:
    """Usuarios y contraseñas configurados: solo para censurar el log, jamás se envían."""
    try:
        empleados = dl.leer_empleados(ruta_empleados) if ruta_empleados else dl.leer_empleados()
    except (ValueError, OSError):
        return []
    secretos = []
    for e in empleados:
        secretos += [str(e[k]) for k in ("usuario", "password") if e.get(k)]
        if credenciales.esta_cifrada(e.get("password")):  # lo que podría salir en un log es la contraseña en claro
            try:
                secretos.append(credenciales.revelar(e["password"]))
            except ValueError:
                pass
    return secretos


def leer_log(nombre: str, cuantas: int = 150, ruta_empleados: Optional[Path] = None,
             ahora: Optional[datetime] = None) -> Dict:
    """Últimas líneas del log de hoy ("programador" o "geovictoria"), con usuarios y claves censurados.

    Solo acepta esos dos nombres (nada de rutas libres) y nunca lanza por un archivo ausente.
    """
    if nombre not in _LOGS_VISIBLES:
        return {"error": "log desconocido", "lineas": []}
    cuantas = max(20, min(int(cuantas), 500))
    ruta = bitacora.LOG_DIR / f"{_LOGS_VISIBLES[nombre]}_{(ahora or datetime.now()).strftime('%Y%m%d')}.log"
    try:
        with open(ruta, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - _COLA_LOG))
            texto = f.read().decode("utf-8", errors="replace")
    except OSError:
        return {"archivo": ruta.name, "lineas": []}
    return {"archivo": ruta.name, "lineas": estado_monitor.ultimas_lineas_censuradas(texto, cuantas, _secretos(ruta_empleados))}


# --- Control del programador (única parte que actúa; nunca toca el portal) ----------

RAIZ = Path(__file__).resolve().parent.parent
ACCIONES = ("iniciar", "detener", "reiniciar", "marcar_pendientes", "novedad", "nombre")
_LOOPBACK = ("127.0.0.1", "::1", "::ffff:127.0.0.1")
_HOSTS_LOCALES = ("127.0.0.1", "localhost", "::1")
_TOKEN_MIN = 16          # un token más corto se rechaza: se adivina o se fuerza con facilidad
_VAR_TOKEN = "GEOVICTORIA_MONITOR_TOKEN"
# Content-Security-Policy. Las respuestas que no son la página (JSON, errores) no cargan nada: default-src 'none'.
# La página lleva script y estilos en línea: solo se ejecutan los que llevan el nonce de ESA respuesta (cambia en
# cada una), así que un texto inyectado en la página no ejecutaría nada ni podría cargar recursos ajenos.
# Los style="" sueltos del HTML se permiten aparte (style-src-attr); el JS cambia estilos por CSSOM, que no se bloquea.
CSP_BASE = "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"


def csp_pagina(nonce: str) -> str:
    return (f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; style-src-attr 'unsafe-inline'; "
            "img-src data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")


def _ruta_token(raiz: Optional[Path] = None) -> Path:
    return (raiz or RAIZ) / "config" / "monitor_token.txt"


def resolver_token(arg: Optional[str], entorno=None, raiz: Optional[Path] = None) -> Optional[str]:
    """Token efectivo: --token, si no la variable de entorno, si no config/monitor_token.txt; None si no hay.
    Lanza ValueError si el token existe pero es demasiado corto o el archivo no se puede leer: un token
    mal puesto no debe degradar en silencio a "sin token"."""
    entorno = os.environ if entorno is None else entorno
    crudo = arg or entorno.get(_VAR_TOKEN) or ""
    origen = "--token" if arg else _VAR_TOKEN
    if not crudo.strip():
        ruta = _ruta_token(raiz)
        if not ruta.exists():
            return None
        try:
            crudo = ruta.read_text(encoding="utf-8")
        except OSError as e:
            raise ValueError(f"No se pudo leer {ruta}: {e}")
        origen = str(ruta)
        if not crudo.strip():
            raise ValueError(f"{ruta} está vacío: bórralo o ejecuta de nuevo con --crear-token.")
    token = crudo.strip()
    if len(token) < _TOKEN_MIN:
        raise ValueError(f"El token de {origen} es demasiado corto (mínimo {_TOKEN_MIN} caracteres).")
    return token


def crear_token(raiz: Optional[Path] = None) -> Path:
    """Escribe un token aleatorio en config/monitor_token.txt. No pisa uno existente (FileExistsError)."""
    ruta = _ruta_token(raiz)
    ruta.parent.mkdir(parents=True, exist_ok=True)
    with open(ruta, "x", encoding="utf-8") as f:   # "x": falla si ya existe
        f.write(secrets.token_urlsafe(24) + "\n")
    return ruta


def ejecutar_accion(accion: str, raiz: Path = RAIZ) -> str:
    """Inicia, detiene o reinicia el programador y devuelve un mensaje. Lanza RuntimeError si falla."""
    if accion in ("detener", "reiniciar"):
        cerrados = control_programador.detener()
    if accion == "detener":
        return f"Programador detenido ({cerrados} proceso(s))." if cerrados else "No había ningún programador en ejecución."
    if accion == "iniciar" and control_programador.procesos_programador():
        raise RuntimeError("Ya hay un programador en ejecución.")
    control_programador.iniciar(raiz)
    if not control_programador.esperar_arranque():
        raise RuntimeError("El programador no aparece tras arrancarlo: revisa el log del programador.")
    return "Programador reiniciado." if accion == "reiniciar" else "Programador iniciado."


# --- Servidor ------------------------------------------------------------------

class Monitor(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, direccion, token: Optional[str], ruta_empleados: Optional[Path] = None):
        super().__init__(direccion, Manejador)
        self.token = token
        self.ruta_empleados = ruta_empleados
        self.raiz = RAIZ
        self._cache: Dict = {"t": 0.0, "dato": {}, "cuerpo": b""}
        self._candado = threading.Lock()
        self.accion_en_curso = threading.Lock()  # una sola acción de control a la vez
        self.vigilante = None                    # hilo opcional que reinicia el programador si muere solo (src/vigilante.py)

    def estado(self):
        """(dict, json) del estado. Una lectura cada 2 s como máximo, aunque haya varias pestañas abiertas."""
        with self._candado:
            if time.monotonic() - self._cache["t"] > 2:
                dato = leer_estado(self.ruta_empleados)
                self._cache.update(dato=dato, cuerpo=json.dumps(dato, ensure_ascii=False).encode("utf-8"),
                                   t=time.monotonic())
            return self._cache["dato"], self._cache["cuerpo"]

    def estado_json(self) -> bytes:
        return self.estado()[1]

    def invalidar_estado(self) -> None:
        with self._candado:
            self._cache["t"] = 0.0


class Manejador(BaseHTTPRequestHandler):
    server: Monitor

    def log_message(self, *args):  # sin ruido en consola
        pass

    def _responder(self, codigo: int, cuerpo: bytes, tipo: str = "text/html; charset=utf-8", csp: str = CSP_BASE) -> None:
        self.send_response(codigo)
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(cuerpo)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        # Anti-clickjacking: ninguna otra página puede incrustar el monitor (sus botones detienen el programador).
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", csp)
        self.end_headers()
        self.wfile.write(cuerpo)

    def _autorizado(self, consulta: Dict) -> bool:
        if not self.server.token:
            return True
        enviado = (consulta.get("t") or [self.headers.get("X-Token", "")])[0]
        return hmac.compare_digest(enviado.encode("utf-8"), self.server.token.encode("utf-8"))

    def _es_local(self) -> bool:
        return self.client_address[0] in _LOOPBACK

    def _host_valido(self) -> bool:
        """Defensa contra DNS rebinding: una web maliciosa abierta en este equipo puede hacer que SU dominio
        resuelva a 127.0.0.1; la petición sale de aquí, con la cabecera propia y Origin == Host, así que
        solo el Host la delata. Sin token se exige un Host local; con token (modo red) el token basta."""
        if self.server.token:
            return True
        try:
            nombre = urlparse("//" + (self.headers.get("Host") or "")).hostname
        except ValueError:
            return False
        return nombre in _HOSTS_LOCALES

    def _json(self, codigo: int, cuerpo: Dict) -> None:
        self._responder(codigo, json.dumps(cuerpo, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _no_permitido(self):
        """PUT, DELETE y PATCH no existen: se lee el cuerpo (ver do_POST) y se contesta 405."""
        try:
            largo = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            largo = 0
        if largo > 0:
            self.rfile.read(min(largo, 1024))
        if largo > 1024:
            self.close_connection = True
        self._responder(405, b"Metodo no permitido", "text/plain; charset=utf-8")

    do_PUT = do_DELETE = do_PATCH = _no_permitido

    def _marcar_pendientes(self, estado: Dict) -> None:
        """Lanza el marcado de los pendientes (vencidos o contradichos por el portal) en segundo plano.

        La lista se recalcula aquí con el estado del servidor: no se confía en lo que muestre la página.
        Quien marca (scripts/marcar_pendientes.py) vuelve a comprobar el portal antes de cada clic.
        """
        pendientes = estado_monitor.pendientes_de_marcar(estado)
        if not pendientes:
            return self._json(200, {"ok": True, "mensaje": "No hay marcajes pendientes."})
        try:
            control_programador.lanzar_marcado(self.server.raiz, pendientes)
        except Exception as e:
            bitacora.registrar("control", accion="marcar_pendientes", ok=False, error=str(e))
            return self._json(500, {"ok": False, "mensaje": f"No se pudo iniciar el marcado: {e}"})
        bitacora.registrar("control", accion="marcar_pendientes", ok=True, pendientes=len(pendientes))
        self.server.invalidar_estado()
        nombres = ", ".join(f"{p['nombre']} ({p['accion']})" for p in pendientes)
        self._json(200, {"ok": True, "mensaje": f"Marcando {len(pendientes)} pendiente(s): {nombres}. "
                                                "El estado se actualiza en 1 o 2 minutos."})

    def _novedad(self, datos: Dict, estado: Dict, forzar: bool) -> None:
        """Agrega o quita una novedad (vacaciones, desactivar, retiro) en config/novedades.json.

        Nunca toca employees.json (credenciales). Lo que afecta a HOY exige confirmar (forzar):
        desactivar a quien ya marcó entrada deja su salida sin marcar, y reactivar a quien ya pasó su
        hora hace que el programador marque la entrada en su revisión horaria.
        """
        ruta = _ruta_novedades(self.server.ruta_empleados)
        hoy = datetime.now().date()
        filas = {f.get("id"): f for f in estado.get("empleados", [])}
        op = datos.get("op")
        try:
            if op == "agregar":
                nueva = novedades.construir(datos, list(filas), hoy)
                fila = filas.get(nueva["emp_id"]) or {}
                entrada, salida = fila.get("entrada") or {}, fila.get("salida") or {}
                if (novedades.afecta_hoy(nueva, hoy) and entrada.get("hora") and not salida.get("hora")
                        and not forzar):
                    return self._json(409, {"ok": False, "bloqueado": "entrada ya marcada",
                                            "mensaje": f"{fila.get('nombre')} ya marcó entrada hoy ({entrada['hora']}): "
                                                       "si guardas ahora, NO se marcará su salida de hoy."})
                novedades.agregar(ruta, nueva)
                emp, como = {"id": nueva["emp_id"], "nombre": fila.get("nombre")}, "agregada"
                afectada = nueva
            elif op == "terminar":
                actuales, _ = novedades.leer(ruta)
                objetivo = next((n for n in actuales if n.get("id") == datos.get("id")), None)
                if objetivo and novedades.afecta_hoy(objetivo, hoy) and not forzar:
                    return self._json(409, {"ok": False, "bloqueado": "vuelve hoy",
                                            "mensaje": "Vuelve a marcar desde HOY: si ya pasó su hora de entrada, el "
                                                       "programador la marcará en su próxima revisión horaria (hasta las 12:00)."})
                afectada, como = novedades.terminar(ruta, str(datos.get("id")), hoy)
                emp = {"id": afectada.get("emp_id"), "nombre": (filas.get(afectada.get("emp_id")) or {}).get("nombre")}
            else:
                return self._json(400, {"ok": False, "mensaje": "Operación desconocida."})
        except novedades.NovedadInvalida as e:
            return self._json(400, {"ok": False, "mensaje": str(e)})
        except OSError as e:
            bitacora.registrar("control", accion="novedad", ok=False, error=str(e))
            return self._json(500, {"ok": False, "mensaje": f"No se pudo guardar: {e}"})
        bitacora.registrar("novedad", emp, operacion=como, novedad_id=afectada.get("id"), tipo_novedad=afectada.get("tipo"),
                           desde=afectada.get("desde"), hasta=afectada.get("hasta"), motivo=afectada.get("motivo"),
                           forzado=forzar)
        self.server.invalidar_estado()
        fin = afectada.get("hasta") or "sin fecha de fin"
        texto = {"agregada": f"Guardado: {emp['nombre']} — {afectada.get('motivo')} desde {afectada.get('desde')} ({fin}).",
                 "eliminada": f"Quitada la novedad de {emp['nombre']} ({afectada.get('motivo')}).",
                 "cerrada": f"{emp['nombre']} vuelve a marcar desde hoy ({afectada.get('motivo')} cerrada ayer)."}[como]
        return self._json(200, {"ok": True, "mensaje": texto + " No hace falta reiniciar."})

    def _nombre(self, datos: Dict, estado: Dict) -> None:
        """Edita o restablece el nombre completo de un empleado en config/nombres.json.

        Nunca toca employees.json (credenciales). Es solo una etiqueta: no cambia nada de lo que se marca.
        """
        ruta = _ruta_nombres(self.server.ruta_empleados)
        filas = {f.get("id"): f for f in estado.get("empleados", [])}
        emp_id, op = datos.get("emp_id"), datos.get("op")
        actual = (filas.get(emp_id) or {}).get("nombre")
        try:
            if op == "guardar":
                anterior, nuevo = nombres.guardar(ruta, emp_id, datos.get("nombre"), list(filas))
                texto = f"Nombre guardado: {actual} → {nuevo}."
            elif op == "restablecer":
                if emp_id not in filas:
                    raise nombres.NombreInvalido("Ese empleado ya no existe en la lista.")
                anterior = nombres.restablecer(ruta, emp_id)
                nuevo = (filas[emp_id].get("nombre_original") or "").strip()
                texto = "Nombre restablecido al de employees.json."
            else:
                return self._json(400, {"ok": False, "mensaje": "Operación desconocida."})
        except nombres.NombreInvalido as e:
            return self._json(400, {"ok": False, "mensaje": str(e)})
        except OSError as e:
            bitacora.registrar("control", accion="nombre", ok=False, error=str(e))
            return self._json(500, {"ok": False, "mensaje": f"No se pudo guardar: {e}"})
        bitacora.registrar("nombre", {"id": emp_id, "nombre": nuevo or actual}, operacion=op, anterior=actual)
        self.server.invalidar_estado()
        return self._json(200, {"ok": True, "mensaje": texto + " Se ve ya en el monitor; el programador lo usa en sus "
                                                           "logs desde su próximo reinicio (no hace falta reiniciar)."})

    def do_POST(self):
        """Única ruta que actúa: /api/accion. Solo desde este equipo, con token si lo hay, con cabecera
        propia (un formulario de otra web no puede enviarla) y sin reiniciar a mitad de un marcaje."""
        url = urlparse(self.path)
        # El cuerpo se lee SIEMPRE, antes de cualquier respuesta: si se contesta (401, 403, 404…) con
        # el cuerpo sin leer, Windows cierra la conexión a lo bruto y el cliente no llega a ver el error.
        try:
            largo = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            largo = 0
        crudo = self.rfile.read(min(largo, 1024)) if largo > 0 else b""
        if largo > 1024:
            self.close_connection = True  # cuerpo desmesurado: se responde y se cierra
        if not self._host_valido():
            return self._json(403, {"ok": False, "mensaje": "Host no permitido."})
        if url.path != "/api/accion":
            return self._json(404, {"ok": False, "mensaje": "No encontrado"})
        if not self._es_local():
            return self._json(403, {"ok": False, "mensaje": "Las acciones solo se permiten desde el propio servidor."})
        if not self._autorizado(parse_qs(url.query)):
            return self._json(401, {"ok": False, "mensaje": "Falta el token."})
        origen = self.headers.get("Origin")
        if self.headers.get("X-GeoVic-Accion") != "1" or (origen and urlparse(origen).netloc != self.headers.get("Host")):
            return self._json(403, {"ok": False, "mensaje": "Petición no válida."})
        try:
            datos = json.loads(crudo or b"{}")
            accion, forzar = datos.get("accion"), bool(datos.get("forzar"))
        except (ValueError, AttributeError):
            return self._json(400, {"ok": False, "mensaje": "Cuerpo no válido."})
        if accion not in ACCIONES:
            return self._json(400, {"ok": False, "mensaje": "Acción desconocida."})

        if not self.server.accion_en_curso.acquire(blocking=False):
            return self._json(409, {"ok": False, "mensaje": "Ya hay una acción en curso."})
        try:
            estado, _ = self.server.estado()
            if accion == "marcar_pendientes":
                return self._marcar_pendientes(estado)
            if accion == "novedad":
                return self._novedad(datos, estado, forzar)
            if accion == "nombre":
                return self._nombre(datos, estado)
            bloqueo = None if accion == "iniciar" else estado_monitor.bloqueo_por_marcaje(estado, datetime.now())
            if bloqueo and not forzar:
                return self._json(409, {"ok": False, "bloqueado": bloqueo,
                                        "mensaje": f"Hay un marcaje en curso o a punto de ejecutarse ({bloqueo})."})
            try:
                mensaje = ejecutar_accion(accion, self.server.raiz)
                bitacora.registrar("control", accion=accion, forzado=bool(bloqueo), ok=True)
                resultado = (200, {"ok": True, "mensaje": mensaje})
            except Exception as e:
                bitacora.registrar("control", accion=accion, forzado=bool(bloqueo), ok=False, error=str(e))
                resultado = (500, {"ok": False, "mensaje": str(e)})
            self.server.invalidar_estado()
            return self._json(*resultado)
        finally:
            self.server.accion_en_curso.release()

    def do_GET(self):
        url = urlparse(self.path)
        if not self._host_valido():
            self._responder(403, b"Host no permitido", "text/plain; charset=utf-8")
        elif url.path == "/":
            # La página es solo estructura (HTML, CSS y JS): no lleva ningún dato. Se sirve sin token a propósito:
            # el token ya no queda en la URL (la recarga con F5 pide "/" sin él) y todo lo que muestra llega por la
            # API, que sí lo exige. Sin token, la página avisa "Falta el token: abre la página con ?t=…".
            nonce = secrets.token_urlsafe(16)
            pagina = PAGINA.replace("<script>", f'<script nonce="{nonce}">').replace("<style>", f'<style nonce="{nonce}">')
            self._responder(200, pagina.encode("utf-8"), csp=csp_pagina(nonce))
        elif not self._autorizado(parse_qs(url.query)):
            self._responder(401, "<h1>401</h1><p>Falta el token: abre la página con <code>?t=TOKEN</code>.</p>".encode("utf-8"))
        elif url.path == "/api/estado":
            self._responder(200, self.server.estado_json(), "application/json; charset=utf-8")
        elif url.path == "/api/control":
            estado, _ = self.server.estado()
            cuerpo = {"permitido": self._es_local(), "bloqueo": estado_monitor.bloqueo_por_marcaje(estado, datetime.now()),
                      "vigilante": self.server.vigilante is not None,
                      "pendientes": [{"nombre": p["nombre"], "accion": p["accion"]}
                                     for p in estado_monitor.pendientes_de_marcar(estado)]}
            self._responder(200, json.dumps(cuerpo, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")
        elif url.path == "/api/historial":
            try:
                dias = int((parse_qs(url.query).get("dias") or ["14"])[0])
            except ValueError:
                dias = 14
            cuerpo = json.dumps(leer_historial(self.server.ruta_empleados, dias), ensure_ascii=False).encode("utf-8")
            self._responder(200, cuerpo, "application/json; charset=utf-8")
        elif url.path == "/api/log":
            consulta = parse_qs(url.query)
            try:
                cuantas = int((consulta.get("n") or ["150"])[0])
            except ValueError:
                cuantas = 150
            cuerpo = leer_log((consulta.get("f") or ["programador"])[0], cuantas, self.server.ruta_empleados)
            self._responder(200, json.dumps(cuerpo, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")
        else:
            self._responder(404, b"No encontrado", "text/plain; charset=utf-8")


PAGINA = r"""<!doctype html>
<html lang="es"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>GeoVic · Monitor</title>
<link id="fav" rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 16 16'%3E%3Ccircle cx='8' cy='8' r='7' fill='%231a7f45'/%3E%3C/svg%3E">
<style>
/* Estilo "Obsidiana / Porcelana": oscuro refinado (o claro) con líneas finas, tipografía del sistema y UN solo uso del
   color: el estado (verde, ámbar, rojo). El azul-índigo solo marca lo interactivo. Todo son variables al inicio y
   light-dark() resuelve el tema (automático por el sistema, o fijo con el botón del pie: data-tema en <html>).
   Pensado para verse por escritorio remoto: sin backdrop-filter ni fondos fijos (van lentos allí) y nada de
   recursos externos (la CSP no los admite). Verde, ámbar y rojo son información del panel: no usarlos de adorno. */
:root{color-scheme:light dark}
:root[data-tema="claro"]{color-scheme:light}
:root[data-tema="oscuro"]{color-scheme:dark}
:root{--ff:"Segoe UI Variable Text","Segoe UI Variable","Segoe UI",system-ui,-apple-system,"Helvetica Neue",Arial,sans-serif;
--ffd:"Segoe UI Variable Display","Segoe UI Variable","Segoe UI",system-ui,-apple-system,"Helvetica Neue",Arial,sans-serif;
--fm:"Cascadia Mono","Cascadia Code",Consolas,"SF Mono",ui-monospace,monospace;
--bg:light-dark(#eef0f5,#080a0f);--g1:light-dark(rgba(77,99,240,.11),rgba(92,112,255,.17));--g2:light-dark(rgba(8,112,67,.07),rgba(61,220,151,.08));
--card:light-dark(rgba(255,255,255,.88),rgba(255,255,255,.04));--line:light-dark(rgba(17,22,40,.10),rgba(255,255,255,.10));--line2:light-dark(rgba(17,22,40,.06),rgba(255,255,255,.06));
--tx:light-dark(#10131c,#eceef5);--mut:light-dark(#4b5368,#a8afc2);--faint:light-dark(#68708a,#8189a0);
--ok:light-dark(#087043,#3ddc97);--av:light-dark(#855800,#f6b93f);--cr:light-dark(#bf1d2d,#ff7683);
--ac:light-dark(#3550e6,#93a6ff);--pri:light-dark(#3550e6,#4a60ee);
--field:light-dark(#ffffff,rgba(255,255,255,.06));--field-solid:light-dark(#ffffff,#161a25);--dlg:light-dark(#ffffff,#10131b);
--sh:0 1px 0 light-dark(rgba(255,255,255,.95),rgba(255,255,255,.06)) inset,0 22px 44px -28px light-dark(rgba(16,24,40,.30),rgba(0,0,0,.8))}
*{box-sizing:border-box;scrollbar-width:thin;scrollbar-color:color-mix(in srgb,var(--tx) 28%,transparent) transparent}
body{margin:0;min-height:100vh;color:var(--tx);font:14px/1.5 var(--ff);font-variant-numeric:tabular-nums;-webkit-font-smoothing:antialiased;
background:radial-gradient(900px 520px at 6% -10%,var(--g1),transparent 62%),radial-gradient(820px 480px at 100% -6%,var(--g2),transparent 60%),var(--bg)}
.ic{width:1.15em;height:1.15em;flex:none;vertical-align:-.2em;fill:none;stroke:currentColor;stroke-width:2;stroke-linecap:round;stroke-linejoin:round}
header{position:sticky;top:0;z-index:20;background:color-mix(in srgb,var(--bg) 90%,transparent);border-bottom:1px solid var(--line)}
.top{max-width:1360px;margin:0 auto;padding:12px 24px;display:flex;gap:14px;align-items:center;flex-wrap:wrap}
.logo{width:38px;height:38px;border-radius:11px;display:grid;place-items:center;color:#fff;background:linear-gradient(140deg,#6a80ff,#3b50e0 58%,#2b8a9c);box-shadow:inset 0 1px 0 rgba(255,255,255,.38),0 8px 18px -8px rgba(70,90,240,.7)}
.logo .ic{width:20px;height:20px}
.brand{flex:1;min-width:180px}.brand h1{margin:0;font:600 16px/1.2 var(--ffd);letter-spacing:.01em}.brand h1 b{font-weight:400;color:var(--faint);margin-left:7px}
.sub{color:var(--faint);font-size:12px;margin-top:2px}
.estado{--c:var(--ok);display:inline-flex;align-items:center;gap:8px;padding:7px 15px 7px 11px;border-radius:999px;font-weight:600;font-size:13px;color:var(--c);
border:1px solid color-mix(in srgb,var(--c) 40%,transparent);background:color-mix(in srgb,var(--c) 13%,transparent);box-shadow:0 0 30px -10px var(--c)}
.estado .ic{width:1.2em;height:1.2em}
.estado.ok{--c:var(--ok)}.estado.aviso{--c:var(--av)}.estado.critico{--c:var(--cr)}
.msgs{max-width:1360px;margin:0 auto;padding:16px 24px 0;list-style:none;display:grid;gap:8px}.msgs:empty{display:none}
.msgs li{--c:var(--ok);display:flex;gap:10px;align-items:center;padding:10px 14px;border-radius:12px;font-weight:500;font-size:13.5px;
border:1px solid color-mix(in srgb,var(--c) 34%,transparent);background:color-mix(in srgb,var(--c) 10%,transparent)}
.msgs li .ic{width:1.2em;height:1.2em;color:var(--c)}
.msgs .critico{--c:var(--cr)}.msgs .aviso{--c:var(--av)}.msgs .ok{--c:var(--ok)}
main{max-width:1360px;margin:0 auto;padding:18px 24px 48px;display:grid;gap:18px;grid-template-columns:minmax(0,1fr);align-items:start}
@media (min-width:1000px){main{grid-template-columns:minmax(0,1fr) minmax(0,1.05fr)}main>section:nth-of-type(3),main>footer{grid-column:1/-1}}
.card{background:var(--card);border:1px solid var(--line);border-radius:18px;padding:22px;box-shadow:var(--sh);min-height:100%}
.card>h2,.card summary h2{margin:0 0 16px;font:600 11.5px/1 var(--ff);letter-spacing:.14em;text-transform:uppercase;color:var(--faint);display:flex;align-items:center;gap:9px}
.card>h2 .ic,.card summary h2 .ic{color:var(--ac);width:16px;height:16px}
.kpis{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px}
.kpi{padding:12px 14px;border-radius:12px;background:color-mix(in srgb,var(--tx) 4%,transparent);border:1px solid var(--line2)}
.kpi b{display:block;font-size:11px;font-weight:500;letter-spacing:.08em;text-transform:uppercase;color:var(--faint)}
.kpi span{display:flex;align-items:center;gap:6px;margin-top:4px;font:500 22px/1.25 var(--ffd);letter-spacing:-.02em;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.kpi span .ic{width:.75em;height:.75em}
.kpi .error{color:var(--cr)}.kpi .aviso{color:var(--av)}.kpi .okc{color:var(--ok)}
.ctl{margin-top:16px;display:flex;gap:8px;flex-wrap:wrap;align-items:center}
button{font:inherit;font-size:13px;font-weight:500;display:inline-flex;align-items:center;gap:7px;padding:9px 14px;border-radius:10px;border:1px solid var(--line);
background:color-mix(in srgb,var(--tx) 6%,transparent);color:var(--tx);cursor:pointer;transition:background .15s,border-color .15s,transform .15s}
button:hover:not(:disabled){background:color-mix(in srgb,var(--tx) 11%,transparent);border-color:color-mix(in srgb,var(--tx) 24%,transparent)}
button:active:not(:disabled){transform:translateY(1px)}button:disabled{opacity:.5;cursor:wait}
button.pri{background:linear-gradient(180deg,color-mix(in srgb,var(--pri) 86%,#fff),var(--pri));border-color:transparent;color:#fff;box-shadow:0 10px 22px -12px var(--pri)}
button.pri:hover:not(:disabled){background:linear-gradient(180deg,color-mix(in srgb,var(--pri) 78%,#fff),color-mix(in srgb,var(--pri) 92%,#fff))}
button.pel{background:color-mix(in srgb,var(--cr) 13%,transparent);border-color:color-mix(in srgb,var(--cr) 46%,transparent);color:var(--cr)}
button.pel:hover:not(:disabled){background:color-mix(in srgb,var(--cr) 24%,transparent);border-color:var(--cr)}
:focus-visible{outline:2px solid var(--ac);outline-offset:2px}
.res{display:grid;gap:22px}
.res>div{display:flex;align-items:center;gap:22px}
.res .lado{min-width:0;flex:1}
.res h3{margin:0 0 10px;font:600 14px/1.3 var(--ffd);display:flex;justify-content:space-between;gap:8px}.res h3 small{color:var(--faint);font-weight:400}
.donut{position:relative;width:128px;height:128px;flex:none}
.donut svg{width:100%;height:100%;transform:rotate(-90deg)}
.donut .pista{fill:none;stroke:var(--line);stroke-width:11}
.donut .arco{fill:none;stroke-width:11;transition:stroke-dasharray .75s cubic-bezier(.2,.7,.2,1),stroke-dashoffset .75s cubic-bezier(.2,.7,.2,1)}
.arco.confirmada{stroke:var(--ok)}.arco.marcada{stroke:color-mix(in srgb,var(--ok) 55%,transparent)}
.arco.pendiente{stroke:color-mix(in srgb,var(--tx) 30%,transparent)}.arco.no_confirmada,.arco.vencida{stroke:var(--cr)}
.donut .centro{position:absolute;inset:0;display:grid;place-content:center;text-align:center;line-height:1.1}
.donut .centro b{font:500 32px/1 var(--ffd);letter-spacing:-.03em}.donut .centro small{margin-top:5px;font-size:11px;color:var(--faint)}
.chips{display:flex;gap:6px;flex-wrap:wrap}
.b{display:inline-flex;align-items:center;gap:5px;padding:3px 11px 3px 8px;border-radius:999px;font-size:12px;font-weight:500;white-space:nowrap;
background:color-mix(in srgb,var(--tx) 8%,transparent);color:var(--mut)}
.b.confirmada,.b.marcada{background:color-mix(in srgb,var(--ok) 15%,transparent);color:var(--ok)}
.b.vencida,.b.no_confirmada{background:color-mix(in srgb,var(--cr) 15%,transparent);color:var(--cr)}
.na{color:var(--faint)}.small{font-size:12px;color:var(--mut)}
td .small{font-family:var(--fm);color:var(--faint)}
.wrap{overflow-x:auto;margin:0 -22px;padding:0 6px}table{width:100%;min-width:640px;border-collapse:separate;border-spacing:0}
th{font:600 11px/1 var(--ff);letter-spacing:.12em;text-transform:uppercase;color:var(--faint);text-align:left;padding:10px 16px;border-bottom:1px solid var(--line);white-space:nowrap}
td{padding:14px 16px;border-bottom:1px solid var(--line2);vertical-align:top}tr:last-child td{border-bottom:0}
tbody tr{transition:background .15s}tbody tr:hover{background:color-mix(in srgb,var(--tx) 3.5%,transparent)}
.emp{display:flex;gap:12px;align-items:flex-start}.emp-txt{min-width:0}.emp-txt>b{font-weight:600;font-size:14px}
.sub-emp{display:flex;align-items:center;gap:4px 10px;flex-wrap:wrap}.sub-emp .nov{margin-top:0}
.orden{margin-left:auto;display:flex;align-items:center;gap:10px;text-transform:none;letter-spacing:0;font-weight:400;font-size:12px}
.orden label{display:flex;align-items:center;gap:8px;color:var(--mut)}.orden select{font-size:12px;padding:4px 8px}.orden .b{font-size:11px}
tr.grupo td{padding:12px 16px 8px;font-size:11px;font-weight:600;letter-spacing:.12em;text-transform:uppercase;color:var(--faint);border-bottom:1px solid var(--line);background:color-mix(in srgb,var(--tx) 3%,transparent)}
tbody tr.grupo:hover{background:transparent}
#hist{grid-column:1/-1}
.seg{display:inline-flex;border:1px solid var(--line);border-radius:10px;overflow:hidden}
.seg button{border:0;border-radius:0;padding:6px 14px;font-size:12px;background:transparent;color:var(--mut)}
.seg button[aria-pressed="true"],.seg button[aria-pressed="true"]:hover:not(:disabled){background:var(--pri);color:#fff}
table.hist{width:auto;min-width:0}table.hist th,table.hist td{padding:8px 10px;text-align:center;white-space:nowrap}
table.hist th:first-child,table.hist td:first-child{text-align:left;position:sticky;left:0;z-index:1;background:color-mix(in srgb,var(--tx) 4%,var(--bg))}
table.hist td{font-family:var(--fm);font-size:12px;color:var(--mut)}table.hist td.h-res{color:var(--tx)}
table.hist td.h-raro{color:var(--av);font-weight:700;background:color-mix(in srgb,var(--av) 14%,transparent)}
table.hist td.h-portal{font-style:italic;text-decoration:underline dotted}table.hist td.h-vacio{opacity:.45}
table.hist .nombre{font:600 13px var(--ff);color:var(--tx)}table.hist td:first-child .small{font-family:var(--fm)}
tr.grupo button.mini{font:inherit;font-size:11px;font-weight:600;letter-spacing:.12em;text-transform:uppercase;color:var(--mut);padding:2px 0;gap:0}
tr.f-aus td{opacity:.75}tr.f-inact td{opacity:.62}tr.f-aus:hover td,tr.f-inact:hover td{opacity:1}
.card:has(details:not([open])){min-height:0;align-self:start}
.av{flex:none;width:36px;height:36px;border-radius:50%;display:grid;place-items:center;font:600 13px/1 var(--ff);letter-spacing:.02em;color:#fff;
background:linear-gradient(145deg,hsl(var(--h) 62% 44%),hsl(var(--h) 60% 32%));box-shadow:inset 0 1px 0 rgba(255,255,255,.3)}
.f-crit td:first-child{box-shadow:inset 3px 0 0 var(--cr)}.dup{color:var(--av);font-weight:700}
.error{color:var(--cr)}.aviso{color:var(--av)}.okc{color:var(--ok)}
ul.act{list-style:none;margin:0;padding:0;max-height:380px;overflow:auto}
ul.act li{position:relative;display:flex;gap:12px;padding:9px 0 9px 24px;font-size:13px}
ul.act li::before{content:"";position:absolute;left:4px;top:15px;width:9px;height:9px;border-radius:50%;background:var(--faint)}
ul.act li::after{content:"";position:absolute;left:8px;top:27px;bottom:-9px;width:1px;background:var(--line)}ul.act li:last-child::after{display:none}
ul.act li.ok::before{background:var(--ok)}ul.act li.aviso::before{background:var(--av)}ul.act li.critico::before{background:var(--cr)}
ul.act .h{color:var(--faint);min-width:64px;font-family:var(--fm)}ul.act .n{min-width:150px;font-weight:600}
[hidden]{display:none!important}
details summary{cursor:pointer;list-style:none;display:flex;align-items:center;gap:8px;flex-wrap:wrap}details summary::-webkit-details-marker{display:none}
details summary h2{margin:0!important}details[open] summary{margin-bottom:12px}
.lb{display:flex;gap:12px;align-items:center;flex-wrap:wrap;margin:0 0 10px}
select{font:inherit;font-size:13px;padding:6px 10px;border-radius:9px;border:1px solid var(--line);background:var(--field);color:var(--tx)}
select option{background:var(--field-solid);color:var(--tx)}
input[type=checkbox],input[type=radio]{accent-color:var(--pri)}
pre.log{margin:0;max-height:380px;overflow:auto;font:12px/1.6 var(--fm);white-space:pre-wrap;word-break:break-word;background:light-dark(#0f1219,#04060a);color:#d9dde9;border:1px solid var(--line);border-radius:12px;padding:12px 14px}
pre.log .e{color:#ff8a95;font-weight:600}pre.log .w{color:#f6c453}
footer{display:flex;gap:16px;align-items:center;flex-wrap:wrap;color:var(--faint);font-size:12px;padding:2px 2px 0}
footer .der{margin-left:auto;display:flex;gap:8px}
footer button{padding:6px 12px;font-size:12px}
.pulso{width:8px;height:8px;border-radius:50%;background:var(--ok);box-shadow:0 0 10px var(--ok);display:inline-block;animation:p 2s infinite}
@keyframes p{50%{opacity:.25}}@media (prefers-reduced-motion:reduce){.pulso{animation:none}}
/* Movimiento con sentido (solo cuando algo CAMBIA entre dos lecturas; la primera carga no destella): la celda cuyo estado
   cambió se tiñe del color del nuevo estado y se apaga, las filas nuevas de actividad se resaltan, los anillos crecen
   en vez de saltar y el aro de la cabecera avisa de un cambio de nivel. Sin decoración: nada se mueve si no hay novedad. */
@keyframes apagar{from{background:var(--flash)}to{background:transparent}}
@keyframes aro{from{outline:3px solid currentColor;outline-offset:0}to{outline:3px solid transparent;outline-offset:8px}}
.cambio-ok{--flash:color-mix(in srgb,var(--ok) 26%,transparent)}.cambio-mal{--flash:color-mix(in srgb,var(--cr) 26%,transparent)}.cambio-neutro{--flash:color-mix(in srgb,var(--tx) 14%,transparent)}
.cambio-ok,.cambio-mal,.cambio-neutro{animation:apagar 2.6s ease-out}
ul.act li.nuevo{--flash:color-mix(in srgb,var(--ac) 18%,transparent);animation:apagar 2.6s ease-out}
.estado.nivelcambio{animation:aro 1.4s ease-out}
@media (prefers-reduced-motion:reduce){.cambio-ok,.cambio-mal,.cambio-neutro,ul.act li.nuevo,.estado.nivelcambio{animation:none}.donut .arco{transition:none}}
/* Novedades (vacaciones, desactivar, retiro): etiqueta bajo el nombre y diálogo */
.nov{display:flex;gap:6px;align-items:center;flex-wrap:wrap;margin-top:5px;font-size:12px}
.nov .b{background:color-mix(in srgb,var(--av) 15%,transparent);color:var(--av)}.nov .b.rem{background:color-mix(in srgb,var(--tx) 8%,transparent);color:var(--mut)}
button.mini{padding:2px 8px;font-size:12px;background:transparent;color:var(--ac);border-color:transparent}
button.mini:hover:not(:disabled){background:color-mix(in srgb,var(--ac) 12%,transparent);border-color:transparent}
dialog{border:1px solid var(--line);border-radius:18px;padding:0;width:min(520px,calc(100vw - 32px));background:var(--dlg);color:var(--tx);box-shadow:0 40px 90px -30px rgba(0,0,0,.65)}
dialog::backdrop{background:rgba(5,7,12,.58)}
dialog form{padding:24px;display:grid;gap:14px}
dialog h3{margin:0;font:600 18px/1.3 var(--ffd)}
dialog fieldset{border:0;margin:0;padding:0;display:grid;gap:8px}
dialog legend{font-size:11px;font-weight:600;letter-spacing:.12em;color:var(--faint);margin-bottom:6px}
dialog label{display:flex;gap:8px;align-items:center}
.campos{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}
.campos label{flex-direction:column;align-items:stretch;gap:5px;font-size:12px;color:var(--mut)}
dialog input[type=date],dialog input[type=text]{font:inherit;font-size:14px;padding:10px 12px;border:1px solid var(--line);background:var(--field);color:var(--tx);border-radius:10px;width:100%}
.pie{display:flex;gap:8px;justify-content:flex-end;margin-top:4px}
#nov-msg,#nom-msg{min-height:1.2em}
@media (max-width:640px){.top{padding:10px 14px}main{padding:14px}.msgs{padding:12px 14px 0}.kpis{grid-template-columns:repeat(2,minmax(0,1fr))}.kpi span{font-size:17px}.ctl button{flex:1 1 auto;justify-content:center}
ul.act .n{min-width:110px}.card{padding:16px}.wrap{margin:0 -16px}.res>div{flex-wrap:wrap}.donut{width:108px;height:108px}.donut .centro b{font-size:27px}}
@media (min-width:1000px) and (max-width:1250px){.kpi span{font-size:19px}}
</style></head><body>
<svg width="0" height="0" style="position:absolute" aria-hidden="true"><defs>
<symbol id="i-pin" viewBox="0 0 24 24"><path d="M12 21s-7-6.2-7-11.5A7 7 0 0 1 19 9.5C19 14.8 12 21 12 21z"/><circle cx="12" cy="9.5" r="2.5"/></symbol>
<symbol id="i-ok" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="m8 12.5 3 3 5-6"/></symbol>
<symbol id="i-warn" viewBox="0 0 24 24"><path d="M12 3.5 2.5 20h19z"/><path d="M12 10v4.5M12 17.6v.1"/></symbol>
<symbol id="i-bad" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="m9 9 6 6M15 9l-6 6"/></symbol>
<symbol id="i-clock" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></symbol>
<symbol id="i-check" viewBox="0 0 24 24"><path d="m5 12.5 4.5 4.5L19 7.5"/></symbol>
<symbol id="i-check2" viewBox="0 0 24 24"><path d="m2.5 12.5 4.5 4.5L16 8M11 16.5l.5.5L21 7.5"/></symbol>
<symbol id="i-x" viewBox="0 0 24 24"><path d="m6 6 12 12M18 6 6 18"/></symbol>
<symbol id="i-refresh" viewBox="0 0 24 24"><path d="M20 12a8 8 0 1 1-2.6-5.9M20 4v5h-5"/></symbol>
<symbol id="i-stop" viewBox="0 0 24 24"><rect x="6" y="6" width="12" height="12" rx="2"/></symbol>
<symbol id="i-play" viewBox="0 0 24 24"><path d="M8 5.5v13l11-6.5z"/></symbol>
<symbol id="i-hand" viewBox="0 0 24 24"><path d="M8 12V6.5a1.5 1.5 0 0 1 3 0V11m0-1V5a1.5 1.5 0 0 1 3 0v6m0-4a1.5 1.5 0 0 1 3 0v6.5a7 7 0 0 1-7 7c-2.5 0-4-1.2-5.5-3.5L4 14.5a1.5 1.5 0 0 1 2.4-1.7L8 14.5"/></symbol>
<symbol id="i-bell" viewBox="0 0 24 24"><path d="M6 16.5V11a6 6 0 0 1 12 0v5.5l1.5 2h-15zM10 21h4"/></symbol>
<symbol id="i-bell-off" viewBox="0 0 24 24"><path d="M6 16.5V11a6 6 0 0 1 9.5-4.9M18 11v5.5l1.5 2h-15M10 21h4M3 3l18 18"/></symbol>
<symbol id="i-pulse" viewBox="0 0 24 24"><path d="M3 12h4l2.5-6 4 12 2.5-6H21"/></symbol>
<symbol id="i-log" viewBox="0 0 24 24"><rect x="4" y="3.5" width="16" height="17" rx="2"/><path d="M8 8.5h8M8 12.5h8M8 16.5h5"/></symbol>
<symbol id="i-users" viewBox="0 0 24 24"><circle cx="9" cy="8.5" r="3.5"/><path d="M2.5 20c.5-3.6 3-5.5 6.5-5.5s6 1.9 6.5 5.5M16 5.2a3.5 3.5 0 0 1 0 6.6M18.5 14.8c1.7.7 2.7 2.3 3 5.2"/></symbol>
<symbol id="i-contrast" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M12 3v18" /><path d="M12 3a9 9 0 0 1 0 18z" fill="currentColor"/></symbol>
<symbol id="i-list" viewBox="0 0 24 24"><path d="M9 6h11M9 12h11M9 18h11M4.5 6h.1M4.5 12h.1M4.5 18h.1"/></symbol>
</defs></svg>
<header>
 <div class="top">
  <div class="logo"><svg class="ic"><use href="#i-pin"/></svg></div>
  <div class="brand"><h1>GeoVic<b>Monitor</b></h1><div class="sub" id="sub">Conectando…</div></div>
  <div class="estado ok" id="cab" role="status"><span id="cab-ic"></span><span id="titulo">Cargando…</span></div>
 </div>
</header>
<ul class="msgs" id="msgs"></ul>
<main>
 <section class="card"><h2><svg class="ic"><use href="#i-pulse"/></svg>Programador</h2><div class="kpis" id="prog"></div>
  <div class="ctl" id="ctl" hidden>
   <button id="b-reiniciar"><svg class="ic"><use href="#i-refresh"/></svg>Reiniciar</button>
   <button id="b-detener" class="pel"><svg class="ic"><use href="#i-stop"/></svg>Detener</button>
   <button id="b-iniciar"><svg class="ic"><use href="#i-play"/></svg>Iniciar</button>
   <button id="b-marcar" class="pri" hidden><svg class="ic"><use href="#i-hand"/></svg><span id="t-marcar">Marcar pendientes</span></button>
   <span class="small" id="vig" title="Si el programador se detiene solo (sin Detener ni detener_programador.bat), se reinicia a los 3 min; máximo 2 veces por hora."></span>
   <span class="small" id="ctlmsg" role="status"></span></div></section>
 <section class="card"><h2><svg class="ic"><use href="#i-list"/></svg>Resumen del día</h2><div class="res" id="resumen"></div><div class="small" id="alertas" style="margin-top:10px"></div></section>
 <section class="card"><h2><svg class="ic"><use href="#i-users"/></svg>Empleados<span class="orden"><span class="b no_confirmada" id="orden-prob" hidden></span><label>Orden<select id="orden" aria-label="Orden de la tabla"><option value="prioridad">Prioridad (problemas primero)</option><option value="id">ID</option><option value="nombre">Nombre</option><option value="hora">Hora de entrada</option></select></label></span></h2><div class="wrap"><table><thead><tr><th>Empleado</th><th>Entrada</th><th>Salida</th><th>Último login</th></tr></thead><tbody id="filas"></tbody></table></div></section>
 <section class="card"><h2><svg class="ic"><use href="#i-clock"/></svg>Actividad reciente</h2><ul class="act" id="act"></ul></section>
 <section class="card"><details id="logbox"><summary><h2><svg class="ic"><use href="#i-log"/></svg>Log en vivo</h2><span class="small">usuarios y claves ocultos</span></summary>
  <div class="lb small"><select id="logsel" aria-label="Archivo de log"><option value="programador">programador</option><option value="geovictoria">geovictoria (navegador)</option></select>
   <label><input type="checkbox" id="logsolo"> solo avisos y errores</label> <span id="logarch"></span></div>
  <pre id="logtxt" class="log">Abre este panel para ver el log.</pre></details></section>
 <section class="card" id="hist"><details id="histbox"><summary><h2><svg class="ic"><use href="#i-clock"/></svg>Historial de marcajes</h2><span class="small">hora de cada entrada y salida por día (auditoría)</span></summary>
  <div class="lb small"><span class="seg" role="group" aria-label="Acción"><button type="button" id="h-entrada" aria-pressed="true">Entrada</button><button type="button" id="h-salida" aria-pressed="false">Salida</button></span>
   <label>Días <select id="hist-dias" aria-label="Días a mostrar"><option value="7">7</option><option value="14" selected>14</option><option value="30">30</option></select></label>
   <button type="button" id="h-csv"><svg class="ic"><use href="#i-list"/></svg>Exportar CSV</button> <span id="hist-msg" class="error"></span></div>
  <div class="wrap"><table class="hist"><thead id="hist-cab"></thead><tbody id="hist-filas"></tbody></table></div>
  <div class="small" id="hist-pie" style="margin-top:10px"></div></details></section>
 <footer><span class="pulso" aria-hidden="true"></span><span>Se actualiza cada 5 s · <span id="ult"></span></span>
  <span>Solo lectura (salvo los botones y las novedades, solo desde este equipo)</span>
  <span class="der"><button id="tema" title="Cambiar el tema"><svg class="ic"><use href="#i-contrast"/></svg><span>Tema: automático</span></button>
  <button id="snd"><svg class="ic"><use href="#i-bell-off"/></svg><span>Sonido apagado</span></button></span></footer>
</main>
<dialog id="nov" aria-labelledby="nov-tit"><form method="dialog" id="nov-form">
 <h3 id="nov-tit">Novedad</h3>
 <fieldset><legend>TIPO</legend>
  <label><input type="radio" name="tipo" value="ausencia" checked> Vacaciones, licencia o incapacidad (con fechas)</label>
  <label><input type="radio" name="tipo" value="desactivado"> Desactivar desde hoy (hasta que lo reactives)</label>
  <label><input type="radio" name="tipo" value="retiro"> Retiro (deja de marcar después de su último día)</label>
 </fieldset>
 <div class="campos" id="c-ausencia">
  <label>Desde<input type="date" id="n-desde" required></label>
  <label>Hasta (vacío = sin fecha de fin)<input type="date" id="n-hasta"></label>
  <label style="grid-column:1/-1">Motivo<input type="text" id="n-motivo" maxlength="60" list="motivos" placeholder="vacaciones"></label>
 </div>
 <div class="campos" id="c-retiro" hidden><label>Último día que marca<input type="date" id="n-ultimo"></label></div>
 <datalist id="motivos"><option value="vacaciones"><option value="licencia"><option value="incapacidad"><option value="permiso"><option value="calamidad"></datalist>
 <div class="small">Se aplica sin reiniciar el programador. Solo se guarda en config/novedades.json (sin contraseñas).</div>
 <div class="small error" id="nov-msg" role="alert"></div>
 <div class="pie"><button type="button" id="nov-cancelar">Cancelar</button><button type="submit" class="pri" id="nov-guardar">Guardar</button></div>
</form></dialog>
<dialog id="nom" aria-labelledby="nom-tit"><form method="dialog" id="nom-form">
 <h3 id="nom-tit">Editar nombre</h3>
 <div class="small" id="nom-id"></div>
 <div class="campos"><label style="grid-column:1/-1">Nombre completo<input type="text" id="nom-texto" maxlength="80" autocomplete="off" required></label></div>
 <div class="small">Es solo la etiqueta que se ve en el monitor y en los logs. No cambia el usuario, la contraseña ni lo que se marca. Se guarda en config/nombres.json (sin contraseñas) y no hace falta reiniciar.</div>
 <div class="small error" id="nom-msg" role="alert"></div>
 <div class="pie"><button type="button" id="nom-cancelar">Cancelar</button><button type="button" id="nom-restablecer" hidden>Restablecer</button><button type="submit" class="pri" id="nom-guardar">Guardar</button></div>
</form></dialog>
<script>
// El token (modo con token) llega en la URL una sola vez: se guarda en esta pestaña (sessionStorage), se quita de
// la barra de direcciones y del historial, y desde ahí viaja en la cabecera X-Token, nunca en la URL de las llamadas.
const Q = new URLSearchParams(location.search); let T = Q.get("t");
try {
  if (T) { sessionStorage.setItem("geovic_t", T); Q.delete("t"); history.replaceState(null, "", location.pathname + (Q.toString() ? "?" + Q : "")); }
  else T = sessionStorage.getItem("geovic_t");
} catch(e) {}
const H = extra => Object.assign({}, T ? {"X-Token": T} : {}, extra);
const URL_API = "/api/estado";
const NS = "http://www.w3.org/2000/svg";
const ico = n => { const s = document.createElementNS(NS, "svg"); s.setAttribute("class", "ic"); const u = document.createElementNS(NS, "use"); u.setAttribute("href", "#i-" + n); s.append(u); return s; };
const E = {pendiente:{t:"Pendiente",i:"clock"}, marcada:{t:"Marcada",i:"check"}, confirmada:{t:"Confirmada",i:"check2"}, no_confirmada:{t:"NO confirmada",i:"warn"}, vencida:{t:"VENCIDA",i:"bad"}};
const NIV = {ok:{t:"Todo en orden",i:"ok",c:"#1a7f45"}, aviso:{t:"Atención",i:"warn",c:"#d98b00"}, critico:{t:"CRÍTICO",i:"bad",c:"#d92d20"}};
let sonido = false, ultimoNivel = "ok", ctx = null;
// Tabla de empleados: orden elegido (se recuerda en este navegador), última lectura (para repintar al cambiar el orden
// sin esperar 5 s) y si la sección "Inactivos" está abierta (empieza plegada).
let ULTIMO = null, ordenSel = "prioridad", inactAbierto = false;
try { const g = localStorage.getItem("geovic_orden"); if (["prioridad", "id", "nombre", "hora"].includes(g)) ordenSel = g; } catch(e) {}
// Memoria de la lectura anterior, para animar solo lo que cambió. En la primera carga nada destella.
const PREV = {est:{}, act:new Set(), num:{}, arco:{}}; let primera = true;
const REDUCIR = matchMedia("(prefers-reduced-motion: reduce)").matches;
const ESTADO_COLOR = {confirmada:"ok", marcada:"ok", vencida:"mal", no_confirmada:"mal"};
// Cuenta desde el valor anterior hasta el nuevo (600 ms, frenando al final). Sin movimiento si no cambió o si se pidió reducirlo.
function contar(nodo, clave, destino){
  const desde = PREV.num[clave] === undefined ? 0 : PREV.num[clave]; PREV.num[clave] = destino;
  nodo.textContent = String(destino);
  if (REDUCIR || desde === destino) return;
  const t0 = performance.now();
  const paso = ahora => { const k = Math.min(1, (ahora - t0) / 600), e = 1 - Math.pow(1 - k, 3);
    nodo.textContent = String(Math.round(desde + (destino - desde) * e));
    if (k < 1 && nodo.isConnected) requestAnimationFrame(paso); else nodo.textContent = String(destino); };
  requestAnimationFrame(paso);
}
const el = (t, c, x) => { const n = document.createElement(t); if (c) n.className = c; if (x !== undefined) n.textContent = x; return n; };
const con = (n, ...h) => { n.append(...h); return n; };
function pitar(){ try{ ctx = ctx || new (window.AudioContext||window.webkitAudioContext)(); const o=ctx.createOscillator(), g=ctx.createGain(); o.connect(g); g.connect(ctx.destination); o.frequency.value=880; g.gain.value=.15; o.start(); o.stop(ctx.currentTime+.4);}catch(e){} }
// Anillo de avance por jornada (entradas / salidas): un arco por estado, en el orden de ORDEN_ARCO. Cada arco nace con su
// tamaño anterior y pasa al nuevo en el siguiente cuadro (transición CSS); en el centro, cuántos están hechos (marcada o confirmada).
const ARCO_R = 52, ARCO_C = 2 * Math.PI * 52, ORDEN_ARCO = ["confirmada","marcada","pendiente","no_confirmada","vencida"];
function donut(k, cuentas){
  const mapa = Object.fromEntries(cuentas), total = cuentas.reduce((s, [,n]) => s + n, 0);
  const caja = el("div","donut"), svg = document.createElementNS(NS, "svg"); svg.setAttribute("viewBox", "0 0 120 120"); svg.setAttribute("aria-hidden", "true");
  const circulo = clase => { const c = document.createElementNS(NS, "circle"); c.setAttribute("class", clase); c.setAttribute("cx", 60); c.setAttribute("cy", 60); c.setAttribute("r", ARCO_R); return c; };
  svg.append(circulo("pista"));
  let inicio = 0;
  ORDEN_ARCO.concat(Object.keys(mapa).filter(e => !ORDEN_ARCO.includes(e))).forEach(e => {
    const n = mapa[e]; if (!n) return;
    const desde = inicio, largo = Math.max(0, n / total * ARCO_C - (cuentas.length > 1 ? 3 : 0)), c = circulo("arco " + e), ant = PREV.arco[k+e] || {largo:0, inicio:desde};
    PREV.arco[k+e] = {largo:largo, inicio:desde};
    const poner = (l, i) => { c.style.strokeDasharray = l + " " + ARCO_C; c.style.strokeDashoffset = String(-i); };
    if (REDUCIR) poner(largo, desde); else { poner(ant.largo, ant.inicio); requestAnimationFrame(() => requestAnimationFrame(() => poner(largo, desde))); }
    svg.append(c); inicio += n / total * ARCO_C;
  });
  const centro = el("div","centro"), num = el("b"), hechas = (mapa.confirmada || 0) + (mapa.marcada || 0);
  contar(num, k+":hechas", hechas);
  centro.append(num, el("small","", total ? "de " + total : "sin jornada")); caja.append(svg, centro);
  return caja;
}
const HUES = [212, 232, 262, 292, 328, 352, 172, 192];   // azules, violetas, rosas y verdes azulados: todos dejan leer las iniciales en blanco
function avatar(f){
  const nombre = String(f.nombre || f.id || "?").trim(), ini = nombre.split(/\s+/).slice(0, 2).map(p => p[0]).join("").toUpperCase() || "?";
  let h = 0; for (const ch of String(f.id || nombre)) h = (h * 31 + ch.charCodeAt(0)) >>> 0;
  const a = el("span","av", ini); a.style.setProperty("--h", HUES[h % HUES.length]); a.setAttribute("aria-hidden", "true"); return a;
}
// Tema: automático (el del sistema), claro u oscuro. Se recuerda en este navegador y se aplica con data-tema en <html>.
const TEMAS = [["auto","Tema: automático"], ["claro","Tema: claro"], ["oscuro","Tema: oscuro"]];
let temaN = 0; try { temaN = Math.max(0, TEMAS.findIndex(t => t[0] === localStorage.getItem("geovic_tema"))); } catch(e) {}
function aplicarTema(){
  const [v, txt] = TEMAS[temaN];
  if (v === "auto") document.documentElement.removeAttribute("data-tema"); else document.documentElement.setAttribute("data-tema", v);
  document.querySelector("#tema span").textContent = txt;
  try { localStorage.setItem("geovic_tema", v); } catch(e) {}
}
document.getElementById("tema").onclick = () => { temaN = (temaN + 1) % TEMAS.length; aplicarTema(); };
aplicarTema();
const selOrden = document.getElementById("orden"); selOrden.value = ordenSel;
selOrden.onchange = () => { ordenSel = selOrden.value; try { localStorage.setItem("geovic_orden", ordenSel); } catch(e) {} if (ULTIMO) pintar(ULTIMO); };
// Historial de marcajes (auditoría): matriz empleado × día con la hora de cada clic del programador, resumen por empleado
// (mediana, variación típica, rango) y exportación a CSV. Se carga al abrir el panel y se refresca cada minuto mientras está abierto.
let histDatos = null, histAccion = "entrada";
const DIAS_SEM = ["D","L","M","M","J","V","S"], h$ = id => document.getElementById(id);
async function cargarHist(){
  if (!h$("histbox").open) return;
  try {
    const r = await fetch("/api/historial?dias=" + encodeURIComponent(h$("hist-dias").value), {cache:"no-store", headers:H()});
    if (r.status === 401) { h$("hist-msg").textContent = "Falta el token."; return; }
    histDatos = await r.json(); h$("hist-msg").textContent = ""; pintarHist();
  } catch(e) { h$("hist-msg").textContent = "No se pudo cargar el historial."; }
}
function pintarHist(){
  const d = histDatos, cab = h$("hist-cab"), cuerpo = h$("hist-filas"); cab.replaceChildren(); cuerpo.replaceChildren();
  if (!d || d.error) { h$("hist-pie").textContent = d && d.error ? d.error : ""; return; }
  const f0 = el("tr"); f0.append(el("th","","Empleado"));
  d.dias.forEach(dia => { const f = new Date(dia + "T12:00:00"); f0.append(el("th","", String(f.getDate()).padStart(2,"0") + "/" + String(f.getMonth() + 1).padStart(2,"0") + " " + DIAS_SEM[f.getDay()])); });
  ["Mediana","Típica","Rango"].forEach(t => f0.append(el("th","",t))); cab.append(f0);
  d.empleados.forEach(e => {
    const m = e.marcas[histAccion] || {}, r = e.resumen[histAccion], tr = el("tr"), t1 = el("td");
    t1.append(el("div","nombre",e.nombre), el("div","small", e.id + (e.activo ? "" : " · inactivo"))); tr.append(t1);
    d.dias.forEach(dia => {
      const x = m[dia], td = el("td", x ? ((x.raro ? "h-raro" : "") + (x.origen === "portal" ? " h-portal" : "")).trim() : "h-vacio", x ? x.hora : "·");
      if (x) td.title = "origen: " + (x.origen || "?") + " · " + (x.desvio_s > 0 ? "+" : "") + x.desvio_s + " s respecto a su mediana";
      tr.append(td);
    });
    tr.append(el("td","h-res", r ? r.mediana : "—"), el("td","h-res", r ? "±" + r.tipica_s + " s" : "—"), el("td","h-res", r ? r.rango_s + " s" : "—"));
    cuerpo.append(tr);
  });
  const raros = d.empleados.reduce((s, e) => s + ((e.resumen[histAccion] || {}).raros || 0), 0);
  h$("hist-pie").textContent = "Hora del clic del programador (el portal guarda la suya, con ~1 s de margen: el registro que vale es el del portal). Resaltado: a más de "
    + d.umbral_s + " s de la mediana del empleado" + (raros ? " (" + raros + " en esta vista)" : "") + ". Cursiva = marcado desde el portal.";
}
function exportarCsv(){
  if (!histDatos || histDatos.error) return;
  const celda = v => { let s = String(v === null || v === undefined ? "" : v); if (/^[=+\-@]/.test(s)) s = "'" + s; return '"' + s.replace(/"/g, '""') + '"'; };   // sin fórmulas en Excel
  const filas = [["id","nombre","accion","fecha","hora","origen","desvio_s_vs_mediana"]];
  histDatos.empleados.forEach(e => ["entrada","salida"].forEach(a => Object.entries(e.marcas[a] || {}).forEach(([dia, x]) => filas.push([e.id, e.nombre, a, dia, x.hora, x.origen, x.desvio_s]))));
  const blob = new Blob(["﻿" + filas.map(f => f.map(celda).join(",")).join("\r\n")], {type:"text/csv;charset=utf-8"});
  const a = document.createElement("a"); a.href = URL.createObjectURL(blob); a.download = "marcajes_" + new Date().toISOString().slice(0, 10) + ".csv";
  document.body.append(a); a.click(); a.remove(); setTimeout(() => URL.revokeObjectURL(a.href), 2000);
}
h$("histbox").ontoggle = cargarHist; h$("hist-dias").onchange = cargarHist; h$("h-csv").onclick = exportarCsv;
["entrada","salida"].forEach(a => h$("h-" + a).onclick = () => { histAccion = a; ["entrada","salida"].forEach(b => h$("h-" + b).setAttribute("aria-pressed", String(b === a))); pintarHist(); });
setInterval(cargarHist, 60000);
document.getElementById("snd").onclick = () => { sonido = !sonido; const b = document.getElementById("snd"); b.replaceChildren(ico(sonido ? "bell" : "bell-off"), el("span","", sonido ? "Sonido encendido" : "Sonido apagado")); if (sonido) pitar(); };
function insignia(estado){ const e = E[estado] || {t:estado, i:null}; return con(el("span","b "+estado), ...(e.i ? [ico(e.i)] : []), e.t); }
function favicon(c){ document.getElementById("fav").href = "data:image/svg+xml," + encodeURIComponent("<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 16 16'><circle cx='8' cy='8' r='7' fill='" + c + "'/></svg>"); }
function celda(a, clave){
  const td = el("td");
  if (!a) { td.append(el("span","na","—")); return td; }
  const antes = PREV.est[clave]; PREV.est[clave] = a.estado;
  if (!primera && antes !== undefined && antes !== a.estado) td.className = "cambio-" + (ESTADO_COLOR[a.estado] || "neutro");
  td.append(insignia(a.estado));
  if (a.duplicada) td.append(" ", el("span","dup","×"+a.exitos+" duplicada"));
  const l = el("div","small"); let t = "programada " + (a.programada || "?");
  if (a.hora) t += " · marcó " + a.hora + (a.origen === "portal" ? " (detectada en el portal)" : "");
  if (a.detalle) t += " · " + a.detalle;
  l.textContent = t; td.append(l); return td;
}
function pintar(d){
  const cab = document.getElementById("cab"), tit = document.getElementById("titulo");
  if (d.error){ tit.textContent = "Error: " + d.error; return; }
  ULTIMO = d;
  const nv = NIV[d.nivel] || NIV.ok; cab.className = "estado " + d.nivel + (!primera && d.nivel !== ultimoNivel ? " nivelcambio" : "");
  document.getElementById("cab-ic").replaceChildren(ico(nv.i)); tit.textContent = nv.t;
  document.getElementById("sub").textContent = new Date(d.ahora).toLocaleString("es-CO", {dateStyle:"full", timeStyle:"short"});
  const ms = document.getElementById("msgs"); ms.replaceChildren();
  d.mensajes.forEach(m => ms.append(con(el("li", m.nivel), ico(m.nivel === "critico" ? "bad" : m.nivel === "aviso" ? "warn" : "ok"), m.texto)));
  document.title = (d.nivel === "ok" ? "" : "[" + nv.t + "] ") + "GeoVic · Monitor"; favicon(nv.c);
  if (d.nivel === "critico" && ultimoNivel !== "critico" && sonido) pitar();
  ultimoNivel = d.nivel;

  const p = d.programador, g = document.getElementById("prog"); g.replaceChildren();
  const kv = (k, v, c, i) => { const x = el("div","kpi"); x.append(el("b","",k), con(el("span", c || ""), ...(i ? [ico(i)] : []), v)); g.append(x); };
  kv("Estado", p.vivo ? "Vivo" : "Sin latido", p.vivo ? "okc" : "error", p.vivo ? "ok" : "bad");
  kv("Último latido", p.edad_seg === null ? "—" : "hace " + p.edad_seg + " s");
  kv("Scheduler", p.scheduler_ok === true ? "Responde" : p.scheduler_ok === false ? "NO responde" : (p.fase || "—"), p.scheduler_ok === false ? "error" : p.scheduler_ok ? "okc" : "", p.scheduler_ok === true ? "check" : p.scheduler_ok === false ? "bad" : "");
  kv("Instancias", p.instancias === null ? "?" : String(p.instancias), p.instancias > 1 ? "aviso" : "", p.instancias > 1 ? "warn" : "");
  kv("PID", p.pid || "—"); kv("Arranques hoy", String(p.arranques_hoy));

  const r = document.getElementById("resumen"); r.replaceChildren();
  ["entrada","salida"].forEach(k => {
    const bloque = el("div"), lado = el("div","lado"), cuentas = Object.entries(d.resumen[k]).filter(([,n]) => n > 0);
    lado.append(con(el("h3"), (k === "entrada" ? "Entradas" : "Salidas") + " ", el("small","","(" + d.resumen.empleados + " empleados)")));
    const chips = el("div","chips"); cuentas.forEach(([e,n]) => { const num = el("span"); contar(num, k+":"+e, n); chips.append(con(insignia(e), " ", num)); });
    lado.append(chips); bloque.append(donut(k, cuentas), lado); r.append(bloque);
  });
  document.getElementById("alertas").textContent = "Alertas hoy: " + d.alertas.total + (d.alertas.total ? " · " + Object.entries(d.alertas.por_usuario).map(([n,c]) => n + " " + c).join(", ") : "");

  // Grupos: "activo" (debe marcar hoy), "ausente" (vacaciones, licencia, cubierto por otro: vuelve solo) e "inactivo"
  // (desactivado en employees.json, o desactivado/retirado desde el monitor: sin fecha de vuelta). Los anillos de arriba
  // cuentan solo a los activos, así que la tabla principal ya coincide con ellos.
  const hoy = String(d.ahora).slice(0,10);
  const vigente = n => n.desde <= hoy && (!n.hasta || n.hasta >= hoy);
  const grupoDe = f => {
    if (f.activo === false || f.dia === "desactivado") return "inactivo";
    if ((f.novedades || []).some(n => vigente(n) && (n.tipo === "desactivado" || n.tipo === "retiro"))) return "inactivo";
    return String(f.dia || "").startsWith("ausente") ? "ausente" : "activo";
  };
  const conProblema = f => !!(f.entrada && (f.entrada.estado === "vencida" || f.entrada.estado === "no_confirmada"));
  const horaDe = f => String(f.entrada && f.entrada.programada);
  const porId = (a, b) => String(a.id || a.nombre).localeCompare(String(b.id || b.nombre), "es", {numeric:true});   // emp2 antes que emp10
  const ORDENES = {
    prioridad: (a, b) => (conProblema(a) ? 0 : 1) - (conProblema(b) ? 0 : 1) || horaDe(a).localeCompare(horaDe(b)) || porId(a, b),
    id: porId,
    nombre: (a, b) => String(a.nombre).localeCompare(String(b.nombre), "es", {sensitivity:"base"}) || porId(a, b),
    hora: (a, b) => horaDe(a).localeCompare(horaDe(b)) || porId(a, b),
  };
  const grupos = {activo:[], ausente:[], inactivo:[]};
  d.empleados.forEach(f => grupos[grupoDe(f)].push(f));
  Object.values(grupos).forEach(g => g.sort(ORDENES[ordenSel] || ORDENES.prioridad));
  // Fuera del orden "Prioridad" un problema podría quedar abajo: el contador lo mantiene a la vista.
  const nProb = d.empleados.filter(conProblema).length, pb = document.getElementById("orden-prob");
  pb.hidden = !(ordenSel !== "prioridad" && nProb); pb.textContent = nProb + " con problema";
  const tb = document.getElementById("filas"); tb.replaceChildren();
  const filaEmp = (f, grupo) => {
    const tr = el("tr", [conProblema(f) ? "f-crit" : "", grupo === "ausente" ? "f-aus" : "", grupo === "inactivo" ? "f-inact" : ""].filter(Boolean).join(" "));
    const t1 = el("td"), caja = el("div","emp"), info = el("div","emp-txt");
    const sub = el("div","sub-emp");   // id · día, y a su lado las acciones (una línea menos por fila)
    sub.append(el("div","small", (f.id ? f.id + " · " : "") + (f.dia === "desactivado" ? "desactivado en employees.json (se reactiva a mano)" : f.dia)));
    info.append(el("b","",f.nombre), sub);
    caja.append(avatar(f), info); t1.append(caja);
    if (f.reemplazo) info.append(con(el("div","nov"), el("span","b rem", f.reemplazo)));
    (f.novedades || []).forEach(n => {
      const fila = con(el("div","nov"), el("span","b", textoNov(n)));
      if (puedeEditar) { const b = el("button","mini", n.desde < hoy ? "Reactivar" : "Quitar"); b.type = "button"; b.onclick = () => terminarNov(f, n, hoy); fila.append(b); }
      info.append(fila);
    });
    if (puedeEditar) {
      const acc = el("div","nov");
      if (f.dia !== "desactivado") { const b = el("button","mini","+ Novedad"); b.type = "button"; b.onclick = () => abrirNov(f); acc.append(b); }
      const bn = el("button","mini","Editar nombre"); bn.type = "button"; bn.onclick = () => abrirNom(f); acc.append(bn);
      sub.append(acc);
    }
    const clave = f.id || f.nombre;
    tr.append(t1, celda(f.entrada, clave + ":entrada"), celda(f.salida, clave + ":salida"));
    const tl = el("td");
    if (f.login) { tl.append(con(el("span", f.login.ok ? "okc" : "error"), ico(f.login.ok ? "check" : "x"), " " + f.login.hora + (f.login.ok ? "" : " " + (f.login.motivo || ""))));
      if (f.fallos_login) tl.append(el("div","small", f.fallos_login + " fallo(s) hoy")); } else tl.append(el("span","na","sin eventos"));
    tr.append(tl);
    return tr;
  };
  const cabeza = (texto, cuenta, plegable, abierto) => {
    const tr = el("tr","grupo"), td = el("td"); td.colSpan = 4;
    if (plegable) {
      const b = el("button","mini", (abierto ? "▾ " : "▸ ") + texto + " (" + cuenta + ")"); b.type = "button"; b.setAttribute("aria-expanded", String(abierto));
      b.onclick = () => { inactAbierto = !inactAbierto; pintar(ULTIMO); }; td.append(b);
    } else td.append(texto + " (" + cuenta + ")");
    tr.append(td); return tr;
  };
  grupos.activo.forEach(f => tb.append(filaEmp(f, "activo")));
  if (grupos.ausente.length) { tb.append(cabeza("Ausentes hoy", grupos.ausente.length, false)); grupos.ausente.forEach(f => tb.append(filaEmp(f, "ausente"))); }
  if (grupos.inactivo.length) { tb.append(cabeza("Inactivos", grupos.inactivo.length, true, inactAbierto)); if (inactAbierto) grupos.inactivo.forEach(f => tb.append(filaEmp(f, "inactivo"))); }

  const a = document.getElementById("act"); a.replaceChildren();
  const vistas = new Set();
  d.actividad.forEach(x => { const k = x.hora + "|" + x.nombre + "|" + x.texto; vistas.add(k);
    const li = el("li", [x.nivel, !primera && !PREV.act.has(k) ? "nuevo" : ""].filter(Boolean).join(" "));
    li.append(el("span","h",x.hora), el("span","n",x.nombre), el("span","",x.texto)); a.append(li); });
  PREV.act = vistas;
  document.getElementById("ult").textContent = "última lectura " + new Date().toLocaleTimeString("es-CO");
  primera = false;
}
async function ciclo(){
  try { const r = await fetch(URL_API, {cache:"no-store", headers:H()}); if (r.status === 401) { document.getElementById("titulo").textContent = "Falta el token: abre la página con ?t=…"; return; } pintar(await r.json()); }
  catch(e){ document.getElementById("titulo").textContent = "Sin conexión con el monitor"; document.getElementById("cab").className = "estado critico"; document.getElementById("cab-ic").replaceChildren(ico("bad")); }
}
const TXT = {reiniciar:"reiniciar", detener:"DETENER (no marcará nada hasta que lo inicies)", iniciar:"iniciar"};
async function accion(nombre, forzar){
  const msg = document.getElementById("ctlmsg"), botones = [...document.querySelectorAll("#ctl button")];
  botones.forEach(b => b.disabled = true); msg.textContent = "Trabajando… (puede tardar unos segundos)";
  try {
    const r = await fetch("/api/accion", {method:"POST",
      headers:H({"Content-Type":"application/json","X-GeoVic-Accion":"1"}), body: JSON.stringify({accion:nombre, forzar:!!forzar})});
    const d = await r.json();
    if (r.status === 409 && d.bloqueado && !forzar) {
      msg.textContent = "";
      if (confirm(d.mensaje + "\n\nReiniciar ahora puede dejar ese marcaje a medias o sin confirmar.\n¿Hacerlo de todos modos?")) return accion(nombre, true);
    } else msg.textContent = (d.ok ? "Listo: " : "Error: ") + d.mensaje;
  } catch(e){ msg.textContent = "Error: no se pudo contactar con el monitor."; }
  botones.forEach(b => b.disabled = false); ciclo();
}
for (const n of ["reiniciar","detener","iniciar"]) document.getElementById("b-"+n).onclick = () => { if (confirm("¿Seguro que quieres " + TXT[n] + " el programador?")) accion(n, false); };
let pendientes = [];
document.getElementById("b-marcar").onclick = () => {
  const lista = pendientes.map(p => "• " + p.nombre + " — " + p.accion).join("\n");
  if (confirm("Se intentará marcar:\n\n" + lista + "\n\nSolo se hace clic si el portal ofrece ese botón (si ya está marcado, no se duplica).\n¿Continuar?")) accion("marcar_pendientes", false);
};
// --- Novedades: vacaciones, desactivar, retiro (solo desde este equipo, igual que los botones) ---
let puedeEditar = false, empNov = null, empNom = null;
async function enviarNom(cuerpo){
  const r = await fetch("/api/accion", {method:"POST",
    headers:H({"Content-Type":"application/json","X-GeoVic-Accion":"1"}), body: JSON.stringify({accion:"nombre", ...cuerpo})});
  return r.json();
}
function abrirNom(f){
  empNom = f;
  document.getElementById("nom-tit").textContent = "Editar nombre · " + f.id;
  document.getElementById("nom-id").textContent = f.nombre_original ? "Nombre en employees.json: " + f.nombre_original : "";
  document.getElementById("nom-texto").value = f.nombre || "";
  document.getElementById("nom-msg").textContent = "";
  document.getElementById("nom-restablecer").hidden = !f.nombre_original;
  document.getElementById("nom").showModal();
  const t = document.getElementById("nom-texto"); t.focus(); t.select();
}
document.getElementById("nom-cancelar").onclick = () => document.getElementById("nom").close();
async function guardarNom(cuerpo){
  const msg = document.getElementById("nom-msg"), botones = document.querySelectorAll("#nom-form button");
  botones.forEach(b => b.disabled = true); msg.textContent = "Guardando…";
  try {
    const d = await enviarNom(cuerpo);
    if (d.ok) { document.getElementById("nom").close(); document.getElementById("ctlmsg").textContent = d.mensaje; ciclo(); }
    else msg.textContent = d.mensaje;
  } catch(e){ msg.textContent = "No se pudo contactar con el monitor."; }
  botones.forEach(b => b.disabled = false);
}
document.getElementById("nom-form").onsubmit = ev => { ev.preventDefault(); guardarNom({op:"guardar", emp_id:empNom.id, nombre:document.getElementById("nom-texto").value}); };
document.getElementById("nom-restablecer").onclick = () => { if (confirm("Volver al nombre de employees.json (" + empNom.nombre_original + ")?")) guardarNom({op:"restablecer", emp_id:empNom.id}); };
const fecha = s => s ? s.slice(8,10) + "/" + s.slice(5,7) + "/" + s.slice(0,4) : "";
function textoNov(n){
  if (n.tipo === "retiro") return "retiro: no marca desde " + fecha(n.desde);
  if (n.tipo === "desactivado") return "desactivado desde " + fecha(n.desde);
  return n.motivo + " " + fecha(n.desde) + (n.hasta ? " → " + fecha(n.hasta) : " → sin fecha de fin");
}
async function enviarNov(cuerpo, forzar){
  const r = await fetch("/api/accion", {method:"POST",
    headers:H({"Content-Type":"application/json","X-GeoVic-Accion":"1"}), body: JSON.stringify({accion:"novedad", forzar:!!forzar, ...cuerpo})});
  const d = await r.json();
  if (r.status === 409 && d.bloqueado && !forzar) {
    if (confirm(d.mensaje + "\n\n¿Guardar de todos modos?")) return enviarNov(cuerpo, true);
    return {ok:false, mensaje:"No se guardó nada."};
  }
  return d;
}
function mostrarCampos(){
  const t = document.querySelector("#nov-form input[name=tipo]:checked").value;
  document.getElementById("c-ausencia").hidden = t !== "ausencia";
  document.getElementById("c-retiro").hidden = t !== "retiro";
  document.getElementById("n-desde").required = t === "ausencia";
  document.getElementById("n-ultimo").required = t === "retiro";
}
document.querySelectorAll("#nov-form input[name=tipo]").forEach(r => r.onchange = mostrarCampos);
function abrirNov(f){
  empNov = f;
  const form = document.getElementById("nov-form"); form.reset();
  document.getElementById("nov-tit").textContent = "Novedad · " + f.nombre;
  document.getElementById("nov-msg").textContent = "";
  const hoy = new Date(); hoy.setMinutes(hoy.getMinutes() - hoy.getTimezoneOffset());
  document.getElementById("n-desde").value = hoy.toISOString().slice(0,10);
  mostrarCampos(); document.getElementById("nov").showModal();
}
document.getElementById("nov-cancelar").onclick = () => document.getElementById("nov").close();
document.getElementById("nov-form").onsubmit = async ev => {
  ev.preventDefault();
  const tipo = document.querySelector("#nov-form input[name=tipo]:checked").value, msg = document.getElementById("nov-msg");
  const cuerpo = {op:"agregar", emp_id:empNov.id, tipo, desde:document.getElementById("n-desde").value,
                  hasta:document.getElementById("n-hasta").value || null, motivo:document.getElementById("n-motivo").value,
                  ultimo_dia:document.getElementById("n-ultimo").value};
  if (tipo === "desactivado" && !confirm(empNov.nombre + " dejará de marcar desde HOY hasta que lo reactives. ¿Continuar?")) return;
  const g = document.getElementById("nov-guardar"); g.disabled = true; msg.textContent = "Guardando…";
  try {
    const d = await enviarNov(cuerpo, false);
    if (d.ok) { document.getElementById("nov").close(); document.getElementById("ctlmsg").textContent = d.mensaje; ciclo(); }
    else msg.textContent = d.mensaje;
  } catch(e){ msg.textContent = "No se pudo contactar con el monitor."; }
  g.disabled = false;
};
async function terminarNov(f, n, hoy){
  const enCurso = n.desde <= hoy;
  const txt = enCurso ? f.nombre + " vuelve a marcar desde HOY (" + textoNov(n) + ").\n\nSi ya pasó su hora de entrada, el programador la marcará en su próxima revisión horaria (hasta las 12:00)."
                      : "Quitar la novedad de " + f.nombre + ": " + textoNov(n) + ".";
  if (!confirm(txt + "\n\n¿Continuar?")) return;
  try { const d = await enviarNov({op:"terminar", id:n.id}, true); document.getElementById("ctlmsg").textContent = (d.ok ? "" : "Error: ") + d.mensaje; }
  catch(e){ document.getElementById("ctlmsg").textContent = "Error: no se pudo contactar con el monitor."; }
  ciclo();
}
async function cicloControl(){
  try {
    const r = await fetch("/api/control", {cache:"no-store", headers:H()}); const d = await r.json();
    if (puedeEditar !== !!d.permitido) { puedeEditar = !!d.permitido; ciclo(); }
    document.getElementById("ctl").hidden = !d.permitido;
    pendientes = d.pendientes || [];
    document.getElementById("vig").textContent = d.vigilante ? "Vigilante activo: reinicia el programador si se detiene solo" : "";
    const bm = document.getElementById("b-marcar"); bm.hidden = !pendientes.length;
    document.getElementById("t-marcar").textContent = "Marcar pendientes (" + pendientes.length + ")";
    ["reiniciar","detener"].forEach(n => document.getElementById("b-"+n).title = d.bloqueo ? "Ahora no conviene: " + d.bloqueo : "");
  } catch(e){}
}
async function cicloLog(){
  const caja = document.getElementById("logbox"); if (!caja.open) return;
  const pre = document.getElementById("logtxt");
  try {
    const f = document.getElementById("logsel").value;
    const r = await fetch("/api/log?f=" + f + "&n=300", {cache:"no-store", headers:H()});
    const d = await r.json(); const solo = document.getElementById("logsolo").checked;
    const abajo = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 30;
    pre.replaceChildren();
    d.lineas.filter(l => !solo || /ERROR|WARNING|❌|⚠/.test(l)).forEach(l => {
      pre.append(el("div", /ERROR|❌/.test(l) ? "e" : /WARNING|⚠/.test(l) ? "w" : "", l));
    });
    if (!pre.childNodes.length) pre.textContent = "Sin líneas todavía hoy.";
    if (abajo) pre.scrollTop = pre.scrollHeight;
    document.getElementById("logarch").textContent = d.archivo || "";
  } catch(e){ pre.textContent = "No se pudo leer el log."; }
}
document.getElementById("logbox").addEventListener("toggle", cicloLog);
document.getElementById("logsel").onchange = cicloLog; document.getElementById("logsolo").onchange = cicloLog;
ciclo(); setInterval(ciclo, 5000); setInterval(cicloLog, 5000); cicloControl(); setInterval(cicloControl, 5000);
</script></body></html>
"""


def main() -> int:
    parser = argparse.ArgumentParser(description="Monitor web de solo lectura del programador.")
    parser.add_argument("--host", default="127.0.0.1", help="dirección donde escuchar (por defecto solo este equipo)")
    parser.add_argument("--puerto", type=int, default=PUERTO)
    parser.add_argument("--token", help="obligatorio si --host no es local; también vale %s o config/monitor_token.txt" % _VAR_TOKEN)
    parser.add_argument("--crear-token", action="store_true", help="crea config/monitor_token.txt con un token aleatorio y sale")
    parser.add_argument("--empleados", help="ruta de employees.json (para pruebas)")
    parser.add_argument("--abrir", action="store_true", help="abrir el navegador")
    args = parser.parse_args()

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    desactivar_seleccion_consola()  # un clic en la ventana no debe congelar el monitor

    if args.crear_token:
        try:
            ruta = crear_token()
        except FileExistsError:
            print(f"❌ Ya existe {_ruta_token()}; no lo piso. Bórralo a mano si quieres uno nuevo.")
            return 1
        print(f"✅ Token creado en {ruta}\n   Reinicia el monitor (detener_monitor.bat y luego monitor.bat) para que lo use.")
        return 0

    try:
        args.token = resolver_token(args.token)
    except ValueError as e:
        print(f"❌ {e}")
        return 2

    if args.host not in _LOCALES and not args.token:
        print("❌ Para escuchar en la red hay que indicar --token (la página muestra nombres y horarios del personal).")
        return 2

    try:
        servidor = Monitor((args.host, args.puerto), args.token, Path(args.empleados) if args.empleados else None)
    except OSError as e:
        print(f"❌ No se pudo abrir el puerto {args.puerto}: {e}\n   ¿Ya hay un monitor abierto? Usa --puerto OTRO.")
        return 1
    ajenos = oyentes_ajenos(args.puerto)
    if ajenos:
        servidor.server_close()
        print(f"❌ Otro proceso (PID {', '.join(str(p) for p in ajenos)}) también escucha en el puerto {args.puerto}: "
              f"podría recibir tu token. No se inicia. Comprueba con `netstat -ano | findstr :{args.puerto}` o usa --puerto OTRO.")
        return 1

    if args.host not in _LOCALES:
        print("⚠️  Modo red: el monitor habla HTTP SIN cifrar. El token, los nombres y los horarios viajan en claro por la red.\n"
              "   Úsalo solo en una red de confianza, o mejor deja el monitor en local y entra por un túnel (SSH o VPN).")
    if vigilante.activo(RAIZ):
        servidor.vigilante = vigilante.Vigilante(RAIZ, bitacora.LOG_DIR, bitacora.leer_latido,
                                                 lambda: len(control_programador.procesos_programador()),
                                                 control_programador.iniciar, bitacora.registrar)
        servidor.vigilante.start()
        print(f"🛡  Vigilante activo: si el programador se detiene solo, se reinicia a los {vigilante.GRACIA_S // 60} min "
              f"(máx. {vigilante.MAX_POR_HORA} por hora). 'Detener' y detener_programador.bat se respetan.")
    url = f"http://{'127.0.0.1' if args.host in ('0.0.0.0', '') else args.host}:{args.puerto}/" + (f"?t={args.token}" if args.token else "")
    contar_instancias()  # la primera lectura de procesos tarda varios segundos en Windows; así la página abre al instante
    print(f"✅ Monitor en {url}   (Ctrl+C para cerrar)")
    if args.abrir:
        webbrowser.open(url)
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        print("\nMonitor cerrado.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
