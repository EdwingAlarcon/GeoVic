"""Historial de marcajes (src/historial.py): qué cuenta, cómo se resume y qué se señala. Datos inventados."""
from datetime import date

import pytest

from src import historial

HOY = date(2026, 12, 4)  # viernes


def dia(fecha, entrada=None, salida=None):
    """{tipo: marca} de un día con horas 'HH:MM:SS.f' de esa fecha."""
    d = {}
    if entrada:
        d["ENTRADA SEMANA (L-V)"] = {"ejecutado": True, "hora": f"{fecha}T{entrada}", "origen": "programador"}
    if salida:
        d["SALIDA SEMANA (L-V)"] = {"ejecutado": True, "hora": f"{fecha}T{salida}", "origen": "programador"}
    return d


EMPS = [{"id": "emp1", "nombre": "Ana", "activo": True}, {"id": "emp2", "nombre": "Luis", "activo": True},
        {"id": "emp10", "nombre": "Zoe", "activo": False}]


def test_resume_mediana_tipica_y_rango_de_la_entrada():
    reg = {"emp1": {f"2026-12-0{d}": dia(f"2026-12-0{d}", entrada=h) for d, h in
                    [(1, "08:01:11.5"), (2, "08:01:12.1"), (3, "08:01:12.9"), (4, "08:01:14.0")]}}
    reg["emp1"]["2026-11-30"] = dia("2026-11-30", entrada="08:01:12.0")
    r = historial.construir(reg, EMPS, 14, HOY)
    (fila,) = r["empleados"]
    res = fila["resumen"]["entrada"]
    assert (res["n"], res["mediana"], res["min"], res["max"], res["rango_s"]) == (5, "08:01:12", "08:01:11", "08:01:14", 3)
    assert res["tipica_s"] in (0, 1)
    assert fila["marcas"]["entrada"]["2026-12-01"]["hora"] == "08:01:11"      # sin microsegundos
    assert res["raros"] == 0 and "salida" not in fila["marcas"]


def test_un_dia_raro_se_senala_y_no_arrastra_la_mediana():
    reg = {"emp1": {}}
    for d in (1, 2, 3, 4):
        reg["emp1"][f"2026-12-0{d}"] = dia(f"2026-12-0{d}", entrada="08:01:12")
    reg["emp1"]["2026-11-30"] = dia("2026-11-30", entrada="08:46:12")           # arranque tardío del programador
    fila = historial.construir(reg, EMPS, 14, HOY)["empleados"][0]
    assert fila["resumen"]["entrada"]["mediana"] == "08:01:12"                    # la mediana es robusta
    assert fila["resumen"]["entrada"]["raros"] == 1
    assert fila["marcas"]["entrada"]["2026-11-30"]["raro"] is True and fila["marcas"]["entrada"]["2026-11-30"]["desvio_s"] == 2700
    assert fila["marcas"]["entrada"]["2026-12-01"]["raro"] is False


def test_con_pocos_datos_no_se_juzga():
    reg = {"emp1": {"2026-12-01": dia("2026-12-01", entrada="08:00:00"), "2026-12-02": dia("2026-12-02", entrada="09:30:00")}}
    fila = historial.construir(reg, EMPS, 14, HOY)["empleados"][0]
    assert fila["resumen"]["entrada"]["raros"] == 0


def test_un_marcaje_anulado_o_no_ejecutado_no_cuenta():
    reg = {"emp1": {"2026-12-03": {"ENTRADA SEMANA (L-V)": {"ejecutado": False, "hora": "2026-12-03T08:00:00", "anulado": "x"},
                                   "SALIDA SEMANA (L-V)": {"ejecutado": True, "hora": "2026-12-03T17:00:05", "origen": "programador"}},
                    "2026-12-04": {"ENTRADA SEMANA (L-V)": {"ejecutado": True, "hora": "2026-12-04T08:00:00", "anulado": "no guardado"}}}}
    fila = historial.construir(reg, EMPS, 14, HOY)["empleados"][0]
    assert "entrada" not in fila["marcas"] and list(fila["marcas"]["salida"]) == ["2026-12-03"]


def test_sabado_y_semana_se_clasifican_por_entrada_o_salida():
    reg = {"emp1": {"2026-11-28": {"ENTRADA SABADO": {"ejecutado": True, "hora": "2026-11-28T08:30:00", "origen": "programador"},
                                    "SALIDA SABADO": {"ejecutado": True, "hora": "2026-11-28T13:00:00", "origen": "portal"}}}}
    fila = historial.construir(reg, EMPS, 14, HOY)["empleados"][0]
    assert fila["marcas"]["entrada"]["2026-11-28"]["hora"] == "08:30:00"
    assert fila["marcas"]["salida"]["2026-11-28"] == {"hora": "13:00:00", "origen": "portal", "desvio_s": 0, "raro": False}


def test_solo_entran_los_dias_pedidos_y_las_columnas_son_los_dias_con_datos():
    reg = {"emp1": {"2026-12-04": dia("2026-12-04", entrada="08:00:00"), "2026-12-02": dia("2026-12-02", entrada="08:00:00"),
                    "2026-11-10": dia("2026-11-10", entrada="08:00:00")}}
    assert historial.construir(reg, EMPS, 3, HOY)["dias"] == ["2026-12-02", "2026-12-04"]      # sin el 03 (sin datos) ni el 10/11
    assert historial.construir(reg, EMPS, 30, HOY)["dias"] == ["2026-11-10", "2026-12-02", "2026-12-04"]
    assert historial.construir(reg, EMPS, 999, HOY)["dias_pedidos"] == 30                        # tope del registro
    assert historial.construir(reg, EMPS, "x", HOY)["dias_pedidos"] == 14                        # basura -> valor por defecto


def test_orden_natural_por_id_y_se_omite_a_quien_no_tiene_marcas():
    reg = {e: {"2026-12-04": dia("2026-12-04", entrada="08:00:00")} for e in ("emp10", "emp2", "emp1")}
    r = historial.construir(reg, EMPS + [{"id": "emp3", "nombre": "Sin datos"}], 14, HOY)
    assert [f["id"] for f in r["empleados"]] == ["emp1", "emp2", "emp10"]


def test_registros_corruptos_no_rompen_nada():
    reg = {"emp1": {"no-es-fecha": dia("2026-12-04", entrada="08:00:00"), "2026-12-04": "basura",
                    "2026-12-03": {"ENTRADA SEMANA (L-V)": {"ejecutado": True, "hora": "no es una hora"},
                                   "OTRO": {"ejecutado": True, "hora": "2026-12-03T08:00:00"}}}}
    assert historial.construir(reg, EMPS, 14, HOY) == {"dias": [], "dias_pedidos": 14, "umbral_s": historial.UMBRAL_S, "empleados": []}


def test_marcas_raras_de_un_dia_para_avisar_en_el_monitor():
    reg = {"emp1": {f"2026-12-0{d}": dia(f"2026-12-0{d}", entrada="08:01:12", salida="17:00:05") for d in (1, 2, 3)}}
    reg["emp1"]["2026-11-30"] = dia("2026-11-30", entrada="08:01:13", salida="17:00:04")
    reg["emp1"]["2026-12-04"] = dia("2026-12-04", entrada="08:46:12", salida="17:00:06")       # entrada tardía, salida normal
    raras = historial.marcas_raras_de(historial.construir(reg, EMPS, 14, HOY), "2026-12-04")
    assert raras == [{"id": "emp1", "nombre": "Ana", "accion": "entrada", "hora": "08:46:12", "desvio_s": 2700, "mediana": "08:01:12"}]
    assert historial.marcas_raras_de(historial.construir(reg, EMPS, 14, HOY), "2026-12-03") == []


def test_la_salida_no_lleva_credenciales_ni_campos_ajenos():
    reg = {"emp1": {"2026-12-04": {"ENTRADA SEMANA (L-V)": {"ejecutado": True, "hora": "2026-12-04T08:00:00", "origen": "programador",
                                                              "password": "SECRETO", "usuario": "ana@x.test"}}}}
    texto = str(historial.construir(reg, [{"id": "emp1", "nombre": "Ana", "usuario": "ana@x.test", "password": "SECRETO"}], 14, HOY))
    assert "SECRETO" not in texto and "ana@x.test" not in texto


def test_estadisticas_toman_ultima_consulta_y_no_exponen_datos():
    from datetime import date
    from src.historial import estadisticas
    eventos = [{"tipo": "confirmacion", "id_marca": "abc", "confirmada": valor}
               for valor in (None, True)]
    eventos += [{"tipo": "login", "ms": 40, "ok": False, "nombre": "privado"}, {"tipo": "alerta"}]
    assert estadisticas(date(2026, 10, 26), 1, lambda _: eventos) == [
        dict(fecha="2026-10-26", consultas=1, confirmadas=1, porcentaje=100,
             login_ms=40, errores=1, alertas=1)]
