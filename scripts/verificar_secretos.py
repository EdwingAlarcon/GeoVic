"""Revisar el índice Git sin imprimir valores. Uso opcional en pre-commit y en CI."""
import re
import subprocess
from pathlib import PurePosixPath

PRIVADOS = {"employees.json", "novedades.json", "nombres.json", "monitor_token.txt",
            "ping_url.txt", "ping_incidencias.txt", ".env"}
PATRONES = (
    re.compile(rb"https://hc-ping\.com/[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", re.I),
    re.compile(rb"-----BEGIN (?:OPENSSH |RSA |EC |DSA )?PRIVATE KEY-----"),
    re.compile(rb"dpapi:[A-Za-z0-9+/]{80,}"),
)


def sensible(nombre, datos):
    ruta = PurePosixPath(nombre.lower())
    if ruta.name in PRIVADOS or ".geovic-respaldos" in ruta.parts:
        return True
    if "logs" in ruta.parts or ruta.suffix in (".sqlite", ".sqlite3"):
        return True
    return any(p.search(datos) for p in PATRONES)


def main():
    indice = subprocess.check_output(["git", "ls-files", "--stage", "-z"])
    problemas = []
    with subprocess.Popen(["git", "cat-file", "--batch"], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE) as objetos:
        try:
            for linea in indice.split(b"\0"):
                if not linea:
                    continue
                campos, ruta = linea.split(b"\t", 1)
                modo, objeto, etapa = campos.split()
                if modo == b"160000":
                    continue
                nombre = ruta.decode("utf-8", errors="replace")
                objetos.stdin.write(objeto + b"\n")
                objetos.stdin.flush()
                _, tipo, longitud = objetos.stdout.readline().split()
                contenido = objetos.stdout.read(int(longitud))
                if tipo != b"blob" or objetos.stdout.read(1) != b"\n":
                    raise RuntimeError("No se pudo verificar el índice")
                if etapa != b"0" or sensible(nombre, contenido):
                    problemas.append(nombre)
        finally:
            objetos.stdin.close()
    if objetos.returncode:
        return 1
    for nombre in problemas:
        print(f"Revisar archivo en el índice: {nombre!r}")
    return int(bool(problemas))


if __name__ == "__main__":
    raise SystemExit(main())
