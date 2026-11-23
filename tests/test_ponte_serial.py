"""Ponte serial com a ESP32 (UART, JSON por linha) usando uma porta falsa."""

import json
import time
from threading import Lock

import pytest

from hardware.bridge.bridge_real import PonteSerial


class PortaFalsa:
    """Imita `serial.Serial`: `entrada` é o que a placa envia."""

    def __init__(self, gaveta=0, responder=True):
        self.escritas: list[dict] = []
        self._entrada = b""
        self._lock = Lock()
        self.gaveta = gaveta
        self.responder = responder
        self.fechada = False

    def placa_envia(self, texto: str) -> None:
        with self._lock:
            self._entrada += texto.encode()

    def write(self, dados: bytes) -> int:
        if self.fechada:
            raise OSError("porta fechada")
        for linha in dados.decode().splitlines():
            msg = json.loads(linha)
            self.escritas.append(msg)
            if self.responder and msg.get("cmd") == "status":
                self.placa_envia(json.dumps({"e": "status", "gaveta": self.gaveta}) + "\n")
            elif self.responder and msg.get("cmd") == "ping":
                self.placa_envia('{"e":"pong"}\n')
        return len(dados)

    def read(self, n: int) -> bytes:
        if self.fechada:
            raise OSError("porta fechada")
        with self._lock:
            dados, self._entrada = self._entrada[:n], self._entrada[n:]
        if not dados:
            time.sleep(0.01)
        return dados

    def reset_input_buffer(self) -> None:
        pass

    def close(self) -> None:
        self.fechada = True

    def comandos(self, cmd):
        return [m for m in self.escritas if m.get("cmd") == cmd]


def _esperar(cond, timeout=2.0):
    fim = time.monotonic() + timeout
    while time.monotonic() < fim:
        if cond():
            return True
        time.sleep(0.01)
    return False


@pytest.fixture
def ponte_e_porta():
    portas = [PortaFalsa()]
    ponte = PonteSerial("/dev/fake", abrir=lambda *_: portas[-1], espera_reconexao_s=0.05)
    yield ponte, portas
    ponte.desconectar()


def test_handshake_le_gaveta_inicial():
    porta = PortaFalsa(gaveta=1)
    ponte = PonteSerial("/dev/fake", abrir=lambda *_: porta)
    ponte.conectar()
    try:
        assert ponte.status() == {"gaveta": 1, "slots": {}}
        assert porta.comandos("ident") and porta.comandos("status")
        assert ponte.tem_sensor_slot is False
    finally:
        ponte.desconectar()


def test_led_do_slot_e_buzzer_viram_comandos(ponte_e_porta):
    ponte, portas = ponte_e_porta
    ponte.conectar()
    ponte.acender_led(5, "on")
    ponte.acender_led(5, "pisca")
    ponte.buzzer("dose")
    ponte.acender_led(5, "off")
    assert portas[-1].comandos("led") == [
        {"cmd": "led", "slot": 5, "estado": "on"},
        {"cmd": "led", "slot": 5, "estado": "pisca"},
        {"cmd": "led", "slot": 5, "estado": "off"},
    ]
    assert portas[-1].comandos("buzzer") == [{"cmd": "buzzer", "padrao": "dose"}]


def test_nunca_acende_ou_pisca_todos(ponte_e_porta):
    ponte, portas = ponte_e_porta
    ponte.conectar()
    ponte.acender_led(-1, "pisca")
    ponte.acender_led(-1, "on")
    ponte.acender_led(13, "on")
    assert portas[-1].comandos("led") == []
    ponte.acender_led(-1, "off")  # apagar é permitido
    assert portas[-1].comandos("led") == [{"cmd": "led", "slot": -1, "estado": "off"}]


def test_eventos_de_gaveta_chegam_e_log_e_ignorado(ponte_e_porta):
    ponte, portas = ponte_e_porta
    eventos = []
    ponte.registrar_evento(eventos.append)
    ponte.conectar()
    portas[-1].placa_envia("I (1040) controle: ultrassonico: 4.2 cm\n")
    portas[-1].placa_envia('\x00\xff{"e":"gaveta_aberta"}\n{"e":"gaveta_fechada"}\n')
    assert _esperar(lambda: len(eventos) == 2)
    assert eventos == [{"e": "gaveta_aberta"}, {"e": "gaveta_fechada"}]
    assert ponte.status()["gaveta"] == 0


def test_sem_placa_nao_derruba_e_reconecta_reenviando_estado():
    portas: list[PortaFalsa] = []

    def abrir(*_):
        if not portas:
            raise OSError("sem placa")
        return portas[-1]

    ponte = PonteSerial("/dev/fake", abrir=abrir, espera_reconexao_s=0.05)
    ponte.conectar()  # não levanta
    try:
        assert ponte.conectada is False
        ponte.acender_led(3, "on")
        ponte.buzzer("dose")
        portas.append(PortaFalsa(gaveta=0))
        assert _esperar(lambda: ponte.conectada)
        porta = portas[-1]
        assert _esperar(lambda: porta.comandos("led") and porta.comandos("buzzer"))
        assert porta.comandos("led")[-1] == {"cmd": "led", "slot": 3, "estado": "on"}
        assert porta.comandos("buzzer")[-1] == {"cmd": "buzzer", "padrao": "dose"}
    finally:
        ponte.desconectar()


def test_status_divergente_apos_reconexao_gera_evento():
    portas = [PortaFalsa(gaveta=0)]
    ponte = PonteSerial("/dev/fake", abrir=lambda *_: portas[-1], espera_reconexao_s=0.05)
    eventos = []
    ponte.registrar_evento(eventos.append)
    ponte.conectar()
    try:
        portas.append(PortaFalsa(gaveta=1))  # gaveta abriu com o cabo solto
        portas[0].close()
        assert _esperar(lambda: eventos == [{"e": "gaveta_aberta"}])
    finally:
        ponte.desconectar()


def test_placa_muda_reconecta():
    portas = [PortaFalsa(responder=False)]
    ponte = PonteSerial(
        "/dev/fake", abrir=lambda *_: portas[-1], espera_status_s=0.05,
        silencio_max_s=0.2, intervalo_ping_s=0.05, espera_reconexao_s=0.05,
    )
    ponte.conectar()
    try:
        primeira = portas[0]
        portas.append(PortaFalsa())
        assert _esperar(lambda: primeira.fechada)
        assert _esperar(lambda: ponte.conectada and portas[-1].comandos("ident"))
    finally:
        ponte.desconectar()


def test_erro_de_comando_reenvia_led_e_buzzer(ponte_e_porta):
    ponte, portas = ponte_e_porta
    ponte.conectar()
    ponte.acender_led(4, "pisca")
    ponte.buzzer("dose")
    antes = len(portas[-1].comandos("led"))
    portas[-1].placa_envia('{"e":"erro","cmd":"lfd","motivo":"desconhecido"}\n')
    assert _esperar(lambda: len(portas[-1].comandos("led")) > antes)
    assert portas[-1].comandos("led")[-1] == {"cmd": "led", "slot": 4, "estado": "pisca"}
    assert portas[-1].comandos("buzzer")[-1] == {"cmd": "buzzer", "padrao": "dose"}
