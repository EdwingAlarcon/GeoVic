"""Incidencias locales y cola de transiciones del segundo check, sin URLs ni credenciales."""
import logging
import sqlite3
import threading
import time
from contextlib import closing, contextmanager
from datetime import datetime

from . import senal

LOG = logging.getLogger(__name__)
ARCHIVO = "incidencias.sqlite3"
_despertar = threading.Event()


@contextmanager
def _db(directorio):
    directorio.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(directorio / ARCHIVO), timeout=2)) as db:
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE IF NOT EXISTS casos(
                id INTEGER PRIMARY KEY AUTOINCREMENT, creado TEXT, empleado TEXT,
                accion TEXT, motivo TEXT, revision TEXT, cierre TEXT, solucion TEXT);
            CREATE TABLE IF NOT EXISTS cola(
                id INTEGER PRIMARY KEY AUTOINCREMENT, fallo INTEGER, intentos INTEGER DEFAULT 0,
                proximo REAL DEFAULT 0);
        """)
        with db:
            yield db


def _abiertos(db):
    return db.execute("SELECT count(*) FROM casos WHERE cierre IS NULL").fetchone()[0]


def abrir(directorio, empleado, accion, motivo):
    ahora = datetime.now().isoformat(timespec="seconds")
    with _db(directorio) as db:
        db.execute("BEGIN IMMEDIATE")
        anterior = db.execute("""SELECT id FROM casos WHERE cierre IS NULL AND creado >= ?
            AND empleado=? AND accion=? AND motivo=?""", (ahora[:10], empleado, accion, motivo)).fetchone()
        if anterior:
            return anterior[0]
        if not _abiertos(db):
            # Si el canal seguía caído y se ha abierto otro caso, un UP pendiente
            # informaría de una recuperación que ya no existe.
            db.execute("DELETE FROM cola WHERE fallo=0")
            if not db.execute("SELECT 1 FROM cola LIMIT 1").fetchone():
                db.execute("INSERT INTO cola(fallo) VALUES (1)")
        numero = db.execute("INSERT INTO casos(creado,empleado,accion,motivo) VALUES(?,?,?,?)",
                            (ahora, empleado, accion, motivo)).lastrowid
    _despertar.set()
    return numero


def actualizar(directorio, numero, solucion=None):
    """Reconocer o resolver sin alterar los registros de asistencia."""
    if type(numero) is not int or not 0 < numero < 2**63:
        raise ValueError("Número de incidencia inválido")
    ahora = datetime.now().isoformat(timespec="seconds")
    with _db(directorio) as db:
        db.execute("BEGIN IMMEDIATE")
        if solucion is None:
            cambio = db.execute("UPDATE casos SET revision=? WHERE id=? AND cierre IS NULL AND revision IS NULL",
                                (ahora, numero))
        else:
            if solucion not in ("verificado", "corregido", "descartado"):
                raise ValueError("Selecciona el resultado de la revisión")
            cambio = db.execute("UPDATE casos SET cierre=?, solucion=? WHERE id=? AND cierre IS NULL",
                                (ahora, solucion, numero))
        if not cambio.rowcount:
            raise ValueError("Incidencia inexistente o ya actualizada")
        if solucion and not _abiertos(db):
            db.execute("INSERT INTO cola(fallo) VALUES (0)")
    _despertar.set()


def panel(directorio):
    if not (directorio / ARCHIVO).exists():
        return {"casos": [], "pendientes": 0, "intentos": 0}
    with _db(directorio) as db:
        casos = db.execute("""SELECT * FROM casos WHERE cierre IS NULL OR id IN
            (SELECT id FROM casos WHERE cierre IS NOT NULL ORDER BY cierre DESC LIMIT 20)
            ORDER BY cierre IS NOT NULL, id DESC""")
        filas = [dict(c) for c in casos]
        pendientes, intentos = db.execute("SELECT count(*),coalesce(max(intentos),0) FROM cola").fetchone()
        return {"casos": filas, "pendientes": pendientes, "intentos": intentos}


def entregar(directorio, url, enviar=senal.enviar, reloj=time.time):
    """Un único consumidor por instalación. Nunca mantener la transacción durante la red."""
    with _db(directorio) as db:
        evento = db.execute("SELECT * FROM cola ORDER BY id LIMIT 1").fetchone()
        ahora = reloj()
        if evento and evento["proximo"] > ahora:
            return min(120, evento["proximo"] - ahora)
        fallo = evento["fallo"] if evento else _abiertos(db)
    try:
        error = enviar(senal.url_fallo(url) if fallo else url)
    except Exception as exc:
        error = type(exc).__name__
    if error:
        LOG.warning("Canal de incidencias sin respuesta. Se reintentará la entrega.")
        if not evento:
            return 30
        pausa = min(120, 5 * 2 ** min(evento["intentos"], 5))
        with _db(directorio) as db:
            db.execute("UPDATE cola SET intentos=intentos+1, proximo=? WHERE id=?",
                       (reloj() + pausa, evento["id"]))
        return pausa
    if evento:
        with _db(directorio) as db:
            db.execute("DELETE FROM cola WHERE id=?", (evento["id"],))
        return 5
    return 120


def iniciar(directorio, url):
    def bucle():
        while True:
            _despertar.clear()
            try:
                espera = entregar(directorio, url)
            except (sqlite3.Error, OSError):
                LOG.exception("No se pudo procesar la cola de incidencias")
                espera = 30
            # El monitor cambia la base desde otro proceso. Detectar cierres en <= 5 s.
            limite = time.monotonic() + espera
            while not _despertar.wait(max(0, min(5, limite - time.monotonic()))):
                if time.monotonic() >= limite:
                    break
                try:
                    with _db(directorio) as db:
                        if db.execute("SELECT 1 FROM cola WHERE proximo<=? LIMIT 1", (time.time(),)).fetchone():
                            break
                except (sqlite3.Error, OSError):
                    break
    threading.Thread(target=bucle, name="incidencias", daemon=True).start()


def resumen_operativo(directorio, latido):
    """Solo campos públicos del latido. Nunca publicar las URL de los checks."""
    import shutil
    import psutil

    origen = (latido or {}).get("salud") or {}
    if not isinstance(origen, dict):
        origen = {}
    salud = {k: origen.get(k) for k in ("paquete", "sandbox", "vida", "incidencias", "conciliacion")}
    try:
        # Cada petición del monitor puede correr en un hilo nuevo. Sin intervalo,
        # la primera muestra de ese hilo siempre sería cero.
        salud.update(cpu=psutil.cpu_percent(interval=0.1), ram=psutil.virtual_memory().percent,
                     libre=round(shutil.disk_usage(directorio).free / (1024 ** 3), 1))
    except (OSError, psutil.Error):
        pass
    try:
        return dict(panel(directorio), salud=salud)
    except (sqlite3.Error, OSError):
        return {"casos": [], "salud": salud, "error": "No se pudo leer la base de incidencias"}
