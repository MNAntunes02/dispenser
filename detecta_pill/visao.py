"""Contagem de detecções e saída NDJSON para a UI (detecção de consumo).

Módulo **puro**: não importa cv2, picamera2 nem ultralytics. Assim pode ser
testado fora do Raspberry Pi (a parte pesada fica nos scripts de câmera) e é a
fonte única do formato lido pela UI Flutter (`ui/lib/src/visao.dart`).

Contrato com a UI: uma linha JSON por frame processado, sempre com as chaves
`pill` e `no_pill` (0 quando ausentes), terminada em newline:

    {"pill": 3, "no_pill": 1}

Com `--preview`, a linha ganha a chave `frame`: um JPEG anotado (caixas
desenhadas) em base64, usado pela UI para o preview ao vivo do passo 4:

    {"pill": 3, "no_pill": 1, "frame": "/9j/4AAQ..."}

A UI confirma o consumo (passo 4) quando a mesma leitura se repete por N
frames e há ao menos um `pill` — ver `ui/lib/src/visao.dart`.
"""

from __future__ import annotations

import json
from typing import Callable, Iterable

#: Classes que a UI entende (o modelo `best.pt` é treinado em pill/no_pill).
CLASSES = ("pill", "no_pill")


def contar_classes(
    deteccoes: Iterable[tuple],
    nome_da_classe: Callable[[object], str],
) -> dict[str, int]:
    """Conta quantas detecções há de cada classe conhecida.

    `deteccoes` é a lista produzida pelo script de câmera: cada item tem o id
    da classe no índice 4 (formato `x1,y1,x2,y2,classe_id,conf`). `nome_da_classe`
    traduz o id para o nome ("pill"/"no_pill"). Classes fora de `CLASSES` são
    ignoradas; o resultado sempre traz as duas chaves (0 quando não há).
    """
    contagem = {classe: 0 for classe in CLASSES}
    for deteccao in deteccoes:
        nome = nome_da_classe(deteccao[4])
        if nome in contagem:
            contagem[nome] += 1
    return contagem


def linha_ndjson(
    contagem: dict[str, int], quadro: str | None = None, *, foto: bool = False
) -> str:
    """Serializa a contagem em uma linha NDJSON (contrato com a UI).

    Garante as duas chaves mesmo quando a detecção não trouxe nenhuma classe
    (a UI usa isso para exigir ao menos um comprimido e não confirmar com a
    câmera ligada sem ler cartela).

    `quadro` é o JPEG anotado já codificado em base64. A chave `frame` só
    aparece quando há quadro — o parser da UI aceita as duas formas.
    """
    linha: dict = {classe: int(contagem.get(classe, 0)) for classe in CLASSES}
    if quadro:
        linha["frame"] = quadro
    if foto:
        # Leitura de foto única (cadastro): a UI usa direto, sem estabilidade.
        linha["foto"] = True
    return json.dumps(linha, ensure_ascii=False)


# --- modo serviço (pré-carregado) -------------------------------------------
#
# O processo sobe junto com a UI, carrega e aquece o modelo uma vez e fica
# esperando comandos em stdin (um JSON por linha):
#
#     {"cmd": "abrir"}   liga o vídeo e emite uma linha por frame (dose)
#     {"cmd": "foto"}    tira uma foto, emite uma linha com "foto": true
#     {"cmd": "fechar"}  desliga o vídeo (a câmera é liberada)
#     {"cmd": "sair"}    encerra o processo (também no EOF do stdin)
#
# Saídas extras no stdout: {"e": "pronto", ...} quando o modelo está aquecido
# e {"e": "erro", "motivo": "..."} quando um comando falha (o serviço segue).

COMANDOS_SERVICO = ("abrir", "foto", "fechar", "sair")


def linha_evento(evento: str, **campos) -> str:
    """Linha NDJSON de evento do serviço (`pronto`, `erro`)."""
    return json.dumps({"e": evento, **campos}, ensure_ascii=False)


def comando_de_linha(linha: str) -> dict | None:
    """Lê um comando do stdin; linha inválida ou desconhecida vira `None`."""
    try:
        msg = json.loads(linha)
    except ValueError:
        return None
    if not isinstance(msg, dict) or msg.get("cmd") not in COMANDOS_SERVICO:
        return None
    return msg


def laco_servico(
    proximo: Callable[[], dict],
    tirar_foto: Callable[[], None],
    transmitir: Callable[[], dict | None],
    ao_erro: Callable[[str, Exception], None],
) -> None:
    """Atende os comandos até `sair`.

    `proximo()` bloqueia até o próximo comando. `transmitir()` roda o vídeo e
    devolve o comando que o interrompeu (`fechar`, `foto`, `sair`) para ser
    tratado aqui. Falha de câmera num comando não derruba o serviço: o modelo
    continua carregado para a próxima tentativa.
    """
    pendente: dict | None = None
    while True:
        msg = pendente or proximo()
        pendente = None
        cmd = msg.get("cmd")
        if cmd == "sair":
            return
        try:
            if cmd == "foto":
                tirar_foto()
            elif cmd == "abrir":
                pendente = transmitir()
        except Exception as erro:  # câmera ocupada, CMA cheio, etc.
            ao_erro(str(cmd), erro)
