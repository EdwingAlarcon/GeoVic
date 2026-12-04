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


def test_encuentra_horas_dentro_de_shadow_dom_y_en_valores_de_campos(mod):
    """El temporizador del portal (tiempo desde la entrada, con segundos) no sale en innerText: puede estar en shadow DOM o en un campo."""
    p, nav = _navegador()
    try:
        pag = nav.new_page()
        pag.set_content("""<html><body><div id="host"></div><input id="campo" value="04:16:42"><span title="Entrada 08:01:12">x</span>
            <script>
              const s = document.getElementById('host').attachShadow({mode: 'open'});
              s.innerHTML = '<div class="gv-timer">05:09:22</div>';
              document.getElementById('campo').value = '04:16:42';
            </script></body></html>""")
        horas = pag.evaluate(mod.JS_HORAS)
    finally:
        nav.close(); p.stop()
    por_texto = {h["texto"]: h for h in horas}
    assert por_texto["05:09:22"]["fuente"] == "texto" and "div.gv-timer" in por_texto["05:09:22"]["ruta"]    # dentro del shadow DOM
    assert por_texto["04:16:42"]["fuente"].startswith(("atributo:value", "propiedad:value"))
    assert por_texto["Entrada 08:01:12"]["fuente"] == "atributo:title"


def test_un_menu_plegado_se_despliega_con_el_raton_y_se_pulsa(mod):
    import asyncio
    html = """<html><body><div id="barra" style="width:60px"><span id="rep">Reportes</span>
      <ul id="sub" style="display:none"><li id="mj">Mi Jornada</li></ul></div><div id="res"></div>
      <script>
        document.getElementById('barra').onmouseover = () => document.getElementById('sub').style.display = 'block';
        document.getElementById('mj').onclick = () => { document.getElementById('res').textContent = 'JORNADA ABIERTA'; };
      </script></body></html>"""

    async def correr():
        from playwright.async_api import async_playwright
        async with async_playwright() as p:
            try:
                nav = await p.chromium.launch(headless=True)
            except Exception as e:
                pytest.skip(f"no hay navegador: {e}")
            pag = await nav.new_page()
            await pag.set_content(html)
            clics = await mod._navegar(pag, ["Reportes", "Mi Jornada"])     # "Mi Jornada" no es visible hasta pasar el ratón
            res = await pag.inner_text("#res")
            await nav.close()
            return clics, res

    clics, res = asyncio.run(correr())
    assert [c["ok"] for c in clics] == [True, True] and res == "JORNADA ABIERTA"


def test_el_recorrido_rechaza_todo_lo_que_parezca_una_accion(mod):
    assert mod.validar_ruta(["Reportes", "Mi Jornada"]) == ["Reportes", "Mi Jornada"]
    assert mod.validar_ruta(["Reportes", "Mi Asistencia", "Solicitudes"]) == ["Reportes", "Mi Asistencia", "Solicitudes"]
    for peligro in ("Marcar Entrada", "marcar salida", "Guardar", "Enviar solicitud", "Eliminar", "Finalizar jornada", "Iniciar",
                    "Registrar", "Aprobar", "Rechazar", "Borrar", "Confirmar", "Solicitar permiso"):
        with pytest.raises(ValueError):
            mod.validar_ruta(["Reportes", peligro])
    with pytest.raises(ValueError):
        mod.validar_ruta(["  "])


MENU_FALSO = """<html><body><nav><div id="rep">Reportes</div>
<div id="sub" style="display:none"><a id="mj">Mi Jornada</a><a id="ma">Mi Asistencia</a></div></nav><div id="cont"></div>
<button id="marcar">Marcar Entrada</button>
<script>
document.getElementById('rep').onclick = () => document.getElementById('sub').style.display = 'block';
document.getElementById('mj').onclick = () => { document.getElementById('cont').innerHTML =
  '<table><tr><th>Turno</th><th>Entrada</th><th>Salida</th></tr><tr><td>Horario Libre</td><td>07:00</td><td>--:--</td></tr></table>'; };
document.getElementById('marcar').onclick = () => { window.__marcado = 1; };
</script></body></html>"""


def test_navega_el_menu_y_lee_la_tabla_sin_pulsar_el_boton_de_marcar(mod):
    import asyncio

    async def correr():
        from playwright.async_api import async_playwright
        async with async_playwright() as p:
            try:
                nav = await p.chromium.launch(headless=True)
            except Exception as e:                   # sin Chromium instalado en esta máquina
                pytest.skip(f"no hay navegador: {e}")
            pag = await nav.new_page()
            await pag.set_content(MENU_FALSO)
            clics = await mod._navegar(pag, ["Reportes", "Mi Jornada"])
            leido = await mod._leer_marcos(pag)
            marcado = await pag.evaluate("window.__marcado || 0")
            fallo = await mod._navegar(pag, ["Reportes", "No existe"])
            await nav.close()
            return clics, leido, marcado, fallo

    clics, leido, marcado, fallo = asyncio.run(correr())
    assert clics == [{"texto": "Reportes", "ok": True}, {"texto": "Mi Jornada", "ok": True}]
    (tabla,) = leido["tablas"]
    assert tabla["encabezados"] == ["Turno", "Entrada", "Salida"] and tabla["filas"] == [["Horario Libre", "07:00", "--:--"]]
    assert marcado == 0                              # el botón "Marcar Entrada" de la misma página jamás se pulsó
    assert fallo == [{"texto": "Reportes", "ok": True}, {"texto": "No existe", "ok": False, "diagnostico": []}]   # se detiene en lo que no encuentra


def test_tachar_quita_usuario_y_contrasena_de_todo_el_resultado(mod):
    r = {"url": "https://x.test/?u=ana@x.test", "horas": [{"contexto": "Hola ana@x.test clave S3cr3to-1"}], "n": 3,
         "marcos": ["https://x.test/ana@x.test"]}
    limpio = mod.tachar(r, ["ana@x.test", "S3cr3to-1", "", None])
    texto = str(limpio)
    assert "ana@x.test" not in texto and "S3cr3to-1" not in texto and "***" in texto and limpio["n"] == 3
    assert r["horas"][0]["contexto"].startswith("Hola ana@x.test")                           # no modifica el original


def test_tachar_prefiere_el_secreto_mas_largo(mod):
    assert mod.tachar("clave abc123456", ["abc", "abc123456"]) == "clave ***"


def test_el_inventario_lista_iconos_y_pastilla_y_solo_pasa_el_raton(mod):
    """--estructura: inventario de clicables y textos que salen al pasar el ratón; jamás pulsa (el botón de la pastilla no se activa)."""
    import asyncio
    html = """<html><body style="margin:0"><div id="barra" style="position:absolute;left:0;top:60px;width:50px;height:50px" title="Mi Jornada"
        onmouseover="document.getElementById('tip').style.display='block'">ico</div><div id="tip" style="display:none;position:absolute;left:60px;top:60px">Mi Jornada</div>
      <div class="pill-wrapper" style="position:absolute;left:300px;top:5px"><div class="pill"><span class="time">05:27:46</span>
        <button id="x" style="width:30px;height:30px" onclick="window.__pulsado=1">X</button><button id="puntos" style="width:30px;height:30px">...</button></div></div>
      </body></html>"""

    async def correr():
        from playwright.async_api import async_playwright
        async with async_playwright() as p:
            try:
                nav = await p.chromium.launch(headless=True)
            except Exception as e:
                pytest.skip(f"no hay navegador: {e}")
            pag = await nav.new_page(viewport={"width": 800, "height": 400})
            await pag.set_content(html)
            inv = await mod._inventario(pag)
            pulsado = await pag.evaluate("window.__pulsado || 0")
            await nav.close()
            return inv, pulsado

    inv, pulsado = asyncio.run(correr())
    assert pulsado == 0
    assert any(e["title"] == "Mi Jornada" for e in inv["elementos"]) and any("pill" in e["clase"] or e["tag"] == "button" for e in inv["elementos"])
    assert any("Mi Jornada" in h["aparece"] for h in inv["hover"])


def test_el_submenu_de_la_barra_lateral_sale_al_pasar_el_raton_por_el_icono(mod):
    """Portal real: el icono de la barra lateral (ul.nav a.nav-link) despliega 'Mi Jornada' solo con el ratón encima."""
    import asyncio
    html = """<html><body style="margin:0"><ul class="nav flex-column" style="margin:0;padding:0"><li class="nav-item"><a class="nav-link" style="display:block;width:60px;height:44px">ico</a>
      <div id="sub" style="display:none;position:absolute;left:60px;top:0"><span id="mj">Mi Jornada</span></div></li></ul><div id="res"></div><button id="x" onclick="window.__p=1">Marcar Salida</button>
      <script>const li=document.querySelector('li'); li.onmouseenter=()=>document.getElementById('sub').style.display='block';
      document.getElementById('mj').onclick=()=>{document.getElementById('res').textContent='ABIERTA'};</script></body></html>"""

    async def correr():
        from playwright.async_api import async_playwright
        async with async_playwright() as p:
            try:
                nav = await p.chromium.launch(headless=True)
            except Exception as e:
                pytest.skip(f"no hay navegador: {e}")
            pag = await nav.new_page()
            await pag.set_content(html)
            clics = await mod._navegar(pag, ["Mi Jornada"])
            res, p_ = await pag.inner_text("#res"), await pag.evaluate("window.__p || 0")
            await nav.close()
            return clics, res, p_

    clics, res, pulsado = asyncio.run(correr())
    assert clics == [{"texto": "Mi Jornada", "ok": True}] and res == "ABIERTA" and pulsado == 0


def test_elegir_rango_abre_el_selector_de_fecha_y_pulsa_la_opcion(mod):
    import asyncio
    html = """<html><body><div id="sel" onclick="document.getElementById('op').style.display='block'">04/12/2026 - 04/12/2026</div>
      <ul id="op" style="display:none"><li id="h">Hoy</li><li id="u30">Últimos 30 dias</li></ul><div id="res"></div><button onclick="window.__p=1">Marcar Entrada</button>
      <script>document.getElementById('u30').onclick=()=>{document.getElementById('res').textContent='30D'};</script></body></html>"""

    async def correr():
        from playwright.async_api import async_playwright
        async with async_playwright() as p:
            try:
                nav = await p.chromium.launch(headless=True)
            except Exception as e:
                pytest.skip(f"no hay navegador: {e}")
            pag = await nav.new_page()
            await pag.set_content(html)
            ok = await mod._elegir_rango(pag, "Últimos 30 dias")
            res, p_ = await pag.inner_text("#res"), await pag.evaluate("window.__p || 0")
            await nav.close()
            return ok, res, p_

    ok, res, pulsado = asyncio.run(correr())
    assert ok and res == "30D" and pulsado == 0
    with pytest.raises(ValueError):
        asyncio.run(mod._elegir_rango(None, "Marcar Entrada"))
