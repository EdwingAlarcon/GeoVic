"""Vigilante del programador (src/vigilante.py): cuándo reinicia y, sobre todo, cuándo NO. Todo con relojes y procesos falsos."""
import time
from datetime import datetime, timedelta

import pytest

from src import vigilante as v

AHORA = datetime(2026, 12, 4, 12, 0, 0)
T0 = AHORA.timestamp()


def latido(edad_s, inicio=AHORA - timedelta(hours=2)):
    return {"ts": (AHORA - timedelta(seconds=edad_s)).isoformat(), "inicio": inicio.isoformat()}


# --- decidir ----------------------------------------------------------------------------------

def test_reinicia_si_no_hay_latido_reciente_ni_proceso_ni_parada():
    ok, motivo = v.decidir(latido(300), AHORA, 0, None, [], T0)
    assert ok and "300" in motivo


@pytest.mark.parametrize("edad", [0, 20, v.GRACIA_S - 1])
def test_con_latido_reciente_no_hace_nada(edad):
    assert v.decidir(latido(edad), AHORA, 0, None, [], T0) == (False, "latido reciente")


def test_sin_latido_previo_no_actua():
    assert v.decidir(None, AHORA, 0, None, [], T0)[0] is False
    assert v.decidir({"ts": "basura", "inicio": "x"}, AHORA, 0, None, [], T0)[0] is False


def test_un_proceso_sin_latido_esta_colgado_y_no_se_toca():
    ok, motivo = v.decidir(latido(600), AHORA, 1, None, [], T0)
    assert not ok and "colgado" in motivo


def test_la_parada_manual_posterior_al_arranque_impide_reiniciar():
    inicio = AHORA - timedelta(hours=2)
    assert v.decidir(latido(600, inicio), AHORA, 0, (AHORA - timedelta(minutes=9)).timestamp(), [], T0) == (False, "parada manual")


def test_una_bandera_vieja_no_impide_reiniciar_tras_un_arranque_posterior():
    """Se paró a mano ayer y se volvió a arrancar: la bandera es anterior al arranque actual y ya no vale."""
    inicio = AHORA - timedelta(hours=2)
    assert v.decidir(latido(600, inicio), AHORA, 0, (AHORA - timedelta(hours=20)).timestamp(), [], T0)[0] is True


def test_tope_de_reinicios_por_hora():
    recientes = [T0 - 600, T0 - 1200]
    ok, motivo = v.decidir(latido(600), AHORA, 0, None, recientes, T0)
    assert not ok and "reinicios automáticos" in motivo
    assert v.decidir(latido(600), AHORA, 0, None, [T0 - 4000, T0 - 5000], T0)[0] is True     # los de hace más de una hora no cuentan


# --- activación -------------------------------------------------------------------------------

def test_esta_apagado_por_defecto_y_se_activa_por_variable_o_archivo(tmp_path):
    assert v.activo(tmp_path, entorno={}) is False
    assert v.activo(tmp_path, entorno={"GEOVICTORIA_AUTOREINICIO": "0"}) is False
    assert v.activo(tmp_path, entorno={"GEOVICTORIA_AUTOREINICIO": "1"}) is True
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "autoreinicio.txt").write_text("", encoding="utf-8")
    assert v.activo(tmp_path, entorno={}) is True


def test_marcar_parada_manual_crea_la_bandera_y_nunca_lanza(tmp_path):
    v.marcar_parada_manual(tmp_path / "logs")
    assert v.ruta_bandera(tmp_path / "logs").exists()
    archivo = tmp_path / "es_un_archivo"
    archivo.write_text("x", encoding="utf-8")
    v.marcar_parada_manual(archivo / "dentro")        # ruta imposible: no debe lanzar


# --- Vigilante.paso ---------------------------------------------------------------------------

class Entorno:
    def __init__(self, tmp_path, edad=600, procesos=0):
        self.tmp, self.edad, self.procesos = tmp_path, edad, procesos
        self.arranques, self.eventos, self.t = [], [], T0

    def vigilante(self):
        return v.Vigilante(self.tmp, self.tmp, lambda: latido(self.edad), lambda: self.procesos, self.arranques.append,
                           lambda *a, **k: self.eventos.append((a, k)), ahora=lambda: AHORA, reloj=lambda: self.t, intervalo=0.01)


def test_paso_reinicia_una_vez_y_lo_deja_en_la_bitacora(tmp_path):
    e = Entorno(tmp_path); vig = e.vigilante()
    assert vig.paso() is not None and e.arranques == [tmp_path]
    assert e.eventos[0][0] == ("vigilante",) and e.eventos[0][1]["accion"] == "reinicio_automatico"


def test_paso_respeta_la_parada_manual(tmp_path):
    e = Entorno(tmp_path); vig = e.vigilante()
    v.marcar_parada_manual(tmp_path)                     # mtime = ahora real, posterior al inicio simulado (hace 2 h)
    assert vig.paso() is None and e.arranques == []


def test_si_sigue_sin_latido_no_reinicia_mas_de_dos_veces_por_hora_y_avisa_una_sola_vez(tmp_path):
    e = Entorno(tmp_path); vig = e.vigilante()
    for _ in range(2):
        assert vig.paso() is not None
        e.t += 60
    for _ in range(3):
        assert vig.paso() is None
        e.t += 60
    assert len(e.arranques) == 2
    sin_accion = [k for _, k in e.eventos if k["accion"] == "sin_accion"]
    assert len(sin_accion) == 1                          # un aviso, no uno por comprobación


def test_un_proceso_colgado_se_avisa_una_vez_y_no_se_reinicia(tmp_path):
    e = Entorno(tmp_path, procesos=1); vig = e.vigilante()
    assert vig.paso() is None and vig.paso() is None
    assert e.arranques == [] and [k["accion"] for _, k in e.eventos] == ["sin_accion"]


def test_un_fallo_al_arrancar_se_registra_sin_romper(tmp_path):
    e = Entorno(tmp_path)
    vig = v.Vigilante(tmp_path, tmp_path, lambda: latido(600), lambda: 0, lambda r: (_ for _ in ()).throw(OSError("no arranca")),
                      lambda *a, **k: e.eventos.append(k), ahora=lambda: AHORA, reloj=lambda: T0)
    assert vig.paso() is not None
    assert e.eventos[0]["accion"] == "fallo_al_reiniciar" and "no arranca" in e.eventos[0]["error"]


def test_el_hilo_reinicia_y_se_puede_parar(tmp_path):
    e = Entorno(tmp_path); vig = e.vigilante(); vig.start()
    for _ in range(100):
        if e.arranques:
            break
        time.sleep(0.02)
    vig.parar(); vig.join(timeout=2)
    assert e.arranques and not vig.is_alive()


def test_detener_deja_la_bandera_antes_de_cerrar_nada(tmp_path, monkeypatch):
    """El botón "Detener" (control_programador.detener) debe dejar la bandera aunque no haya procesos que cerrar."""
    from src import bitacora, control_programador
    monkeypatch.setattr(bitacora, "LOG_DIR", tmp_path)
    monkeypatch.setattr(control_programador, "procesos_programador", lambda incluir_ventanas=False: [])
    assert not v.ruta_bandera(tmp_path).exists()
    assert control_programador.detener() == 0
    assert v.ruta_bandera(tmp_path).exists()


def test_el_hilo_sobrevive_a_un_error_inesperado(tmp_path):
    eventos = []

    def explota():
        raise RuntimeError("latido ilegible")

    vig = v.Vigilante(tmp_path, tmp_path, explota, lambda: 0, lambda r: None, lambda *a, **k: eventos.append(k), intervalo=0.01)
    vig.start(); time.sleep(0.15); vig.parar(); vig.join(timeout=2)
    assert not vig.is_alive() and eventos and eventos[0]["accion"] == "error"
