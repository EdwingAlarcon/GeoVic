#!/usr/bin/env python3
"""
Reconocimiento de SOLO LECTURA: ¿dónde muestra el portal la hora a la que quedó guardado un marcaje?

Hoy el historial usa la hora del clic del programador. Para comparar con la hora que guardó el portal (la que vale)
hace falta saber en qué parte de la página aparece. Este script abre el portal con UN empleado, inicia sesión, NO hace
clic en ningún botón de marcaje y guarda en src/logs/exploracion_horas_<id>_<fecha>.json todos los textos con forma de
hora (HH:MM o HH:MM:SS) que ve en la página y en cada iframe, con su ruta de elementos y el texto cercano. Con ese
archivo se puede escribir (y probar) el selector que lee la hora del portal.

Uso:
  python scripts/explorar_horas_portal.py emp7                 # por id (o parte del nombre)
  python scripts/explorar_horas_portal.py emp7 --captura       # además guarda una captura de pantalla (puede mostrar el nombre del empleado)

Cuenta como un intento de login. Usuario y contraseña se tachan en lo guardado. Ejecútalo EN EL SERVIDOR (las
contraseñas cifradas con DPAPI solo se leen allí).
"""
import argparse
import asyncio
import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeoutError

from src import diagnostico_login as dl
from src.geovictoria import _SEL, Config, _crear_contexto_browser, wait_for_iframe

LOGS = Path(__file__).parent.parent / "src" / "logs"

# Recorre los textos de la página y devuelve los que contienen algo con forma de hora, sin tocar nada.
JS_HORAS = r"""() => {
  // Busca horas en los textos, en valores/atributos de campos y DENTRO de shadow DOM (innerText no los atraviesa).
  const forma = /\b([01]?\d|2[0-3]):[0-5]\d(:[0-5]\d)?\b/, salida = [];
  const agregar = (e, texto, fuente) => {
    const ruta = []; let x = e;
    for (let i = 0; i < 4 && x && x.tagName; i++, x = x.parentElement || (x.getRootNode && x.getRootNode().host)) {
      const clases = typeof x.className === "string" && x.className.trim() ? "." + x.className.trim().split(/\s+/).slice(0, 3).join(".") : "";
      ruta.push(x.tagName.toLowerCase() + (x.id ? "#" + x.id : "") + clases);
    }
    const padre = e.parentElement || e;
    const contexto = ((padre.innerText || padre.textContent) || "").trim().replace(/\s+/g, " ").slice(0, 160);
    salida.push({texto: texto.slice(0, 120), fuente: fuente, visible: !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length),
                 ruta: ruta.reverse().join(" > "), contexto: contexto});
  };
  const visitar = raiz => {
    const recorrido = document.createTreeWalker(raiz, NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT);
    let n;
    while ((n = recorrido.nextNode()) && salida.length < 80) {
      if (n.nodeType === 3) {
        const t = (n.nodeValue || "").trim();
        if (t && forma.test(t) && n.parentElement) agregar(n.parentElement, t, "texto");
        continue;
      }
      for (const a of ["value", "title", "aria-label", "placeholder", "data-time", "data-hora"]) {
        const v = n.getAttribute && n.getAttribute(a);
        if (v && forma.test(v)) agregar(n, v, "atributo:" + a);
      }
      if (typeof n.value === "string" && n.value && forma.test(n.value) && !(n.getAttribute && n.getAttribute("value") === n.value)) agregar(n, n.value, "propiedad:value");
      if (n.shadowRoot) visitar(n.shadowRoot);
    }
  };
  visitar(document.body || document);
  return salida;
}"""


# Mapa de lo que hay en un marco (título, texto visible, enlaces y botones) para saber por dónde navegar. Solo lee.
JS_MAPA = r"""() => {
  const limpio = s => (s || "").replace(/\s+/g, " ").trim();
  const enlaces = [...document.querySelectorAll("a[href], [role=menuitem], [role=tab]")].slice(0, 60)
    .map(e => ({texto: limpio(e.innerText || e.getAttribute("aria-label") || "").slice(0, 60), href: (e.getAttribute("href") || "").slice(0, 160)}))
    .filter(e => e.texto || e.href);
  const botones = [...document.querySelectorAll("button, input[type=button], input[type=submit]")].slice(0, 40)
    .map(e => limpio(e.innerText || e.value || e.getAttribute("aria-label") || "").slice(0, 60)).filter(Boolean);
  return {titulo: document.title || "", texto: limpio(document.body ? document.body.innerText : "").slice(0, 2500), enlaces: enlaces, botones: botones};
}"""

INFORME_SEMANAL = "https://gvplanning.geovictoria.com/ModuleReport/WeeklyAttendance"   # marco que el portal abre a veces (visto en los logs)

# Tablas de la página (p. ej. Reportes > Mi Jornada: Turno | Entrada | Salida Descanso | Ingreso Descanso | Salida | HNT | HT).
JS_TABLAS = r"""() => {
  const limpio = s => (s || "").replace(/\s+/g, " ").trim();
  return [...document.querySelectorAll("table")].slice(0, 10).map(t => {
    const filas = [...t.querySelectorAll("tr")].slice(0, 40).map(tr => [...tr.querySelectorAll("th,td")].map(c => limpio(c.innerText).slice(0, 60)));
    return {encabezados: filas.length ? filas[0] : [], filas: filas.slice(1), visible: !!(t.offsetWidth || t.offsetHeight)};
  }).filter(t => t.filas.length || t.encabezados.length);
}"""

# Solo se navega por el menú: jamás se pulsa nada que marque, guarde, envíe o borre.
# Inventario SIN pulsar nada: elementos clicables (iconos del menú, la pastilla del cronómetro) con su texto, título, clases y
# posición, para saber qué selector pulsar después.
JS_ESTRUCTURA = r"""() => {
  const r = [];
  const sel = 'a, button, [role=button], [onclick], [title], [aria-label], [data-original-title], [class*=pill], [class*=timer], [class*=menu] li, nav li, i, svg';
  for (const e of document.querySelectorAll(sel)) {
    const b = e.getBoundingClientRect();
    if (!b.width || !b.height) continue;
    r.push({tag: e.tagName.toLowerCase(), texto: (e.innerText || '').trim().replace(/\s+/g, ' ').slice(0, 50),
            title: e.getAttribute('title') || e.getAttribute('data-original-title') || '', aria: e.getAttribute('aria-label') || '',
            id: e.id || '', clase: (e.getAttribute('class') || '').toString().slice(0, 90), href: (e.getAttribute('href') || '').slice(0, 80),
            x: Math.round(b.x), y: Math.round(b.y), w: Math.round(b.width), h: Math.round(b.height),
            padre: e.parentElement ? (e.parentElement.tagName.toLowerCase() + '.' + (e.parentElement.getAttribute('class') || '').toString().slice(0, 50)) : ''});
    if (r.length >= 250) break;
  }
  return r;
}"""


async def _inventario(page) -> dict:
    """Inventario de elementos clicables por marco y textos que aparecen al pasar el ratón por la barra lateral y la superior.
    Solo pasa el ratón (hover): no pulsa nada, así que no puede marcar."""
    salida = {"elementos": [], "hover": []}
    for marco in page.frames:
        try:
            for e in await marco.evaluate(JS_ESTRUCTURA):
                salida["elementos"].append({"marco": marco.url, **e})
        except Exception:
            continue
    zonas = [e for e in salida["elementos"] if (e["x"] < 80 and e["y"] > 45) or e["y"] < 45]     # barra lateral y barra superior
    vistos = set()
    for e in zonas[:40]:
        clave = (e["marco"], e["x"], e["y"], e["w"], e["h"])
        if clave in vistos:
            continue
        vistos.add(clave)
        for marco in page.frames:
            if marco.url != e["marco"]:
                continue
            try:
                antes = await marco.evaluate("() => document.body.innerText")
                await page.mouse.move(e["x"] + e["w"] / 2, e["y"] + e["h"] / 2)
                await page.wait_for_timeout(500)
                despues = await marco.evaluate("() => document.body.innerText")
                lineas = antes.splitlines()
                nuevo = [l.strip() for l in despues.splitlines() if l.strip() and l not in lineas]
                if nuevo:
                    salida["hover"].append({"x": e["x"], "y": e["y"], "w": e["w"], "h": e["h"], "tag": e["tag"], "clase": e["clase"], "aparece": nuevo[:8]})
            except Exception:
                pass
            break
    return salida


PROHIBIDO = re.compile(r"marcar|iniciar|finalizar|registrar|guardar|enviar|aprobar|rechazar|eliminar|borrar|cancelar|solicitar|confirmar", re.I)


def validar_ruta(ruta):
    """Lanza ValueError si algún elemento del recorrido pide pulsar algo que no es de simple navegación."""
    for texto in ruta:
        if not str(texto).strip():
            raise ValueError("Un elemento del recorrido está vacío.")
        if PROHIBIDO.search(str(texto)):
            raise ValueError(f"'{texto}' parece una acción (marcar, guardar, enviar…), no navegación: este script solo lee.")
    return list(ruta)


JS_DONDE = r"""(texto) => {
  const out = [];
  for (const e of document.querySelectorAll('body *')) {
    if (e.children.length > 0 && !(e.innerText || '').trim().startsWith(texto)) continue;
    if ((e.innerText || e.textContent || '').trim().replace(/\s+/g, ' ') !== texto) continue;
    const b = e.getBoundingClientRect(), cs = getComputedStyle(e);
    const cx = b.x + b.width / 2, cy = b.y + b.height / 2;
    const alto = document.elementFromPoint(cx, cy);
    out.push({tag: e.tagName.toLowerCase(), clase: (e.getAttribute('class') || '').toString().slice(0, 60), x: Math.round(b.x), y: Math.round(b.y),
              w: Math.round(b.width), h: Math.round(b.height), display: cs.display, visibility: cs.visibility, opacity: cs.opacity,
              cx: cx, cy: cy, tapado: !(alto && (alto === e || e.contains(alto)))});
  }
  return out;
}"""


async def _clic_con_raton(page, marco, texto: str) -> bool:
    """Con el submenú ya desplegado por el hover: localiza el elemento con ese texto exacto, comprueba que está a la vista y que
    nada lo tapa (elementFromPoint) y lo pulsa moviendo el ratón hasta allí poco a poco, para que el menú no se cierre por el camino."""
    for d in await marco.evaluate(JS_DONDE, texto):
        if d["w"] <= 0 or d["h"] <= 0 or d["visibility"] == "hidden" or d["display"] == "none" or d["tapado"]:
            continue
        caja = await (await marco.frame_element()).bounding_box() if marco != page.main_frame else {"x": 0, "y": 0}
        await page.mouse.move(caja["x"] + d["cx"], caja["y"] + d["cy"], steps=12)
        await page.mouse.click(caja["x"] + d["cx"], caja["y"] + d["cy"])
        return True
    return False


async def _diagnostico_texto(page, texto: str) -> list:
    """Si no se encontró el texto: dónde está en el DOM y por qué no se pudo pulsar (solo lectura)."""
    salida = []
    for marco in page.frames:
        try:
            for d in await marco.evaluate(JS_DONDE, texto):
                salida.append({"marco": marco.url, **d})
        except Exception:
            continue
    return salida


async def _clic_por_texto(page, texto: str) -> bool:
    """Pulsa el primer elemento visible con exactamente ese texto, en la página o en cualquier iframe.

    Si ninguno está visible (p. ej. un menú lateral plegado cuyas opciones solo salen al pasar el ratón), pasa el ratón por
    encima del primer candidato para desplegarlo y lo pulsa. Solo navegación: el texto ya pasó por validar_ruta."""
    ocultos = []
    for marco in page.frames:
        try:
            candidatos = marco.get_by_text(texto, exact=True)
            for i in range(await candidatos.count()):
                if await candidatos.nth(i).is_visible():
                    await candidatos.nth(i).click(timeout=5000)
                    return True
                ocultos.append(candidatos.nth(i))
        except Exception:
            continue
    for marco in page.frames:                      # barra lateral: el submenú (p. ej. Mi Jornada) sale al pasar el ratón por sus iconos
        try:
            n_iconos = await marco.locator("ul.nav a.nav-link").count()
        except Exception:
            continue
        for i in range(n_iconos):
            try:
                await marco.locator("ul.nav a.nav-link").nth(i).hover(timeout=2000)
                await page.wait_for_timeout(600)
                if await _clic_con_raton(page, marco, texto):
                    return True
            except Exception:
                continue
    for candidato in ocultos:                      # menú plegado: desplegar con el ratón y volver a intentar; último recurso, forzar
        try:
            await candidato.hover(timeout=1500, force=True)
            await page.wait_for_timeout(400)
            if await candidato.is_visible():
                await candidato.click(timeout=3000)
            else:
                await candidato.click(timeout=3000, force=True)
            return True
        except Exception:
            continue
    return False


RANGOS_VALIDOS = ("Hoy", "Ayer", "Últimos 7 dias", "Últimos 30 dias", "Este mes", "Mes anterior")
_PATRON_RANGO = re.compile(r"^\d{2}/\d{2}/\d{4}\s*-\s*\d{2}/\d{2}/\d{4}$")


async def _elegir_rango(page, rango: str) -> bool:
    """En Mi Jornada: abre el selector de fecha (el que muestra «dd/mm/aaaa - dd/mm/aaaa») y elige uno de los rangos predefinidos.
    Solo cambia el filtro del reporte; no marca ni guarda nada."""
    if rango not in RANGOS_VALIDOS:
        raise ValueError(f"Rango desconocido: {rango!r}. Usa uno de: {', '.join(RANGOS_VALIDOS)}")
    for marco in page.frames:
        try:
            for el in await marco.locator("div, button, span, a, input").all():
                texto = ((await el.inner_text()) if await el.evaluate("e => e.tagName !== 'INPUT'") else (await el.input_value())).strip()
                if _PATRON_RANGO.match(texto) and await el.is_visible():
                    await el.click(timeout=3000)
                    await page.wait_for_timeout(600)
                    return await _clic_por_texto(page, rango)
        except Exception:
            continue
    return False


async def _navegar(page, ruta) -> list:
    """Recorre el menú pulsando cada texto en orden. Devuelve [{"texto", "ok"}]; se detiene en el primero que no encuentra."""
    clics = []
    for texto in validar_ruta(ruta):
        ok = await _clic_por_texto(page, texto)
        clics.append({"texto": texto, "ok": ok})
        if not ok:
            clics[-1]["diagnostico"] = await _diagnostico_texto(page, texto)
            break
        await page.wait_for_timeout(1500)
    return clics


async def _esperar_marcos_estables(page, maximo: float = 15.0, calma: float = 4.0) -> None:
    """Espera a que la lista de marcos (iframes) deje de cambiar `calma` s: algunos módulos del portal cargan tarde."""
    inicio, firma, desde = time.monotonic(), None, time.monotonic()
    while time.monotonic() - inicio < maximo:
        actual = tuple(sorted(f.url for f in page.frames))
        if actual != firma:
            firma, desde = actual, time.monotonic()
        elif time.monotonic() - desde >= calma:
            return
        await asyncio.sleep(0.5)


async def _leer_marcos(page) -> dict:
    """{"marcos": [url], "horas": [...], "mapa": [...]} de la página y de cada iframe. Solo lee."""
    salida = {"marcos": [], "horas": [], "mapa": [], "tablas": []}
    for marco in page.frames:
        salida["marcos"].append(marco.url)
        try:
            for h in await marco.evaluate(JS_HORAS):
                salida["horas"].append({"marco": marco.url, **h})
            salida["mapa"].append({"marco": marco.url, **await marco.evaluate(JS_MAPA)})
            for t in await marco.evaluate(JS_TABLAS):
                salida["tablas"].append({"marco": marco.url, **t})
        except Exception as e:
            salida["horas"].append({"marco": marco.url, "error": str(e).splitlines()[0][:120]})
    return salida


def tachar(valor, secretos):
    """Copia de `valor` (str, list, dict) con cada secreto sustituido por ***. Para no guardar usuarios ni contraseñas."""
    if isinstance(valor, str):
        for s in sorted((x for x in secretos if x), key=len, reverse=True):
            valor = valor.replace(s, "***")
        return valor
    if isinstance(valor, list):
        return [tachar(v, secretos) for v in valor]
    if isinstance(valor, dict):
        return {k: tachar(v, secretos) for k, v in valor.items()}
    return valor


async def explorar(emp: dict, headless: bool, url: str, captura: bool, informe: str = "", ruta=(), estructura: bool = False, rango: str = "") -> dict:
    ruta = validar_ruta(ruta)                                    # antes de abrir nada: un recorrido peligroso se rechaza ya
    if rango and rango not in RANGOS_VALIDOS:
        raise ValueError(f"Rango desconocido: {rango!r}. Usa uno de: {', '.join(RANGOS_VALIDOS)}")
    resultado = {"estructura": None,"empleado": emp.get("id"), "fecha": datetime.now().isoformat(timespec="seconds"), "salio_del_login": False,
                 "url_tras_login": "", "iframe_del_portal": None, "marcos": [], "horas": [], "mapa": [], "tablas": [],
                 "navegacion": None, "informe": None, "captura": "", "error": ""}
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=headless, args=["--disable-blink-features=AutomationControlled",
                                                                    "--disable-dev-shm-usage", "--no-sandbox"])
        try:
            context = await browser.new_context(**_crear_contexto_browser())
            page = await context.new_page()
            try:
                await page.goto(url, wait_until="domcontentloaded")
                await page.fill(_SEL["login"]["username"], emp["usuario"])
                await page.fill(_SEL["login"]["password"], emp["password"])
                await page.click(_SEL["login"]["submit"])
                await page.wait_for_url(lambda u: "login" not in u, timeout=Config.LOGIN_TIMEOUT)
                resultado["salio_del_login"] = True
            except PlaywrightTimeoutError:
                resultado["error"] = "el login no avanzó (¿clave incorrecta o cuenta bloqueada?): usa probar_login.bat"
            except Exception as e:
                resultado["error"] = str(e).splitlines()[0][:200]
            resultado["url_tras_login"] = page.url
            if resultado["salio_del_login"]:
                resultado["iframe_del_portal"] = (await wait_for_iframe(page, max_retries=2)) is not None
                await _esperar_marcos_estables(page)                    # algunos módulos (informes) cargan tarde
                resultado.update(await _leer_marcos(page))
                if estructura:                                           # solo hover: inventario de iconos y de la pastilla del cronómetro
                    resultado["estructura"] = await _inventario(page)
                if ruta:                                               # navegar el menú (p. ej. Reportes > Mi Jornada) y leer lo que muestre
                    clics = await _navegar(page, ruta)
                    await _esperar_marcos_estables(page, maximo=12.0, calma=3.0)
                    leido = await _leer_marcos(page)
                    if clics and all(c["ok"] for c in clics) and not any("entrada" in " ".join(t["encabezados"]).lower() for t in leido["tablas"]):
                        if await _clic_por_texto(page, "Generar reporte"):    # el reporte puede pedir generarse (solo lectura)
                            clics.append({"texto": "Generar reporte", "ok": True})
                            await _esperar_marcos_estables(page, maximo=12.0, calma=3.0)
                            leido = await _leer_marcos(page)
                    if rango and clics and all(c["ok"] for c in clics):          # histórico: elegir el rango y regenerar el reporte (solo lectura)
                        ok = await _elegir_rango(page, rango)
                        clics.append({"texto": f"rango: {rango}", "ok": ok})
                        if ok:
                            if await _clic_por_texto(page, "Generar reporte"):
                                clics.append({"texto": "Generar reporte", "ok": True})
                            await _esperar_marcos_estables(page, maximo=15.0, calma=3.0)
                            leido = await _leer_marcos(page)
                    resultado["navegacion"] = {"ruta": list(ruta), "clics": clics, "url": page.url, **leido}
                    if captura:
                        await page.screenshot(path=str(LOGS / f"exploracion_horas_{emp.get('id')}_menu_{datetime.now():%Y%m%d_%H%M%S}.png"), full_page=True)
                if informe:                                              # otra pestaña de la MISMA sesión: solo se abre y se lee
                    pagina2 = await context.new_page()
                    try:
                        await pagina2.goto(informe, wait_until="domcontentloaded", timeout=30000)
                        await _esperar_marcos_estables(pagina2, maximo=15.0, calma=3.0)
                        resultado["informe"] = {"url": pagina2.url, **await _leer_marcos(pagina2)}
                        if captura:
                            await pagina2.screenshot(path=str(LOGS / f"exploracion_horas_{emp.get('id')}_informe_{datetime.now():%Y%m%d_%H%M%S}.png"), full_page=True)
                    except Exception as e:
                        resultado["informe"] = {"url": informe, "error": str(e).splitlines()[0][:200]}
                if captura:
                    LOGS.mkdir(parents=True, exist_ok=True)
                    ruta = LOGS / f"exploracion_horas_{emp.get('id')}_{datetime.now():%Y%m%d_%H%M%S}.png"
                    await page.screenshot(path=str(ruta), full_page=True)
                    resultado["captura"] = ruta.name
        finally:
            await browser.close()
    return resultado


def main() -> int:
    ap = argparse.ArgumentParser(description="Busca dónde muestra el portal la hora de los marcajes (solo lectura).")
    ap.add_argument("empleado", nargs="?", help="id o parte del nombre")
    ap.add_argument("--captura", action="store_true", help="guarda también una captura de pantalla")
    ap.add_argument("--headless", action="store_true", help="sin ventana (el portal puede comportarse distinto)")
    ap.add_argument("--url", default=Config.LOGIN_URL, help="URL de login (para pruebas)")
    ap.add_argument("--informe", nargs="?", const=INFORME_SEMANAL, default="", metavar="URL",
                    help="además abre esa pantalla (sin valor: el informe semanal de asistencia que el portal a veces carga) y la lee")
    ap.add_argument("--ir", nargs="+", metavar="TEXTO", default=[],
                    help='recorrido del menú, un texto por paso: --ir Reportes "Mi Jornada" (solo navegación; rechaza todo lo que parezca una acción)')
    ap.add_argument("--rango", default="", choices=["", *RANGOS_VALIDOS],
                    help='con --ir "Mi Jornada": elige el rango del reporte (p. ej. "Últimos 30 dias", sin tilde en dias) y lo lee')
    ap.add_argument("--estructura", action="store_true",
                    help="inventario de iconos y de la pastilla del cronómetro (solo pasa el ratón, no pulsa nada)")
    args = ap.parse_args()
    try:
        validar_ruta(args.ir)
    except ValueError as e:
        print(f"❌ {e}")
        return 2
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    empleados = dl.leer_empleados()
    if not args.empleado:
        print("Indica a quién explorar (id o parte del nombre). Empleados:")
        for e in empleados:
            print(f"  {e.get('id'):8s} {e.get('nombre')}")
        return 2
    try:
        emp = dl.con_password_en_claro(dl.elegir_empleado(empleados, args.empleado))
    except ValueError as e:
        print(f"❌ {e}")
        return 2
    print(f"Explorando el portal con {emp.get('id')} (no se marca nada)…")
    r = asyncio.run(explorar(emp, args.headless, args.url, args.captura, args.informe, args.ir, args.estructura, args.rango))
    r = tachar(r, [emp.get("usuario"), emp.get("password")])
    LOGS.mkdir(parents=True, exist_ok=True)
    salida = LOGS / f"exploracion_horas_{emp.get('id')}_{datetime.now():%Y%m%d_%H%M%S}.json"
    salida.write_text(json.dumps(r, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nTextos con forma de hora encontrados: {len([h for h in r['horas'] if 'texto' in h])} en {len(r['marcos'])} marco(s).")
    if r["error"]:
        print(f"⚠️  {r['error']}")
    for h in [h for h in r["horas"] if "texto" in h][:12]:
        print(f"  {'●' if h.get('visible') else '○'} {h['texto'][:40]:40s} {h['ruta'][-70:]}")
    if r.get("navegacion"):
        nv = r["navegacion"]
        print("Recorrido " + " > ".join(f"{c['texto']}{'' if c['ok'] else ' (NO encontrado)'}" for c in nv["clics"]) + f": {len(nv['tablas'])} tabla(s)")
        for t in nv["tablas"][:3]:
            print("   encabezados:", " | ".join(t["encabezados"])[:110])
            for f in t["filas"][:3]:
                print("   fila:       ", " | ".join(f)[:110])
    if r.get("informe"):
        inf = r["informe"]
        print(f"Informe {inf.get('url', '')[:70]}: " + (inf["error"] if "error" in inf else
              f"{len([h for h in inf['horas'] if 'texto' in h])} texto(s) con forma de hora en {len(inf['marcos'])} marco(s)."))
    print(f"\nGuardado en {salida}\nEnvía ese archivo para escribir el lector de la hora del portal.")
    return 0 if r["salio_del_login"] else 1


if __name__ == "__main__":
    sys.exit(main())
