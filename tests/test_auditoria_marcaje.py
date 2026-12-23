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


# --- seguridad: auditoría 3 (H1 guardia de instancia, H2 procesos ajenos, H5 sandbox, puerto) -------------

class _Proc:
    def __init__(self, nombre, cmdline, usuario, pid=1):
        self.pid = pid
        self.info = {"name": nombre, "cmdline": cmdline, "username": usuario, "pid": pid}


def test_un_senuelo_de_otra_cuenta_no_cuenta_como_programador():
    from src import control_programador as cp
    propio = _Proc("python.exe", ["python", "src\\programador.py"], "SRV\\operador")
    senuelo = _Proc("python.exe", ["python", "-c", "import time", "programador.py"], "SRV\\intruso")
    assert cp._es_programador(propio, usuario="srv\\operador")
    assert not cp._es_programador(senuelo, usuario="srv\\operador")


def test_sin_usuario_conocido_no_se_filtra_por_usuario():
    from src import control_programador as cp
    assert cp._es_programador(_Proc("python.exe", ["python", "src\\programador.py"], "SRV\\otro"))


def test_la_consola_cmd_solo_cuenta_si_se_piden_ventanas_y_es_del_usuario():
    from src import control_programador as cp
    consola = _Proc("cmd.exe", ["cmd", "/k", '""python" src\\programador.py"'], "SRV\\operador")
    assert not cp._es_programador(consola, usuario="srv\\operador")
    assert cp._es_programador(consola, incluir_ventanas=True, usuario="srv\\operador")
    assert not cp._es_programador(_Proc("cmd.exe", consola.info["cmdline"], "SRV\\intruso"),
                                  incluir_ventanas=True, usuario="srv\\operador")


def test_un_proceso_sin_permiso_de_lectura_de_usuario_no_cuenta():
    from src import control_programador as cp
    sin_usuario = _Proc("python.exe", ["python", "src\\programador.py"], None)
    assert not cp._es_programador(sin_usuario, usuario="srv\\operador")


def test_el_usuario_actual_se_puede_leer():
    from src import control_programador as cp
    assert cp.usuario_actual()


@pytest.mark.parametrize("activo", [True, False])
def test_playwright_recibe_sandbox_explicito(monkeypatch, activo):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from src import geovictoria as gv
    monkeypatch.setattr(gv.Config, "SANDBOX", activo)
    launch = AsyncMock()
    asyncio.run(gv.lanzar_chromium(SimpleNamespace(chromium=SimpleNamespace(launch=launch)), False))
    launch.assert_awaited_once()
    opciones = launch.call_args.kwargs
    assert opciones["chromium_sandbox"] is activo
    assert opciones["headless"] is False
    assert "--no-sandbox" not in opciones["args"]


def _monitor():
    import importlib.util
    from pathlib import Path
    ruta = Path(__file__).resolve().parent.parent / "scripts" / "monitor.py"
    spec = importlib.util.spec_from_file_location("monitor_auditoria", ruta)
    modulo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(modulo)
    return modulo


class _Con:
    def __init__(self, puerto, pid, estado="LISTEN"):
        from types import SimpleNamespace
        self.laddr, self.pid, self.status = SimpleNamespace(port=puerto), pid, estado


def test_detecta_a_otro_proceso_escuchando_en_el_puerto():
    m = _monitor()
    conexiones = [_Con(8765, 100), _Con(8765, 200), _Con(9999, 300), _Con(8765, 400, "ESTABLISHED")]
    assert m.oyentes_ajenos(8765, conexiones, propio=100) == [200]


def test_sin_otros_oyentes_no_hay_problema_y_un_pid_desconocido_se_marca():
    m = _monitor()
    assert m.oyentes_ajenos(8765, [_Con(8765, 100)], propio=100) == []
    assert m.oyentes_ajenos(8765, [_Con(8765, None)], propio=100) == [-1]


import sys as _sys
_win = pytest.mark.skipif(_sys.platform != "win32", reason="guardia exclusivo de Windows")


@_win
def test_el_guardia_no_se_puede_borrar_ni_ocupar_mientras_vive_el_programador(tmp_path):
    import subprocess
    from pathlib import Path
    from src import control_concurrencia as cc
    guardia = tmp_path / "g.guard"
    codigo = ("import sys; sys.path.insert(0, %r)\n"
              "from pathlib import Path\nfrom src import control_concurrencia as cc\n"
              "cc.adquirir_instancia_unica(Path(%r))\nprint('listo', flush=True)\nsys.stdin.readline()\n"
              % (str(Path(__file__).resolve().parent.parent), str(guardia)))
    hijo = subprocess.Popen([_sys.executable, "-c", codigo], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert hijo.stdout.readline().strip() == "listo"
        with pytest.raises(PermissionError):
            guardia.unlink()  # borrar el guardia (lo que hacían los scripts de reinicio) no abre paso a un segundo
        with pytest.raises(cc.InstanciaYaEnEjecucion):
            cc.adquirir_instancia_unica(guardia)
    finally:
        hijo.stdin.close()
        hijo.wait(timeout=15)


@_win
def test_sin_permiso_sobre_el_guardia_no_se_confunde_con_ya_en_ejecucion(tmp_path):
    from src import control_concurrencia as cc
    # Un directorio donde debería haber un archivo: Windows responde "acceso denegado"
    with pytest.raises(OSError) as e:
        cc.adquirir_instancia_unica(tmp_path)
    assert not isinstance(e.value, cc.InstanciaYaEnEjecucion)


def test_confirmacion_obsoleta_no_anula_reintento(prog, monkeypatch, tmp_path):
    monkeypatch.setattr(prog, "log_dir", tmp_path)
    tipo = "ENTRADA SEMANA (L-V)"
    marca = {"id_marca": "a", "ejecutado": True}
    monkeypatch.setattr(prog, "leer_registro", lambda _: {LUNES.isoformat(): {tipo: marca}})

    async def cambio_durante_consulta(**kwargs):
        marca["id_marca"] = "b"
        return "Entrada"

    monkeypatch.setattr(prog, "verificar_estado", cambio_durante_consulta)
    monkeypatch.setattr(prog, "anular_registro", lambda *a: pytest.fail("anulación obsoleta"))
    prog.confirmar_marcaje_emp({"id": "e1", "nombre": "Test"}, tipo, "Entrada", id_marca="a")
    assert marca["id_marca"] == "b"


def test_reinicio_preserva_identidad_y_numero_reintento(prog, tmp_path, monkeypatch):
    monkeypatch.setattr(prog, "log_dir", tmp_path)
    monkeypatch.setattr(prog, "CONFIRMAR", True)
    tipo = "ENTRADA SEMANA (L-V)"
    id_marca = prog.guardar_registro("e1", tipo, reintento=2)
    assert id_marca
    anterior = dict(tipo="confirmacion", emp_id="e1", accion="Entrada",
                    id_marca="anterior", confirmada=False)
    monkeypatch.setattr(prog.bitacora, "leer_eventos", lambda: [anterior])
    jobs = []
    monkeypatch.setattr(prog, "_programar_confirmacion", lambda *a, **k: jobs.append(k))
    assert prog._reconciliar_confirmaciones([_empleado()]) == 1
    assert jobs[0]["id_marca"] == id_marca and jobs[0]["reintento"] == 2


@pytest.mark.parametrize("activo", [True, False])
def test_proceso_chromium_respeta_el_sandbox(monkeypatch, activo):
    """Prueba local, sin credenciales ni navegación. Requiere Chromium instalado."""
    import os
    from pathlib import Path
    import psutil
    from playwright.async_api import async_playwright
    from src import geovictoria as gv

    async def comprobar():
        async with async_playwright() as p:
            if not Path(p.chromium.executable_path).exists():
                pytest.skip("Chromium de Playwright no está instalado")
            if activo and hasattr(os, "geteuid") and os.geteuid() == 0:
                pytest.skip("Chromium con sandbox no admite root")
            previos = {proc.pid for proc in psutil.Process().children(recursive=True)}
            navegador = await gv.lanzar_chromium(p, headless=True)
            try:
                comandos = []
                for proc in psutil.Process().children(recursive=True):
                    if proc.pid in previos:
                        continue
                    try:
                        args = proc.cmdline()
                    except psutil.NoSuchProcess:
                        continue
                    if "--remote-debugging-pipe" in args and not any(a.startswith("--type=") for a in args):
                        comandos.append(args)
                assert len(comandos) == 1
                assert ("--no-sandbox" in comandos[0]) is not activo
            finally:
                await navegador.close()

    monkeypatch.setattr(gv.Config, "SANDBOX", activo)
    asyncio.run(comprobar())


@pytest.mark.parametrize("resultado", ["Entrada", None])
def test_verificacion_horaria_no_reinicia_serie_ni_duplica_clics(prog, tmp_path, monkeypatch, resultado):
    from datetime import datetime
    empleado, tipo = _empleado(), "ENTRADA SEMANA (L-V)"
    llamadas, agenda, alertas = [], [], []

    class Reloj(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 10, 26, 8, 5, 30)

    async def marcar(**kwargs):
        llamadas.append(kwargs["accion_esperada"])
        return resultado

    async def no_quedo(**kwargs):
        return "Entrada"

    monkeypatch.setattr(prog, "log_dir", tmp_path)
    monkeypatch.setattr(prog, "datetime", Reloj)
    monkeypatch.setattr(prog, "_scheduler", object())
    monkeypatch.setattr(prog, "run", marcar)
    monkeypatch.setattr(prog, "verificar_estado", no_quedo)
    monkeypatch.setattr(prog, "verificar_estado_emp", lambda *a: "Entrada")
    monkeypatch.setattr(prog, "_programar_reintento",
                        lambda *args: (agenda.append(args[-1]) or True) if args[-1] <= 2 else False)
    monkeypatch.setattr(prog, "alertar_fallo", lambda *a, **kw: alertas.append(a))
    prog.ejecutar_marcaje_emp(empleado, tipo)
    for numero in range(3):
        if numero:
            prog.reintentar_marcaje_emp(empleado, tipo, "Entrada", numero)
        if resultado:
            marca = prog.leer_registro("e1")[LUNES.isoformat()][tipo]
            prog.confirmar_marcaje_emp(empleado, tipo, "Entrada", reintento=numero, id_marca=marca["id_marca"])
        prog.verificar_pendientes_emp(empleado)
        prog.entrada_semana_emp(empleado)
    prog.reintentar_marcaje_emp(empleado, tipo, "Entrada", 2)
    monkeypatch.setattr(prog, "_scheduler", None)
    prog.verificar_pendientes_emp(empleado)
    assert llamadas == ["Entrada"] * 3
    assert agenda == [1, 2]
    assert len(alertas) == 1
    assert not prog.ya_se_ejecuto_hoy("e1", tipo)


def test_reinicio_recupera_solo_el_reintento_restante(prog, tmp_path, monkeypatch):
    empleado, tipo = _empleado(), "ENTRADA SEMANA (L-V)"
    monkeypatch.setattr(prog, "log_dir", tmp_path)
    monkeypatch.setattr(prog, "_scheduler", None)
    monkeypatch.setattr(prog, "REINTENTOS_MAX", 2)
    prog._intento_no_confirmado("e1", tipo, 1)
    agenda = []
    monkeypatch.setattr(prog, "_programar_reintento", lambda *args: agenda.append(args[-1]) or True)
    monkeypatch.setattr(prog, "run", lambda **kwargs: pytest.fail("No debe repetirse el clic inicial"))
    prog.ejecutar_marcaje_emp(empleado, tipo, validar_horario=False)
    assert agenda == [2]
