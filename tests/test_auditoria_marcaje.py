"""Tests de los hallazgos de la auditoría de la lógica de marcaje (2026-12-14):
turno anterior sin cerrar, exclusión por empleado y diagnóstico de la URL de la señal externa."""
import asyncio
import threading
from datetime import date

import pytest

from src import senal

LUNES = date(2026, 10, 26)


def _marca(ejecutado=True):
    return {"ejecutado": ejecutado, "hora": "2026-10-23T07:00:00", "timestamp": 0.0,
            "variacion_minutos": 0, "origen": "programador"}


def _empleado(id_="e1"):
    return {"id": id_, "nombre": "Ana", "activo": True, "ausencias": [],
            "horario": {"entrada_semana_hora": 8, "entrada_semana_minuto": 0,
                        "salida_semana_hora": 17, "salida_semana_minuto": 0,
                        "entrada_sabado_hora": 8, "entrada_sabado_minuto": 0,
                        "salida_sabado_hora": 13, "salida_sabado_minuto": 0}}


@pytest.fixture
def prog(monkeypatch):
    from src import programador

    class FechaFalsa(date):
        @classmethod
        def today(cls):
            return cls(2026, 10, 26)  # lunes: no depende del día en que se corran los tests

    monkeypatch.setattr(programador, "date", FechaFalsa)
    monkeypatch.setattr(programador, "es_festivo", lambda d: False)
    monkeypatch.setattr(programador, "ausencia_vigente", lambda emp, dia: None)
    monkeypatch.setattr(programador, "tiempo_desde_ultimo_marcaje", lambda *a: 10 ** 6)
    monkeypatch.setattr(programador.bitacora, "registrar", lambda *a, **k: None)
    monkeypatch.setattr(programador, "_programar_confirmacion", lambda *a, **k: None)
    programador._AVISADOS_TURNO_ABIERTO.clear()
    programador._BLOQUEOS_EMP.clear()
    return programador


# --- 1. turno anterior sin cerrar ----------------------------------------------

def test_detecta_el_turno_de_ayer_sin_salida(prog):
    registro = {"2026-10-23": {"ENTRADA SEMANA (L-V)": _marca()}}
    assert prog.turno_anterior_sin_cerrar(registro, "2026-10-26") == "2026-10-23"


def test_un_turno_cerrado_no_avisa(prog):
    registro = {"2026-10-23": {"ENTRADA SEMANA (L-V)": _marca(), "SALIDA SEMANA (L-V)": _marca()}}
    assert prog.turno_anterior_sin_cerrar(registro, "2026-10-26") is None


def test_una_salida_anulada_no_cierra_el_turno(prog):
    registro = {"2026-10-23": {"ENTRADA SEMANA (L-V)": _marca(), "SALIDA SEMANA (L-V)": _marca(False)}}
    assert prog.turno_anterior_sin_cerrar(registro, "2026-10-26") == "2026-10-23"


def test_una_entrada_anulada_no_cuenta(prog):
    assert prog.turno_anterior_sin_cerrar({"2026-10-23": {"ENTRADA SEMANA (L-V)": _marca(False)}}, "2026-10-26") is None


def test_solo_mira_el_ultimo_dia_con_entrada_y_nunca_hoy(prog):
    registro = {"2026-10-21": {"ENTRADA SEMANA (L-V)": _marca()},  # viejo y sin salida: ya no importa
                "2026-10-23": {"ENTRADA SEMANA (L-V)": _marca(), "SALIDA SEMANA (L-V)": _marca()},
                "2026-10-26": {"ENTRADA SEMANA (L-V)": _marca()}}  # hoy: no cuenta
    assert prog.turno_anterior_sin_cerrar(registro, "2026-10-26") is None


def test_el_sabado_se_empareja_con_su_salida(prog):
    registro = {"2026-10-24": {"ENTRADA SÁBADO": _marca(), "SALIDA SÁBADO": _marca()}}
    assert prog.turno_anterior_sin_cerrar(registro, "2026-10-26") is None
    registro["2026-10-24"].pop("SALIDA SÁBADO")
    assert prog.turno_anterior_sin_cerrar(registro, "2026-10-26") == "2026-10-24"


def test_sin_historial_no_hay_aviso(prog):
    assert prog.turno_anterior_sin_cerrar({}, "2026-10-26") is None


def test_la_entrada_del_portal_con_turno_abierto_alerta_una_sola_vez_y_sigue_guardando(prog, monkeypatch):
    alertas, guardados = [], []
    monkeypatch.setattr(prog, "leer_registro", lambda emp_id: {"2026-10-23": {"ENTRADA SEMANA (L-V)": _marca()}})
    monkeypatch.setattr(prog, "alertar_fallo", lambda *a, **k: alertas.append(a))
    monkeypatch.setattr(prog, "guardar_registro", lambda *a, **k: guardados.append((a, k)))
    for _ in range(3):  # la verificación horaria repite la sincronización
        prog._guardar_desde_portal(_empleado(), "ENTRADA SEMANA (L-V)")
    assert len(alertas) == 1 and "2026-10-23" in alertas[0][2]
    assert len(guardados) == 3 and all(k == {"origen": "portal"} for _, k in guardados)  # no cambia lo que se marca


def test_una_salida_sincronizada_no_comprueba_nada(prog, monkeypatch):
    alertas = []
    monkeypatch.setattr(prog, "leer_registro", lambda emp_id: {"2026-10-23": {"ENTRADA SEMANA (L-V)": _marca()}})
    monkeypatch.setattr(prog, "alertar_fallo", lambda *a, **k: alertas.append(a))
    monkeypatch.setattr(prog, "guardar_registro", lambda *a, **k: None)
    prog._guardar_desde_portal(_empleado(), "SALIDA SEMANA (L-V)")
    assert alertas == []


def test_un_fallo_al_comprobar_no_impide_guardar(prog, monkeypatch):
    guardados = []

    def roto(emp_id):
        raise OSError("disco")

    monkeypatch.setattr(prog, "leer_registro", roto)
    monkeypatch.setattr(prog, "guardar_registro", lambda *a, **k: guardados.append(a))
    prog._guardar_desde_portal(_empleado(), "ENTRADA SEMANA (L-V)")
    assert len(guardados) == 1


# --- 2. exclusión por empleado --------------------------------------------------

def _preparar_marcaje_lento(prog, monkeypatch):
    estado = {"hecho": False, "clics": 0, "activos": 0, "max_activos": 0}

    async def run_lento(*a, **k):
        estado["activos"] += 1
        estado["max_activos"] = max(estado["max_activos"], estado["activos"])
        await asyncio.sleep(0.3)  # tiempo suficiente para que el otro hilo llegue a las validaciones
        estado["clics"] += 1
        estado["activos"] -= 1
        return "Entrada"

    def guardar(*a, **k):
        estado["hecho"] = True

    monkeypatch.setattr(prog, "run", run_lento)
    monkeypatch.setattr(prog, "ya_se_ejecuto_hoy", lambda *a: estado["hecho"])
    monkeypatch.setattr(prog, "guardar_registro", guardar)
    monkeypatch.setattr(prog, "alertar_fallo", lambda *a, **k: None)
    return estado


def test_dos_jobs_sobre_la_misma_persona_no_hacen_clic_dos_veces(prog, monkeypatch):
    estado = _preparar_marcaje_lento(prog, monkeypatch)
    hilos = [threading.Thread(target=prog.ejecutar_marcaje_emp, args=(_empleado(), "ENTRADA SEMANA (L-V)"),
                              kwargs={"validar_horario": False}) for _ in range(2)]
    for h in hilos:
        h.start()
    for h in hilos:
        h.join(10)
    assert estado["clics"] == 1
    assert estado["max_activos"] == 1


def test_personas_distintas_si_marcan_en_paralelo(prog, monkeypatch):
    estado = _preparar_marcaje_lento(prog, monkeypatch)
    monkeypatch.setattr(prog, "ya_se_ejecuto_hoy", lambda *a: False)
    hilos = [threading.Thread(target=prog.ejecutar_marcaje_emp, args=(_empleado(i), "ENTRADA SEMANA (L-V)"),
                              kwargs={"validar_horario": False}) for i in ("a", "b")]
    for h in hilos:
        h.start()
    for h in hilos:
        h.join(10)
    assert estado["clics"] == 2
    assert estado["max_activos"] == 2


def test_si_el_candado_no_se_libera_se_omite_sin_abrir_el_portal(prog, monkeypatch):
    estado = _preparar_marcaje_lento(prog, monkeypatch)
    monkeypatch.setattr(prog, "ESPERA_BLOQUEO_EMP_S", 0.05)
    prog._bloqueo_de("e1").acquire()
    assert prog.ejecutar_marcaje_emp(_empleado(), "ENTRADA SEMANA (L-V)", validar_horario=False) is None
    assert estado["clics"] == 0


def test_un_reintento_bloqueado_se_vuelve_a_agendar(prog, monkeypatch):
    estado = _preparar_marcaje_lento(prog, monkeypatch)
    agendados = []
    monkeypatch.setattr(prog, "ESPERA_BLOQUEO_EMP_S", 0.05)
    monkeypatch.setattr(prog, "_programar_reintento", lambda *a: agendados.append(a) or True)
    prog._bloqueo_de("e1").acquire()
    prog.reintentar_marcaje_emp(_empleado(), "ENTRADA SEMANA (L-V)", "Entrada", 1)
    assert estado["clics"] == 0
    assert len(agendados) == 1 and agendados[0][3] == 1


def test_el_candado_se_libera_aunque_el_marcaje_falle(prog, monkeypatch):
    _preparar_marcaje_lento(prog, monkeypatch)

    async def explota(*a, **k):
        raise RuntimeError("portal caído")

    monkeypatch.setattr(prog, "run", explota)
    monkeypatch.setattr(prog, "ya_se_ejecuto_hoy", lambda *a: False)
    prog.ejecutar_marcaje_emp(_empleado(), "ENTRADA SEMANA (L-V)", validar_horario=False)
    assert prog._bloqueo_de("e1").acquire(blocking=False)  # quedó libre


# --- 4. diagnóstico de la URL de la señal ---------------------------------------

def _config(tmp_path, texto):
    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "config" / "ping_url.txt").write_text(texto, encoding="utf-8")


def test_sin_archivo_la_senal_esta_apagada_a_proposito(tmp_path):
    assert senal.diagnosticar(tmp_path, entorno={}) == (None, None)


def test_una_url_http_se_reporta_como_problema_sin_mostrar_la_url(tmp_path):
    _config(tmp_path, "http://hc-ping.com/secreto-xyz")
    url, problema = senal.diagnosticar(tmp_path, entorno={})
    assert url is None and "https://" in problema and "secreto-xyz" not in problema


def test_un_archivo_vacio_se_reporta(tmp_path):
    _config(tmp_path, "  \n")
    url, problema = senal.diagnosticar(tmp_path, entorno={})
    assert url is None and "vacío" in problema


def test_una_variable_de_entorno_mala_no_cae_al_archivo_bueno(tmp_path):
    _config(tmp_path, "https://hc-ping.com/ok")
    url, problema = senal.diagnosticar(tmp_path, entorno={senal.VAR_ENTORNO: "ftp://x"})
    assert url is None and senal.VAR_ENTORNO in problema


def test_una_url_valida_no_tiene_problema(tmp_path):
    _config(tmp_path, "https://hc-ping.com/ok\n")
    assert senal.diagnosticar(tmp_path, entorno={}) == ("https://hc-ping.com/ok", None)


# --- seguridad: auditoría 2 (H3, H4, H6) ----------------------------------------

def _cargar_script(nombre):
    import importlib.util
    from pathlib import Path
    ruta = Path(__file__).resolve().parent.parent / "scripts" / f"{nombre}.py"
    spec = importlib.util.spec_from_file_location(nombre, ruta)
    modulo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(modulo)
    return modulo


def test_escribir_atomico_fuerza_el_disco_antes_del_replace(tmp_path, monkeypatch):
    import os
    cifrar = _cargar_script("cifrar_credenciales")
    orden = []
    real_fsync, real_replace = os.fsync, os.replace
    monkeypatch.setattr(os, "fsync", lambda fd: (orden.append("fsync"), real_fsync(fd))[1])
    monkeypatch.setattr(os, "replace", lambda a, b: (orden.append("replace"), real_replace(a, b))[1])
    destino = tmp_path / "employees.json"
    cifrar.escribir_atomico(destino, [{"id": "e1"}])
    assert orden == ["fsync", "replace"]
    assert '"e1"' in destino.read_text(encoding="utf-8")


def test_la_limpieza_borra_capturas_viejas_pero_no_alertas_ni_datos(prog, tmp_path, monkeypatch):
    import os
    import time
    monkeypatch.setattr(prog, "log_dir", tmp_path)
    viejo = time.time() - 30 * 86400
    borrables = ["x.log", "probar_login_e1_20260101_000000.png", "exploracion_horas_e1_1.json"]
    conservables = ["alertas.log", "portal_e1.json", "registro_e1.json"]
    for nombre in borrables + conservables:
        (tmp_path / nombre).write_text("x")
        os.utime(tmp_path / nombre, (viejo, viejo))
    (tmp_path / "reciente.log").write_text("x")
    prog._limpiar_logs_viejos(dias=14)
    assert not any((tmp_path / n).exists() for n in borrables)
    assert all((tmp_path / n).exists() for n in conservables + ["reciente.log"])


def test_la_exportacion_no_incluye_los_secretos_de_config():
    from pathlib import Path
    raiz = Path(__file__).resolve().parent.parent
    excluye = (raiz / "exportar_exclude.txt").read_text(encoding="utf-8").split()
    for secreto in ("monitor_token.txt", "ping_url.txt", "novedades.json", "nombres.json", "autoreinicio.txt"):
        assert secreto in excluye
    linea = next(l for l in (raiz / "exportar_proyecto.bat").read_text(encoding="utf-8", errors="replace").splitlines()
                 if "xcopy" in l and "config" in l and "EXPORT_DIR" in l)
    assert "/EXCLUDE:exportar_exclude.txt" in linea
