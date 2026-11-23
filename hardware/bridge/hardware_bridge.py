"""Interface `HardwareBridge`.

Todo acesso a hardware passa por esta interface (regra 8 do AGENTS.md).
Duas implementações: real (serial USB, ver PROTOCOLO.md) e simulada
(controlável por script/CLI para reproduzir o fluxo sem o dispensador).

Eventos seguem o contrato do PROTOCOLO.md: gaveta_aberta, gaveta_fechada,
slot_presente, slot_ausente, botao, falha.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Callable

EventoHandler = Callable[[dict], None]


class HardwareBridge(ABC):
    """Contrato mínimo da ponte com a placa controladora."""

    @abstractmethod
    def conectar(self) -> None:
        """Abre a conexão e faz o handshake (com reconexão automática)."""

    @abstractmethod
    def desconectar(self) -> None:
        """Fecha a conexão."""

    @abstractmethod
    def status(self) -> dict:
        """Consulta sensores atuais: {"gaveta": 0|1, "slots": {...}}."""

    @abstractmethod
    def acender_led(self, slot: int, estado: str) -> None:
        """Controla o LED do slot (1..12) com `on`/`off`/`pisca`.

        `-1` só é aceito com `off` (apaga). O circuito de LEDs (mux) acende um
        LED por vez: acender ou piscar todos de uma vez nunca é pedido.
        """

    @abstractmethod
    def buzzer(self, padrao: str) -> None:
        """Aciona o buzzer (`dose`/`retorno`/`falha`/`off`)."""

    def registrar_evento(self, handler: EventoHandler) -> None:
        """Registra callback que recebe eventos da placa (dict do PROTOCOLO)."""

    @property
    def tem_sensor_slot(self) -> bool:
        """`True` quando a placa informa `slot_presente`/`slot_ausente`.

        Sem esse sensor (placa ESP32 atual), o core não espera a confirmação
        do slot: a devolução é dada como feita depois de
        `Config.tempo_colocacao_s` com a gaveta fechada.
        """
        return True

    def simular(self, evento: dict) -> bool:
        """Tenta injetar um evento como se viesse da placa.

        Devolve `False` na implementação base — e a ponte real **nunca**
        deve sobrescrever isto para aceitar: hardware de verdade não fabrica
        leitura de sensor. O comando `simular` do protocolo da UI (ADR 015,
        painel de desenvolvimento) só funciona com a ponte simulada.
        """
        return False