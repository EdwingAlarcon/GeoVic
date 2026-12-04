"""Espera del iframe del portal (wait_for_iframe) sin la pausa fija de 4 s.

Lo crítico: nunca espera MÁS que antes (tope 4 s), no devuelve un frame desprendido ni uno que aún se está
recreando, y con el iframe ya cargado sigue en ~1 s en vez de 4 s. Reloj y página falsos: sin navegador ni portal.
"""
import asyncio
from types import SimpleNamespace

import pytest

from src import geovictoria as geo

DOMINIO = geo.Config.IFRAME_DOMAIN


class Reloj:
    def __init__(self):
        self.t = 0.0
        self.dormido = []
        self.pasos = {}

    def monotonic(self):
        return self.t

    async def sleep(self, s):
        self.dormido.append(s)
        self.t += s
        self.pasos.get(round(self.t, 2), lambda: None)()


class Frame:
    def __init__(self, url, desprendido=False):
        self.url, self._desprendido = url, desprendido

    def is_detached(self):
        return self._desprendido


class Pagina:
    def __init__(self, frames):
        self.frames = frames

    async def wait_for_load_state(self, *a, **k):
        return None


@pytest.fixture
def reloj(monkeypatch):
    r = Reloj()
    monkeypatch.setattr(geo, "time", SimpleNamespace(monotonic=r.monotonic))
    monkeypatch.setattr(geo, "asyncio", SimpleNamespace(sleep=r.sleep))
    return r


def correr(pagina, **kw):
    return asyncio.run(geo.wait_for_iframe(pagina, **kw))


def test_con_el_iframe_ya_cargado_sigue_en_un_segundo_no_en_cuatro(reloj):
    frame = Frame(f"https://{DOMINIO}/")
    assert correr(Pagina([Frame("https://x.test/"), frame]), max_retries=1) is frame
    assert reloj.t == pytest.approx(geo.Config.IFRAME_ASENTAR, abs=geo.Config.IFRAME_SONDEO)
    assert reloj.t < 4


def test_si_el_iframe_tarda_en_aparecer_lo_espera_y_lo_devuelve(reloj):
    pagina = Pagina([Frame("https://x.test/")])
    frame = Frame(f"https://{DOMINIO}/")
    reloj.pasos[1.5] = lambda: pagina.frames.append(frame)           # aparece a 1,5 s
    assert correr(pagina, max_retries=1) is frame
    assert 1.5 + geo.Config.IFRAME_ASENTAR - 0.3 <= reloj.t <= geo.Config.IFRAME_ESPERA   # 1,5 + asentar, bajo el tope


def test_si_nunca_aparece_espera_como_mucho_lo_que_esperaba_antes(reloj):
    assert correr(Pagina([Frame("https://x.test/")]), max_retries=1) is None
    assert reloj.t == pytest.approx(geo.Config.IFRAME_ESPERA, abs=geo.Config.IFRAME_SONDEO)   # 4 s, igual que la pausa fija


def test_un_frame_desprendido_no_se_devuelve(reloj):
    muerto = Frame(f"https://{DOMINIO}/", desprendido=True)
    assert correr(Pagina([muerto]), max_retries=1) is None


def test_si_el_iframe_se_recrea_se_devuelve_el_nuevo_no_el_viejo(reloj):
    viejo, nuevo = Frame(f"https://{DOMINIO}/a"), Frame(f"https://{DOMINIO}/b")
    pagina = Pagina([viejo])

    def recrear():                                                   # a 0,5 s el iframe se destruye y se vuelve a crear
        viejo._desprendido = True
        pagina.frames[:] = [nuevo]

    reloj.pasos[0.5] = recrear
    assert correr(pagina, max_retries=1) is nuevo
    assert reloj.t >= 0.5 + geo.Config.IFRAME_ASENTAR - geo.Config.IFRAME_SONDEO   # esperó a que el nuevo se asentara


def test_si_el_iframe_desaparece_un_momento_la_cuenta_de_estabilidad_se_reinicia(reloj):
    frame = Frame(f"https://{DOMINIO}/")
    pagina = Pagina([frame])
    reloj.pasos[0.75] = lambda: pagina.frames.clear()                # desaparece a 0,75 s (antes de asentar)
    reloj.pasos[1.25] = lambda: pagina.frames.append(frame)          # vuelve a 1,25 s
    assert correr(pagina, max_retries=1) is frame
    assert reloj.t >= 1.25 + geo.Config.IFRAME_ASENTAR - geo.Config.IFRAME_SONDEO   # contó 1 s desde que volvió


def test_el_tope_total_nunca_supera_el_de_la_pausa_fija(reloj):
    """Aunque el iframe aparezca justo al final, la espera no pasa de IFRAME_ESPERA (+ un sondeo)."""
    pagina = Pagina([])
    reloj.pasos[3.75] = lambda: pagina.frames.append(Frame(f"https://{DOMINIO}/"))
    assert correr(pagina, max_retries=1) is not None
    assert reloj.t <= geo.Config.IFRAME_ESPERA + geo.Config.IFRAME_SONDEO
