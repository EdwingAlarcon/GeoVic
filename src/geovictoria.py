import asyncio
import json
import logging
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Dict, Optional

from dotenv import load_dotenv
from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeoutError

try:
    from src.control_concurrencia import CupoNavegador, maximo_navegadores_desde_entorno
except ImportError:  # ejecución directa: python src/geovictoria.py
    from control_concurrencia import CupoNavegador, maximo_navegadores_desde_entorno

try:
    from src.bitacora import registrar
    from src.credenciales import revelar
    from src.log_diario import ArchivoDiario
except ImportError:  # ejecución directa: python src/geovictoria.py
    from bitacora import registrar
    from credenciales import revelar
    from log_diario import ArchivoDiario


class Config:
    # GEOVICTORIA_LOGIN_URL permite apuntar a un portal falso en pruebas
    LOGIN_URL = os.getenv("GEOVICTORIA_LOGIN_URL", "https://clients.geovictoria.com/account/login?ReturnUrl=%2f")
    IFRAME_DOMAIN = "gvportal.geovictoria.com"
    IFRAME_TIMEOUT = 30000
    # Espera del iframe tras cargar la página: antes era una pausa FIJA de 4 s siempre. Ahora se sondea cada
    # IFRAME_SONDEO s y se sigue cuando el iframe lleva IFRAME_ASENTAR s presente y estable (no se está recreando),
    # con el MISMO tope de antes (IFRAME_ESPERA): en el peor caso espera lo que esperaba, nunca más.
    IFRAME_ESPERA = 4.0
    IFRAME_SONDEO = 0.25
    IFRAME_ASENTAR = 1.0
    BUTTON_TIMEOUT = 5000
    MAX_RETRIES = 2
    RETRY_DELAY = 1
    # Visible por defecto. GEOVICTORIA_HEADLESS=1 oculta el navegador, PERO NO ESTÁ VALIDADO contra el portal
    # real: el 26-oct-2026 los clics de las 3 primeras salidas reales hechas en headless no se guardaron
    # (el portal seguía ofreciendo "Salida"). No usarlo en producción sin una prueba controlada antes.
    HEADLESS = os.getenv("GEOVICTORIA_HEADLESS", "").strip().lower() in ("1", "true", "yes")
    # Con varios navegadores a la vez el login puede tardar; 10 s daba timeouts falsos en horas pico
    LOGIN_TIMEOUT = 25000
    # Navegadores simultáneos como máximo (el resto de jobs espera). GEOVICTORIA_MAX_NAVEGADORES lo cambia.
    MAX_NAVEGADORES = maximo_navegadores_desde_entorno()
    # Sandbox de Chromium. Hasta validarlo contra el portal real se sigue lanzando con --no-sandbox (comportamiento
    # histórico). GEOVICTORIA_SANDBOX=1 lo activa: en Windows no hace falta desactivarlo y protege la cuenta del
    # programador (que descifra las credenciales) si una página explota el navegador. Probar con UN empleado:
    # set GEOVICTORIA_SANDBOX=1 y scripts\probar_login.bat <id>; si el login funciona, fijar la variable en el servidor.
    SANDBOX = os.getenv("GEOVICTORIA_SANDBOX", "").strip().lower() in ("1", "true", "yes")


def argumentos_chromium() -> list:
    """Argumentos de lanzamiento de Chromium (un solo sitio para el programador y los scripts)."""
    argumentos = ["--disable-blink-features=AutomationControlled", "--disable-dev-shm-usage"]
    if not Config.SANDBOX:
        argumentos.append("--no-sandbox")
    return argumentos


_cupo_navegador = CupoNavegador(Config.MAX_NAVEGADORES)


# --- Selectores CSS desde config/selectors.json ---
_selectors_path = Path(__file__).parent.parent / "config" / "selectors.json"
try:
    with open(_selectors_path, "r", encoding="utf-8") as _f:
        _SEL = json.load(_f)
except (FileNotFoundError, json.JSONDecodeError):
    _SEL = {
        "login": {"username": "#user", "password": "input[type='password']", "submit": "#btnLogin"},
        "attendance": {
            "btn_entrada": "button[data-help-title='Marcar Entrada']:visible",
            "btn_salida": "button[data-help-title='Marcar Salida']:visible",
        },
    }

# --- Logging con rotación (5 MB x 5 archivos) ---
log_dir = Path(__file__).parent / "logs"
log_dir.mkdir(exist_ok=True)
_fmt = logging.Formatter("%(asctime)s - %(levelname)s - %(message)s")
# Un archivo por día sin renombrar: varios procesos (scripts manuales, marcar_pendientes) escriben aquí
# a la vez y RotatingFileHandler no puede rotar en Windows un archivo que otro tiene abierto.
_fh = ArchivoDiario(log_dir, "geovictoria")
log_file = Path(_fh.baseFilename)
_fh.setFormatter(_fmt)
_sh = logging.StreamHandler()
_sh.setFormatter(_fmt)

logging.basicConfig(level=logging.INFO, handlers=[_fh, _sh])
logger = logging.getLogger(__name__)

load_dotenv()


def enmascarar_usuario(usuario: Optional[str]) -> str:
    """Usuario del portal apto para el log: 2 primeros caracteres + *** (+ el dominio si es un correo).

    El nombre del empleado ya va en el tag; el usuario completo en un archivo de log solo ayuda a quien
    quiera probar contraseñas contra el portal.
    """
    local, arroba, dominio = (usuario or "").strip().partition("@")
    oculto = "***" if len(local) <= 2 else f"{local[:2]}***"
    return oculto + (f"@{dominio}" if arroba else "")


def _tag(empleado: Optional[Dict]) -> str:
    """Prefijo de log para identificar el empleado en modo multi-empleado."""
    if empleado and empleado.get("id", "default") != "default":
        return f"[{empleado['nombre']}] "
    return ""


def get_credentials(empleado: Optional[Dict] = None):
    """Obtiene credenciales desde el dict de empleado o desde variables de entorno."""
    if empleado:
        # "dpapi:…" se descifra aquí, justo antes del login; si no se puede, falla solo este empleado
        return empleado["usuario"], revelar(empleado["password"])

    usuario = os.getenv("GEOVICTORIA_USER")
    password = os.getenv("GEOVICTORIA_PASSWORD")
    if not usuario or not password:
        logger.error("❌ Credenciales no encontradas. Configure GEOVICTORIA_USER y GEOVICTORIA_PASSWORD")
        raise ValueError("Credenciales no configuradas")
    return usuario, password


def _frame_del_portal(page):
    """El iframe del portal (el primero cuya URL es del dominio esperado y no está desprendido), o None."""
    for frame in page.frames:
        if Config.IFRAME_DOMAIN in frame.url and not frame.is_detached():
            return frame
    return None


async def _esperar_iframe_estable(page) -> None:
    """Espera a que el iframe exista y lleve IFRAME_ASENTAR s presente (señal de que no se está recreando).

    Sustituye a la pausa fija de 4 s: con el iframe ya cargado sigue tras ~1 s, y si tarda o no aparece espera
    como mucho IFRAME_ESPERA s, igual que antes. No decide nada: quien llama vuelve a buscar el frame después.
    """
    inicio = time.monotonic()
    visto, visto_desde = None, None
    while time.monotonic() - inicio < Config.IFRAME_ESPERA:
        frame = _frame_del_portal(page)
        if frame is None:
            visto, visto_desde = None, None            # no está: vuelve a contar cuando aparezca
        elif frame is not visto:
            visto, visto_desde = frame, time.monotonic()   # apareció, o es OTRO (se recreó): cuenta desde ahora
        elif time.monotonic() - visto_desde >= Config.IFRAME_ASENTAR:
            return
        await asyncio.sleep(Config.IFRAME_SONDEO)


async def wait_for_iframe(page, tag: str = "", max_retries: int = 2):
    """Espera y busca el iframe con reintentos."""
    for attempt in range(1, max_retries + 1):
        try:
            if attempt > 1:
                logger.info(f"{tag}Reintentando iframe ({attempt}/{max_retries})...")

            try:
                await page.wait_for_load_state("networkidle", timeout=10000)
            except PlaywrightTimeoutError:
                pass

            await _esperar_iframe_estable(page)

            frames_urls = [f.url for f in page.frames]
            logger.info(f"{tag}Frames disponibles (intento {attempt}): {len(page.frames)}")
            for idx, url in enumerate(frames_urls):
                logger.info(f"{tag}  Frame {idx}: {url}")

            frame = _frame_del_portal(page)
            if frame is not None:
                logger.info(f"{tag}✅ Iframe encontrado: {frame.url}")
                return frame

            if attempt < max_retries:
                logger.warning(f"{tag}Iframe no encontrado en intento {attempt}, reintentando...")
                await asyncio.sleep(3)

        except Exception as e:
            logger.warning(f"{tag}⚠️ Error buscando iframe (intento {attempt}): {e}")
            if attempt < max_retries:
                await asyncio.sleep(Config.RETRY_DELAY)

    try:
        frames_urls = [f.url for f in page.frames]
        logger.error(f"{tag}❌ Iframe no encontrado tras {max_retries} intentos. Frames: {frames_urls}")
    except Exception:
        logger.error(f"{tag}❌ Iframe no encontrado tras {max_retries} intentos")

    return None


async def login(page, usuario: str, password: str, tag: str = "", empleado: Optional[Dict] = None) -> bool:
    """Realiza el login usando selectores configurables y deja el resultado en la bitácora."""
    inicio = time.monotonic()

    def _resultado(ok: bool, motivo: Optional[str] = None) -> bool:
        registrar("login", empleado, ok=ok, ms=int((time.monotonic() - inicio) * 1000), motivo=motivo)
        return ok

    try:
        logger.debug(f"{tag}Navegando a login...")
        await page.goto(Config.LOGIN_URL, wait_until="domcontentloaded")

        if "browsernotsupported" in page.url:
            logger.error(f"{tag}❌ GeoVictoria detectó navegador no soportado")
            return _resultado(False, "navegador_no_soportado")

        await page.fill(_SEL["login"]["username"], usuario)
        await page.fill(_SEL["login"]["password"], password)
        await page.click(_SEL["login"]["submit"])

        await page.wait_for_url(lambda url: "login" not in url, timeout=Config.LOGIN_TIMEOUT)

        if "browsernotsupported" in page.url:
            logger.error(f"{tag}❌ Redirigido a browsernotsupported tras login")
            return _resultado(False, "navegador_no_soportado")

        logger.debug(f"{tag}✅ Login exitoso")
        return _resultado(True)

    except PlaywrightTimeoutError:
        logger.error(f"{tag}❌ Timeout en login - Verifique credenciales y conexión")
        return _resultado(False, "timeout")
    except Exception as e:
        logger.error(f"{tag}❌ Error en login: {e}")
        return _resultado(False, f"error: {(str(e).splitlines() or [''])[0][:120]}")


async def verificar_boton_disponible(target_frame, tag: str = "") -> Optional[str]:
    """Verifica qué botón de marcaje está disponible sin ejecutarlo.

    Espera a CUALQUIERA de los dos botones a la vez. Antes esperaba 5 s a "Entrada" y solo después
    buscaba "Salida": cada consulta con el portal ofreciendo "Salida" perdía 5 s con el cupo de
    navegador ocupado. El plazo total (2 x BUTTON_TIMEOUT) es el mismo que tenía "Salida" antes, así
    que un portal lento no tiene menos margen. Si se vieran los dos, gana "Entrada", como antes.
    """
    entrada = target_frame.locator(_SEL["attendance"]["btn_entrada"])
    salida = target_frame.locator(_SEL["attendance"]["btn_salida"])
    try:
        await entrada.or_(salida).first.wait_for(timeout=2 * Config.BUTTON_TIMEOUT, state="visible")
    except PlaywrightTimeoutError:
        logger.warning(f"{tag}⚠️ Ningún botón de marcaje disponible")
        return None

    for nombre, btn in (("Entrada", entrada), ("Salida", salida)):
        if await btn.first.is_visible():
            logger.debug(f"{tag}🔍 Botón disponible: Marcar {nombre}")
            return nombre

    logger.warning(f"{tag}⚠️ El botón de marcaje desapareció mientras se consultaba")
    return None


CONFIRMACION_TIMEOUT = 15000


async def _confirmar_marcaje(btn, nombre: str, tag: str = "") -> bool:
    """Espera a que el botón pulsado desaparezca: prueba de que el portal registró el marcaje.

    Sin esto el navegador (sobre todo en headless) se cierra antes de que la petición
    termine y el clic se pierde aunque el log diga que fue exitoso.
    """
    try:
        await btn.first.wait_for(timeout=CONFIRMACION_TIMEOUT, state="hidden")
        await asyncio.sleep(2)
        return True
    except PlaywrightTimeoutError:
        logger.error(f"{tag}❌ El portal no confirmó el marcaje de {nombre}: el botón sigue visible")
        return False


async def _clic_y_confirmar(target_frame, nombre: str, tag: str = "") -> Optional[str]:
    """Espera el botón "Marcar <nombre>", lo pulsa y confirma. Lanza PlaywrightTimeoutError si no aparece."""
    btn = target_frame.locator(_SEL["attendance"]["btn_entrada" if nombre == "Entrada" else "btn_salida"])
    await btn.wait_for(timeout=Config.BUTTON_TIMEOUT, state="visible")
    logger.info(f"{tag}Haciendo clic en 'Marcar {nombre}'...")
    await btn.click(force=True)
    if not await _confirmar_marcaje(btn, nombre, tag):
        return None
    logger.info(f"{tag}✅ Marcaje de {nombre} realizado")
    return nombre


async def marcar_asistencia(target_frame, tag: str = "", accion: Optional[str] = None) -> Optional[str]:
    """Ejecuta el marcaje y confirma que el portal lo registró.

    accion "Entrada"/"Salida": solo se espera y se pulsa ESE botón (el programador ya comprobó que el
    portal lo ofrece). Antes se esperaban 5 s a "Entrada" también al marcar una salida.
    accion None (marcaje manual): lo que haya, probando primero "Entrada", como siempre.
    """
    for nombre in ([accion] if accion else ["Entrada", "Salida"]):
        try:
            return await _clic_y_confirmar(target_frame, nombre, tag)
        except PlaywrightTimeoutError:
            continue
        except Exception as e:
            logger.error(f"{tag}❌ Error al marcar {nombre}: {e}")
            return None
    logger.warning(f"{tag}❌ Ningún botón de marcaje disponible")
    return None


def _crear_contexto_browser():
    """Parámetros comunes del contexto de navegador."""
    return {
        "viewport": {"width": 1920, "height": 1080},
        "user_agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
        "locale": "es-CO",
        "timezone_id": "America/Bogota",
    }


async def verificar_estado(empleado: Optional[Dict] = None) -> Optional[str]:
    """Verifica qué botón está disponible en GeoVictoria sin ejecutar marcaje."""
    tag = _tag(empleado)
    try:
        usuario, password = get_credentials(empleado)
        logger.debug(f"{tag}🔍 Verificando estado...")

        async with _cupo_navegador.reservar(tag), async_playwright() as p:
            browser = await p.chromium.launch(headless=Config.HEADLESS, args=argumentos_chromium())
            context = await browser.new_context(**_crear_contexto_browser())
            await context.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
            )
            page = await context.new_page()

            try:
                if not await login(page, usuario, password, tag=tag, empleado=empleado):
                    return None

                target_frame = await wait_for_iframe(page, tag=tag, max_retries=Config.MAX_RETRIES)
                if not target_frame:
                    registrar("estado_portal", empleado, boton=None, motivo="iframe_no_encontrado")
                    return None

                boton = await verificar_boton_disponible(target_frame, tag=tag)
                registrar("estado_portal", empleado, boton=boton)
                return boton
            finally:
                await browser.close()

    except Exception as e:
        logger.error(f"{tag}❌ Error verificando estado: {e}")
        return None


async def run(accion_esperada: Optional[str] = None, empleado: Optional[Dict] = None) -> Optional[str]:
    """
    Ejecuta el marcaje de asistencia.

    Args:
        accion_esperada: "Entrada" o "Salida". Si se especifica, solo ejecuta si coincide.
                         None = ejecuta lo que esté disponible (modo manual).
        empleado: Dict de configuración del empleado. None = usa variables de entorno.
    """
    tag = _tag(empleado)
    accion = None

    try:
        usuario, password = get_credentials(empleado)
        logger.info("=" * 60)
        logger.info(f"{tag}Iniciando marcaje GeoVictoria")
        logger.info(f"{tag}Usuario: {enmascarar_usuario(usuario)}")
        if accion_esperada:
            logger.info(f"{tag}Acción esperada: {accion_esperada}")
        logger.info("=" * 60)

        async with _cupo_navegador.reservar(tag), async_playwright() as p:
            browser = await p.chromium.launch(headless=Config.HEADLESS, args=argumentos_chromium())
            context = await browser.new_context(**_crear_contexto_browser())
            await context.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
            )
            page = await context.new_page()

            try:
                if not await login(page, usuario, password, tag=tag, empleado=empleado):
                    logger.error(f"{tag}❌ Fallo en login")
                    registrar("marcaje", empleado, esperada=accion_esperada, accion=None,
                              resultado="no_realizado", motivo="login_fallido")
                    return None

                target_frame = await wait_for_iframe(page, tag=tag, max_retries=Config.MAX_RETRIES)
                if not target_frame:
                    logger.error(f"{tag}❌ No se encontró el iframe")
                    registrar("marcaje", empleado, esperada=accion_esperada, accion=None,
                              resultado="no_realizado", motivo="iframe_no_encontrado")
                    return None

                if accion_esperada:
                    boton_disponible = await verificar_boton_disponible(target_frame, tag=tag)
                    if boton_disponible != accion_esperada:
                        logger.warning(f"{tag}⚠️ Validación fallida: esperado='{accion_esperada}', disponible='{boton_disponible or 'Ninguno'}' - No se ejecutará")
                        registrar("marcaje", empleado, esperada=accion_esperada, accion=None, resultado="no_realizado",
                                  motivo=f"el_portal_ofrece_{boton_disponible or 'ningun_boton'}")
                        return None

                accion = await marcar_asistencia(target_frame, tag=tag, accion=accion_esperada)
                registrar("marcaje", empleado, esperada=accion_esperada, accion=accion,
                          resultado="ok" if accion else "no_realizado",
                          motivo=None if accion else "sin_botones_o_sin_confirmar")

                if accion:
                    logger.info(f"{tag}✅ MARCAJE EXITOSO: {accion} | {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
                else:
                    logger.warning(f"{tag}⚠️ NO SE REALIZÓ MARCAJE - Sin botones disponibles")

                if not Config.HEADLESS and accion:
                    await asyncio.sleep(2)

            finally:
                await browser.close()

    except ValueError as e:
        logger.error(f"{tag}❌ Error de configuración: {e}")
    except Exception as e:
        logger.error(f"{tag}❌ Error inesperado: {e}", exc_info=True)
        if not accion:
            registrar("marcaje", empleado, esperada=accion_esperada, accion=None, resultado="no_realizado",
                      motivo=f"error: {(str(e).splitlines() or [''])[0][:120]}")

    return accion


if __name__ == "__main__":
    asyncio.run(run())
