"""Nombres completos de los empleados, editables desde el monitor.

Se guardan en config/nombres.json, junto a employees.json pero SIN credenciales: el monitor escribe solo
aquí y nunca toca el archivo de usuarios y contraseñas (mismo criterio que novedades.json):

    {"nombres": {"emp7": "Alexander Castro Bornacelys", "emp12": "Heiner Yamid Lozano Martínez"}}

Un nombre de aquí SUSTITUYE al "nombre" de employees.json. Solo es una etiqueta: marcar, reintentar y
confirmar usan el id, el usuario y la contraseña, nunca el nombre.

- El monitor lo relee en cada lectura: el cambio se ve en segundos, sin reiniciar nada.
- El programador lo lee al arrancar (empleados.cargar_empleados): sus logs, alertas y trabajos usan el
  nombre nuevo desde el siguiente reinicio. Los eventos y líneas ya escritas conservan el nombre con el que
  se escribieron.

Un archivo que no existe = sin cambios. Uno que existe pero no se puede leer no borra los nombres: se usa la
última lectura buena y se avisa (y no se guarda nada hasta corregirlo).
"""
import json
import re
import threading
from pathlib import Path
from typing import Dict, List, Optional, Tuple

NOMBRE_ARCHIVO = "nombres.json"
NOMBRE_MAX = 80

_ULTIMO_BUENO: Dict[str, Dict[str, str]] = {}
_candado_escritura = threading.Lock()
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f  ]")  # saltos de línea y otros: no deben llegar a los logs


class NombreInvalido(ValueError):
    """Datos rechazados al guardar: el mensaje se muestra tal cual en el monitor."""


def ruta_nombres(ruta_empleados: Path) -> Path:
    """nombres.json vive junto a employees.json (así los tests con un employees.json temporal quedan aislados)."""
    return Path(ruta_empleados).parent / NOMBRE_ARCHIVO


def validar(texto) -> str:
    """Nombre limpio: sin espacios sobrantes, sin caracteres de control, de 1 a NOMBRE_MAX caracteres."""
    if not isinstance(texto, str):
        raise NombreInvalido("El nombre debe ser texto.")
    if _CONTROL.search(texto):
        raise NombreInvalido("El nombre no puede tener saltos de línea ni caracteres de control.")
    limpio = " ".join(texto.split())
    if not limpio:
        raise NombreInvalido("Escribe el nombre completo.")
    if len(limpio) > NOMBRE_MAX:
        raise NombreInvalido(f"El nombre es demasiado largo (máximo {NOMBRE_MAX} caracteres).")
    return limpio


def leer(ruta: Path) -> Tuple[Dict[str, str], Optional[str]]:
    """(nombres, error). Nunca lanza.

    Sin archivo -> ({}, None). Ilegible -> (última lectura buena o {}, mensaje de error).
    """
    clave = str(Path(ruta).resolve())
    try:
        datos = json.loads(Path(ruta).read_text(encoding="utf-8"))
        crudo = datos.get("nombres") if isinstance(datos, dict) else None
        if not isinstance(crudo, dict):
            raise ValueError("falta el objeto 'nombres'")
    except FileNotFoundError:
        _ULTIMO_BUENO[clave] = {}
        return {}, None
    except (OSError, ValueError) as e:
        return dict(_ULTIMO_BUENO.get(clave, {})), f"{Path(ruta).name} ilegible ({e}): se usa la última lectura válida"
    nombres = {str(k): v for k, v in crudo.items() if isinstance(v, str) and v.strip()}
    _ULTIMO_BUENO[clave] = nombres
    return dict(nombres), None


def aplicar(empleados: List[Dict], nombres: Dict[str, str]) -> List[Dict]:
    """Copias de los empleados con el nombre sustituido donde haya uno guardado. No toca los originales."""
    return [({**e, "nombre": nombres[e.get("id")]} if e.get("id") in nombres else e) for e in empleados]


def _escribir(ruta: Path, nombres: Dict[str, str]) -> None:
    from src.bitacora import escribir_json_atomico
    Path(ruta).parent.mkdir(parents=True, exist_ok=True)
    escribir_json_atomico(Path(ruta), {"nombres": nombres})
    _ULTIMO_BUENO[str(Path(ruta).resolve())] = dict(nombres)


def guardar(ruta: Path, emp_id: str, nombre, ids_validos: List) -> Tuple[Optional[str], str]:
    """Guarda el nombre de un empleado. Devuelve (nombre anterior guardado o None, nombre nuevo ya limpio)."""
    if emp_id not in ids_validos:
        raise NombreInvalido("Ese empleado ya no existe en la lista.")
    limpio = validar(nombre)
    with _candado_escritura:
        actuales, error = leer(ruta)
        if error:
            raise NombreInvalido(f"No se guarda nada: {error}. Corrige o borra el archivo primero.")
        anterior = actuales.get(emp_id)
        _escribir(ruta, {**actuales, emp_id: limpio})
    return anterior, limpio


def restablecer(ruta: Path, emp_id: str) -> Optional[str]:
    """Quita el nombre guardado de un empleado (vuelve el de employees.json). Devuelve el que había, o None."""
    with _candado_escritura:
        actuales, error = leer(ruta)
        if error:
            raise NombreInvalido(f"No se modifica nada: {error}.")
        if emp_id not in actuales:
            raise NombreInvalido("Ese empleado no tiene un nombre editado.")
        resto = {k: v for k, v in actuales.items() if k != emp_id}
        _escribir(ruta, resto)
    return actuales[emp_id]
