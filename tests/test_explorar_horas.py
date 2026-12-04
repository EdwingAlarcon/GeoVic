"""scripts/explorar_horas_portal.py: la extracción de textos con forma de hora y que nunca guarde credenciales.

La parte que abre el portal no se prueba aquí (necesita cuentas reales); sí el JavaScript que recorre la página, contra
HTML inventado con un navegador real, y el tachado de secretos.
"""
import importlib.util
from pathlib import Path

import pytest

RUTA = Path(__file__).parent.parent / "scripts" / "explorar_horas_portal.py"


@pytest.fixture(scope="module")
def mod():
    spec = importlib.util.spec_from_file_location("explorar_horas_script", RUTA)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


HTML = """<html><body>
<div id="reloj" class="gv-clock main">Hora actual 10:42:07</div>
<table class="marcas"><tr><td>Entrada</td><td class="hora-entrada">08:01:12</td></tr>
<tr><td>Salida</td><td class="hora-salida" style="display:none">17:02:03</td></tr></table>
<p>Sin horas aquí. Versión 3.14 y 25:99 no son horas.</p><span>Turno 8:00 - 17:00</span>
</body></html>"""


def test_extrae_los_textos_con_forma_de_hora_con_su_ruta_y_si_son_visibles(mod):
    sync_api = pytest.importorskip("playwright.sync_api")
    with sync_api.sync_playwright() as p:
        try:
            nav = p.chromium.launch(headless=True)
        except Exception as e:                      # sin Chromium instalado en esta máquina
            pytest.skip(f"no hay navegador: {e}")
        pag = nav.new_page()
        pag.set_content(HTML)
        horas = pag.evaluate(mod.JS_HORAS)
        nav.close()
    textos = {h["texto"]: h for h in horas}
    assert "Hora actual 10:42:07" in textos and "08:01:12" in textos and "17:02:03" in textos and "Turno 8:00 - 17:00" in textos
    assert not any("Sin horas" in t for t in textos)                                          # ni versiones ni horas imposibles
    assert textos["08:01:12"]["visible"] is True and textos["17:02:03"]["visible"] is False   # el oculto se distingue
    assert "td.hora-entrada" in textos["08:01:12"]["ruta"] and "div#reloj.gv-clock.main" in textos["Hora actual 10:42:07"]["ruta"]
    assert "Entrada" in textos["08:01:12"]["contexto"]                                       # el texto cercano orienta


def test_tachar_quita_usuario_y_contrasena_de_todo_el_resultado(mod):
    r = {"url": "https://x.test/?u=ana@x.test", "horas": [{"contexto": "Hola ana@x.test clave S3cr3to-1"}], "n": 3,
         "marcos": ["https://x.test/ana@x.test"]}
    limpio = mod.tachar(r, ["ana@x.test", "S3cr3to-1", "", None])
    texto = str(limpio)
    assert "ana@x.test" not in texto and "S3cr3to-1" not in texto and "***" in texto and limpio["n"] == 3
    assert r["horas"][0]["contexto"].startswith("Hola ana@x.test")                           # no modifica el original


def test_tachar_prefiere_el_secreto_mas_largo(mod):
    assert mod.tachar("clave abc123456", ["abc", "abc123456"]) == "clave ***"
