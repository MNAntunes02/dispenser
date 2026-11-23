"""Entrypoint do dispenser-core (executável `dispenser-core`).

Monta Config + banco + coordenador + ponte e roda o loop de `tick`.
Fase 3: com credencial própria configurada, a agenda vem da nuvem (Firestore)
via `Sincronizador` + `FonteAgendaLocal`; sem ela, mantém `DISPENSER_AGENDA_JSON`
(demonstração). A ponte com a placa é escolhida por `_montar_ponte`
(`DISPENSER_PONTE`/`SERIAL_BY_ID`): UART com a ESP32 ou simulada no dev.

Fase 7 (boot e robustez) acrescenta o que o sistema operacional exige:
- **fuso do paciente** aplicado no processo (`core/relogio.py`): a agenda não
  pode depender do fuso do SO;
- **instância única** por `flock`: dois cores no mesmo banco disparariam alarmes
  fora de hora;
- **watchdog** para o systemd (`core/saude.py`): se o loop travar, o systemd
  reinicia o processo;
- **recarga do provisionamento**: o app pareia por Bluetooth depois que o core
  já está no ar; com `SIGHUP` (ou com o arquivo de configuração aparecendo) o
  core passa a sincronizar sem precisar reiniciar.
"""

from __future__ import annotations

import json
import os
import signal
import sys
import time
from pathlib import Path

from core.armazenamento import Database
from core.config import Config
from core.coordenador import AgendaMemo, Coordenador, PublicadorLog
from core.instancia import JaExisteInstancia, TravaDeInstancia
from core.relogio import aplicar_fuso_com_padrao
from core.saude import NotificadorSaude
from core.servidor_ui import ServidorUI
from core.sync import FonteAgendaLocal, Sincronizador
from core.transporte import TransporteFirestore
from hardware.bridge.bridge_real import PonteSerial
from hardware.bridge.bridge_simulada import PonteSimulada
from hardware.bridge.hardware_bridge import HardwareBridge

PADRAO_ESTADO = Path("/var/lib/dispenser/state.db")
PADRAO_ENV = Path("/var/lib/dispenser/dispenser.env")
PADRAO_SOCKET = Path("/run/dispenser/core.sock")

#: Código de saída quando outro core já está rodando (systemdRestart=on-failure
#: não entra em laço; o log do journald mostra a causa).
SAIDA_INSTANCIA_DUPLICADA = 3


def _log(mensagem: str) -> None:
    print(f"dispenser-core: {mensagem}", flush=True)


def _erro(mensagem: str) -> None:
    print(f"dispenser-core: {mensagem}", file=sys.stderr, flush=True)


def _carregar_env_arquivo(forcar: bool = False) -> list[str]:
    """Sobe para o ambiente as variáveis provisionadas via Bluetooth (Fase 3b).

    O arquivo (permissão 600) contém FIREBASE_PROJECT_ID,
    DISPENSER_FIREBASE_API_KEY e DISPENSER_USER_ID.

    No boot (`forcar=False`) o ambiente do systemd tem precedência, para o
    instalador poder sobrepor valores numa emergência sem editar o arquivo.

    Na recarga por SIGHUP (`forcar=True`) o arquivo vence: ele foi reescrito
    pelo provisionamento **depois** do boot, e manter o valor antigo seria
    deixar o aparelho apontando para um backend que o paciente não usa mais.
    Sem estado global entre chamadas — quem chama decide o precedente.

    Devolve as chaves efetivamente alteradas, para o chamador saber se precisa
    reconstruir transporte/agenda.
    """
    caminho = Path(os.environ.get("DISPENSER_ENV_PATH", str(PADRAO_ENV)))
    try:
        linhas = caminho.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    alteradas: list[str] = []
    for linha in linhas:
        linha = linha.strip()
        if not linha or linha.startswith("#") or "=" not in linha:
            continue
        chave, valor = linha.split("=", 1)
        chave = chave.strip()
        valor = valor.strip()
        if not forcar and chave in os.environ:
            continue  # precedência do ambiente do systemd
        if os.environ.get(chave) == valor:
            continue
        os.environ[chave] = valor
        alteradas.append(chave)
    return alteradas


def _mtime_env() -> float | None:
    """Última alteração do arquivo de provisionamento (para saber se mudou)."""
    caminho = Path(os.environ.get("DISPENSER_ENV_PATH", str(PADRAO_ENV)))
    try:
        return caminho.stat().st_mtime
    except OSError:
        return None


#: Chaves do arquivo de provisionamento que exigem refazer o transporte.
_CHAVES_CRITICAS = (
    "FIREBASE_PROJECT_ID",
    "DISPENSER_USER_ID",
    "DISPENSER_FIREBASE_API_KEY",
    "DISPENSER_CREDENTIALS_PATH",
    "DISPENSER_ID",
)


def _agenda_inicial() -> list[dict]:
    caminho = os.environ.get("DISPENSER_AGENDA_JSON")
    if not caminho:
        return []
    try:
        with open(caminho, encoding="utf-8") as fh:
            dados = json.load(fh)
    except (OSError, ValueError) as erro:
        _erro(f"agenda de demonstração inválida: {erro}")
        return []
    return dados if isinstance(dados, list) else [dados]


def _ler_credenciais(caminho: Path) -> dict | None:
    try:
        with open(caminho, encoding="utf-8") as fh:
            dados = json.load(fh)
    except (OSError, ValueError) as erro:
        _erro(f"credencial inválida em {caminho}: {erro}")
        return None
    email, senha = dados.get("email"), dados.get("senha")
    if not email or not senha:
        _erro("credencial sem email/senha")
        return None
    uid = dados.get("uid")
    return {
        "email": email,
        "senha": senha,
        "dispenser_id": uid if isinstance(uid, str) else "",
    }


def _transporte_de_env() -> dict | None:
    """Monta a configuração do transporte se a Fase 3 estiver presente."""
    projeto = os.environ.get("FIREBASE_PROJECT_ID")
    usuario_id = os.environ.get("DISPENSER_USER_ID")
    api_key = os.environ.get("DISPENSER_FIREBASE_API_KEY")
    caminho = os.environ.get("DISPENSER_CREDENTIALS_PATH")
    if not (projeto and usuario_id and api_key and caminho):
        return None
    credencial = _ler_credenciais(Path(caminho))
    if credencial is None:
        return None
    dispenser_id = (os.environ.get("DISPENSER_ID") or "").strip() or credencial.get(
        "dispenser_id", ""
    )
    if not dispenser_id:
        # Agenda/histórico continuam funcionando; só a ponte com o app fica
        # indisponível até o uid do dispensador ser anotado na credencial.
        _erro("credencial sem uid do dispensador: ponte com o app desativada")
    return {
        "projeto": projeto,
        "usuario_id": usuario_id,
        "api_key": api_key,
        **credencial,
        "dispenser_id": dispenser_id,
    }


def _subir_servidor_ui(coord: Coordenador) -> ServidorUI | None:
    """Sobe o socket da UI (Fase 5). Sem socket, o core segue funcionando.

    A UI é opcional por desenho: o paciente pode tomar a dose guiado só pelo
    alarme/LEDs, e uma UI quebrada nunca impede o fluxo de dose.
    """
    caminho = Path(os.environ.get("DISPENSER_SOCKET", str(PADRAO_SOCKET)))
    servidor = ServidorUI(
        caminho,
        retrato=coord.retrato_cache,
        intervalo_health_s=float(os.environ.get("DISPENSER_UI_HEALTH_S", "2")),
    )
    # O retrato é preso **antes** de o socket aceitar conexões: a thread do
    # socket não pode calculá-lo (tocaria o SQLite) e uma UI que conectasse
    # nesse instante ficaria sem tela até o próximo estado.
    coord.definir_publicador_ui(servidor)
    coord.definir_ui(servidor)
    try:
        servidor.iniciar()
    except (OSError, RuntimeError) as erro:
        _erro(
            f"UI não disponível em {caminho}: {erro}. "
            "A tela não receberá dados até o socket ser liberado "
            "(pgrep -af core.dispenser_main)."
        )
        coord.definir_publicador_ui(PublicadorLog())
        coord.definir_ui(None)
        return None
    return servidor


def _montar_agenda(db: Database) -> tuple[object, Sincronizador | None]:
    """Escolhe a fonte da agenda: nuvem provisionada ou agenda de demonstração."""
    transporte_cfg = _transporte_de_env()
    if transporte_cfg is None:
        return AgendaMemo(_agenda_inicial()), None
    return FonteAgendaLocal(db), Sincronizador(
        db, TransporteFirestore(**transporte_cfg)
    )


def _aplicar_provisionamento(
    coord: Coordenador, db: Database, ponte: dict | None = None
) -> bool:
    """Relê o arquivo provisionado e passa a agenda a vir da nuvem.

    Não derruba a dose em andamento: só troca a fonte das próximas
    ocorrências. Se o pareamento ainda estiver incompleto, mantém a fonte atual
    — trocar a agenda de uma que funciona por uma vazia seria pior que esperar.
    """
    alteradas = _carregar_env_arquivo(forcar=True)
    db.purgar_logs()
    if not any(chave in alteradas for chave in _CHAVES_CRITICAS):
        _log("provisionamento sem mudança relevante; mantendo a agenda")
        return False
    fonte, sincronizador = _montar_agenda(db)
    if sincronizador is None:
        _erro("provisionamento ainda incompleto; mantendo a agenda anterior")
        return False
    coord.definir_agenda_fonte(fonte)
    coord.definir_envio_outbox(sincronizador.enviar_item)
    # O loop principal guarda o transporte num holder: sem isto o SIGHUP trocava
    # a agenda, mas a ponte com o app continuava com o dispenser_id antigo.
    if ponte is not None:
        ponte["sincronizador"] = sincronizador
    _log("provisionamento aplicado: agenda e ponte via Firestore")
    return True


def main() -> None:
    trava = TravaDeInstancia(os.environ.get("DISPENSER_LOCK_PATH") or None)
    try:
        trava.adquirir()
    except JaExisteInstancia as erro:
        _erro(str(erro))
        raise SystemExit(SAIDA_INSTANCIA_DUPLICADA)

    try:
        _rodar()
    finally:
        trava.liberar()


def _montar_ponte() -> HardwareBridge:
    """Escolhe a ponte com a placa.

    `DISPENSER_PONTE=serial` usa a ESP32 pela UART em `SERIAL_BY_ID`
    (padrão `/dev/serial0`, a UART dos pinos 8/10 da Pi);
    `DISPENSER_PONTE=simulada` força o simulador. Sem `DISPENSER_PONTE`,
    usa a serial quando `SERIAL_BY_ID` está definido (instalação na Pi) e a
    simulada caso contrário (desenvolvimento/painel).
    """
    modo = (os.environ.get("DISPENSER_PONTE") or "").strip().lower()
    porta = (os.environ.get("SERIAL_BY_ID") or "").strip()
    if not modo:
        modo = "serial" if porta else "simulada"
    if modo == "serial":
        porta = porta or "/dev/serial0"
        try:
            baud = int(os.environ.get("DISPENSER_SERIAL_BAUD") or 115200)
        except ValueError:
            baud = 115200
        _log(f"ponte serial com a placa em {porta} ({baud} baud)")
        return PonteSerial(porta, baud)
    if modo != "simulada":
        _erro(f"DISPENSER_PONTE desconhecida ({modo!r}); usando a simulada")
    _log("ponte de hardware simulada")
    return PonteSimulada()


def _rodar() -> None:
    _carregar_env_arquivo()
    config = Config.de_env()
    fuso, fuso_ok = aplicar_fuso_com_padrao(config.fuso)
    if not fuso_ok:
        _erro(f"fuso configurado inválido; usando {fuso}")
    _log(f"iniciado (fuso {fuso})")

    caminho_db = Path(os.environ.get("DISPENSER_DB_PATH", str(PADRAO_ESTADO)))
    db = Database(caminho_db, retencao_log_dias=config.retencao_log_dias)
    db.conectar()
    removidos = db.purgar_logs()
    if removidos:
        _log(f"trilha local: {removidos} registros antigos removidos")

    fonte_agenda, sincronizador = _montar_agenda(db)
    # Holder: o SIGHUP troca o transporte dentro dele e o loop sempre lê daqui.
    ponte = {"sincronizador": sincronizador}
    if sincronizador is None:
        _log("ponte simulada; sem backend (aguardando provisionamento)")
    else:
        _log("ponte ativa; agenda e comandos via Firestore")
        try:
            descartados = sincronizador.descartar_comandos_antigos()
            if descartados:
                _log(f"comandos antigos cancelados no boot: {descartados}")
        except Exception as erro:  # falha de rede não impede o boot
            _erro(f"limpeza de comandos antigos falhou: {erro}")
    coord = Coordenador(
        config,
        db,
        fonte_agenda,
        _montar_ponte(),
        publicador_ui=PublicadorLog(),
    )
    coord.conectar()
    if sincronizador is not None:
        # Só existe entrega com o provisionamento feito; sem ele a outbox
        # acumula e é enviada assim que o app parear.
        coord.definir_envio_outbox(sincronizador.enviar_item)
    servidor = _subir_servidor_ui(coord)
    if servidor is not None:
        _log(f"UI em {servidor.caminho}")

    saude = NotificadorSaude(
        intervalo_s=float(os.environ.get("DISPENSER_WATCHDOG_S", "15")),
        ao_falhar=lambda motivo: _erro(f"watchdog indisponível ({motivo}); seguindo"),
    )
    saude.iniciar("core no ar")

    parar = False
    recarregar = False

    def _finaliza(sinal, _quadro):
        nonlocal parar
        parar = True

    def _recarrega(sinal, _quadro):
        # O app acabou de parear por Bluetooth: lê a configuração nova sem
        # derrubar a dose em andamento.
        nonlocal recarregar
        recarregar = True

    signal.signal(signal.SIGTERM, _finaliza)
    signal.signal(signal.SIGINT, _finaliza)
    signal.signal(signal.SIGHUP, _recarrega)

    def executar_comando(cmd: dict) -> tuple[bool, str]:
        """Executa a intenção do app na thread do core e devolve o motivo."""
        ok = coord.entrada_ui(
            {
                "v": 1,
                "type": "comando",
                "cmd": str(cmd.get("tipo") or ""),
                "args": cmd.get("args") or {},
            }
        )
        return bool(ok), "" if ok else coord.motivo_ui()

    ultimo_sync = 0.0
    #: Último `Registro/estado` publicado. A contagem do cadastro pode vir da
    #: câmera (UI do dispensador), sem comando do app: publicar na mudança
    #: faz o app avançar na hora, em vez de esperar o ciclo de sync.
    ultimo_registro: dict | None = None
    mtime_env = _mtime_env()
    try:
        while not parar:
            coord.tick()
            coord.tentar_envio()
            agora = time.monotonic()
            sincronizador = ponte["sincronizador"]
            if sincronizador is not None:
                # Cadastro guiado pelo app: comandos são executados na thread
                # do core, que continua sendo a única fonte de decisão.
                try:
                    sincronizador.atender_dispositivo(
                        executar_comando,
                        coord.retrato_estoque(),
                        coord.retrato_registro(),
                        saude={"ativa": True},
                    )
                except Exception as erro:  # rede não pode travar a dose
                    _erro(f"ponte com o app falhou: {erro}")
                registro_atual = coord.retrato_registro()
                if registro_atual != ultimo_registro and sincronizador.publicar_registro(
                    registro_atual
                ):
                    ultimo_registro = registro_atual
            if sincronizador is not None and agora - ultimo_sync >= config.intervalo_sync_s:
                ultimo_sync = agora
                try:
                    sincronizador.ciclo(
                        estoque=coord.retrato_estoque(),
                        registro=coord.retrato_registro(),
                        saude={"ativa": True},
                    )
                except Exception as erro:  # rede: a fila fica pendente
                    _erro(f"sync falhou: {erro}")
            if recarregar or _mtime_env() != mtime_env:
                recarregar = False
                mtime_env = _mtime_env()
                _aplicar_provisionamento(coord, db, ponte)
            else:
                db.purgar_logs()
            saude.pulso()
            if servidor is not None:
                # Dorme até a UI mandar algo (botão) ou passar o tick.
                servidor.aguardar_proxima(config.tick_s)
            else:
                time.sleep(config.tick_s)
    finally:
        saude.parar("encerrando")
        saude.fechar()
        if servidor is not None:
            servidor.parar()
        coord.finalizar()
        _log("encerrado")


if __name__ == "__main__":
    main()
