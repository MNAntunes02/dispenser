# Dispensador de Medicamentos (Raspberry Pi + Ubuntu)

Sistema complementar ao app Flutter `app-saude/`: na hora da dose, alarme
sonoro + LEDs + tela LCD guiam o usuário a abrir a gaveta, ingerir o
medicamento e devolvê-lo ao slot; sensores confirmam cada etapa; se a dose
não for tomada, repete o alarme e notifica cuidador/app. Inicia sozinho no
boot e funciona offline.

> **Importante**: este projeto é um **auxiliar de adesão** e **não é um
> dispositivo médico certificado**. Não substitui orientação médica nem
> prescrição.

Documentação e estado do projeto: `docs/PROGRESSO.md`, `docs/BOOT.md`,
`docs/DESCOBERTA.md`, `docs/PROTOCOLO.md`, `docs/BLUETOOTH.md`,
`docs/HARDWARE.md` e `docs/decisoes/`.

## Arquitetura

- `dispenser-core` (Python 3): agendador + máquina de estados da dose + sync
  (polling + outbox) + notificador + relógio confiável. É o serviço
  **obrigatório**: dose, alarme e sensores vivem aqui.
- `dispenser-ui` (Flutter Linux/arm64): telas guiadas no LCD HDMI (kiosk).
  Serviço **opcional** — se cair, a dose segue por alarme e LED.
- `dispenser-provision`: pareamento com o app por Bluetooth (Fase 3b). Só
  roda até o aparelho ser pareado.
- Comunicação core ↔ UI: Unix socket com JSON (`/run/dispenser/core.sock`).
- Placa controladora ESP32 (projeto `Controle`): UART (`/dev/serial0`,
  pinos 8/10 da Pi ↔ GPIO16/17 da ESP), um JSON por linha (protocolo no
  README do `Controle` e em `hardware/bridge/bridge_real.py`). Todo acesso
  passa por `HardwareBridge` (real e simulada). `DISPENSER_PONTE=serial|simulada`;
  sem a variável, usa a serial quando `SERIAL_BY_ID` está definido.
- A placa não tem sensor de slot: o LED do slot (achado no estoque pelo nome
  do medicamento) acende na dose e na devolução, e a devolução é dada como
  feita após `DISPENSER_TEMPO_COLOCACAO_S` (60 s) com a gaveta fechada. Só um
  LED acende ou pisca por vez.

## Avisos ao cuidador (Fases 3, 6 e 7)

Dose não tomada, medicamento não devolvido, falha de sensor e **relógio
incorreto** viram documentos em
`UsuarioMedicamento/{paciente}/Notificacoes` (mensagem em pt-BR, com o
medicamento, o horário previsto e o motivo). O `Historico` do app continua
sendo só dose tomada. Os avisos entram numa fila local e saem quando houver
rede — sem rede, o fluxo da dose continua funcionando. Detalhes em
`docs/firestore-integracao.md` e `docs/decisoes/010-*.md`.

## Relógio e fuso (Fase 7)

O Raspberry Pi não tem RTC de fábrica. O core:

- aplica o fuso do paciente (`DISPENSER_TZ`, padrão `America/Sao_Paulo`) para
  a agenda não depender do fuso do SO;
- considera a hora **não confiável** se estiver abaixo de
  `DISPENSER_DATA_MINIMA` (padrão 2024-01-01) ou se saltar mais que
  `DISPENSER_TOLERANCIA_SALTO_S` (padrão 300 s);
- nesse caso **não dispara dose**, mostra aviso na tela e manda **um** aviso
  agregado ao cuidador quando a hora volta;
- ao recuperar, retoma o fluxo: doses mais de `DISPENSER_JANELA_ATRASO_S`
  (padrão 15 min) atrasadas são marcadas como não atendidas em vez de
  disparar alarme fora de hora.

Detalhes em `docs/BOOT.md` e `docs/decisoes/012-*.md`.

## Estrutura

```
core/       núcleo Python (daemon)
ui/         interface Flutter (LCD)
hardware/   ponte de hardware (real/simulada)
rede/       configuração de rede do pareamento
deploy/     systemd, udev, journald, instalador
config/     .env.example (sem segredos)
tests/      testes pytest
docs/       documentação e decisões
```

## Desenvolvimento

```bash
python3 -m venv .venv && .venv/bin/pip install -r core/requirements.txt -r tests/requirements-dev.txt
.venv/bin/python -m pytest          # núcleo
.venv/bin/python -m core.demo       # fluxo completo no simulador
```

A UI roda no dev (x86) com `flutter run` dentro de `ui/`; `flutter test` roda
a UI sobre um canal em memória. A compilação arm64 para o Pi é feita antes da
instalação:

```bash
cd ui && flutter build linux --target-platform linux-arm64
```

### Painel de desenvolvimento (opcional)

Para não precisar de dois terminais, o painel abre uma janela Tkinter que
inicia/para/reinicia o core e a UI Flutter no PC e mostra os logs dos dois:

```bash
.venv/bin/python -m painel
```

- Roda como processos locais, **sem `sudo`** e sem systemd.
- O core usa estado isolado em `dispenser/.run/` (`state.db`, `core.sock`,
  `core.lock`), em vez de `/var/lib/dispenser`.
- A UI roda com `flutter run -d linux` e recebe `DISPENSER_SOCKET` apontando
  para o socket de dev.
- Credenciais de produção (`FIREBASE_*`, `DISPENSER_CREDENTIALS_PATH`) e
  variáveis do systemd (`NOTIFY_SOCKET` etc.) são removidas do ambiente dos
  filhos: o painel é para desenvolvimento.
- A opção **“Agenda de demonstração”** grava uma dose para daqui a 2 minutos
  em `.run/agenda-demo.json`, para exercitar o início do fluxo.
- O quadro **“Simulador de hardware”** injeta os eventos de sensor (abrir e
  fechar a gaveta, retirar e devolver o medicamento do slot escolhido) no core
  pela ponte simulada — assim o fluxo inteiro da dose pode ser percorrido sem
  o aparelho. Só sensores: o OK da dose continua no botão da tela/UI, e com
  hardware real os botões não têm efeito (ADR 015).
- Requer `python3-tk` no Ubuntu (`sudo apt install python3-tk`, se faltar);
  o Tkinter já vem na maioria dos desktops.

### Scripts de CLI de estoque (dev)

Os scripts abaixo falam o protocolo do core pelo socket Unix (padrão em dev:
`.run/core.sock`, alterável com `--socket`). Exigem o `dispenser-core` em
execução (ex.: via `python -m painel`).

**Registrar cartela em um slot** (`painel.registrar`): o core escolhe o maior
slot vazio ao receber a quantidade; a confirmação grava no estoque.

```bash
# 1) Inicia o registro (posiciona a cartela para detecção)
.venv/bin/python -m painel.registrar iniciar [--medicamento "Losartana"] [--dosagem "50mg"]
# --dosagem tem alias --mg

# 2) Informa a quantidade (fallback manual, sem câmera)
.venv/bin/python -m painel.registrar manual --quantidade 10 [--id <registroId>]

# 3) Confirma a colocação no slot indicado pelo core
.venv/bin/python -m painel.registrar confirmar [--id <registroId>]
```

`--id` é opcional em `manual`/`confirmar`: se omitido, vale para o registro em
andamento.

**Excluir ou consumir medicamento de um slot** (`painel.estoque`, ação
administrativa manual, com log e atualização da UI):

```bash
# Esvazia o slot (remove medicamento/dosagem e zera quantidade). Alias: limpar
.venv/bin/python -m painel.estoque excluir --slot 12

# Desconta comprimidos do slot (padrão: 1). Rejeita slot vazio ou quantidade
# insuficiente; se chegar a 0, o slot é esvaziado.
.venv/bin/python -m painel.estoque consumir --slot 12 [--quantidade 1]
```

O consumo manual é distinto da baixa automática por ocorrência no fluxo de dose.

## Instalação no Pi (Fase 7/8)

O instalador **não faz nada por padrão**: sem `--executar`, ele só mostra o
plano. Ele altera o sistema (usuário, venv, units, udev, journald), então
confirme antes de rodar.

```bash
sudo ./deploy/install.sh                # mostra o plano
sudo ./deploy/install.sh --executar     # instala
```

O que ele faz: cria o usuário `dispenser` (sem root) nos grupos `dialout`,
`video`, `input`, `render` e `bluetooth`; monta o venv em `/opt/dispenser`;
cria os wrappers `dispenser-core`, `dispenser-ui` e `dispenser-provision` em
`/usr/local/bin`; instala as três units, o drop-in do journald e a regra udev
da placa; habilita `dispenser-core` (obrigatório) e os demais quando existem.

Depois da instalação:

```bash
sudoedit /etc/dispenser/dispenser.conf   # fuso, socket, caminho da placa
sudo /opt/dispenser/detectar-placa.sh    # nome estável da placa
systemctl status dispenser-core
journalctl -u dispenser-core -f
```

O app faz o pareamento por Bluetooth na primeira vez (`docs/BLUETOOTH.md`); o
core detecta a configuração nova **sem reiniciar** (recarga por SIGHUP ou
pelo mtime do arquivo de provisionamento).

Para remover: `sudo ./deploy/uninstall.sh --executar`. Os dados em
`/var/lib/dispenser` (histórico de adesão e fila de eventos) **só são
apagados** com `--apagar-dados`.

Detalhes de operação, diagnóstico e queda de energia: `docs/BOOT.md`.

## Configuração

`config/.env.example` é instalado em `/etc/dispenser/dispenser.conf`
(permissão 640, grupo `dispenser`) e é o único arquivo de configuração
versãoado. Segredos (credenciais do backend) ficam em arquivo próprio com
permissão 600, **fora** do repositório — nunca versione tokens ou
`google-services.json`.

SCRIPT:
 cd ~/Desktop/dispenser
mkdir -p .run
sed -i "s#/home/alissonantunes/Projetos/OptiBlister/dispenser#$PWD#g" .env
grep -E "LOCK_PATH|DB_PATH|SOCKET|CREDENTIALS_PATH" .env   # devem apontar para /home/pi/...
set -a; source .env; set +a
python -m core.dispenser_main
