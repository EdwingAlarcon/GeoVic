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


def _navegador():
    sync_api = pytest.importorskip("playwright.sync_api")
    p = sync_api.sync_playwright().start()
    try:
        return p, p.chromium.launch(headless=True)
    except Exception as e:                           # sin Chromium instalado en esta máquina
        p.stop()
        pytest.skip(f"no hay navegador: {e}")


def test_el_mapa_lista_titulo_texto_enlaces_y_botones(mod):
    p, nav = _navegador()
    try:
        pag = nav.new_page()
        pag.set_content("""<html><head><title>Asistencia</title></head><body><nav><a href="/informes/semanal">Informe semanal</a>
            <a href="/inicio">Inicio</a></nav><button>Marcar Entrada</button><p>Hola   mundo</p></body></html>""")
        mapa = pag.evaluate(mod.JS_MAPA)
    finally:
        nav.close(); p.stop()
    assert mapa["titulo"] == "Asistencia" and "Hola mundo" in mapa["texto"] and "Informe semanal" in mapa["texto"]
    assert {"texto": "Informe semanal", "href": "/informes/semanal"} in mapa["enlaces"]
    assert mapa["botones"] == ["Marcar Entrada"]


def test_el_recorrido_de_horas_tambien_entra_en_los_iframes(mod):
    """_leer_marcos recorre page.frames con este mismo JS: aquí se comprueba que una hora dentro de un iframe se encuentra."""
    p, nav = _navegador()
    try:
        pag = nav.new_page()
        pag.set_content('<html><body><p>Sin horas</p><iframe srcdoc="&lt;table&gt;&lt;tr&gt;&lt;td class=hora&gt;08:01:12&lt;/td&gt;&lt;/tr&gt;&lt;/table&gt;"></iframe></body></html>')
        pag.wait_for_timeout(300)
        textos = [h["texto"] for marco in pag.frames for h in marco.evaluate(mod.JS_HORAS)]
    finally:
        nav.close(); p.stop()
    assert textos == ["08:01:12"]


def test_espera_a_que_la_lista_de_marcos_deje_de_cambiar(mod, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    t = {"v": 0.0}

    async def dormir(s):
        t["v"] += s
    monkeypatch.setattr(mod, "time", SimpleNamespace(monotonic=lambda: t["v"]))
    monkeypatch.setattr(mod, "asyncio", SimpleNamespace(sleep=dormir))

    class Marco:
        def __init__(self, url): self.url = url

    class Pagina:
        @property
        def frames(self):                             # a los 2 s aparece un marco nuevo (un informe que carga tarde)
            return [Marco("a"), Marco("b")] + ([Marco("informe")] if t["v"] >= 2 else [])

    asyncio.run(mod._esperar_marcos_estables(Pagina(), maximo=15.0, calma=4.0))
    assert 2 + 4 <= t["v"] <= 2 + 4 + 1               # esperó 4 s DESPUÉS del último cambio, no 4 s desde el inicio

    t["v"] = 0.0

    class Siempre:
        @property
        def frames(self):                             # cambia siempre: no se queda esperando para siempre
            return [Marco(str(t["v"]))]

    asyncio.run(mod._esperar_marcos_estables(Siempre(), maximo=15.0, calma=4.0))
    assert 15 <= t["v"] <= 16


def test_tachar_quita_usuario_y_contrasena_de_todo_el_resultado(mod):
    r = {"url": "https://x.test/?u=ana@x.test", "horas": [{"contexto": "Hola ana@x.test clave S3cr3to-1"}], "n": 3,
         "marcos": ["https://x.test/ana@x.test"]}
    limpio = mod.tachar(r, ["ana@x.test", "S3cr3to-1", "", None])
    texto = str(limpio)
    assert "ana@x.test" not in texto and "S3cr3to-1" not in texto and "***" in texto and limpio["n"] == 3
    assert r["horas"][0]["contexto"].startswith("Hola ana@x.test")                           # no modifica el original


def test_tachar_prefiere_el_secreto_mas_largo(mod):
    assert mod.tachar("clave abc123456", ["abc", "abc123456"]) == "clave ***"
