"""Validación y copia de código. No importa GeoVic ni abre el portal."""
import argparse
import hashlib
import json
import os
import tempfile
import time
from datetime import datetime
from pathlib import Path

OBLIGATORIOS = ("src/programador.py", "src/geovictoria.py", "src/incidencias.py",
                "scripts/monitor.py", "scripts/actualizacion.py",
                "scripts/monitor_web/monitor.html", "scripts/monitor_web/monitor.css",
                "scripts/monitor_web/monitor.js", "config/selectors.json",
                "requirements.txt", "actualizar_servidor.bat")
RAIZ = ("requirements.txt", "setup.bat", "setup.sh", "README.md", "LEEME_PRIMERO.txt",
        "exportar_exclude.txt", ".env.example", "actualizar_servidor.bat", "config/selectors.json")


def ruta_segura(raiz, relativa):
    relativa = Path(relativa)
    if relativa.is_absolute() or ".." in relativa.parts:
        raise ValueError("Ruta fuera de la instalación")
    ruta = raiz / relativa
    if ruta.resolve() != ruta or not ruta.is_relative_to(raiz):
        raise ValueError(f"Ruta no permitida: {relativa}")
    return ruta


def inventario(origen):
    archivos = [Path(n) for n in RAIZ if (origen / n).is_file()]
    archivos.extend(Path(n) for n in OBLIGATORIOS if n.startswith("scripts/monitor_web/")
                    and (origen / n).is_file())
    for carpeta, tipos in (("src", {".py"}), ("scripts", {".py", ".bat", ".ps1", ".md"}),
                           ("tests", {".py"}), ("docs", {".md", ".txt"})):
        for ruta in (origen / carpeta).rglob("*"):
            rel = ruta.relative_to(origen)
            if set(rel.parts) & {"logs", "__pycache__", ".pytest_cache"}:
                continue
            if ruta.suffix.lower() in tipos and ruta.is_file():
                archivos.append(rel)
    if not all(Path(n) in archivos for n in OBLIGATORIOS):
        raise ValueError("Paquete incompleto")
    firmas = {}
    for rel in sorted(archivos):
        contenido = ruta_segura(origen, rel).read_bytes()
        if rel.suffix == ".py":
            compile(contenido, str(rel), "exec")
        if rel.as_posix() == "config/selectors.json":
            if not isinstance(json.loads(contenido), dict):
                raise ValueError("Selectores inválidos")
        firmas[rel] = hashlib.sha256(contenido).hexdigest()
    return firmas


def escribir(ruta, contenido):
    ruta.parent.mkdir(parents=True, exist_ok=True)
    fd, temporal = tempfile.mkstemp(dir=ruta.parent)
    try:
        with os.fdopen(fd, "wb") as archivo:
            archivo.write(contenido)
            archivo.flush()
            os.fsync(archivo.fileno())
        os.replace(temporal, ruta)
    finally:
        Path(temporal).unlink(missing_ok=True)


def identificador(firmas):
    contenido = json.dumps({r.as_posix(): v for r, v in firmas.items()}, sort_keys=True)
    return hashlib.sha256(contenido.encode()).hexdigest()[:12]


def instalar(origen, destino, firmas):
    """Con los procesos detenidos. Guarda solo lo que va a cambiar."""
    base = ruta_segura(destino, ".geovic-respaldos")
    respaldo = base / datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    respaldo.mkdir(parents=True)
    cambios = []
    for rel, firma in firmas.items():
        ruta = ruta_segura(destino, rel)
        if ruta.exists():
            anterior = ruta.read_bytes()
            if hashlib.sha256(anterior).hexdigest() == firma:
                continue
            escribir(respaldo / rel, anterior)
        cambios.append(rel)
    manifiesto = {"paquete": identificador(firmas),
                  "archivos": {r.as_posix(): firmas[r] for r in cambios},
                  "nuevos": [r.as_posix() for r in cambios if not (respaldo / r).exists()]}
    escribir(respaldo / "manifiesto.json", json.dumps(manifiesto, indent=2).encode())
    print("Respaldo de código:", respaldo)
    aplicados = []
    try:
        for rel in cambios:
            ruta = ruta_segura(destino, rel)
            escribir(ruta, ruta_segura(origen, rel).read_bytes())
            aplicados.append(rel)
        for rel, firma in firmas.items():
            if hashlib.sha256(ruta_segura(destino, rel).read_bytes()).hexdigest() != firma:
                raise ValueError(f"Falló la verificación de {rel}")
        escribir(respaldo / "verificado.txt", identificador(firmas).encode("ascii"))
    except BaseException:
        errores = []
        for rel in reversed(aplicados):
            try:
                ruta = ruta_segura(destino, rel)
                if (respaldo / rel).exists():
                    escribir(ruta, (respaldo / rel).read_bytes())
                else:
                    ruta.unlink(missing_ok=True)
            except (OSError, ValueError):
                errores.append(str(rel))
        if errores:
            raise RuntimeError(f"Restauración incompleta en {respaldo}: {errores}")
        print("Se restauró la versión anterior del código.")
        raise
    return respaldo


def esperar_latido(destino, espera=90):
    limite = time.monotonic() + espera
    while True:
        try:
            logs = destino / "src/logs"
            latido = json.loads((logs / "latido.json").read_text(encoding="utf-8"))
            pid = int((logs / "programador.lock").read_text().strip())
            tick = datetime.fromisoformat(latido["tick_scheduler"])
            if (latido["fase"] == "activo" and latido["pid"] == pid
                    and 0 <= (datetime.now() - tick).total_seconds() < 60):
                return True
        except (OSError, ValueError, TypeError, KeyError):
            pass
        if time.monotonic() >= limite:
            return False
        time.sleep(2)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("modo", choices=("validar", "copiar", "latido"))
    ap.add_argument("destino", type=Path)
    args = ap.parse_args()
    origen = Path(__file__).resolve().parents[1]
    destino = args.destino.resolve()
    if (destino.is_relative_to(origen) or origen.is_relative_to(destino)
            or not (destino / "src/programador.py").is_file()):
        raise ValueError("Destino inválido o solapado con el origen")
    if args.modo == "latido":
        return 0 if esperar_latido(destino) else 1
    firmas = inventario(origen)
    print("Paquete validado:", identificador(firmas))
    for relativa in firmas:
        ruta_segura(destino, relativa)
    if ((destino / "config/ping_url.txt").is_file()
            and not (destino / "config/ping_incidencias.txt").is_file()
            and not os.getenv("GEOVICTORIA_INCIDENCIAS_URL")):
        print("[AVISO] Sin segundo check, los fallos quedarán solo en el monitor.")
    if args.modo == "copiar":
        instalar(origen, destino, firmas)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
