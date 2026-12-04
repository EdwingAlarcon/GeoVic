"""Tests de los nombres completos editables desde el monitor (config/nombres.json).

Lo crítico: es solo una etiqueta (nunca se escribe employees.json ni se guardan credenciales), se ve sin
reiniciar el monitor, el programador la toma al arrancar, y un archivo ilegible no pierde los nombres ni
impide marcar.
"""
import http.client
import importlib.util
import json
import threading
from pathlib import Path

import pytest

from src import bitacora
from src import empleados as emps
from src import nombres as nom

IDS = ["e1", "e2"]


# --- validar -----------------------------------------------------------------------

def test_validar_limpia_espacios_y_conserva_tildes():
    assert nom.validar("  Heiner   Yamid  Lozano Martínez ") == "Heiner Yamid Lozano Martínez"


@pytest.mark.parametrize("texto, error", [
    ("", "completo"), ("   ", "completo"), ("x" * (nom.NOMBRE_MAX + 1), "largo"),
    ("Ana\nPérez", "control"), ("Ana\rPérez", "control"), ("Ana\x00", "control"), ("Ana Pérez", "control"),
    (None, "texto"), (123, "texto"),
])
def test_validar_rechaza_con_un_mensaje_claro(texto, error):
    with pytest.raises(nom.NombreInvalido, match=error):
        nom.validar(texto)


def test_validar_acepta_el_largo_maximo():
    assert len(nom.validar("x" * nom.NOMBRE_MAX)) == nom.NOMBRE_MAX


# --- archivo ------------------------------------------------------------------------

def test_sin_archivo_no_hay_nombres_ni_error(tmp_path):
    assert nom.leer(tmp_path / "nombres.json") == ({}, None)


def test_guardar_leer_y_pisar(tmp_path):
    ruta = tmp_path / "nombres.json"
    assert nom.guardar(ruta, "e1", " Ana  María Pérez ", IDS) == (None, "Ana María Pérez")
    assert nom.guardar(ruta, "e1", "Ana María Pérez Gómez", IDS) == ("Ana María Pérez", "Ana María Pérez Gómez")
    assert nom.leer(ruta) == ({"e1": "Ana María Pérez Gómez"}, None)


def test_guardar_rechaza_un_empleado_que_no_existe_y_no_escribe(tmp_path):
    ruta = tmp_path / "nombres.json"
    with pytest.raises(nom.NombreInvalido, match="ya no existe"):
        nom.guardar(ruta, "otro", "Ana", IDS)
    assert not ruta.exists()


def test_restablecer_quita_solo_ese_nombre(tmp_path):
    ruta = tmp_path / "nombres.json"
    nom.guardar(ruta, "e1", "Ana Pérez", IDS)
    nom.guardar(ruta, "e2", "Luis Gómez", IDS)
    assert nom.restablecer(ruta, "e1") == "Ana Pérez"
    assert nom.leer(ruta) == ({"e2": "Luis Gómez"}, None)
    with pytest.raises(nom.NombreInvalido, match="no tiene"):
        nom.restablecer(ruta, "e1")


def test_un_archivo_ilegible_conserva_la_ultima_lectura_y_no_deja_guardar(tmp_path):
    ruta = tmp_path / "nombres.json"
    nom.guardar(ruta, "e1", "Ana Pérez", IDS)
    ruta.write_text("{esto no es json", encoding="utf-8")
    nombres, error = nom.leer(ruta)
    assert nombres == {"e1": "Ana Pérez"} and "ilegible" in error
    with pytest.raises(nom.NombreInvalido, match="No se guarda nada"):
        nom.guardar(ruta, "e2", "Luis", IDS)
    with pytest.raises(nom.NombreInvalido, match="No se modifica nada"):
        nom.restablecer(ruta, "e1")
    assert ruta.read_text(encoding="utf-8") == "{esto no es json"       # no se pisó el archivo roto


def test_ilegible_sin_lectura_previa_devuelve_vacio_con_aviso(tmp_path):
    ruta = tmp_path / "nombres.json"
    ruta.write_text('{"nombres": 5}', encoding="utf-8")
    nombres, error = nom.leer(ruta)
    assert nombres == {} and "ilegible" in error


def test_valores_vacios_o_que_no_son_texto_se_ignoran(tmp_path):
    ruta = tmp_path / "nombres.json"
    ruta.write_text(json.dumps({"nombres": {"e1": "Ana Pérez", "e2": "  ", "e3": 7}}), encoding="utf-8")
    assert nom.leer(ruta) == ({"e1": "Ana Pérez"}, None)


def test_aplicar_no_toca_los_originales():
    original = [{"id": "e1", "nombre": "Ana", "password": "x"}, {"id": "e2", "nombre": "Luis"}]
    nuevos = nom.aplicar(original, {"e1": "Ana María Pérez"})
    assert [e["nombre"] for e in nuevos] == ["Ana María Pérez", "Luis"]
    assert nuevos[0]["password"] == "x"                    # el resto de campos pasa intacto
    assert original[0]["nombre"] == "Ana"


# --- el programador lo toma al arrancar ---------------------------------------------

def _employees(tmp_path, monkeypatch):
    archivo = tmp_path / "employees.json"
    archivo.write_text(json.dumps({"employees": [
        {"id": "e1", "nombre": "Ana", "usuario": "ana@correo.test", "password": "x", "activo": True},
        {"id": "e2", "nombre": "Luis", "usuario": "luis@correo.test", "password": "x", "activo": True},
    ]}), encoding="utf-8")
    monkeypatch.setattr(emps, "EMPLOYEES_FILE", archivo)
    return archivo


def test_cargar_empleados_usa_el_nombre_completo(tmp_path, monkeypatch):
    _employees(tmp_path, monkeypatch)
    assert [e["nombre"] for e in emps.cargar_empleados()] == ["Ana", "Luis"]
    nom.guardar(tmp_path / "nombres.json", "e1", "Ana María Pérez Gómez", IDS)
    cargados = emps.cargar_empleados()
    assert [e["nombre"] for e in cargados] == ["Ana María Pérez Gómez", "Luis"]
    assert cargados[0]["usuario"] == "ana@correo.test"          # lo que se usa para marcar no cambia


def test_cargar_empleados_sigue_funcionando_con_nombres_json_ilegible(tmp_path, monkeypatch):
    """Un nombres.json roto nunca impide arrancar ni marcar: se queda el nombre de employees.json."""
    _employees(tmp_path, monkeypatch)
    (tmp_path / "nombres.json").write_text("{roto", encoding="utf-8")
    assert [e["nombre"] for e in emps.cargar_empleados()] == ["Ana", "Luis"]


# --- monitor: lectura y POST /api/accion --------------------------------------------

RUTA_MONITOR = Path(__file__).parent.parent / "scripts" / "monitor.py"
SECRETO = "S3cr3t0-Unico"
OK = {"X-GeoVic-Accion": "1"}


@pytest.fixture(scope="module")
def monitor_mod():
    spec = importlib.util.spec_from_file_location("monitor_script_nombres", RUTA_MONITOR)
    modulo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(modulo)
    modulo.contar_instancias()
    return modulo


@pytest.fixture
def entorno(tmp_path, monkeypatch, monitor_mod):
    monkeypatch.setattr(bitacora, "LOG_DIR", tmp_path)
    monkeypatch.setattr(monitor_mod, "es_festivo", lambda d: False)
    ruta = tmp_path / "employees.json"
    ruta.write_text(json.dumps({"employees": [
        {"id": "e1", "nombre": "Ana", "usuario": "ana@correo.test", "password": SECRETO, "activo": True},
        {"id": "e2", "nombre": "Luis", "usuario": "luis@correo.test", "password": SECRETO, "activo": True},
    ]}), encoding="utf-8")
    srv = monitor_mod.Monitor(("127.0.0.1", 0), None, ruta)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv, ruta
    srv.shutdown()


def _post(srv, cuerpo, cabeceras=OK):
    c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=30)
    c.request("POST", "/api/accion", body=json.dumps(cuerpo), headers={"Content-Type": "application/json", **cabeceras})
    r = c.getresponse()
    return r.status, json.loads(r.read().decode("utf-8"))


def _fila(monitor_mod, ruta, emp_id):
    return next(f for f in monitor_mod.leer_estado(ruta)["empleados"] if f["id"] == emp_id)


def test_el_monitor_guarda_el_nombre_lo_muestra_y_no_toca_employees_json(monitor_mod, entorno):
    srv, ruta = entorno
    antes = ruta.read_bytes()
    assert _fila(monitor_mod, ruta, "e1")["nombre_original"] is None
    estado, cuerpo = _post(srv, {"accion": "nombre", "op": "guardar", "emp_id": "e1", "nombre": "  Ana María  Pérez Gómez "})
    assert (estado, cuerpo["ok"]) == (200, True), cuerpo
    assert ruta.read_bytes() == antes                                   # employees.json intacto
    guardado = (ruta.parent / "nombres.json").read_text(encoding="utf-8")
    assert SECRETO not in guardado and "ana@correo.test" not in guardado
    fila = _fila(monitor_mod, ruta, "e1")
    assert fila["nombre"] == "Ana María Pérez Gómez" and fila["nombre_original"] == "Ana"
    assert _fila(monitor_mod, ruta, "e2")["nombre"] == "Luis"
    assert any(e["tipo"] == "nombre" and e["operacion"] == "guardar" and e["emp_id"] == "e1" and e["anterior"] == "Ana"
               for e in bitacora.leer_eventos())


def test_el_monitor_restablece_el_nombre_original(monitor_mod, entorno):
    srv, ruta = entorno
    _post(srv, {"accion": "nombre", "op": "guardar", "emp_id": "e1", "nombre": "Ana María Pérez"})
    estado, cuerpo = _post(srv, {"accion": "nombre", "op": "restablecer", "emp_id": "e1"})
    assert (estado, cuerpo["ok"]) == (200, True), cuerpo
    fila = _fila(monitor_mod, ruta, "e1")
    assert fila["nombre"] == "Ana" and fila["nombre_original"] is None


def test_el_monitor_rechaza_nombres_invalidos_y_no_escribe(monitor_mod, entorno):
    srv, ruta = entorno
    for cuerpo in ({"op": "guardar", "emp_id": "e1", "nombre": ""},
                   {"op": "guardar", "emp_id": "e1", "nombre": "Ana\nPérez"},
                   {"op": "guardar", "emp_id": "e1", "nombre": "x" * 200},
                   {"op": "guardar", "emp_id": "nadie", "nombre": "Ana"},
                   {"op": "restablecer", "emp_id": "e1"},          # no tenía nombre editado
                   {"op": "restablecer", "emp_id": "nadie"},
                   {"op": "borrar_todo", "emp_id": "e1"}):
        estado, resp = _post(srv, {"accion": "nombre", **cuerpo})
        assert estado == 400 and resp["ok"] is False, cuerpo
    assert not (ruta.parent / "nombres.json").exists()


def test_la_edicion_de_nombres_exige_la_cabecera_propia(monitor_mod, entorno):
    srv, ruta = entorno
    estado, _ = _post(srv, {"accion": "nombre", "op": "guardar", "emp_id": "e1", "nombre": "Ana Pérez"}, cabeceras={})
    assert estado == 403 and not (ruta.parent / "nombres.json").exists()


def test_el_monitor_avisa_si_nombres_json_esta_ilegible(monitor_mod, entorno):
    srv, ruta = entorno
    (ruta.parent / "nombres.json").write_text("{roto", encoding="utf-8")
    estado = monitor_mod.leer_estado(ruta)
    assert any("nombres.json ilegible" in m["texto"] for m in estado["mensajes"]) and estado["nivel"] != "ok"
    estado_http, resp = _post(srv, {"accion": "nombre", "op": "guardar", "emp_id": "e1", "nombre": "Ana Pérez"})
    assert estado_http == 400 and "No se guarda nada" in resp["mensaje"]


def test_nunca_sirve_usuarios_ni_contrasenas_con_nombres_editados(monitor_mod, entorno):
    srv, ruta = entorno
    _post(srv, {"accion": "nombre", "op": "guardar", "emp_id": "e1", "nombre": "Ana María Pérez"})
    cuerpo = json.dumps(monitor_mod.leer_estado(ruta), ensure_ascii=False)
    assert SECRETO not in cuerpo and "ana@correo.test" not in cuerpo
