"""Máquina de estados da dose (núcleo puro e testável, sem serial/tela).

Implementa a transição completa de docs/spec/03-fluxo-dose.md:
AGUARDANDO -> ALARME -> AGUARDANDO_DETECCAO -> AGUARDANDO_RETORNO ->
CONCLUIDA, com NAO_ATENDIDA, RETORNO_PENDENTE e FALHA como desvios.

Regras de projeto (AGENTS.md):
- Máquina pura: entrada = eventos, saída = ações (sem hardware/rede).
- Nunca marcar dose como tomada sem a liberação explícita do operador
  (evento `liberar_proximo`) no passo de detecção. O `slot_ausente` é usado
  para identificar o slot de devolução, não como confirmação da tomada.
- Falha/estado incoerente vai a FALHA e a dose NÃO é considerada tomada.
- Idempotência: estado terminal (CONCLUIDA/NAO_ATENDIDA) não reabre.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum

from core.config import Config


class Fase(str, Enum):
    AGUARDANDO = "AGUARDANDO"
    ALARME = "ALARME"
    AGUARDANDO_DETECCAO = "AGUARDANDO_DETECCAO"
    AGUARDANDO_RETORNO = "AGUARDANDO_RETORNO"
    RETORNO_PENDENTE = "RETORNO_PENDENTE"
    CONCLUIDA = "CONCLUIDA"
    NAO_ATENDIDA = "NAO_ATENDIDA"
    FALHA = "FALHA"


@dataclass(frozen=True)
class Contexto:
    nome: str = ""
    dosagem: str = ""
    slot: int | None = None
    slot_retorno: int | None = None
    proxima_dose: str = ""
    tentativas: int = 0


@dataclass(frozen=True)
class Acao:
    tipo: str
    dados: dict = field(default_factory=dict)


def _alarme_tentativa(ctx: Contexto, config: Config, tent: int) -> tuple[Fase, list[Acao]]:
    """Lógica compartilhada de nova tentativa de alarme (timeout/sem resposta)."""
    tent += 1
    if tent >= config.max_tentativas:
        return Fase.NAO_ATENDIDA, [
            Acao("parar_buzzer"),
            Acao("registrar", {"tipo": "dose_perdida"}),
            Acao("notificar", {"motivo": "dose_perdida"}),
        ]
    return Fase.ALARME, [
        Acao("buzzer", {"padrao": "dose"}),
        Acao("tela", {"chave": "abra_gaveta"}),
    ]


def processar(
    fase: Fase,
    ctx: Contexto,
    config: Config,
    evento: str,
    dados: dict | None = None,
) -> tuple[Fase, list[Acao], int]:
    """Transição pura. Retorna (nova fase, ações, tentativas após o evento).

    Eventos não previstos para a fase atual são ignorados (estado inalterado,
    sem ações), o que garante idempotência na reentrega.
    """
    dados = dados or {}
    tent = ctx.tentativas

    if evento == "falha":
        if fase == Fase.FALHA:
            return fase, [], tent
        return Fase.FALHA, [
            Acao("parar_buzzer"),
            Acao("tela", {"chave": "falha", "codigo": dados.get("codigo", "?")}),
            Acao("registrar", {"tipo": "falha", "codigo": dados.get("codigo", "?")}),
            Acao("notificar", {"motivo": "falha", "codigo": dados.get("codigo", "?")}),
        ], tent

    if fase == Fase.AGUARDANDO:
        if evento == "horario_chegou":
            return Fase.ALARME, [
                Acao("buzzer", {"padrao": "dose"}),
                Acao("led", {"slot": ctx.slot, "estado": "pisca"}),
                Acao("tela", {"chave": "abra_gaveta"}),
            ], tent
        if evento == "gaveta_aberta":
            # Só o LED do slot da próxima dose pisca: o circuito (mux) acende
            # um LED por vez, então "piscar todos" nunca é pedido.
            acoes = []
            if ctx.slot is not None:
                acoes.append(Acao("led", {"slot": ctx.slot, "estado": "pisca"}))
            acoes += [
                Acao("tela", {"chave": "gaveta_fora_de_horario"}),
                Acao("registrar", {"tipo": "gaveta_fora_de_horario"}),
            ]
            return Fase.AGUARDANDO, acoes, tent
        if evento == "gaveta_fechada" and ctx.slot is not None:
            return Fase.AGUARDANDO, [Acao("apagar_led", {"slot": ctx.slot})], tent
        return fase, [], tent

    if fase == Fase.ALARME:
        if evento == "gaveta_aberta":
            return Fase.AGUARDANDO_DETECCAO, [
                Acao("parar_buzzer"),
                Acao("tela", {"chave": "consuma_e_detectar"}),
            ], tent
        if evento == "timeout_alarme":
            nova_fase, acoes = _alarme_tentativa(ctx, config, tent)
            return nova_fase, acoes, tent + 1
        return fase, [], tent

    if fase == Fase.AGUARDANDO_DETECCAO:
        if evento == "liberar_proximo":
            slot = ctx.slot_retorno if ctx.slot_retorno is not None else ctx.slot
            return Fase.AGUARDANDO_RETORNO, [
                Acao("registrar", {"tipo": "dose_tomada"}),
                Acao("led", {"slot": slot, "estado": "pisca"}),
                Acao("tela", {"chave": "devolva_slot", "slot": slot}),
            ], tent
        # `slot_ausente` só identifica o slot de devolução; o coordenador
        # persiste o valor e a dose continua aguardando a liberação manual.
        return fase, [], tent

    if fase in (Fase.AGUARDANDO_RETORNO, Fase.RETORNO_PENDENTE):
        slot = ctx.slot_retorno if ctx.slot_retorno is not None else ctx.slot
        if evento == "retorno_ok":
            return Fase.CONCLUIDA, [
                Acao("registrar", {"tipo": "dose_concluida"}),
                Acao("tela", {"chave": "tudo_certo", "proxima": ctx.proxima_dose}),
                Acao("apagar_led", {"slot": slot}),
            ], tent
        if fase == Fase.AGUARDANDO_RETORNO and evento == "timeout_retorno":
            return Fase.RETORNO_PENDENTE, [
                Acao("buzzer", {"padrao": "retorno"}),
                Acao("led", {"slot": slot, "estado": "pisca"}),
                Acao("tela", {"chave": "aviso_retorno", "slot": slot}),
            ], tent
        if fase == Fase.RETORNO_PENDENTE and evento == "limite_retorno_excedido":
            return Fase.RETORNO_PENDENTE, [
                Acao("notificar", {"motivo": "nao_devolvido"}),
            ], tent
        return fase, [], tent

    return fase, [], tent