"""Conciliación entre lo que el programador marcó (registro_<id>.json) y lo que el portal guardó (reporte "Mi Jornada").

El portal es la verdad: si el programador cree haber marcado y el portal no lo tiene, o las horas difieren, hay que verlo.
Este módulo es PURO (sin red ni navegador):
  - parsear_tablas: tablas leídas de "Mi Jornada" -> {"YYYY-MM-DD": {"entrada": "HH:MM"|None, "salida": ...}}
    (solo fecha y horas: las anotaciones del portal, como licencias o ausencias, no se guardan);
  - comparar: portal vs registro local -> discrepancias;
  - guardar / leer: archivo src/logs/portal_<id>.json con lo último leído.
El portal da la hora al minuto; el programador, al segundo, así que se tolera TOLERANCIA_MIN minutos de diferencia.
"""
import json
import os
import re
from datetime import date, datetime
from pathlib import Path
from typing import Dict, List, Optional

from src import historial

TOLERANCIA_MIN = 1
_FECHA = re.compile(r"(\d{2})-(\d{2})-(\d{4})")
_HORA = re.compile(r"^\d{1,2}:\d{2}$")


def _hora_o_none(texto) -> Optional[str]:
    t = str(texto or "").strip()
    return t if _HORA.match(t) else None


def parsear_tablas(tablas: List[Dict]) -> Dict[str, Dict]:
    """Une las filas de todas las tablas del reporte que tengan columnas Fecha/Entrada/Salida (una tabla por semana)."""
    dias: Dict[str, Dict] = {}
    for t in tablas or []:
        enc = [str(h).strip() for h in t.get("encabezados", [])]
        if "Fecha" not in enc or "Entrada" not in enc or "Salida" not in enc:
            continue
        i_f, i_e, i_s = enc.index("Fecha"), enc.index("Entrada"), enc.index("Salida")     # "Salida" exacta: no "Salida Descanso"
        for fila in t.get("filas", []):
            if len(fila) <= max(i_f, i_e, i_s):
                continue
            m = _FECHA.search(str(fila[i_f]))
            if not m:
                continue                                       # fila de totales u otra cosa
            dia = f"{m.group(3)}-{m.group(2)}-{m.group(1)}"
            dias[dia] = {"entrada": _hora_o_none(fila[i_e]), "salida": _hora_o_none(fila[i_s])}
    return dias


def _min(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def comparar(portal: Dict[str, Dict], registro: Dict, hoy: date, tolerancia_min: int = TOLERANCIA_MIN) -> List[Dict]:
    """Discrepancias por día y acción. Cada una: {"fecha", "accion", "tipo", "local", "portal"} con tipo:
       - "falta_en_portal": el programador marcó y el portal no tiene esa marca (el caso grave);
       - "difiere": las dos tienen hora pero a más de `tolerancia_min` minutos;
       - "solo_portal": el portal tiene una marca que el programador no registró (p. ej. marcó la persona a mano).
    Solo se juzgan los días que el portal devolvió; hoy no se juzga "falta_en_portal" (la marca pudo ser posterior a la lectura)."""
    out: List[Dict] = []
    for dia, datos in sorted(portal.items()):
        marcas = historial._marcas_del_dia(registro.get(dia)) if isinstance(registro, dict) else {}
        for accion in ("entrada", "salida"):
            p = datos.get(accion)
            loc = marcas.get(accion)
            loc_txt = historial._formato(loc["seg"]) if loc else None
            if loc and not p:
                if dia != hoy.isoformat():
                    out.append({"fecha": dia, "accion": accion, "tipo": "falta_en_portal", "local": loc_txt, "portal": None})
            elif p and not loc:
                out.append({"fecha": dia, "accion": accion, "tipo": "solo_portal", "local": None, "portal": p})
            elif p and loc:
                if abs(_min(p) - loc["seg"] // 60) > tolerancia_min:
                    out.append({"fecha": dia, "accion": accion, "tipo": "difiere", "local": loc_txt, "portal": p})
    return out


def ruta(log_dir: Path, emp_id: str) -> Path:
    return Path(log_dir) / f"portal_{emp_id}.json"


def guardar(log_dir: Path, emp_id: str, dias: Dict[str, Dict], ahora: Optional[datetime] = None) -> Path:
    """Escritura atómica de lo leído del portal. Solo fechas y horas."""
    destino = ruta(log_dir, emp_id)
    destino.parent.mkdir(parents=True, exist_ok=True)
    tmp = destino.with_suffix(".tmp")
    tmp.write_text(json.dumps({"leido": (ahora or datetime.now()).isoformat(timespec="seconds"), "dias": dias},
                              ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, destino)
    return destino


def leer(log_dir: Path, emp_id: str) -> Optional[Dict]:
    """{"leido", "dias"} o None si no existe o no se puede leer (nunca lanza)."""
    try:
        d = json.loads(ruta(log_dir, emp_id).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) and isinstance(d.get("dias"), dict) else None
    except (OSError, ValueError):
        return None


def _ord(dia: str) -> Optional[int]:
    try:
        return date.fromisoformat(dia).toordinal()
    except ValueError:
        return None


def discrepancias_de(log_dir: Path, emp_id: str, registro: Dict, hoy: date, dias_atras: int = 7) -> List[Dict]:
    """Discrepancias graves (falta_en_portal / difiere) de los últimos `dias_atras` días según lo último leído del portal."""
    leido = leer(log_dir, emp_id)
    if not leido:
        return []
    desde = hoy.toordinal() - dias_atras
    recientes = {d: v for d, v in leido["dias"].items() if _ord(d) is not None and _ord(d) >= desde}
    return [x for x in comparar(recientes, registro, hoy) if x["tipo"] != "solo_portal"]


_DIAS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def cerca_de_marcaje(plan: Optional[Dict], emp_id: str, ahora: datetime, margen_min: int = 10) -> bool:
    """¿Hay un marcaje programado (o su confirmación, ~90 s después) de ese empleado a menos de `margen_min` minutos de `ahora`?
    `plan` es el del latido (src/logs/latido.json): {"emp7": {"mon": {"entrada": "08:01:00", "salida": "16:31:00"}, ...}}.
    Sirve para que la lectura del portal no coincida con los marcajes de la persona cuya sesión se abre."""
    horas = ((plan or {}).get(emp_id) or {}).get(_DIAS[ahora.weekday()]) or {}
    for h in horas.values():
        try:
            hh, mm = str(h).split(":")[:2]
        except ValueError:
            continue
        objetivo = ahora.replace(hour=int(hh), minute=int(mm), second=0, microsecond=0)
        if abs((ahora - objetivo).total_seconds()) < margen_min * 60:
            return True
    return False
