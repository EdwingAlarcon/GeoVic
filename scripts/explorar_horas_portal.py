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
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeoutError

from src import diagnostico_login as dl
from src.geovictoria import _SEL, Config, _crear_contexto_browser, wait_for_iframe

LOGS = Path(__file__).parent.parent / "src" / "logs"

# Recorre los textos de la página y devuelve los que contienen algo con forma de hora, sin tocar nada.
JS_HORAS = r"""() => {
  const forma = /\b([01]?\d|2[0-3]):[0-5]\d(:[0-5]\d)?\b/;
  const salida = [], recorrido = document.createTreeWalker(document.body || document, NodeFilter.SHOW_TEXT);
  let nodo;
  while ((nodo = recorrido.nextNode()) && salida.length < 80) {
    const texto = (nodo.nodeValue || "").trim();
    if (!texto || !forma.test(texto)) continue;
    const e = nodo.parentElement; if (!e) continue;
    const ruta = []; let x = e;
    for (let i = 0; i < 4 && x && x.tagName; i++, x = x.parentElement) {
      const clases = typeof x.className === "string" && x.className.trim() ? "." + x.className.trim().split(/\s+/).slice(0, 3).join(".") : "";
      ruta.push(x.tagName.toLowerCase() + (x.id ? "#" + x.id : "") + clases);
    }
    const contexto = ((e.parentElement ? e.parentElement.innerText : e.innerText) || "").trim().replace(/\s+/g, " ").slice(0, 160);
    salida.push({texto: texto.slice(0, 120), visible: !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length),
                 ruta: ruta.reverse().join(" > "), contexto: contexto});
  }
  return salida;
}"""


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


async def explorar(emp: dict, headless: bool, url: str, captura: bool) -> dict:
    resultado = {"empleado": emp.get("id"), "fecha": datetime.now().isoformat(timespec="seconds"), "salio_del_login": False,
                 "url_tras_login": "", "iframe_del_portal": None, "marcos": [], "horas": [], "captura": "", "error": ""}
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
                await page.wait_for_timeout(2000)                       # que terminen de pintar los relojes y tablas
                for marco in page.frames:
                    resultado["marcos"].append(marco.url)
                    try:
                        for h in await marco.evaluate(JS_HORAS):
                            resultado["horas"].append({"marco": marco.url, **h})
                    except Exception as e:
                        resultado["horas"].append({"marco": marco.url, "error": str(e).splitlines()[0][:120]})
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
    args = ap.parse_args()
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
    r = asyncio.run(explorar(emp, args.headless, args.url, args.captura))
    r = tachar(r, [emp.get("usuario"), emp.get("password")])
    LOGS.mkdir(parents=True, exist_ok=True)
    salida = LOGS / f"exploracion_horas_{emp.get('id')}_{datetime.now():%Y%m%d_%H%M%S}.json"
    salida.write_text(json.dumps(r, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nTextos con forma de hora encontrados: {len([h for h in r['horas'] if 'texto' in h])} en {len(r['marcos'])} marco(s).")
    if r["error"]:
        print(f"⚠️  {r['error']}")
    for h in [h for h in r["horas"] if "texto" in h][:12]:
        print(f"  {'●' if h.get('visible') else '○'} {h['texto'][:40]:40s} {h['ruta'][-70:]}")
    print(f"\nGuardado en {salida}\nEnvía ese archivo para escribir el lector de la hora del portal.")
    return 0 if r["salio_del_login"] else 1


if __name__ == "__main__":
    sys.exit(main())
