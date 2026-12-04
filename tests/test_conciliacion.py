"""src/conciliacion.py: tablas de "Mi Jornada" -> días, comparación con el registro local y archivo portal_<id>.json (datos inventados)."""
from datetime import date, datetime

from src import conciliacion as c

ENC = ["Fecha", "Anotaciones", "Turno", "Entrada", "Salida Descanso", "Ingreso Descanso", "Salida", "HNT", "HT"]
TABLAS = [
    {"encabezados": ["", "Diciembre 2026", ""], "filas": [["Lu", "Ma"], ["1", "2"]]},            # calendario: se ignora
    {"encabezados": ENC, "filas": [
        ["Miércoles 02-12-2026", "Licencia", "Horario Libre", "08:01", "--:--", "--:--", "16:31", "00:00", "08:30"],
        ["Jueves 03-12-2026", "Ninguno", "Horario Libre", "--:--", "--:--", "--:--", "--:--", "00:00", "00:00"],
        ["Totales", "00:00", "08:30"]]},
    {"encabezados": ENC, "filas": [["Viernes 04-12-2026", "Ninguno", "Horario Libre", "08:01", "12:00", "13:00", "--:--", "00:00", "00:00"]]},
]
HOY = date(2026, 12, 4)


def _reg(dia, entrada=None, salida=None, **extra):
    r = {}
    if entrada:
        r["ENTRADA SEMANA (L-V)"] = {"ejecutado": True, "hora": f"{dia}T{entrada}", "origen": "programador", **extra}
    if salida:
        r["SALIDA SEMANA (L-V)"] = {"ejecutado": True, "hora": f"{dia}T{salida}", "origen": "programador"}
    return r


def test_parsea_todas_las_semanas_y_solo_fecha_y_horas():
    dias = c.parsear_tablas(TABLAS)
    assert dias == {"2026-12-02": {"entrada": "08:01", "salida": "16:31"},
                    "2026-12-03": {"entrada": None, "salida": None},
                    "2026-12-04": {"entrada": "08:01", "salida": None}}      # "Salida" no se confunde con "Salida Descanso"
    assert "Licencia" not in str(dias)                                       # las anotaciones no se guardan


def test_todo_coincide_con_tolerancia_de_un_minuto():
    portal = {"2026-12-02": {"entrada": "08:01", "salida": "16:32"}}          # 16:31:59 local, 16:32 en el portal
    reg = {"2026-12-02": _reg("2026-12-02", "08:01:13", "16:31:59")}
    assert c.comparar(portal, reg, HOY) == []


def test_falta_en_portal_difiere_y_solo_portal():
    portal = {"2026-12-01": {"entrada": None, "salida": None},                # nosotros creemos haber marcado, el portal no
              "2026-12-02": {"entrada": "08:45", "salida": "16:31"},          # difiere 44 min
              "2026-12-03": {"entrada": "08:01", "salida": None}}             # el portal tiene algo que no registramos
    reg = {"2026-12-01": _reg("2026-12-01", "08:01:12", "16:31:19"),
           "2026-12-02": _reg("2026-12-02", "08:01:10", "16:31:14")}
    por_tipo = {(x["fecha"], x["accion"]): x["tipo"] for x in c.comparar(portal, reg, HOY)}
    assert por_tipo == {("2026-12-01", "entrada"): "falta_en_portal", ("2026-12-01", "salida"): "falta_en_portal",
                        ("2026-12-02", "entrada"): "difiere", ("2026-12-03", "entrada"): "solo_portal"}


def test_hoy_no_se_juzga_falta_en_portal_ni_se_ignoran_marcas_anuladas():
    portal = {"2026-12-04": {"entrada": None, "salida": None}}
    reg = {"2026-12-04": _reg("2026-12-04", "08:01:13")}
    assert c.comparar(portal, reg, HOY) == []                                 # hoy el portal puede ir por detrás
    anulada = {"2026-12-03": _reg("2026-12-03", "08:01:13", anulado="x")}
    assert c.comparar({"2026-12-03": {"entrada": None, "salida": None}}, anulada, HOY) == []   # lo anulado no cuenta como marca


def test_guardar_y_leer_son_atomicos_y_toleran_archivos_malos(tmp_path):
    c.guardar(tmp_path, "emp7", {"2026-12-04": {"entrada": "08:01", "salida": None}}, ahora=datetime(2026, 12, 4, 18, 0))
    assert c.leer(tmp_path, "emp7") == {"leido": "2026-12-04T18:00:00", "dias": {"2026-12-04": {"entrada": "08:01", "salida": None}}}
    assert not list(tmp_path.glob("*.tmp"))
    assert c.leer(tmp_path, "emp99") is None
    (tmp_path / "portal_emp5.json").write_text("{no es json", encoding="utf-8")
    assert c.leer(tmp_path, "emp5") is None


def test_discrepancias_de_solo_mira_los_ultimos_dias_y_omite_solo_portal(tmp_path):
    c.guardar(tmp_path, "emp7", {"2026-11-10": {"entrada": None, "salida": None},          # fuera de 7 días
                                 "2026-12-02": {"entrada": None, "salida": None},
                                 "2026-12-03": {"entrada": "08:01", "salida": None}})      # solo_portal: no es grave
    reg = {d: _reg(d, "08:01:12", "16:31:19") for d in ("2026-11-10", "2026-12-02")}
    malos = c.discrepancias_de(tmp_path, "emp7", reg, HOY)
    assert {(x["fecha"], x["accion"]) for x in malos} == {("2026-12-02", "entrada"), ("2026-12-02", "salida")}
    assert c.discrepancias_de(tmp_path, "emp99", reg, HOY) == []


def test_cerca_de_marcaje_usa_el_plan_del_dia_de_ese_empleado():
    plan = {"emp7": {"fri": {"entrada": "08:01:00", "salida": "16:31:00"}, "sat": {"entrada": "08:01:00"}}}
    assert c.cerca_de_marcaje(plan, "emp7", datetime(2026, 12, 4, 16, 25)) is True        # viernes 16:25, salida a las 16:31
    assert c.cerca_de_marcaje(plan, "emp7", datetime(2026, 12, 4, 18, 0)) is False
    assert c.cerca_de_marcaje(plan, "emp7", datetime(2026, 12, 6, 8, 1)) is False          # domingo: sin plan
    assert c.cerca_de_marcaje(plan, "emp9", datetime(2026, 12, 4, 8, 1)) is False          # otro empleado
    assert c.cerca_de_marcaje(None, "emp7", datetime(2026, 12, 4, 8, 1)) is False


def _modulo_lector():
    import importlib.util
    from pathlib import Path
    ruta = Path(__file__).parent.parent / "scripts" / "leer_portal.py"
    spec = importlib.util.spec_from_file_location("leer_portal_script", ruta)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_el_lector_devuelve_los_dias_o_el_motivo_sin_guardar_anotaciones(monkeypatch):
    import asyncio
    lector = _modulo_lector()

    async def explorar_ok(*a, **k):
        return {"salio_del_login": True, "navegacion": {"clics": [{"texto": "Mi Jornada", "ok": True}, {"texto": "rango: Últimos 7 dias", "ok": True}],
                                                          "tablas": TABLAS}}
    monkeypatch.setattr(lector.explorador, "explorar", explorar_ok)
    r = asyncio.run(lector.leer_empleado({"id": "emp7"}, "Últimos 7 dias"))
    assert r["ok"] and r["dias"]["2026-12-02"] == {"entrada": "08:01", "salida": "16:31"} and "Licencia" not in str(r)

    async def sin_menu(*a, **k):
        return {"salio_del_login": True, "navegacion": {"clics": [{"texto": "Mi Jornada", "ok": False}], "tablas": []}}
    monkeypatch.setattr(lector.explorador, "explorar", sin_menu)
    r = asyncio.run(lector.leer_empleado({"id": "emp7"}, "Últimos 7 dias"))
    assert not r["ok"] and "Mi Jornada" in r["motivo"]

    async def sin_login(*a, **k):
        return {"salio_del_login": False, "error": "el login no avanzó", "navegacion": None}
    monkeypatch.setattr(lector.explorador, "explorar", sin_login)
    assert not asyncio.run(lector.leer_empleado({"id": "emp7"}, "Ayer"))["ok"]
