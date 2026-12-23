"""Tests de scripts/monitor.py: servidor de solo lectura, token y que nunca filtre credenciales."""
import http.client
import importlib.util
import json
import threading
from datetime import datetime
from pathlib import Path

import pytest

from src import bitacora

RUTA = Path(__file__).parent.parent / "scripts" / "monitor.py"
SECRETO = "S3cr3t0-Unico"


@pytest.fixture(scope="module")
def monitor_mod():
    spec = importlib.util.spec_from_file_location("monitor_script", RUTA)
    modulo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(modulo)
    modulo.contar_instancias()  # la primera lectura de procesos tarda ~6 s en Windows: el monitor real también la calienta al arrancar
    return modulo


@pytest.fixture
def empleados_json(tmp_path, monkeypatch):
    monkeypatch.setattr(bitacora, "LOG_DIR", tmp_path)
    ruta = tmp_path / "employees.json"
    ruta.write_text(json.dumps({"employees": [
        {"id": "e1", "nombre": "Ana", "usuario": "ana@correo.test", "password": SECRETO, "activo": True},
        {"id": "e2", "nombre": "Luis", "usuario": "luis@correo.test", "password": SECRETO, "activo": False},
    ]}), encoding="utf-8")
    return ruta


def _servidor(monitor_mod, ruta, token=None):
    srv = monitor_mod.Monitor(("127.0.0.1", 0), token, ruta)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _get(srv, camino, cabeceras=None):
    c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=30)
    c.request("GET", camino, headers=cabeceras or {})
    r = c.getresponse()
    return r.status, r.read().decode("utf-8")


def test_sirve_la_pagina_y_el_estado(monitor_mod, empleados_json):
    srv = _servidor(monitor_mod, empleados_json)
    try:
        estado, html = _get(srv, "/")
        assert estado == 200 and "GeoVic" in html and "/api/estado" in html

        estado, cuerpo = _get(srv, "/api/estado")
        datos = json.loads(cuerpo)
        assert estado == 200 and [e["nombre"] for e in datos["empleados"]] == ["Ana", "Luis"]
        assert datos["empleados"][1]["dia"] == "desactivado"
    finally:
        srv.shutdown()


def test_nunca_sirve_usuarios_ni_contrasenas(monitor_mod, empleados_json):
    srv = _servidor(monitor_mod, empleados_json)
    try:
        _, cuerpo = _get(srv, "/api/estado")
        _, html = _get(srv, "/")
        for texto in (cuerpo, html):
            assert SECRETO not in texto and "ana@correo.test" not in texto and "luis@correo.test" not in texto
    finally:
        srv.shutdown()


def test_con_token_rechaza_sin_el_y_acepta_con_el(monitor_mod, empleados_json):
    srv = _servidor(monitor_mod, empleados_json, token="clave-larga")
    try:
        estado, pagina = _get(srv, "/")                     # la página base es solo estructura: sin datos, sin token
        assert estado == 200 and "Ana" not in pagina and "Luis" not in pagina
        assert _get(srv, "/api/estado")[0] == 401           # los datos sí lo exigen
        assert _get(srv, "/api/estado?t=equivocado")[0] == 401
        assert _get(srv, "/api/estado?t=clave-larga")[0] == 200
        assert _get(srv, "/api/estado", {"X-Token": "clave-larga"})[0] == 200
        assert _get(srv, "/?t=clave-larga")[0] == 200
    finally:
        srv.shutdown()


def test_solo_hay_una_ruta_que_actua(monitor_mod, empleados_json):
    """Todo es lectura salvo POST /api/accion (protegida): cualquier otro método o ruta no modifica nada."""
    srv = _servidor(monitor_mod, empleados_json)
    try:
        for metodo in ("PUT", "DELETE", "PATCH"):
            c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
            c.request(metodo, "/api/estado", body="x")
            r = c.getresponse()
            r.read()
            assert r.status in (405, 501)  # sin do_PUT/do_DELETE/do_PATCH
        c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
        c.request("POST", "/api/estado", body="x")
        r = c.getresponse()
        r.read()
        assert r.status == 404  # POST solo existe en /api/accion
        assert _get(srv, "/otra-cosa")[0] == 404
    finally:
        srv.shutdown()


def test_sin_lista_de_empleados_devuelve_error_en_vez_de_romper(monitor_mod, tmp_path, monkeypatch):
    monkeypatch.setattr(bitacora, "LOG_DIR", tmp_path)
    monkeypatch.setattr(monitor_mod.dl, "load_dotenv", lambda *a, **k: None)
    monkeypatch.delenv("GEOVICTORIA_USER", raising=False)
    monkeypatch.delenv("GEOVICTORIA_PASSWORD", raising=False)
    datos = monitor_mod.leer_estado(tmp_path / "no_existe.json")
    assert "error" in datos


def test_un_registro_a_medio_escribir_no_se_confunde_con_sin_marcaje(monitor_mod, empleados_json, tmp_path):
    hoy = datetime.now().strftime("%Y-%m-%d")
    valido = {hoy: {"ENTRADA SEMANA (L-V)": {"ejecutado": True, "hora": f"{hoy}T07:00:30", "origen": "programador"}}}
    ruta = tmp_path / "registro_e1.json"
    ruta.write_text(json.dumps(valido), encoding="utf-8")
    emps = [{"id": "e1"}]
    assert monitor_mod._leer_registros(emps)["e1"] == valido

    ruta.write_text('{"2026-10-26": {"ENTRADA SEMANA (L-V)": {"ejec', encoding="utf-8")  # el programador está escribiendo
    assert monitor_mod._leer_registros(emps)["e1"] == valido  # conserva la última lectura buena, no {}

    ruta.unlink()  # sin archivo = realmente no hay registro
    assert monitor_mod._leer_registros(emps)["e1"] == {}


def test_los_registros_y_alertas_de_hoy_se_leen(monitor_mod, empleados_json, tmp_path):
    hoy = datetime.now().strftime("%Y-%m-%d")
    (tmp_path / "registro_e1.json").write_text(json.dumps({hoy: {"ENTRADA SEMANA (L-V)": {
        "ejecutado": True, "hora": f"{hoy}T07:00:30", "origen": "portal"}}}), encoding="utf-8")
    (tmp_path / "alertas.log").write_text(f"{hoy}T08:00:00.1 | ALERTA | Ana | ENTRADA SEMANA (L-V) no ejecutado\n"
                                          "2020-01-01T08:00:00.1 | ALERTA | Luis | vieja\n", encoding="utf-8")
    datos = monitor_mod.leer_estado(empleados_json)
    assert datos["alertas"] == {"total": 1, "por_usuario": {"Ana": 1}}
    ana = datos["empleados"][0]
    if ana["dia"] == "semana":  # la clave del registro es la de L-V; en sábado/domingo/festivo no aplica
        assert ana["entrada"]["estado"] == "confirmada" and ana["entrada"]["hora"] == "07:00:30"


def _escribir_log(tmp_path, nombre, lineas):
    (tmp_path / f"{nombre}_{datetime.now().strftime('%Y%m%d')}.log").write_text("\n".join(lineas) + "\n", encoding="utf-8")


def test_log_oculta_usuarios_y_contrasenas(monitor_mod, empleados_json, tmp_path):
    _escribir_log(tmp_path, "geovictoria", [
        "2026-10-26 08:00:01 INFO [Ana] Usuario: ana@correo.test",
        f"2026-10-26 08:00:02 ERROR clave {SECRETO} rechazada para luis@correo.test",
        "2026-10-26 08:00:03 INFO login correcto",
    ])
    srv = _servidor(monitor_mod, empleados_json)
    try:
        estado, cuerpo = _get(srv, "/api/log?f=geovictoria")
        assert estado == 200
        for prohibido in (SECRETO, "ana@correo.test", "luis@correo.test"):
            assert prohibido not in cuerpo
        assert "login correcto" in cuerpo and "***" in cuerpo
    finally:
        srv.shutdown()


def test_log_solo_acepta_los_logs_conocidos_y_devuelve_el_final(monitor_mod, empleados_json, tmp_path):
    _escribir_log(tmp_path, "programador", [f"linea {i}" for i in range(1000)])
    srv = _servidor(monitor_mod, empleados_json)
    try:
        _, cuerpo = _get(srv, "/api/log?f=programador&n=30")
        lineas = json.loads(cuerpo)["lineas"]
        assert len(lineas) == 30 and lineas[-1] == "linea 999"

        for malo in ("../employees", "..%5Cconfig%5Cemployees", "alertas"):
            estado, cuerpo = _get(srv, f"/api/log?f={malo}")
            assert estado == 200 and json.loads(cuerpo)["lineas"] == []

        _, cuerpo = _get(srv, "/api/log?f=geovictoria")  # sin archivo hoy: vacío, sin error
        assert json.loads(cuerpo)["lineas"] == []
    finally:
        srv.shutdown()


def test_log_exige_token_si_hay_token(monitor_mod, empleados_json):
    srv = _servidor(monitor_mod, empleados_json, token="CLAVE")
    try:
        assert _get(srv, "/api/log?f=programador")[0] == 401
        assert _get(srv, "/api/log?f=programador&t=CLAVE")[0] == 200
    finally:
        srv.shutdown()


# --- Botones de control: POST /api/accion --------------------------------------

def _post(srv, cuerpo, cabeceras=None, camino="/api/accion"):
    c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=30)
    c.request("POST", camino, body=json.dumps(cuerpo), headers={"Content-Type": "application/json", **(cabeceras or {})})
    r = c.getresponse()
    return r.status, json.loads(r.read().decode("utf-8"))


OK = {"X-GeoVic-Accion": "1"}


@pytest.fixture
def control(monitor_mod, empleados_json, monkeypatch):
    llamadas = []
    monkeypatch.setattr(monitor_mod, "ejecutar_accion", lambda accion, raiz=None: llamadas.append(accion) or f"hecho {accion}")
    monkeypatch.setattr(monitor_mod.estado_monitor, "bloqueo_por_marcaje", lambda estado, ahora: None)
    srv = _servidor(monitor_mod, empleados_json)
    yield srv, llamadas
    srv.shutdown()


def test_accion_ejecuta_y_queda_en_la_bitacora(control):
    srv, llamadas = control
    estado, cuerpo = _post(srv, {"accion": "reiniciar"}, OK)
    assert (estado, cuerpo["ok"]) == (200, True) and llamadas == ["reiniciar"]
    assert any(e["tipo"] == "control" and e["accion"] == "reiniciar" and e["ok"] for e in bitacora.leer_eventos())


def test_accion_exige_la_cabecera_propia_y_rechaza_otro_origen(control):
    srv, llamadas = control
    assert _post(srv, {"accion": "reiniciar"})[0] == 403  # sin cabecera (p. ej. un formulario ajeno)
    assert _post(srv, {"accion": "reiniciar"}, {**OK, "Origin": "http://malo.example"})[0] == 403
    assert llamadas == []


def test_accion_valida_el_cuerpo(control):
    srv, llamadas = control
    assert _post(srv, {"accion": "borrar_todo"}, OK)[0] == 400
    assert _post(srv, {}, OK)[0] == 400
    assert _post(srv, {"accion": "reiniciar"}, OK, camino="/api/otra")[0] == 404
    assert llamadas == []


def test_dns_rebinding_host_ajeno_no_lee_ni_actua(control):
    """Una web maliciosa abierta en el servidor puede apuntar su dominio a 127.0.0.1 (DNS rebinding):
    la petición sale de este equipo, con la cabecera propia y con Origin == Host. Solo el Host la delata."""
    srv, llamadas = control
    ajeno = {"Host": "malo.example:8765"}
    assert _get(srv, "/", ajeno)[0] == 403
    assert _get(srv, "/api/estado", ajeno)[0] == 403
    assert _get(srv, "/api/log?f=programador", ajeno)[0] == 403
    cabeceras = {**OK, **ajeno, "Origin": "http://malo.example:8765"}
    assert _post(srv, {"accion": "detener"}, cabeceras)[0] == 403
    assert _post(srv, {"accion": "novedad", "op": "agregar"}, cabeceras)[0] == 403
    assert llamadas == []


@pytest.mark.parametrize("host", ["127.0.0.1:8765", "localhost:8765", "LOCALHOST", "[::1]:8765"])
def test_host_local_se_acepta(control, host):
    srv, llamadas = control
    assert _get(srv, "/api/estado", {"Host": host})[0] == 200
    assert _post(srv, {"accion": "reiniciar"}, {**OK, "Host": host})[0] == 200


def test_con_token_el_host_puede_ser_el_de_la_red(monitor_mod, empleados_json):
    """En modo red (--host 0.0.0.0 --token) se entra por la IP del servidor; el token es la defensa."""
    srv = _servidor(monitor_mod, empleados_json, token="clave-larga")
    try:
        assert _get(srv, "/api/estado?t=clave-larga", {"Host": "172.16.14.28:8765"})[0] == 200
        assert _get(srv, "/api/estado", {"Host": "172.16.14.28:8765"})[0] == 401
    finally:
        srv.shutdown()


def test_accion_bloqueada_por_un_marcaje_exige_forzar(monitor_mod, empleados_json, monkeypatch):
    llamadas = []
    monkeypatch.setattr(monitor_mod, "ejecutar_accion", lambda accion, raiz=None: llamadas.append(accion) or "ok")
    monkeypatch.setattr(monitor_mod.estado_monitor, "bloqueo_por_marcaje", lambda estado, ahora: "Ana: su entrada está programada")
    srv = _servidor(monitor_mod, empleados_json)
    try:
        estado, cuerpo = _post(srv, {"accion": "reiniciar"}, OK)
        assert estado == 409 and cuerpo["bloqueado"] and llamadas == []
        assert _post(srv, {"accion": "reiniciar", "forzar": True}, OK)[0] == 200 and llamadas == ["reiniciar"]
        assert any(e["tipo"] == "control" and e["forzado"] for e in bitacora.leer_eventos())
        llamadas.clear()
        assert _post(srv, {"accion": "iniciar"}, OK)[0] == 200  # iniciar nunca se bloquea
    finally:
        srv.shutdown()


def test_accion_exige_token_y_un_fallo_se_informa(monitor_mod, empleados_json, monkeypatch):
    def falla(accion, raiz=None):
        raise RuntimeError("no arrancó")

    monkeypatch.setattr(monitor_mod, "ejecutar_accion", falla)
    monkeypatch.setattr(monitor_mod.estado_monitor, "bloqueo_por_marcaje", lambda estado, ahora: None)
    srv = _servidor(monitor_mod, empleados_json, token="CLAVE")
    try:
        assert _post(srv, {"accion": "reiniciar"}, OK)[0] == 401
        estado, cuerpo = _post(srv, {"accion": "reiniciar"}, OK, camino="/api/accion?t=CLAVE")
        assert estado == 500 and "no arrancó" in cuerpo["mensaje"]
        assert any(e["tipo"] == "control" and e["ok"] is False for e in bitacora.leer_eventos())
    finally:
        srv.shutdown()


def test_ejecutar_accion_reiniciar_detiene_inicia_y_espera(monitor_mod, monkeypatch):
    pasos = []
    cp = monitor_mod.control_programador
    monkeypatch.setattr(cp, "detener", lambda: pasos.append("detener") or 2)
    monkeypatch.setattr(cp, "procesos_programador", lambda: [])
    monkeypatch.setattr(cp, "iniciar", lambda raiz: pasos.append("iniciar") or 1)
    monkeypatch.setattr(cp, "esperar_arranque", lambda: True)
    assert "reiniciado" in monitor_mod.ejecutar_accion("reiniciar") and pasos == ["detener", "iniciar"]

    monkeypatch.setattr(cp, "esperar_arranque", lambda: False)
    with pytest.raises(RuntimeError):
        monitor_mod.ejecutar_accion("reiniciar")

    monkeypatch.setattr(cp, "procesos_programador", lambda: [object()])
    with pytest.raises(RuntimeError, match="Ya hay"):
        monitor_mod.ejecutar_accion("iniciar")


def test_control_informa_si_se_permite_el_bloqueo_y_los_pendientes(monitor_mod, empleados_json, monkeypatch):
    monkeypatch.setattr(monitor_mod.estado_monitor, "bloqueo_por_marcaje", lambda estado, ahora: "Ana: algo")
    monkeypatch.setattr(monitor_mod.estado_monitor, "pendientes_de_marcar",
                        lambda estado: [{"id": "e1", "nombre": "Ana", "accion": "salida"}])
    srv = _servidor(monitor_mod, empleados_json)
    try:
        estado, cuerpo = _get(srv, "/api/control")
        assert estado == 200 and json.loads(cuerpo) == {
            "permitido": True, "bloqueo": "Ana: algo", "vigilante": False, "pendientes": [{"nombre": "Ana", "accion": "salida"}]}
    finally:
        srv.shutdown()


def test_marcar_pendientes_lanza_el_marcado_solo_con_ids_y_acciones(monitor_mod, empleados_json, monkeypatch):
    lanzados = []
    pendientes = [{"id": "e1", "nombre": "Ana", "accion": "salida"}]
    monkeypatch.setattr(monitor_mod.estado_monitor, "pendientes_de_marcar", lambda estado: pendientes)
    monkeypatch.setattr(monitor_mod.control_programador, "lanzar_marcado", lambda raiz, p: lanzados.append(p) or 1)
    srv = _servidor(monitor_mod, empleados_json)
    try:
        estado, cuerpo = _post(srv, {"accion": "marcar_pendientes"}, OK)
        assert estado == 200 and cuerpo["ok"] and "Ana" in cuerpo["mensaje"] and lanzados == [pendientes]
        assert any(e["tipo"] == "control" and e["accion"] == "marcar_pendientes" and e["ok"] for e in bitacora.leer_eventos())
        assert _post(srv, {"accion": "marcar_pendientes"})[0] == 403  # sin la cabecera propia no actúa
    finally:
        srv.shutdown()


def test_marcar_pendientes_sin_pendientes_no_lanza_nada(monitor_mod, empleados_json, monkeypatch):
    lanzados = []
    monkeypatch.setattr(monitor_mod.estado_monitor, "pendientes_de_marcar", lambda estado: [])
    monkeypatch.setattr(monitor_mod.control_programador, "lanzar_marcado", lambda raiz, p: lanzados.append(p))
    srv = _servidor(monitor_mod, empleados_json)
    try:
        estado, cuerpo = _post(srv, {"accion": "marcar_pendientes"}, OK)
        assert estado == 200 and "No hay" in cuerpo["mensaje"] and lanzados == []
    finally:
        srv.shutdown()


def test_marcar_pendientes_informa_si_no_se_pudo_lanzar(monitor_mod, empleados_json, monkeypatch):
    def falla(raiz, pendientes):
        raise OSError("no hay python")

    monkeypatch.setattr(monitor_mod.estado_monitor, "pendientes_de_marcar",
                        lambda estado: [{"id": "e1", "nombre": "Ana", "accion": "salida"}])
    monkeypatch.setattr(monitor_mod.control_programador, "lanzar_marcado", falla)
    srv = _servidor(monitor_mod, empleados_json)
    try:
        estado, cuerpo = _post(srv, {"accion": "marcar_pendientes"}, OK)
        assert estado == 500 and "no hay python" in cuerpo["mensaje"]
    finally:
        srv.shutdown()


# --- Anti-clickjacking -------------------------------------------------------

def _cabeceras(srv, camino, cabeceras=None):
    c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=30)
    c.request("GET", camino, headers=cabeceras or {})
    r = c.getresponse()
    r.read()
    return r.status, {k.lower(): v for k, v in r.getheaders()}


def test_ninguna_respuesta_se_puede_incrustar_en_otra_pagina(monitor_mod, empleados_json):
    """Los botones del monitor detienen el programador: una página ajena no debe poder ponerlo en un iframe."""
    srv = _servidor(monitor_mod, empleados_json, token="clave-larga-de-prueba")
    try:
        casos = [("/api/estado", None, 401),                        # 401 sin token
                 ("/?t=clave-larga-de-prueba", None, 200),          # la página
                 ("/api/estado?t=clave-larga-de-prueba", None, 200),  # JSON
                 ("/api/estado?t=clave-larga-de-prueba", {"Host": "malo.example"}, 200)]
        for camino, extra, esperado in casos:
            estado, h = _cabeceras(srv, camino, extra)
            assert estado == esperado
            assert h.get("x-frame-options") == "DENY", camino
            assert "frame-ancestors 'none'" in h.get("content-security-policy", ""), camino
    finally:
        srv.shutdown()


def test_el_rechazo_por_host_ajeno_tambien_lleva_las_cabeceras(monitor_mod, empleados_json):
    srv = _servidor(monitor_mod, empleados_json)
    try:
        estado, h = _cabeceras(srv, "/api/estado", {"Host": "malo.example:8765"})
        assert estado == 403 and h.get("x-frame-options") == "DENY"
    finally:
        srv.shutdown()


# --- Animaciones de la página ------------------------------------------------

def test_la_pagina_no_carga_nada_de_internet(monitor_mod):
    """El monitor corre en un servidor sin necesidad de salida a la red: ni CDN, ni fuentes, ni scripts externos."""
    import re
    externas = [u for u in re.findall(r"https?://[^\s\"'<>)]+", monitor_mod.PAGINA) if u != "http://www.w3.org/2000/svg"]
    assert externas == []
    assert "<script src" not in monitor_mod.PAGINA and "@import" not in monitor_mod.PAGINA


def test_el_id_del_empleado_viaja_en_el_estado_y_se_muestra_en_la_tabla(monitor_mod, empleados_json):
    """El id (emp7…) es el que aparece en los logs y en employees.json: verlo en la tabla evita buscar por nombre."""
    srv = _servidor(monitor_mod, empleados_json)
    try:
        _, cuerpo = _get(srv, "/api/estado")
        assert [e["id"] for e in json.loads(cuerpo)["empleados"]] == ["e1", "e2"]
    finally:
        srv.shutdown()
    assert 'f.id ? f.id + " · " : ""' in monitor_mod.PAGINA


def test_la_tabla_ofrece_orden_y_separa_ausentes_e_inactivos(monitor_mod):
    """Orden elegible (el numérico evita que emp10 quede antes que emp2) y tres grupos: activos, ausentes e inactivos."""
    pagina = monitor_mod.PAGINA
    for valor in ("prioridad", "id", "nombre", "hora"):
        assert f'<option value="{valor}"' in pagina
    assert 'id="orden"' in pagina and "{numeric:true}" in pagina and "geovic_orden" in pagina
    for grupo in ("Ausentes hoy", "Inactivos", 'return "inactivo"', 'return String(f.dia || "").startsWith("ausente")'):
        assert grupo in pagina
    # inactivo = desactivado en employees.json O desactivado/retirado desde el monitor; las vacaciones NO lo son
    assert 'n.tipo === "desactivado" || n.tipo === "retiro"' in pagina


def test_historial_por_la_api_exige_token_y_no_lleva_credenciales(monitor_mod, empleados_json, tmp_path):
    hoy = datetime.now().date().isoformat()
    (tmp_path / "registro_e1.json").write_text(json.dumps({hoy: {"ENTRADA SEMANA (L-V)": {
        "ejecutado": True, "hora": f"{hoy}T08:01:12.5", "origen": "programador"}}}), encoding="utf-8")
    srv = _servidor(monitor_mod, empleados_json, token="clave-larga-de-prueba")
    cab = {"X-Token": "clave-larga-de-prueba"}
    try:
        assert _get(srv, "/api/historial")[0] == 401
        estado, cuerpo = _get(srv, "/api/historial?dias=7", cab)
        datos = json.loads(cuerpo)
        assert estado == 200 and datos["dias_pedidos"] == 7 and [e["id"] for e in datos["empleados"]] == ["e1"]
        assert datos["empleados"][0]["marcas"]["entrada"][hoy]["hora"] == "08:01:12"
        assert SECRETO not in cuerpo and "ana@correo.test" not in cuerpo
        assert json.loads(_get(srv, "/api/historial?dias=basura", cab)[1])["dias_pedidos"] == 14
        assert json.loads(_get(srv, "/api/historial?dias=999", cab)[1])["dias_pedidos"] == 30
    finally:
        srv.shutdown()


def _registro_con_dia_raro(ruta_logs, emp_id, hoy, hora_hoy):
    """5 días previos a las 08:01:12 y hoy a `hora_hoy`."""
    from datetime import timedelta
    reg = {}
    for k in range(1, 6):
        d = (hoy - timedelta(days=k)).isoformat()
        reg[d] = {"ENTRADA SEMANA (L-V)": {"ejecutado": True, "hora": f"{d}T08:01:12.5", "origen": "programador"}}
    reg[hoy.isoformat()] = {"ENTRADA SEMANA (L-V)": {"ejecutado": True, "hora": f"{hoy.isoformat()}T{hora_hoy}", "origen": "programador"}}
    (ruta_logs / f"registro_{emp_id}.json").write_text(json.dumps(reg), encoding="utf-8")


def test_el_monitor_avisa_de_un_marcaje_de_hoy_fuera_de_lo_habitual(monitor_mod, empleados_json, tmp_path):
    hoy = datetime.now().date()
    _registro_con_dia_raro(tmp_path, "e1", hoy, "09:30:00.5")
    estado = monitor_mod.leer_estado(empleados_json)
    textos = [m["texto"] for m in estado["mensajes"] if "habitual" in m["texto"]]
    assert textos == ["Ana: entrada a las 09:30:00, 89 min después de lo habitual (08:01:12)"]
    assert estado["nivel"] in ("aviso", "critico")


def test_con_marcajes_normales_hoy_no_hay_aviso_de_desvio(monitor_mod, empleados_json, tmp_path):
    _registro_con_dia_raro(tmp_path, "e1", datetime.now().date(), "08:01:14.5")
    assert not [m for m in monitor_mod.leer_estado(empleados_json)["mensajes"] if "habitual" in m["texto"]]


def test_muchos_marcajes_raros_a_la_vez_se_resumen_en_un_solo_aviso(monitor_mod, empleados_json, tmp_path):
    hoy = datetime.now().date()
    empleados_json.write_text(json.dumps({"employees": [
        {"id": f"e{i}", "nombre": f"Emp{i}", "usuario": f"u{i}@x.test", "password": "x", "activo": True} for i in range(1, 6)]}), encoding="utf-8")
    for i in range(1, 6):
        _registro_con_dia_raro(tmp_path, f"e{i}", hoy, "08:46:12.5")             # arranque tardío: todos marcan a la vez
    textos = [m["texto"] for m in monitor_mod.leer_estado(empleados_json)["mensajes"] if "habitual" in m["texto"]]
    assert len(textos) == 1 and textos[0].startswith("5 marcajes de hoy se apartan más de 60 s")


def test_control_informa_si_el_vigilante_esta_activo(monitor_mod, empleados_json):
    srv = _servidor(monitor_mod, empleados_json)
    try:
        assert json.loads(_get(srv, "/api/control")[1])["vigilante"] is False
        srv.vigilante = object()
        assert json.loads(_get(srv, "/api/control")[1])["vigilante"] is True
    finally:
        srv.shutdown()


def test_la_pagina_trae_el_historial_con_csv_sin_innerhtml(monitor_mod):
    pagina = monitor_mod.PAGINA
    for texto in ('id="histbox"', "/api/historial", "exportarCsv", 'id="h-csv"', 'id="hist-dias"', "desvio_s_vs_mediana"):
        assert texto in pagina
    assert "innerHTML" not in pagina and "<script src" not in pagina        # nombres y horas siempre como texto
    # Las celdas del historial no pueden usar clases que ya tienen estilo propio en otra parte (.res es el "Resumen del día",
    # display:grid: apilaba Mediana/Típica/Rango en una sola columna).
    assert 'el("td","res"' not in pagina and 'el("td","h-res"' in pagina


def test_el_selector_usa_el_color_de_texto_de_su_fondo(monitor_mod):
    """El <select> debe fijar fondo Y color de texto a la vez, de la misma pareja de variables (ambas se adaptan al tema).
    Antes quedaba casi negro sobre gris oscuro en el tema claro y no se leía: nunca un color sin el fondo que le toca."""
    import re
    regla = re.search(r"\nselect\{([^}]*)\}", monitor_mod.PAGINA).group(1)
    assert "background:var(--field)" in regla and "color:var(--tx)" in regla
    assert "select option{background:var(--field-solid);color:var(--tx)}" in monitor_mod.PAGINA   # la lista desplegable también


def test_cada_animacion_nueva_se_apaga_con_reducir_movimiento(monitor_mod):
    pagina = monitor_mod.PAGINA
    bloque = pagina.split("@media (prefers-reduced-motion:reduce){.cambio-ok", 1)[1].split("}}", 1)[0]
    for clase in (".cambio-mal", ".cambio-neutro", "ul.act li.nuevo", ".estado.nivelcambio", ".donut .arco"):
        assert clase in bloque
    assert "const REDUCIR = matchMedia(" in pagina       # el JS también lo respeta (contadores y barras)


# --- Content-Security-Policy y token fuera de la URL ---------------------------

def _pagina_y_csp(srv):
    c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=30)
    c.request("GET", "/")
    r = c.getresponse()
    return r.read().decode("utf-8"), r.getheader("Content-Security-Policy")


def test_la_pagina_lleva_una_csp_con_un_nonce_distinto_en_cada_respuesta(monitor_mod, empleados_json):
    import re
    srv = _servidor(monitor_mod, empleados_json)
    try:
        (html1, csp1), (html2, csp2) = _pagina_y_csp(srv), _pagina_y_csp(srv)
    finally:
        srv.shutdown()
    n1, n2 = (re.search(r"script-src 'nonce-([^']+)'", c).group(1) for c in (csp1, csp2))
    assert n1 != n2 and len(n1) >= 16
    for html, nonce, csp in ((html1, n1, csp1), (html2, n2, csp2)):
        assert html.count(f'nonce="{nonce}"') == 2                 # el único <script> y el único <style>
        assert "<script>" not in html and "<style>" not in html     # ninguno quedó sin nonce
        assert f"style-src 'nonce-{nonce}'" in csp
        assert "'unsafe-inline'" not in csp.split("script-src")[1].split(";")[0]   # el script NO admite en línea sin nonce
        for directiva in ("default-src 'none'", "connect-src 'self'", "img-src data:", "frame-ancestors 'none'",
                          "base-uri 'none'", "form-action 'none'"):
            assert directiva in csp


def test_las_respuestas_que_no_son_la_pagina_no_cargan_nada(monitor_mod, empleados_json):
    srv = _servidor(monitor_mod, empleados_json)
    try:
        for camino, extra in (("/api/estado", None), ("/api/estado", {"Host": "malo.example"}), ("/no-existe", None)):
            _, h = _cabeceras(srv, camino, extra)
            assert h["content-security-policy"] == monitor_mod.CSP_BASE, camino
            assert "nonce" not in h["content-security-policy"]
    finally:
        srv.shutdown()


def test_el_token_no_viaja_en_la_url_de_las_llamadas_de_la_pagina(monitor_mod):
    """Pasa de la URL a la cabecera X-Token: no queda en el historial, ni en la barra de direcciones, ni en las
    URL de las peticiones que muestra el navegador (se copiaban junto con las cabeceras al reportar algo)."""
    pagina = monitor_mod.PAGINA
    assert "encodeURIComponent(T)" not in pagina and '"?t=" +' not in pagina and '"&t=" +' not in pagina
    assert '"X-Token"' in pagina and "history.replaceState" in pagina and "sessionStorage" in pagina


def test_con_token_la_cabecera_x_token_basta_para_la_api_y_la_url_sigue_valiendo(monitor_mod, empleados_json):
    srv = _servidor(monitor_mod, empleados_json, token="clave-larga-de-prueba")
    try:
        assert _get(srv, "/api/estado", {"X-Token": "clave-larga-de-prueba"})[0] == 200
        assert _get(srv, "/api/control", {"X-Token": "clave-larga-de-prueba"})[0] == 200
        assert _get(srv, "/api/log?f=programador&n=5", {"X-Token": "clave-larga-de-prueba"})[0] == 200
        assert _get(srv, "/api/estado", {"X-Token": "otra-clave"})[0] == 401
        assert _get(srv, "/?t=clave-larga-de-prueba")[0] == 200     # la primera carga sigue entrando por la URL
    finally:
        srv.shutdown()


# --- Token en archivo / variable de entorno ----------------------------------

def test_sin_token_en_ningun_sitio_no_hay_token(monitor_mod, tmp_path):
    assert monitor_mod.resolver_token(None, entorno={}, raiz=tmp_path) is None


def test_el_token_se_toma_en_orden_argumento_entorno_archivo(monitor_mod, tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "monitor_token.txt").write_text("token-del-archivo-0123456789\n", encoding="utf-8")
    entorno = {"GEOVICTORIA_MONITOR_TOKEN": "token-del-entorno-0123456789"}
    assert monitor_mod.resolver_token("token-del-argumento-012345", entorno, tmp_path) == "token-del-argumento-012345"
    assert monitor_mod.resolver_token(None, entorno, tmp_path) == "token-del-entorno-0123456789"
    assert monitor_mod.resolver_token(None, {}, tmp_path) == "token-del-archivo-0123456789"   # sin salto de línea


def test_un_token_corto_o_un_archivo_vacio_se_rechaza_en_vez_de_degradar_a_sin_token(monitor_mod, tmp_path):
    with pytest.raises(ValueError, match="demasiado corto"):
        monitor_mod.resolver_token("corto", {}, tmp_path)
    with pytest.raises(ValueError, match="demasiado corto"):
        monitor_mod.resolver_token(None, {"GEOVICTORIA_MONITOR_TOKEN": "corto"}, tmp_path)
    (tmp_path / "config").mkdir()
    ruta = tmp_path / "config" / "monitor_token.txt"
    ruta.write_text("  \n", encoding="utf-8")
    with pytest.raises(ValueError, match="vacío"):
        monitor_mod.resolver_token(None, {}, tmp_path)
    ruta.write_text("corto\n", encoding="utf-8")
    with pytest.raises(ValueError, match="demasiado corto"):
        monitor_mod.resolver_token(None, {}, tmp_path)


def test_crear_token_genera_uno_valido_y_no_pisa_el_existente(monitor_mod, tmp_path):
    ruta = monitor_mod.crear_token(tmp_path)
    assert ruta == tmp_path / "config" / "monitor_token.txt"
    token = monitor_mod.resolver_token(None, {}, tmp_path)
    assert len(token) >= 16
    with pytest.raises(FileExistsError):
        monitor_mod.crear_token(tmp_path)
    assert monitor_mod.resolver_token(None, {}, tmp_path) == token      # el original sigue ahí


def test_con_el_token_del_archivo_en_local_las_acciones_exigen_la_clave(monitor_mod, empleados_json, tmp_path):
    """Caso del servidor: otra cuenta con sesión en el equipo llega a 127.0.0.1 pero no conoce la clave."""
    monitor_mod.crear_token(tmp_path)
    token = monitor_mod.resolver_token(None, {}, tmp_path)
    srv = _servidor(monitor_mod, empleados_json, token=token)
    try:
        assert _get(srv, "/api/estado")[0] == 401
        assert _post(srv, {"accion": "detener"}, OK)[0] == 401
        assert _get(srv, "/api/estado?t=" + token)[0] == 200
    finally:
        srv.shutdown()


def test_el_monitor_avisa_si_el_portal_no_tiene_una_marca_que_hicimos(monitor_mod, empleados_json, tmp_path):
    from datetime import timedelta
    from src import conciliacion
    hoy = datetime.now().date()
    ayer = (hoy - timedelta(days=1)).isoformat()
    (tmp_path / "registro_e1.json").write_text(json.dumps({ayer: {"ENTRADA SEMANA (L-V)": {
        "ejecutado": True, "hora": f"{ayer}T08:01:12.5", "origen": "programador"}}}), encoding="utf-8")
    assert not [m for m in monitor_mod.leer_estado(empleados_json)["mensajes"] if "portal" in m["texto"]]   # sin lectura del portal: sin aviso
    conciliacion.guardar(tmp_path, "e1", {ayer: {"entrada": None, "salida": None}})
    textos = [m["texto"] for m in monitor_mod.leer_estado(empleados_json)["mensajes"] if "portal" in m["texto"]]
    assert textos == [f"Ana: {ayer} entrada: programador 08:01:12, el portal no tiene la marca"]
    conciliacion.guardar(tmp_path, "e1", {ayer: {"entrada": "08:01", "salida": None}})                       # el portal ya coincide
    assert not [m for m in monitor_mod.leer_estado(empleados_json)["mensajes"] if "portal" in m["texto"]]


def test_incidencias_usan_token_y_no_modifican_marcajes(monitor_mod, empleados_json):
    from src import incidencias
    numero = incidencias.abrir(bitacora.LOG_DIR, "e1", "Salida", "inconclusa")
    srv = _servidor(monitor_mod, empleados_json, "prueba")
    try:
        cab = {**OK, "X-Token": "prueba"}
        datos = {"accion": "revisar", "numero": numero}
        assert _post(srv, datos, OK)[0] == 401
        assert _post(srv, datos, cab)[0] == 200
        estado = json.loads(_get(srv, "/api/estado", cab)[1])
        assert estado["operativo"]["casos"][0]["revision"]
        assert estado["nivel"] != "ok"
        datos["accion"] = "resolver"
        assert _post(srv, datos, cab)[0] == 400
        datos["solucion"] = "verificado"
        assert _post(srv, datos, cab)[0] == 200
        assert incidencias.panel(bitacora.LOG_DIR)["casos"][0]["cierre"]
        assert not (bitacora.LOG_DIR / "registro_e1.json").exists()
    finally:
        srv.shutdown()
        srv.server_close()


def test_interfaz_incidencias_en_chromium(monitor_mod, empleados_json):
    from playwright.sync_api import sync_playwright
    from src import incidencias
    incidencias.abrir(bitacora.LOG_DIR, "e1", "Entrada", "prueba <b>local</b>")
    srv = _servidor(monitor_mod, empleados_json, "prueba")
    try:
        with sync_playwright() as p:
            if not Path(p.chromium.executable_path).exists():
                pytest.skip("Falta Chromium")
            navegador = p.chromium.launch(headless=True)
            pagina = navegador.new_page()
            errores = []
            pagina.on("pageerror", lambda error: errores.append(str(error)))
            pagina.on("dialog", lambda dialog: dialog.accept())
            pagina.set_default_timeout(12000)
            pagina.goto(f"http://127.0.0.1:{srv.server_port}/?t=prueba")
            pagina.locator("summary").filter(has_text="Incidencias").click()
            fila = pagina.locator("#inc-filas tr")
            fila.wait_for()
            assert "<b>local</b>" in fila.inner_text()
            assert fila.locator("b").count() == 0
            fila.get_by_role("button", name="Revisar", exact=True).click()
            fila.get_by_text("En revisión", exact=True).wait_for()
            fila.get_by_role("button", name="Resolver", exact=True).click()
            fila.locator("td").filter(has_text="verificado ·").wait_for()
            assert incidencias.panel(bitacora.LOG_DIR)["casos"][0]["cierre"]
            assert not errores
            navegador.close()
    finally:
        srv.shutdown()
        srv.server_close()
