"""Ponte real: placa ESP32 (projeto `Controle`) por UART.

Protocolo: uma mensagem JSON por linha (`\\n`), 115200 8N1.

Pi -> ESP (comandos):
    {"cmd":"ident"}                               -> {"e":"ident",...}
    {"cmd":"status"}                              -> {"e":"status","gaveta":0|1,...}
    {"cmd":"led","slot":1..12,"estado":"on"|"pisca"|"off"}
    {"cmd":"led","slot":-1,"estado":"off"}       (apaga)
    {"cmd":"buzzer","padrao":"dose"|"retorno"|"falha"|"off"}
    {"cmd":"ping"}                                -> {"e":"pong"}

ESP -> Pi (eventos espontâneos):
    {"e":"gaveta_aberta"} / {"e":"gaveta_fechada"} / {"e":"pronto"}

Linhas que não são JSON (log do ESP-IDF, se a placa estiver na UART0/USB) são
ignoradas. A ponte nunca derruba o core: sem placa, ela fica tentando
reconectar em segundo plano e reenvia o último LED/buzzer quando a placa volta.

A placa atual não tem sensor de slot (`tem_sensor_slot = False`): o core dá a
devolução por feita após `DISPENSER_TEMPO_COLOCACAO_S` com a gaveta fechada.
"""

from __future__ import annotations

import json
import sys
import time
from threading import Event, RLock, Thread
from typing import Any, Callable, Optional

from hardware.bridge.hardware_bridge import EventoHandler, HardwareBridge

#: Estados de LED e padrões de buzzer aceitos pelo firmware.
ESTADOS_LED = ("on", "off", "pisca")
PADROES_BUZZER = ("dose", "retorno", "falha", "off")
TOTAL_LEDS = 12

#: Eventos espontâneos da placa repassados ao coordenador.
EVENTOS_PLACA = ("gaveta_aberta", "gaveta_fechada")

#: Respostas tratadas aqui dentro (não vão ao coordenador).
_RESPOSTAS = ("ident", "status", "ok", "erro", "pong", "pronto")


def _log(mensagem: str) -> None:
    print(f"ponte-serial: {mensagem}", file=sys.stderr, flush=True)


def _abrir_pyserial(porta: str, baud: int) -> Any:
    import serial  # pyserial (core/requirements.txt)

    return serial.Serial(porta, baudrate=baud, timeout=0.2, write_timeout=1.0)


class PonteSerial(HardwareBridge):
    """Ponte real via pyserial, com reconexão e heartbeat."""

    def __init__(
        self,
        caminho_porta: str,
        baud: int = 115200,
        *,
        abrir: Callable[[str, int], Any] = _abrir_pyserial,
        intervalo_ping_s: float = 5.0,
        silencio_max_s: float = 15.0,
        espera_reconexao_s: float = 2.0,
        espera_status_s: float = 2.0,
    ) -> None:
        self._caminho_porta = caminho_porta
        self._baud = baud
        self._abrir = abrir
        self._intervalo_ping_s = intervalo_ping_s
        self._silencio_max_s = silencio_max_s
        self._espera_reconexao_s = espera_reconexao_s
        self._espera_status_s = espera_status_s

        self._lock = RLock()
        self._serial: Any = None
        self._handlers: list[EventoHandler] = []
        self._parar = Event()
        self._status_recebido = Event()
        self._thread: Optional[Thread] = None

        self._gaveta = 0
        self._gaveta_conhecida = False
        self._ultimo_rx = 0.0
        self._ultimo_ping = 0.0
        # Estado desejado, reenviado após reconexão (a placa reinicia apagada).
        self._led: tuple[int, str] = (-1, "off")
        self._buzzer = "off"

    # --- interface ---------------------------------------------------------

    @property
    def tem_sensor_slot(self) -> bool:
        return False

    @property
    def conectada(self) -> bool:
        with self._lock:
            return self._serial is not None

    def conectar(self) -> None:
        """Abre a porta (se der) e sobe a thread de leitura/reconexão.

        Não levanta exceção sem placa: o core precisa subir mesmo assim
        (alarme na tela e notificação continuam funcionando).
        """
        if self._thread is not None:
            return
        self._parar.clear()
        if self._tentar_abrir():
            # Espera o primeiro status para o coordenador ler a gaveta certa.
            self._status_recebido.wait(self._espera_status_s)
        self._thread = Thread(target=self._laco, name="ponte-serial", daemon=True)
        self._thread.start()

    def desconectar(self) -> None:
        self._parar.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        self._fechar()

    def status(self) -> dict:
        with self._lock:
            return {"gaveta": self._gaveta, "slots": {}}

    def acender_led(self, slot: int, estado: str) -> None:
        if estado not in ESTADOS_LED:
            _log(f"estado de LED inválido: {estado!r}")
            return
        slot = int(slot)
        if slot < 0 or estado == "off":
            if estado != "off":
                # O mux acende um LED por vez: "todos" nunca é enviado.
                _log(f"LED '{estado}' para todos recusado (circuito não suporta)")
                return
            alvo = (-1 if slot < 0 else slot, "off")
        elif 1 <= slot <= TOTAL_LEDS:
            alvo = (slot, estado)
        else:
            _log(f"slot de LED fora da faixa 1..{TOTAL_LEDS}: {slot}")
            return
        with self._lock:
            if alvo[1] == "off" and alvo[0] != -1 and self._led[0] != alvo[0]:
                return  # apagar um LED que não é o aceso: nada a fazer
            self._led = alvo
            self._enviar({"cmd": "led", "slot": alvo[0], "estado": alvo[1]})

    def buzzer(self, padrao: str) -> None:
        if padrao not in PADROES_BUZZER:
            _log(f"padrão de buzzer inválido: {padrao!r}")
            return
        with self._lock:
            self._buzzer = padrao
            self._enviar({"cmd": "buzzer", "padrao": padrao})

    def registrar_evento(self, handler: EventoHandler) -> None:
        self._handlers.append(handler)

    # --- conexão -------------------------------------------------------------

    def _tentar_abrir(self) -> bool:
        try:
            porta = self._abrir(self._caminho_porta, self._baud)
        except Exception as erro:  # porta ausente, permissão, etc.
            _log(f"placa indisponível em {self._caminho_porta}: {erro}")
            return False
        with self._lock:
            self._serial = porta
            self._ultimo_rx = time.monotonic()
            self._ultimo_ping = 0.0
            self._status_recebido.clear()
            try:
                porta.reset_input_buffer()
            except Exception:
                pass
            _log(f"placa conectada em {self._caminho_porta} ({self._baud} baud)")
            self._enviar({"cmd": "ident"})
            self._enviar({"cmd": "status"})
            self._reenviar_estado()
        return True

    def _reenviar_estado(self) -> None:
        slot, estado = self._led
        if estado != "off":
            self._enviar({"cmd": "led", "slot": slot, "estado": estado})
        if self._buzzer != "off":
            self._enviar({"cmd": "buzzer", "padrao": self._buzzer})

    def _fechar(self) -> None:
        with self._lock:
            porta, self._serial = self._serial, None
        if porta is not None:
            try:
                porta.close()
            except Exception:
                pass

    def _enviar(self, msg: dict) -> bool:
        with self._lock:
            porta = self._serial
            if porta is None:
                return False
            linha = (json.dumps(msg, separators=(",", ":")) + "\n").encode()
            try:
                porta.write(linha)
                return True
            except Exception as erro:
                _log(f"falha ao escrever na placa: {erro}")
                self._serial = None
        try:
            porta.close()
        except Exception:
            pass
        return False

    # --- laço de leitura -----------------------------------------------------

    def _laco(self) -> None:
        pendente = b""
        while not self._parar.is_set():
            with self._lock:
                porta = self._serial
            if porta is None:
                if self._parar.wait(self._espera_reconexao_s):
                    break
                pendente = b""
                self._tentar_abrir()
                continue
            try:
                dados = porta.read(256)
            except Exception as erro:
                _log(f"placa desconectada: {erro}")
                self._fechar()
                continue
            agora = time.monotonic()
            if dados:
                pendente += dados
                while b"\n" in pendente:
                    linha, pendente = pendente.split(b"\n", 1)
                    self._tratar_linha(linha)
                if len(pendente) > 1024:  # lixo sem fim de linha
                    pendente = b""
            self._vigiar(agora)

    def _vigiar(self, agora: float) -> None:
        with self._lock:
            if self._serial is None:
                return
            if agora - self._ultimo_rx > self._silencio_max_s:
                _log(f"placa sem resposta há {self._silencio_max_s:.0f} s; reconectando")
            elif agora - self._ultimo_ping >= self._intervalo_ping_s:
                self._ultimo_ping = agora
                self._enviar({"cmd": "ping"})
                return
            else:
                return
        self._fechar()

    def _tratar_linha(self, bruta: bytes) -> None:
        texto = bruta.decode("utf-8", errors="replace").strip()
        inicio = texto.find("{")
        if inicio < 0:
            return  # log do ESP-IDF ou ruído
        # Ruído antes do JSON (boot da placa, cabo mexido) não perde o evento.
        texto = texto[inicio:]
        try:
            msg = json.loads(texto)
        except ValueError:
            return
        if not isinstance(msg, dict):
            return
        with self._lock:
            self._ultimo_rx = time.monotonic()
        tipo = msg.get("e")
        if tipo == "status":
            self._aplicar_gaveta(1 if msg.get("gaveta") else 0, sintetizar=True)
            self._status_recebido.set()
        elif tipo == "pronto":
            # A placa reiniciou sozinha (brownout/watchdog): ela volta apagada.
            with self._lock:
                self._reenviar_estado()
                self._enviar({"cmd": "status"})
        elif tipo == "erro":
            _log(f"placa recusou comando: {msg}")
            # Byte corrompido na linha pode ter sido um LED/buzzer: reenvia o
            # estado desejado (idempotente na placa).
            if msg.get("cmd") not in ("ping", "status", "ident"):
                with self._lock:
                    self._reenviar_estado()
        elif tipo in EVENTOS_PLACA:
            self._aplicar_gaveta(1 if tipo == "gaveta_aberta" else 0, sintetizar=False)
            self._emitir({"e": tipo})
        elif tipo not in _RESPOSTAS:
            _log(f"mensagem desconhecida da placa: {msg}")

    def _aplicar_gaveta(self, valor: int, *, sintetizar: bool) -> None:
        """Atualiza a gaveta; num `status` que diverge, gera o evento que faltou.

        Se a gaveta mudou enquanto a placa estava desconectada, o coordenador
        não viu o evento: o status da reconexão o recupera.
        """
        with self._lock:
            mudou = self._gaveta_conhecida and valor != self._gaveta
            self._gaveta = valor
            self._gaveta_conhecida = True
        if sintetizar and mudou:
            self._emitir({"e": "gaveta_aberta" if valor else "gaveta_fechada"})

    def _emitir(self, evento: dict) -> None:
        for h in list(self._handlers):
            try:
                h(evento)
            except Exception as erro:
                _log(f"handler de evento falhou: {erro}")
