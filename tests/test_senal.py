from datetime import datetime, timedelta
from urllib.error import URLError

from src import senal

AHORA = datetime(2026, 12, 11, 7, 0, 0)
URL = "https://hc-ping.com/secreto-123"


def _hace(segundos):
    return (AHORA - timedelta(seconds=segundos)).isoformat(timespec="seconds")


def _config(tmp_path, texto, codificacion="utf-8"):
    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "config" / "ping_url.txt").write_text(texto, encoding=codificacion)


def test_sin_archivo_no_hay_url(tmp_path):
    assert senal.leer_url(tmp_path, entorno={}) is None


def test_lee_la_url_aunque_tenga_bom_y_saltos(tmp_path):
    _config(tmp_path, URL + "\n\n", "utf-8-sig")
    assert senal.leer_url(tmp_path, entorno={}) == URL


def test_la_variable_de_entorno_gana(tmp_path):
    _config(tmp_path, URL)
    assert senal.leer_url(tmp_path, entorno={senal.VAR_ENTORNO: URL + "-otra"}) == URL + "-otra"


def test_rechaza_url_sin_https_o_archivo_ilegible(tmp_path):
    _config(tmp_path, "http://hc-ping.com/x")
    assert senal.leer_url(tmp_path, entorno={}) is None
    _config(tmp_path, URL, "utf-16")
    assert senal.leer_url(tmp_path, entorno={}) is None


def test_envia_con_el_scheduler_respondiendo():
    assert senal.programador_sano("activo", _hace(20), _hace(9000), AHORA)


def test_no_envia_si_el_scheduler_esta_colgado():
    assert not senal.programador_sano("activo", _hace(600), _hace(9000), AHORA)
    assert not senal.programador_sano("activo", None, _hace(9000), AHORA)


def test_durante_el_arranque_envia_solo_un_rato():
    assert senal.programador_sano("arrancando", None, _hace(60), AHORA)
    assert not senal.programador_sano("arrancando", None, _hace(3600), AHORA)


def test_enviar_ok():
    pedidas = []

    class Respuesta:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def abrir(url, **kwargs):
        pedidas.append((url, kwargs.get("timeout")))
        return Respuesta()

    assert senal.enviar(URL, abrir=abrir) is None
    assert pedidas == [(URL, senal.TIMEOUT_S)]


def test_enviar_no_lanza_ni_revela_la_url():
    def abrir(url, **kwargs):
        raise URLError(f"sin red hacia {url}")

    error = senal.enviar(URL, abrir=abrir)
    assert error and "secreto" not in error


def test_el_emisor_solo_avisa_cuando_cambia_el_resultado():
    resultados = iter([None, None, "URLError", "URLError", None])
    avisos = []
    emisor = senal.Emisor(URL, sano=lambda: True, avisar=lambda ok, d: avisos.append(ok),
                          enviar_fn=lambda url: next(resultados))
    for _ in range(5):
        emisor.paso()
    assert avisos == [True, False, True]


def test_el_emisor_no_envia_si_no_esta_sano():
    enviadas = []
    emisor = senal.Emisor(URL, sano=lambda: False, avisar=lambda *a: None, enviar_fn=enviadas.append)
    emisor.paso()
    assert enviadas == []


def test_url_de_fallo_quita_query_y_barra_final():
    assert senal.url_fallo("https://hc-ping.com/abc/") == "https://hc-ping.com/abc/fail"
    assert senal.url_fallo("https://hc-ping.com/abc?create=1") == "https://hc-ping.com/abc/fail"


def test_aviso_de_fallo_envia_a_fail_y_limita_la_frecuencia(monkeypatch):
    monkeypatch.setattr(senal, "_ultimo_fallo", None)
    enviadas, reloj = [], [1000.0]
    avisar = lambda: senal.avisar_fallo(URL, enviar_fn=lambda u: enviadas.append(u), ahora=lambda: reloj[0])
    avisar()
    avisar()  # dentro de la espera: no se repite
    reloj[0] += senal.FALLO_ESPERA_S + 1
    avisar()
    assert enviadas == [URL.rstrip("/") + "/fail"] * 2


def test_aviso_de_fallo_nunca_lanza(monkeypatch):
    monkeypatch.setattr(senal, "_ultimo_fallo", None)

    def roto(u):
        raise RuntimeError("secreto")

    assert senal.avisar_fallo(URL, enviar_fn=roto) == "RuntimeError"
