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
import sqlite3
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

from src import incidencias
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
    latido = bitacora.leer_latido()
    estado = estado_monitor.calcular_estado(
        ahora, con_novedades, registros,
        bitacora.leer_eventos(ahora.strftime("%Y%m%d")), latido,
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
    operativo = incidencias.resumen_operativo(bitacora.LOG_DIR, latido)
    estado["operativo"] = operativo
    abiertas = sum(not c["cierre"] for c in operativo["casos"])
    avisos = []
    if operativo.get("error"):
        avisos.append(operativo["error"])
    if abiertas:
        avisos.append(f"Incidencias por resolver: {abiertas}")
    if operativo.get("intentos"):
        avisos.append("Falló la entrega de avisos. Reintentos en curso.")
    if operativo["salud"]["incidencias"] is False:
        avisos.append("Incidencias solo locales. Configura un segundo check en ping_incidencias.txt.")
    for aviso in avisos:
        estado["mensajes"].append({"nivel": "aviso", "texto": aviso})
        if estado["nivel"] == "ok":
            estado["nivel"] = "aviso"
    return estado


def leer_historial(ruta_empleados: Optional[Path] = None, dias: int = 14, hoy=None) -> Dict:
    """Historial de marcajes de los últimos `dias` días (ver src/historial.py). Solo lectura, sin credenciales."""
    try:
        crudos = dl.leer_empleados(ruta_empleados) if ruta_empleados else dl.leer_empleados()
    except (ValueError, OSError) as e:
        return {"error": f"No se pudo leer la lista de empleados: {e}"}
    mapa_nombres, _ = nombres.leer(_ruta_nombres(ruta_empleados))       # mismos nombres que ve la tabla
    empleados = _sin_credenciales(nombres.aplicar(crudos, mapa_nombres))
    hoy = hoy or datetime.now().date()
    datos = historial.construir(_leer_registros(empleados), empleados, dias, hoy)
    datos["estadisticas"] = historial.estadisticas(hoy, datos["dias_pedidos"], bitacora.leer_eventos)
    return datos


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
ACCIONES = ("iniciar", "detener", "reiniciar", "marcar_pendientes", "novedad", "nombre", "revisar", "resolver")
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
            if accion in ("revisar", "resolver"):
                if not self.server.token:
                    return self._json(403, {"ok": False, "mensaje": "Configura el token para gestionar incidencias."})
                numero = datos.get("numero")
                solucion = (datos.get("solucion") or "") if accion == "resolver" else None
                try:
                    incidencias.actualizar(bitacora.LOG_DIR, numero, solucion)
                except ValueError as exc:
                    return self._json(400, {"ok": False, "mensaje": str(exc)})
                except (OSError, sqlite3.Error):
                    return self._json(503, {"ok": False, "mensaje": "Incidencias no disponibles."})
                bitacora.registrar("control", accion=accion, numero=numero, solucion=solucion, ok=True)
                self.server.invalidar_estado()
                return self._json(200, {"ok": True, "mensaje": "Incidencia actualizada."})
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


def _pagina():
    """Empaquetar recursos locales en memoria. Se conserva el nonce por respuesta."""
    web = Path(__file__).resolve().parent / "monitor_web"
    pagina = (web / "monitor.html").read_text(encoding="utf-8")
    for recurso in ("css", "js"):
        contenido = (web / f"monitor.{recurso}").read_text(encoding="utf-8")
        pagina = pagina.replace("{{" + recurso + "}}", contenido)
    return pagina


PAGINA = _pagina()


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
