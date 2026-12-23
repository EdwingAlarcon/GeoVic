import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from scripts import actualizacion as act


@pytest.fixture
def paquete(tmp_path):
    origen, destino = tmp_path / "paquete", tmp_path / "instalacion"
    for raiz in (origen, destino):
        for nombre in (*act.OBLIGATORIOS, "config/employees.json", "config/ping_incidencias.txt",
                       "src/logs/registro.json", "src/logs/privado.py", ".env"):
            ruta = raiz / nombre
            ruta.parent.mkdir(parents=True, exist_ok=True)
            ruta.write_text("{}" if nombre.endswith(".json") else "# " + raiz.name)
    return origen, destino


def test_actualizacion_solo_codigo(paquete):
    origen, destino = paquete
    firmas = act.inventario(origen)
    copia = act.instalar(origen, destino, firmas)
    for nombre in (".env", "config/employees.json", "config/ping_incidencias.txt", "src/logs/privado.py"):
        assert Path(nombre) not in firmas
        assert not (copia / nombre).exists()
    assert (destino / "config/ping_incidencias.txt").read_text() == "# instalacion"
    assert (destino / "src/programador.py").read_text() == "# paquete"
    assert (copia / "src/programador.py").read_text() == "# instalacion"


def test_rollback_si_cambia_el_paquete_tras_validarlo(paquete):
    origen, destino = paquete
    (origen / "src/nuevo.py").write_text("x=1")
    firmas = act.inventario(origen)
    (origen / "src/programador.py").write_text("x=2")
    with pytest.raises(ValueError):
        act.instalar(origen, destino, firmas)
    assert (destino / "src/programador.py").read_text() == "# instalacion"
    assert not (destino / "src/nuevo.py").exists()


def test_validacion_rechaza_errores_y_rutas_externas(paquete):
    origen, destino = paquete
    (origen / "src/programador.py").write_text("def ???")
    with pytest.raises(SyntaxError):
        act.inventario(origen)
    with pytest.raises(ValueError):
        act.ruta_segura(destino, Path("../privado"))


def test_verificacion_rechaza_latido_antiguo_o_de_otro_pid(paquete):
    logs = paquete[1] / "src/logs"
    (logs / "programador.lock").write_text("42")
    for pid, edad, valido in [(42, 120, False), (43, 0, False), (42, 0, True)]:
        tick = datetime.now() - timedelta(seconds=edad)
        (logs / "latido.json").write_text(json.dumps(dict(pid=pid, fase="activo", tick_scheduler=tick.isoformat())))
        assert act.esperar_latido(paquete[1], 0) is valido


def test_inventario_real_incluye_monitor_y_no_datos():
    raiz = Path(__file__).resolve().parents[1]
    inventario = act.inventario(raiz)
    for ext in ["html", "css", "js"]:
        assert Path(f"scripts/monitor_web/monitor.{ext}") in inventario
    assert all(r.as_posix() == "config/selectors.json" for r in inventario if r.parts[0] == "config")
    assert not any("logs" in r.parts for r in inventario)


def test_archivos_de_incidentes_y_datos_privados_no_deben_versionarse():
    from scripts.verificar_secretos import sensible
    for ruta in ("config/ping_incidencias.txt", "config/ping_url.txt", "src/logs/registro.json",
                 "incidencias.sqlite3", ".geovic-respaldos/ejemplo/manifiesto.json"):
        assert sensible(ruta, b"")
    assert sensible("datos.txt", b"dpapi:" + b"A" * 90)
    assert not sensible("config/employees.example.json", b"{}")
