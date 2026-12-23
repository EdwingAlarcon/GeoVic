"""Historial de marcajes por empleado y día: a qué hora marcó cada quien y con qué regularidad.

Es una herramienta de AUDITORÍA y documentación (solo lectura): sale de los registros que el programador ya guarda
(registro_<id>.json, ~30 días), sin credenciales:

    {"2026-12-04": {"ENTRADA SEMANA (L-V)": {"ejecutado": true, "hora": "2026-12-04T08:01:13.866524",
                                              "origen": "programador"}, ...}}

La hora mostrada es la del clic del programador (el portal guarda la suya, que coincide con ~1 s de margen; el registro
que vale es el del portal). Los marcajes anulados (el portal no los guardó) no cuentan. Por empleado y acción se resumen
la mediana, la variación típica (mediana de las desviaciones absolutas, robusta a un día raro) y el rango; un marcaje que
se aparta más de UMBRAL_S de su mediana se señala como "raro" (con menos de 5 datos no se juzga).
"""
import re
from datetime import date, datetime, timedelta
from statistics import median
from typing import Dict, List, Optional, Tuple

UMBRAL_S = 60        # una marca a más de un minuto de la mediana del empleado se señala
MIN_PARA_JUZGAR = 5  # con menos marcas no hay mediana fiable
DIAS_MAX = 30        # lo que conserva el registro


def _segundos(hora_iso) -> Optional[int]:
    """Segundos desde medianoche de una hora ISO (sin microsegundos), o None si no es legible."""
    try:
        h = datetime.fromisoformat(str(hora_iso))
    except ValueError:
        return None
    return h.hour * 3600 + h.minute * 60 + h.second


def _formato(seg: int) -> str:
    return f"{seg // 3600:02d}:{seg % 3600 // 60:02d}:{seg % 60:02d}"


def _clave_id(emp_id) -> Tuple[str, int]:
    """Orden natural: emp2 antes que emp10."""
    texto = str(emp_id)
    m = re.search(r"(\d+)$", texto)
    return (texto[:m.start()] if m else texto, int(m.group(1)) if m else 0)


def _marcas_del_dia(registro_dia) -> Dict[str, Dict]:
    """{"entrada": {"seg", "origen"}, "salida": {...}} con la primera marca ejecutada y no anulada de cada acción."""
    salida: Dict[str, Dict] = {}
    if not isinstance(registro_dia, dict):
        return salida
    for tipo, marca in registro_dia.items():
        if not isinstance(marca, dict) or not marca.get("ejecutado", True) or marca.get("anulado"):
            continue
        t = str(tipo).upper()
        accion = "entrada" if t.startswith("ENTRADA") else "salida" if t.startswith("SALIDA") else None
        seg = _segundos(marca.get("hora"))
        if accion is None or seg is None:
            continue
        if accion not in salida or seg < salida[accion]["seg"]:
            salida[accion] = {"seg": seg, "origen": marca.get("origen")}
    return salida


def marcas_raras_de(datos: Dict, dia: str) -> List[Dict]:
    """Marcajes de `dia` ("YYYY-MM-DD") que se apartan más de UMBRAL_S de la mediana de su empleado, para avisar en el monitor.

    Cada uno: {"id", "nombre", "accion", "hora", "desvio_s", "mediana"}. Sirve para notar, por ejemplo, un arranque tardío
    del programador que marcó de golpe una hora después de lo habitual."""
    raras = []
    for fila in datos.get("empleados", []):
        for accion, por_dia in fila.get("marcas", {}).items():
            m = por_dia.get(dia)
            if m and m.get("raro"):
                raras.append({"id": fila["id"], "nombre": fila["nombre"], "accion": accion, "hora": m["hora"],
                              "desvio_s": m["desvio_s"], "mediana": fila["resumen"][accion]["mediana"]})
    return raras


def construir(registros: Dict[str, Dict], empleados: List[Dict], dias: int, hoy: date) -> Dict:
    """Historial de los últimos `dias` días (máximo DIAS_MAX) de quien tenga alguna marca en ese rango."""
    try:
        dias = max(1, min(int(dias), DIAS_MAX))
    except (TypeError, ValueError):
        dias = 14
    desde = hoy - timedelta(days=dias - 1)
    por_empleado: Dict[str, Tuple[Dict, Dict[str, Dict[str, Dict]]]] = {}
    for e in empleados:
        registro = registros.get(e.get("id")) or {}
        marcas: Dict[str, Dict[str, Dict]] = {"entrada": {}, "salida": {}}
        for dia, registro_dia in registro.items():
            try:
                fecha = date.fromisoformat(dia)
            except ValueError:
                continue
            if not desde <= fecha <= hoy:
                continue
            for accion, marca in _marcas_del_dia(registro_dia).items():
                marcas[accion][dia] = marca
        if marcas["entrada"] or marcas["salida"]:
            por_empleado[e.get("id")] = (e, marcas)

    dias_con_datos = sorted({d for _, marcas in por_empleado.values() for por_dia in marcas.values() for d in por_dia})
    filas = []
    for emp_id in sorted(por_empleado, key=_clave_id):
        e, marcas = por_empleado[emp_id]
        fila = {"id": emp_id, "nombre": e.get("nombre"), "activo": e.get("activo", True), "marcas": {}, "resumen": {}}
        for accion, por_dia in marcas.items():
            if not por_dia:
                continue
            segundos = [m["seg"] for m in por_dia.values()]
            med = round(median(segundos))
            fila["marcas"][accion] = {
                dia: {"hora": _formato(m["seg"]), "origen": m["origen"], "desvio_s": m["seg"] - med,
                      "raro": len(segundos) >= MIN_PARA_JUZGAR and abs(m["seg"] - med) > UMBRAL_S}
                for dia, m in por_dia.items()}
            fila["resumen"][accion] = {
                "n": len(segundos), "mediana": _formato(med), "tipica_s": round(median(abs(s - med) for s in segundos)),
                "min": _formato(min(segundos)), "max": _formato(max(segundos)), "rango_s": max(segundos) - min(segundos),
                "raros": sum(1 for m in fila["marcas"][accion].values() if m["raro"])}
        filas.append(fila)
    return {"dias": dias_con_datos, "dias_pedidos": dias, "umbral_s": UMBRAL_S, "empleados": filas}


def estadisticas(hoy, dias, leer_eventos):
    """Agregados diarios sin datos personales. Último resultado por intento identificado."""
    filas = []
    for n in reversed(range(min(DIAS_MAX, max(1, dias)))):
        dia = hoy - timedelta(days=n)
        resultados, tiempos = {}, []
        errores = alertas = 0
        for i, evento in enumerate(leer_eventos(dia.strftime("%Y%m%d"))):
            if not isinstance(evento, dict):
                continue
            tipo = evento.get("tipo")
            if tipo == "confirmacion":
                resultados[str(evento.get("id_marca") or i)] = evento.get("confirmada")
            elif tipo == "login":
                if type(evento.get("ms")) is int and evento["ms"] >= 0:
                    tiempos.append(evento["ms"])
                errores += evento.get("ok") is False
            elif tipo == "alerta":
                alertas += 1
        if resultados or tiempos or errores or alertas:
            ok = sum(x is True for x in resultados.values())
            filas.append(dict(fecha=dia.isoformat(), consultas=len(resultados), confirmadas=ok,
                              porcentaje=round(100 * ok / len(resultados), 1) if resultados else None,
                              login_ms=round(sum(tiempos) / len(tiempos)) if tiempos else None,
                              errores=errores, alertas=alertas))
    return filas
