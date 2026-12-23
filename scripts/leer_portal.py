#!/usr/bin/env python3
"""
Lector de SOLO LECTURA de las horas que el portal guardó (reporte "Mi Jornada") y conciliación con lo que marcó el programador.

Por cada empleado activo: inicia sesión, abre Reportes > Mi Jornada, elige el rango (por defecto "Últimos 7 dias"), regenera el
reporte y lee la tabla; guarda SOLO fechas y horas en src/logs/portal_<id>.json (sin anotaciones de licencias ni credenciales)
y muestra las diferencias con registro_<id>.json. El monitor avisa de las diferencias graves (marca nuestra que el portal no
tiene, u horas que difieren más de un minuto).

NO marca nada: solo navega por el menú y pulsa "Generar reporte". Es una tarea APARTE del programador (no está dentro de run()):
una sesión por empleado, una a una, con pausa entre ellas, y se salta a quien tenga un marcaje programado a menos de 10 min.
Ejecútalo EN EL SERVIDOR (las contraseñas DPAPI solo se descifran allí), fuera del horario de marcajes (p. ej. 18:00).

Uso:
  python scripts/leer_portal.py                       # todos los activos, últimos 7 días
  python scripts/leer_portal.py emp7 emp9             # solo esos
  python scripts/leer_portal.py --rango "Últimos 30 dias"
"""
import argparse
import asyncio
import json
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent))

from src import bitacora, conciliacion, diagnostico_login as dl            # noqa: E402
from src.geovictoria import Config                                         # noqa: E402
from src.empleados import ausencia_vigente
from src.control_concurrencia import reserva_empleado, InstanciaYaEnEjecucion
import explorar_horas_portal as explorador                                 # noqa: E402

PAUSA_ENTRE_EMPLEADOS_S = 5


def _leer_json(ruta: Path) -> dict:
    try:
        return json.loads(ruta.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


async def leer_empleado(emp: dict, rango: str, headless: bool = False) -> dict:
    """{"ok", "dias", "motivo"}: los días leídos del portal, o el motivo por el que no se pudo. Nunca guarda nada aquí."""
    r = await explorador.explorar(emp, headless, Config.LOGIN_URL, False, "", ["Mi Jornada"], False, rango)
    nav = r.get("navegacion") or {}
    clics = nav.get("clics") or []
    if not r.get("salio_del_login"):
        return {"ok": False, "dias": {}, "motivo": r.get("error") or "el login no avanzó"}
    if not clics or not all(c["ok"] for c in clics):
        fallo = next((c["texto"] for c in clics if not c["ok"]), "Mi Jornada")
        return {"ok": False, "dias": {}, "motivo": f"no se pudo abrir «{fallo}»"}
    dias = conciliacion.parsear_tablas(nav.get("tablas"))
    if not dias:
        return {"ok": False, "dias": {}, "motivo": "el reporte no trajo filas de días"}
    return {"ok": True, "dias": dias, "motivo": ""}


def main() -> int:
    ap = argparse.ArgumentParser(description="Lee las horas guardadas en el portal y las concilia con el registro local (solo lectura).")
    ap.add_argument("empleados", nargs="*", help="ids a leer (por defecto, todos los activos)")
    ap.add_argument("--rango", default="Últimos 7 dias", choices=["Ayer", "Últimos 7 dias", "Últimos 30 dias", "Este mes", "Mes anterior"])
    ap.add_argument("--headless", action="store_true")
    ap.add_argument("--forzar", action="store_true", help="no saltarse a quien tenga un marcaje programado cerca")
    ap.add_argument("--automatico", action="store_true", help="Respetar ausencias y no forzar lecturas")
    args = ap.parse_args()
    if args.automatico and (args.forzar or args.headless):
        ap.error("La conciliación automática debe ser visible y sin --forzar")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    todos = [e for e in dl.leer_empleados() if e.get("activo", True)]
    if args.empleados:
        pedidos = set(args.empleados)
        todos = [e for e in todos if e.get("id") in pedidos]
    if not todos:
        print("No hay empleados que leer.")
        return 2
    plan = (bitacora.leer_latido() or {}).get("plan")
    hoy = datetime.now().date()
    resumen = {"leidos": 0, "saltados": 0, "fallos": 0, "discrepancias": 0}
    print(f"Leyendo el portal de {len(todos)} empleado(s), rango «{args.rango}» (no se marca nada)…\n")
    for i, emp in enumerate(todos):
        eid = emp.get("id")
        if args.automatico and (not plan or eid not in plan or ausencia_vigente(emp, hoy)):
            resumen["saltados"] += 1
            continue
        if not args.forzar and conciliacion.cerca_de_marcaje(plan, eid, datetime.now()):
            print(f"  {eid:8s} saltado: tiene un marcaje programado a menos de 10 min")
            resumen["saltados"] += 1
            continue
        try:
            with reserva_empleado(bitacora.LOG_DIR, eid):
                r = asyncio.run(leer_empleado(dl.con_password_en_claro(emp), args.rango, args.headless))
        except InstanciaYaEnEjecucion:
            resumen["saltados"] += 1
            continue
        except Exception as e:                                           # un empleado con problemas no corta a los demás
            r = {"ok": False, "dias": {}, "motivo": str(e).splitlines()[0][:120]}
        if not r["ok"]:
            print(f"  {eid:8s} ✗ {r['motivo']}")
            resumen["fallos"] += 1
            bitacora.registrar("portal", emp, accion="lectura_fallida", motivo=r["motivo"])
        else:
            conciliacion.guardar(bitacora.LOG_DIR, eid, r["dias"])
            registro = _leer_json(bitacora.LOG_DIR / f"registro_{eid}.json")
            malas = [x for x in conciliacion.comparar(r["dias"], registro, hoy) if x["tipo"] != "solo_portal"]
            resumen["leidos"] += 1
            resumen["discrepancias"] += len(malas)
            print(f"  {eid:8s} {'✓' if not malas else f'⚠ {len(malas)} diferencia(s)'}  ({len(r['dias'])} días)")
            for x in malas:
                print(f"           {x['fecha']} {x['accion']}: programador={x['local']} portal={x['portal']} ({x['tipo']})")
            bitacora.registrar("portal", emp, accion="lectura", dias=len(r["dias"]), discrepancias=len(malas))
        if i < len(todos) - 1:
            time.sleep(PAUSA_ENTRE_EMPLEADOS_S)
    print(f"\nLeídos: {resumen['leidos']}  saltados: {resumen['saltados']}  fallos: {resumen['fallos']}  "
          f"diferencias: {resumen['discrepancias']}")
    return 0 if not resumen["fallos"] and (not args.automatico or resumen["leidos"]) else 1


if __name__ == "__main__":
    sys.exit(main())
