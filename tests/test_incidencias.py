import subprocess
import sys
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

import pytest

from src import incidencias as inc
from src.control_concurrencia import reserva_empleado

URL = "https://example.invalid/test"


def test_no_hay_recuperacion_hasta_resolver_la_ultima(tmp_path):
    llamadas = []
    primero = inc.abrir(tmp_path, "e1", "Entrada", "pendiente")
    segundo = inc.abrir(tmp_path, "e2", "Salida", "pendiente")
    inc.entregar(tmp_path, URL, llamadas.append)
    inc.actualizar(tmp_path, primero)
    inc.actualizar(tmp_path, primero, "corregido")
    inc.entregar(tmp_path, URL, llamadas.append)
    inc.actualizar(tmp_path, segundo, "verificado")
    inc.entregar(tmp_path, URL, llamadas.append)
    assert llamadas == [URL + "/fail", URL + "/fail", URL]
    assert not inc.panel(tmp_path)["pendientes"]
    with pytest.raises(ValueError):
        inc.actualizar(tmp_path, segundo, "descartado")


def test_cola_persiste_y_respeta_orden_tras_error(tmp_path):
    def sin_red(url):
        raise RuntimeError(url)

    caso = inc.abrir(tmp_path, "e1", "Entrada", "pendiente")
    assert inc.entregar(tmp_path, URL, sin_red, lambda: 10) == 5
    inc.actualizar(tmp_path, caso, "corregido")
    assert inc.panel(tmp_path)["intentos"] == 1
    llamadas = []
    for hora in (12, 16, 22):
        inc.entregar(tmp_path, URL, llamadas.append, lambda: hora)
    assert llamadas == [URL + "/fail", URL]
    assert URL.encode() not in (tmp_path / inc.ARCHIVO).read_bytes()


def test_concurrencia_no_duplica_incidencias(tmp_path):
    with ThreadPoolExecutor(5) as pool:
        ids = list(pool.map(lambda _: inc.abrir(tmp_path, "e1", "Entrada", "pendiente"), range(10)))
    assert len(set(ids)) == 1
    assert inc.panel(tmp_path)["pendientes"] == 1


def test_reapertura_cancela_recuperacion_obsoleta(tmp_path):
    primero = inc.abrir(tmp_path, "e1", "Entrada", "fallo")
    enviados = []
    inc.entregar(tmp_path, URL, enviados.append)
    inc.actualizar(tmp_path, primero, "verificado")
    inc.entregar(tmp_path, URL, lambda url: "fallo de red")
    inc.abrir(tmp_path, "e2", "Salida", "fallo")
    inc.entregar(tmp_path, URL, enviados.append)
    assert enviados == [URL + "/fail"] * 2


def test_segunda_consulta_inconclusa_abre_incidencia_sin_anular(tmp_path, monkeypatch):
    from src import programador as p
    async def sin_respuesta(**kwargs):
        return None
    monkeypatch.setattr(p, "log_dir", tmp_path)
    monkeypatch.setattr(p, "alerta_file", tmp_path / "alertas.log")
    monkeypatch.setattr(p.bitacora, "LOG_DIR", tmp_path)
    monkeypatch.setattr(p, "verificar_estado", sin_respuesta)
    monkeypatch.setattr(p, "_programar_confirmacion", lambda *a, **kw: None)
    empleado = {"id": "e1", "nombre": "Ejemplo"}
    marca = p.guardar_registro("e1", "Entrada")
    p.confirmar_marcaje_emp(empleado, "Entrada", "Entrada", id_marca=marca)
    assert not inc.panel(tmp_path)["casos"]
    p.confirmar_marcaje_emp(empleado, "Entrada", "Entrada", intento=2, id_marca=marca)
    assert "inconclusa" in inc.panel(tmp_path)["casos"][0]["motivo"]
    assert p.ya_se_ejecuto_hoy("e1", "Entrada")


def test_reserva_entre_procesos_y_liberacion(tmp_path):
    codigo = """
from pathlib import Path
from src.control_concurrencia import reserva_empleado, InstanciaYaEnEjecucion
import sys
try:
    with reserva_empleado(Path(sys.argv[1]), sys.argv[2]):
        print('libre')
except InstanciaYaEnEjecucion:
    print('ocupado')
"""
    def probar(emp):
        return subprocess.check_output([sys.executable, "-c", codigo, str(tmp_path), emp],
                                       cwd=Path(__file__).resolve().parents[1], text=True).strip()
    with reserva_empleado(tmp_path, "e1"):
        with reserva_empleado(tmp_path, "e1"):
            assert probar("e1") == "ocupado"
            assert probar("e2") == "libre"
    assert probar("e1") == "libre"


def test_conciliacion_diaria_es_optativa_visible_y_sin_forzar(monkeypatch):
    from src import programador as p
    from unittest.mock import Mock
    monkeypatch.setattr(p, "_scheduler", None)
    monkeypatch.setattr(p, "_SALUD", {})
    monkeypatch.setattr(p, "_cola_confirmaciones", [])
    monkeypatch.setattr(p, "_cola_reintentos", [])
    monkeypatch.delenv("GEOVICTORIA_CONCILIACION_DIARIA", raising=False)
    scheduler = Mock()
    p._preparar_scheduler(scheduler)
    assert scheduler.add_job.call_count == 1
    monkeypatch.setenv("GEOVICTORIA_CONCILIACION_DIARIA", "1")
    p._preparar_scheduler(scheduler)
    assert scheduler.add_job.call_count == 3
    monkeypatch.setattr(p, "date", Mock())
    p.date.today.return_value.weekday.return_value = 1
    monkeypatch.setattr(p, "es_festivo", lambda _: False)
    monkeypatch.setattr(p.bitacora, "registrar", Mock())
    run = Mock(return_value=Mock(returncode=0))
    monkeypatch.setattr(p.subprocess, "run", run)
    p._conciliar_diario()
    assert run.call_args.args[0][2:] == ["--automatico"]
    assert "completada" in p._SALUD["conciliacion"]


def test_canal_sano_no_cierra_incidente_abierto(tmp_path):
    from src import senal
    enviados = []
    inc.abrir(tmp_path, "e1", "Entrada", "inconclusa")
    inc.entregar(tmp_path, URL, enviados.append)
    vida = URL + "-vida"
    senal.Emisor(vida, lambda: True, lambda *args: None, enviar_fn=enviados.append).paso()
    inc.entregar(tmp_path, URL, enviados.append)
    assert enviados == [URL + "/fail", vida, URL + "/fail"]


def test_panel_sin_acceso_a_base_no_finge_recuperacion(tmp_path):
    (tmp_path / inc.ARCHIVO).write_bytes(b"contenido invalido" * 20)
    estado = inc.resumen_operativo(tmp_path, {"salud": {"privado": "no publicar"}})
    assert estado["error"]
    assert "privado" not in estado["salud"]
