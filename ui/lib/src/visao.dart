/// Detecção de consumo do passo 2 (câmera + YOLO via subprocesso Python).
///
/// Regra de segurança do paciente (ADR 009/017): a UI **não decide** a dose.
/// A câmera é apoio visual do operador; quando a leitura fica estável, a UI
/// apenas mostra o status "aguardando liberação". Quem confirma o consumo é o
/// painel/CLI, por um comando explícito ao core.
///
/// A inferência (picamera2 + YOLO) roda em Python (`detecta_pill/`), iniciado
/// como subprocesso só durante o passo 2. Ele imprime uma linha NDJSON por
/// frame (`{"pill":N,"no_pill":M}`); a estabilidade é decidida aqui em Dart
/// (ver [EstabilidadeLeitura]).
library;

import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'dart:typed_data';

/// Uma leitura da câmera: quantos `pill` e `no_pill` foram detectados.
///
/// [quadro] é o JPEG anotado do preview (quando `--preview` está ligado). Ele
/// **não** entra na igualdade: a estabilidade depende só da contagem, e cada
/// frame novo invalidaria a janela.
class Leitura {
  const Leitura(this.pill, this.noPill, {this.quadro, this.foto = false});

  final int pill;
  final int noPill;
  final Uint8List? quadro;

  /// Leitura de foto única (cadastro): vale sozinha, sem janela de estabilidade.
  final bool foto;

  @override
  bool operator ==(Object other) =>
      other is Leitura && other.pill == pill && other.noPill == noPill;

  @override
  int get hashCode => Object.hash(pill, noPill);

  @override
  String toString() =>
      'Leitura(pill: $pill, noPill: $noPill, quadro: ${quadro?.length ?? 0}B)';
}

/// Lê uma linha NDJSON do detector. Devolve `null` se a linha for inválida
/// (ruído do processo não pode virar leitura de câmera).
Leitura? leituraDeLinha(String linha) {
  final texto = linha.trim();
  if (texto.isEmpty) return null;
  final Object? bruto;
  try {
    bruto = jsonDecode(texto);
  } on FormatException {
    return null;
  }
  if (bruto is! Map) return null;
  final pill = bruto['pill'];
  final noPill = bruto['no_pill'];
  if (pill is! int || noPill is! int) return null;
  return Leitura(
    pill,
    noPill,
    quadro: _decodificarQuadro(bruto['frame']),
    foto: bruto['foto'] == true,
  );
}

/// Decodifica o JPEG em base64 do preview. Frame inválido não invalida a
/// leitura: a contagem continua valendo e o preview simplesmente não aparece.
Uint8List? _decodificarQuadro(Object? bruto) {
  if (bruto is! String || bruto.isEmpty) return null;
  try {
    final bytes = base64Decode(bruto);
    return bytes.isEmpty ? null : bytes;
  } on FormatException {
    return null;
  }
}

/// Regra de estabilidade da detecção de consumo.
///
/// Avisa quando a **mesma** leitura se repete por [frames] quadros seguidos.
///
/// Com [minPilulas] > 0, leituras abaixo do mínimo zeram a janela (evita
/// avisar com a câmera ligada sem ler nenhuma cartela). O fluxo novo usa o
/// padrão 0: qualquer leitura estável é suficiente para o operador decidir.
class EstabilidadeLeitura {
  EstabilidadeLeitura({this.frames = 30, this.minPilulas = 0})
    : assert(frames > 0),
      assert(minPilulas >= 0);

  final int frames;
  final int minPilulas;

  final List<Leitura> _janela = <Leitura>[];

  /// Reinicia a janela (nova tentativa de leitura).
  void reiniciar() => _janela.clear();

  /// Registra uma leitura. Devolve `true` no instante em que a condição é
  /// atingida — e reinicia a janela para não repetir o aviso.
  bool registrar(Leitura leitura) {
    if (leitura.pill < minPilulas) {
      _janela.clear();
      return false;
    }
    if (_janela.isNotEmpty && _janela.last != leitura) {
      _janela.clear();
    }
    _janela.add(leitura);
    if (_janela.length >= frames) {
      _janela.clear();
      return true;
    }
    return false;
  }
}

/// Configuração da detecção, lida do ambiente (`DISPENSER_VISAO_*`).
class ConfiguracaoVisao {
  const ConfiguracaoVisao({
    required this.ativo,
    required this.python,
    required this.script,
    required this.modelo,
    required this.camera,
    required this.conf,
    required this.frames,
    required this.minPilulas,
    this.preview = true,
    this.previewFps = 5,
    this.largura = larguraPadrao,
    this.altura = alturaPadrao,
    this.maxTentativas = 5,
    this.esperaNovaTentativa = const Duration(seconds: 3),
  });

  /// Resolução de captura padrão: sensor IMX219 inteiro (3280x2464).
  static const int larguraPadrao = 3280;
  static const int alturaPadrao = 2464;

  final bool ativo;
  final String python;
  final String script;
  final String modelo;
  final int camera;
  final double conf;
  final int frames;
  final int minPilulas;

  /// Pede o JPEG anotado junto do NDJSON (preview ao vivo do passo 2).
  final bool preview;

  /// Quadros de preview por segundo (0 = todo frame).
  final double previewFps;

  /// Resolução de captura passada ao script (`--largura`/`--altura`).
  final int largura;
  final int altura;

  /// Quantas vezes seguidas a câmera é reaberta quando o processo cai antes
  /// do primeiro frame (CMA ocupado, câmera ainda presa por outro processo).
  final int maxTentativas;
  final Duration esperaNovaTentativa;

  /// Lê `DISPENSER_VISAO_*` do ambiente. Sem `DISPENSER_VISAO_SCRIPT` a
  /// detecção fica desligada; a liberação manual continua disponível.
  factory ConfiguracaoVisao.doAmbiente(Map<String, String> ambiente) {
    final script = (ambiente['DISPENSER_VISAO_SCRIPT'] ?? '').trim();
    final ligada =
        _bool(ambiente['DISPENSER_VISAO_ATIVA']) ?? script.isNotEmpty;
    return ConfiguracaoVisao(
      ativo: ligada && script.isNotEmpty,
      python: (ambiente['DISPENSER_VISAO_PYTHON'] ?? 'python3').trim(),
      script: script,
      modelo: (ambiente['DISPENSER_VISAO_MODELO'] ?? 'best_ncnn_model').trim(),
      camera: _int(ambiente['DISPENSER_VISAO_CAMERA']) ?? 0,
      conf: _double(ambiente['DISPENSER_VISAO_CONF']) ?? 0.5,
      frames: _int(ambiente['DISPENSER_VISAO_FRAMES']) ?? 30,
      minPilulas: _int(ambiente['DISPENSER_VISAO_MIN_PILL']) ?? 0,
      preview: _bool(ambiente['DISPENSER_VISAO_PREVIEW']) ?? true,
      previewFps: _double(ambiente['DISPENSER_VISAO_PREVIEW_FPS']) ?? 5,
      largura: _int(ambiente['DISPENSER_VISAO_LARGURA']) ?? larguraPadrao,
      altura: _int(ambiente['DISPENSER_VISAO_ALTURA']) ?? alturaPadrao,
    );
  }
}

bool? _bool(String? valor) {
  final texto = valor?.trim().toLowerCase();
  if (texto == null || texto.isEmpty) return null;
  return const {'1', 'true', 'sim', 'on', 'yes'}.contains(texto);
}

int? _int(String? valor) => int.tryParse((valor ?? '').trim());

/// Log informativo do libcamera/picamera2 (`[0:27:17.0] [2202]  INFO ...`).
final _logLibcamera = RegExp(r'\]\s+(INFO|DEBUG|WARN)\s');

/// Linha do stderr que indica falha de verdade (vai para a tela).
final _linhaDeErro = RegExp(
  r'error|erro|traceback|exception|falh|fail|cannot|could not|nenhuma camera|'
  r'killed|out of memory|no such',
  caseSensitive: false,
);

/// O stderr do script é ruidoso (libcamera, carregamento do modelo). Só o que
/// parece erro vira aviso na tela; o resto fica no log.
bool linhaStderrEhErro(String linha) {
  if (_logLibcamera.hasMatch(linha)) return false;
  return _linhaDeErro.hasMatch(linha);
}

double? _double(String? valor) => double.tryParse((valor ?? '').trim());

/// Fonte de estabilidade da visão. O stream é informativo: a UI mostra o
/// status, mas não confirma a dose (a liberação é do painel/CLI).
abstract class DetectorConsumo {
  /// Emite quando a leitura da câmera ficou estável (status informativo).
  Stream<void> get confirmacoes;

  /// A última leitura estável, com a contagem de comprimidos.
  ///
  /// Usada no registro de cartela: a UI envia a contagem ao core, mas quem
  /// decide o slot e confirma a colocação é o painel/CLI.
  Stream<Leitura> get leituras => const Stream<Leitura>.empty();

  /// Emite o JPEG anotado do preview (vazio quando `preview` está desligado).
  Stream<Uint8List> get quadros;

  /// Mensagens de diagnóstico da câmera (stderr e falhas do subprocesso).
  Stream<String> get avisos => const Stream<String>.empty();

  /// A detecção está ligada e deveria haver uma câmera rodando.
  bool get ativo => false;

  /// Sobe o processo de detecção já com o modelo carregado, sem abrir a
  /// câmera (chamado no boot da UI). Idempotente.
  void preaquecer();

  /// Liga a detecção (chamado ao entrar no passo 2). Idempotente.
  void iniciar();

  /// Tira uma única foto e emite a leitura dela em [leituras] (cadastro).
  void tirarFoto();

  /// Desliga a detecção (ao sair do passo 2 ou cair a conexão).
  void parar();

  Future<void> dispose();
}

/// Detecção desligada: nenhuma leitura estável é produzida.
class DetectorConsumoNulo implements DetectorConsumo {
  const DetectorConsumoNulo();

  @override
  Stream<void> get confirmacoes => const Stream<void>.empty();

  @override
  Stream<Leitura> get leituras => const Stream<Leitura>.empty();

  @override
  Stream<Uint8List> get quadros => const Stream<Uint8List>.empty();

  @override
  Stream<String> get avisos => const Stream<String>.empty();

  @override
  bool get ativo => false;

  @override
  void preaquecer() {}

  @override
  void iniciar() {}

  @override
  void tirarFoto() {}

  @override
  void parar() {}

  @override
  Future<void> dispose() async {}
}

/// Detector controlável para testes (não abre câmera nem processo).
class DetectorConsumoFake implements DetectorConsumo {
  final _controller = StreamController<void>.broadcast();
  final _leiturasController = StreamController<Leitura>.broadcast();
  final _quadrosController = StreamController<Uint8List>.broadcast();
  final _avisosController = StreamController<String>.broadcast();

  int inicios = 0;
  int paradas = 0;
  int fotos = 0;
  int preaquecimentos = 0;
  bool _ligado = false;

  @override
  Stream<void> get confirmacoes => _controller.stream;

  @override
  Stream<Leitura> get leituras => _leiturasController.stream;

  @override
  Stream<Uint8List> get quadros => _quadrosController.stream;

  @override
  Stream<String> get avisos => _avisosController.stream;

  @override
  bool get ativo => _ligado;

  @override
  void preaquecer() => preaquecimentos++;

  @override
  void iniciar() {
    _ligado = true;
    inicios++;
  }

  @override
  void tirarFoto() {
    _ligado = true;
    fotos++;
  }

  @override
  void parar() {
    _ligado = false;
    paradas++;
  }

  /// Simula a câmera com uma leitura estável.
  void confirmar({Leitura leitura = const Leitura(10, 0)}) {
    if (!_controller.isClosed) _controller.add(null);
    if (!_leiturasController.isClosed) _leiturasController.add(leitura);
  }

  /// Simula uma leitura estável sem emitir o status de dose.
  void emitirLeitura(Leitura leitura) {
    if (!_leiturasController.isClosed) _leiturasController.add(leitura);
  }

  /// Simula um quadro do preview ao vivo.
  void emitirQuadro(Uint8List quadro) {
    if (!_quadrosController.isClosed) _quadrosController.add(quadro);
  }

  /// Simula uma falha da câmera.
  void emitirAviso(String aviso) {
    if (!_avisosController.isClosed) _avisosController.add(aviso);
  }

  @override
  Future<void> dispose() async {
    await _controller.close();
    await _leiturasController.close();
    await _quadrosController.close();
    await _avisosController.close();
  }
}

/// Detector real: um processo Python **pré-carregado** (`--servico`).
///
/// O processo sobe no boot da UI ([preaquecer]), importa o YOLO e faz a 1ª
/// inferência (que é quando o NCNN realmente carrega) uma única vez. Depois
/// fica esperando comandos no stdin: `abrir` (vídeo, passo da dose), `foto`
/// (foto única, cadastro) e `fechar`. Abrir a câmera passa a custar só o
/// tempo do libcamera, em vez de ~1 min por vez no Pi 3.
///
/// Se o processo cair, ele é reaberto sozinho; o comando em andamento é
/// reenviado quando a nova instância sobe.
class DetectorConsumoProcesso implements DetectorConsumo {
  DetectorConsumoProcesso(this.config, {EstabilidadeLeitura? estabilidade})
    : _estabilidade =
          estabilidade ??
          EstabilidadeLeitura(
            frames: config.frames,
            minPilulas: config.minPilulas,
          );

  final ConfiguracaoVisao config;
  final EstabilidadeLeitura _estabilidade;
  final _controller = StreamController<void>.broadcast();
  final _leiturasController = StreamController<Leitura>.broadcast();
  final _quadrosController = StreamController<Uint8List>.broadcast();
  final _avisosController = StreamController<String>.broadcast();
  final _ultimosErros = <String>[];

  Process? _processo;
  StreamSubscription<String>? _linhas;
  Timer? _novaTentativa;
  int _tentativas = 0;
  bool _pronto = false;
  bool _recebeuFrame = false;
  bool _encerrado = false;
  DateTime? _pedidoEm;

  /// Comando em andamento (`abrir`/`foto`), ou `null` com a câmera desligada.
  String? _modo;

  @override
  Stream<void> get confirmacoes => _controller.stream;

  @override
  Stream<Leitura> get leituras => _leiturasController.stream;

  @override
  Stream<Uint8List> get quadros => _quadrosController.stream;

  @override
  Stream<String> get avisos => _avisosController.stream;

  @override
  bool get ativo => _modo != null && config.ativo;

  /// Modelo carregado e aquecido no processo atual.
  bool get pronto => _pronto;

  @override
  void preaquecer() {
    if (!config.ativo || _encerrado) return;
    _garantirProcesso();
  }

  @override
  void iniciar() {
    if (!config.ativo || _modo == 'abrir') return;
    _pedir('abrir');
  }

  @override
  void tirarFoto() {
    if (!config.ativo) return;
    _pedir('foto');
  }

  void _pedir(String modo) {
    _modo = modo;
    _pedidoEm = DateTime.now();
    _recebeuFrame = false;
    _ultimosErros.clear();
    _estabilidade.reiniciar();
    if (_processo == null) {
      _tentativas = 0;
      _garantirProcesso(); // o comando sai quando o processo subir
    } else {
      _enviar(modo);
    }
  }

  @override
  void parar() {
    final estava = _modo;
    _modo = null;
    _estabilidade.reiniciar();
    if (estava == 'abrir') _enviar('fechar');
  }

  void _enviar(String cmd) {
    final processo = _processo;
    if (processo == null) return;
    try {
      processo.stdin.writeln(jsonEncode({'cmd': cmd}));
    } catch (erro) {
      _registrarLog('falha ao enviar $cmd: $erro');
    }
  }

  void _registrarLog(String mensagem) {
    final texto = _resumir(mensagem);
    if (texto.isEmpty) return;
    stderr.writeln('[visao] $texto');
  }

  void _registrarAviso(String mensagem) {
    final texto = _resumir(mensagem);
    if (texto.isEmpty) return;
    _registrarLog(texto);
    // Sem câmera pedida, falha do processo de fundo não aparece na tela.
    if (_modo != null && !_avisosController.isClosed) {
      _avisosController.add(texto);
    }
  }

  void _guardarErro(String linha) {
    final texto = _resumir(linha);
    if (texto.isEmpty) return;
    _ultimosErros.add(texto);
    if (_ultimosErros.length > 8) _ultimosErros.removeAt(0);
  }

  bool _subindo = false;

  void _garantirProcesso() {
    if (_processo != null || _subindo || _encerrado) return;
    _subindo = true;
    unawaited(_iniciarProcesso().whenComplete(() => _subindo = false));
  }

  Future<void> _iniciarProcesso() async {
    _tentativas++;
    _pronto = false;
    _registrarLog(
      'iniciando ${config.script} --servico (camera=${config.camera}, '
      '${config.largura}x${config.altura}, modelo=${config.modelo}, '
      'tentativa $_tentativas)',
    );
    final inicio = DateTime.now();
    try {
      final processo = await Process.start(config.python, <String>[
        config.script,
        '--modelo',
        config.modelo,
        '--camera',
        '${config.camera}',
        '--largura',
        '${config.largura}',
        '--altura',
        '${config.altura}',
        '--conf',
        '${config.conf}',
        '--ndjson',
        if (config.preview) ...[
          '--preview',
          '--preview-fps',
          '${config.previewFps}',
        ],
        '--servico',
      ]);
      if (_encerrado) {
        processo.kill();
        return;
      }
      _processo = processo;
      // Processo que morreu com o pipe aberto: o erro de escrita (EPIPE) sai
      // no `done` do stdin. Sem isto ele vira exceção não tratada na UI.
      unawaited(
        processo.stdin.done.then<void>((_) {}, onError: (Object erro) {
          _registrarLog('stdin da detecção fechado: $erro');
        }),
      );
      _registrarLog('processo de detecção iniciado (pid ${processo.pid})');
      _linhas = processo.stdout
          .transform(utf8.decoder)
          .transform(const LineSplitter())
          .listen((linha) => _tratarLinha(linha, inicio));
      processo.stderr
          .transform(utf8.decoder)
          .transform(const LineSplitter())
          .listen((linha) {
            if (linhaStderrEhErro(linha)) {
              _guardarErro(linha);
              _registrarAviso('stderr: $linha');
            } else {
              _registrarLog(linha);
            }
          });
      // Comando pedido antes de o processo existir: vai para o buffer do
      // stdin e é lido assim que o modelo terminar de aquecer.
      final modo = _modo;
      if (modo != null) _enviar(modo);
      unawaited(
        processo.exitCode.then((codigo) {
          if (!identical(_processo, processo)) return;
          _processo = null;
          _linhas = null;
          _pronto = false;
          if (_encerrado) return;
          final ultimo = _ultimosErros.isEmpty
              ? ''
              : ' — ${_ultimosErros.last}';
          _agendarNovaTentativa('detecção encerrou (código $codigo)$ultimo');
        }),
      );
    } on ProcessException catch (erro) {
      // Sem câmera/script: o status mostra a falha; a liberação manual segue.
      _processo = null;
      _registrarAviso('não foi possível iniciar a câmera: ${erro.message}');
    }
  }

  /// Reabre o processo se ele cair. Cair depois de já ter funcionado zera a
  /// contagem (é uma falha nova); caindo seguido sem nunca ficar pronto, para
  /// em `maxTentativas` e deixa o aviso na tela (um novo pedido tenta de novo).
  void _agendarNovaTentativa(String motivo) {
    if (_pronto || _recebeuFrame) _tentativas = 0;
    if (_tentativas >= config.maxTentativas) {
      _registrarAviso('$motivo; a câmera não abriu após $_tentativas tentativas');
      return;
    }
    _registrarAviso(
      '$motivo; abrindo de novo (tentativa ${_tentativas + 1} de ${config.maxTentativas})',
    );
    _novaTentativa?.cancel();
    _novaTentativa = Timer(config.esperaNovaTentativa, () {
      _novaTentativa = null;
      _garantirProcesso();
    });
  }

  void _tratarLinha(String linha, DateTime inicioProcesso) {
    final texto = linha.trim();
    if (texto.startsWith('{"e"')) {
      _tratarEvento(texto, inicioProcesso);
      return;
    }
    final leitura = leituraDeLinha(linha);
    if (leitura == null) {
      if (texto.isNotEmpty && !texto.startsWith('{')) _registrarLog(texto);
      return;
    }
    // Frame que chegou depois do `fechar` (ou foto já entregue): descarta.
    final modo = _modo;
    if (modo == null) return;
    if (!_recebeuFrame) {
      _recebeuFrame = true;
      final espera = _pedidoEm == null
          ? 0
          : DateTime.now().difference(_pedidoEm!).inMilliseconds / 1000;
      _registrarLog(
        'primeira imagem da câmera após ${espera.toStringAsFixed(1)}s'
        '${leitura.foto ? ' (foto)' : ''}',
      );
    }
    final quadro = leitura.quadro;
    if (quadro != null && !_quadrosController.isClosed) {
      _quadrosController.add(quadro);
    }
    if (leitura.foto) {
      // Foto única: é o resultado do cadastro, sem janela de estabilidade.
      if (modo == 'foto') _modo = null;
      if (!_controller.isClosed) _controller.add(null);
      if (!_leiturasController.isClosed) _leiturasController.add(leitura);
      return;
    }
    if (_estabilidade.registrar(leitura)) {
      if (!_controller.isClosed) _controller.add(null);
      if (!_leiturasController.isClosed) _leiturasController.add(leitura);
    }
  }

  void _tratarEvento(String texto, DateTime inicioProcesso) {
    final Object? bruto;
    try {
      bruto = jsonDecode(texto);
    } on FormatException {
      return;
    }
    if (bruto is! Map) return;
    switch (bruto['e']) {
      case 'pronto':
        _pronto = true;
        _tentativas = 0;
        final segundos = DateTime.now().difference(inicioProcesso).inSeconds;
        _registrarLog(
          'detecção pronta em ${segundos}s (aquecimento ${bruto['aquecimento_s']}s)',
        );
      case 'erro':
        final motivo = '${bruto['motivo'] ?? 'falha'}';
        _guardarErro(motivo);
        _registrarAviso('${bruto['cmd'] ?? ''}: $motivo');
        // Foto que falhou: tenta de novo enquanto a tela ainda pede.
        if (_modo == 'foto') {
          _novaTentativa?.cancel();
          _novaTentativa = Timer(config.esperaNovaTentativa, () {
            _novaTentativa = null;
            if (_modo == 'foto') _enviar('foto');
          });
        }
    }
  }

  @override
  Future<void> dispose() async {
    _encerrado = true;
    _modo = null;
    _novaTentativa?.cancel();
    _novaTentativa = null;
    final processo = _processo;
    _processo = null;
    await _linhas?.cancel();
    _linhas = null;
    if (processo != null) {
      try {
        processo.stdin.writeln(jsonEncode({'cmd': 'sair'}));
        await processo.stdin.close();
      } catch (_) {}
      processo.kill();
      Timer(const Duration(seconds: 3), () {
        processo.kill(ProcessSignal.sigkill);
      });
    }
    await _controller.close();
    await _leiturasController.close();
    await _quadrosController.close();
    await _avisosController.close();
  }
}

String _resumir(String texto) {
  final limpo = texto.replaceAll(RegExp(r'\s+'), ' ').trim();
  if (limpo.length <= 300) return limpo;
  return '${limpo.substring(0, 297)}...';
}

/// Cria o detector a partir do ambiente: processo real se ativo, senão nulo.
DetectorConsumo detectorDoAmbiente(Map<String, String> ambiente) {
  final config = ConfiguracaoVisao.doAmbiente(ambiente);
  if (!config.ativo) return const DetectorConsumoNulo();
  return DetectorConsumoProcesso(config);
}
