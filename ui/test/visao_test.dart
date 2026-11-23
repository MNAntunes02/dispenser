/// Testes da detecção de consumo (passo 2): regra de estabilidade, leitura do
/// NDJSON, configuração por ambiente e o detector real via subprocesso.
@TestOn('vm')
library;

import 'dart:convert';
import 'dart:io';
import 'dart:typed_data';

import 'package:dispenser_ui/src/visao.dart';
import 'package:flutter_test/flutter_test.dart';

Future<void> _esperar(
  bool Function() condicao, {
  Duration limite = const Duration(seconds: 5),
  String porque = 'a condição',
}) async {
  final fim = DateTime.now().add(limite);
  while (!condicao()) {
    if (DateTime.now().isAfter(fim)) fail('timeout esperando $porque');
    await Future<void>.delayed(const Duration(milliseconds: 20));
  }
}

/// Cria um executável temporário (shell) com o conteúdo dado.
File _executavel(String conteudo) {
  final dir = Directory.systemTemp.createTempSync('visao');
  final arquivo = File('${dir.path}/gerador.sh')..writeAsStringSync(conteudo);
  Process.runSync('chmod', ['+x', arquivo.path]);
  return arquivo;
}

void main() {
  group('EstabilidadeLeitura', () {
    test('confirma só ao repetir a mesma leitura por N frames', () {
      final regra = EstabilidadeLeitura(frames: 3, minPilulas: 1);
      const leitura = Leitura(2, 1);
      expect(regra.registrar(leitura), isFalse);
      expect(regra.registrar(leitura), isFalse);
      expect(regra.registrar(leitura), isTrue);
      // reinicia depois de confirmar: não confirma de novo com o mesmo quadro
      expect(regra.registrar(leitura), isFalse);
    });

    test('leitura diferente reinicia a contagem', () {
      final regra = EstabilidadeLeitura(frames: 3, minPilulas: 1);
      expect(regra.registrar(const Leitura(2, 1)), isFalse);
      expect(regra.registrar(const Leitura(2, 1)), isFalse);
      expect(regra.registrar(const Leitura(1, 2)), isFalse);
      expect(regra.registrar(const Leitura(1, 2)), isFalse);
      expect(regra.registrar(const Leitura(1, 2)), isTrue);
    });

    test('com minPilulas=1 não confirma sem comprimido', () {
      final regra = EstabilidadeLeitura(frames: 2, minPilulas: 1);
      for (var i = 0; i < 10; i++) {
        expect(regra.registrar(const Leitura(0, 3)), isFalse);
      }
    });

    test('padrão aceita qualquer leitura estável (inclusive no_pill)', () {
      final regra = EstabilidadeLeitura(frames: 2);
      expect(regra.minPilulas, 0);
      expect(regra.registrar(const Leitura(0, 3)), isFalse);
      expect(regra.registrar(const Leitura(0, 3)), isTrue);
    });

    test('respeita minPilulas', () {
      final regra = EstabilidadeLeitura(frames: 2, minPilulas: 2);
      expect(regra.registrar(const Leitura(1, 0)), isFalse);
      expect(regra.registrar(const Leitura(2, 0)), isFalse);
      expect(regra.registrar(const Leitura(2, 0)), isTrue);
    });
  });

  group('leituraDeLinha', () {
    test('lê o NDJSON do detector', () {
      expect(leituraDeLinha('{"pill": 3, "no_pill": 1}'), const Leitura(3, 1));
    });

    test('lê o frame do preview em base64', () {
      final jpeg = Uint8List.fromList(<int>[0xFF, 0xD8, 0xFF, 0xD9]);
      final linha = jsonEncode({
        'pill': 2,
        'no_pill': 1,
        'frame': base64Encode(jpeg),
      });

      final leitura = leituraDeLinha(linha)!;

      expect(leitura.pill, 2);
      expect(leitura.noPill, 1);
      expect(leitura.quadro, jpeg);
    });

    test('frame inválido não invalida a contagem', () {
      final leitura = leituraDeLinha(
        '{"pill": 1, "no_pill": 0, "frame": "não é base64"}',
      )!;

      expect(leitura.pill, 1);
      expect(leitura.noPill, 0);
      expect(leitura.quadro, isNull);
    });

    test('o frame não entra na igualdade da leitura', () {
      final jpeg = Uint8List.fromList(<int>[1, 2, 3]);

      expect(const Leitura(2, 1, quadro: null), Leitura(2, 1, quadro: jpeg));
      expect(
        const Leitura(2, 1).hashCode,
        Leitura(2, 1, quadro: jpeg).hashCode,
      );
    });

    test('ignora linhas inválidas', () {
      expect(leituraDeLinha(''), isNull);
      expect(leituraDeLinha('não é json'), isNull);
      expect(leituraDeLinha('[1,2,3]'), isNull);
      expect(leituraDeLinha('{"pill": 1}'), isNull);
      expect(leituraDeLinha('{"pill": "x", "no_pill": 1}'), isNull);
    });
  });

  group('ConfiguracaoVisao', () {
    test('desligada por padrão (sem script)', () {
      final config = ConfiguracaoVisao.doAmbiente(const {});
      expect(config.ativo, isFalse);
      expect(config.frames, 30);
      expect(config.minPilulas, 0);
      expect(config.python, 'python3');
      expect(config.preview, isTrue);
      expect(config.previewFps, 5);
    });

    test('liga quando há script e lê os valores', () {
      final config = ConfiguracaoVisao.doAmbiente(const {
        'DISPENSER_VISAO_SCRIPT': '/opt/detector.py',
        'DISPENSER_VISAO_PYTHON': '/opt/venv/bin/python',
        'DISPENSER_VISAO_MODELO': 'best.pt',
        'DISPENSER_VISAO_CAMERA': '1',
        'DISPENSER_VISAO_CONF': '0.7',
        'DISPENSER_VISAO_FRAMES': '10',
        'DISPENSER_VISAO_MIN_PILL': '2',
        'DISPENSER_VISAO_PREVIEW': '0',
        'DISPENSER_VISAO_PREVIEW_FPS': '2',
      });
      expect(config.ativo, isTrue);
      expect(config.python, '/opt/venv/bin/python');
      expect(config.modelo, 'best.pt');
      expect(config.camera, 1);
      expect(config.conf, 0.7);
      expect(config.frames, 10);
      expect(config.minPilulas, 2);
      expect(config.preview, isFalse);
      expect(config.previewFps, 2);
    });

    test('DISPENSER_VISAO_ATIVA=0 desliga mesmo com script', () {
      final config = ConfiguracaoVisao.doAmbiente(const {
        'DISPENSER_VISAO_SCRIPT': '/opt/detector.py',
        'DISPENSER_VISAO_ATIVA': '0',
      });
      expect(config.ativo, isFalse);
    });
  });

  group('DetectorConsumoNulo', () {
    test('não confirma nada e não quebra ao iniciar/parar', () async {
      const detector = DetectorConsumoNulo();
      final confirmacoes = <void>[];
      final sub = detector.confirmacoes.listen(confirmacoes.add);
      detector.iniciar();
      detector.parar();
      await Future<void>.delayed(const Duration(milliseconds: 50));
      expect(confirmacoes, isEmpty);
      await sub.cancel();
      await detector.dispose();
    });
  });

  group('DetectorConsumoFake', () {
    test('emite os quadros do preview', () async {
      final detector = DetectorConsumoFake();
      final quadros = <Uint8List>[];
      final sub = detector.quadros.listen(quadros.add);
      final jpeg = Uint8List.fromList(<int>[0xFF, 0xD8, 0xFF, 0xD9]);

      detector.emitirQuadro(jpeg);
      await Future<void>.delayed(const Duration(milliseconds: 20));

      expect(quadros, [jpeg]);
      await sub.cancel();
      await detector.dispose();
    });

    test('ativo acompanha iniciar/parar e emite avisos', () async {
      final detector = DetectorConsumoFake();
      final avisos = <String>[];
      final sub = detector.avisos.listen(avisos.add);

      expect(detector.ativo, isFalse);
      detector.iniciar();
      expect(detector.ativo, isTrue);
      detector.parar();
      expect(detector.ativo, isFalse);

      detector.emitirAviso('câmera falhou');
      await Future<void>.delayed(const Duration(milliseconds: 20));
      expect(avisos, ['câmera falhou']);
      await sub.cancel();
      await detector.dispose();
    });
  });

  group('DetectorConsumoProcesso', () {
    test('confirma quando o detector emite leitura estável', () async {
      final gerador = _executavel(
        '#!/bin/sh\n'
        'i=0\n'
        'while [ \$i -lt 3 ]; do\n'
        '  echo \'{"pill": 2, "no_pill": 1}\'\n'
        '  i=\$((i+1))\n'
        'done\n',
      );
      final config = ConfiguracaoVisao(
        ativo: true,
        python: gerador.path,
        script: 'ignorado',
        modelo: 'm',
        camera: 0,
        conf: 0.5,
        frames: 3,
        minPilulas: 1,
      );
      final detector = DetectorConsumoProcesso(config);
      final confirmacoes = <void>[];
      final sub = detector.confirmacoes.listen(confirmacoes.add);
      detector.iniciar();
      await _esperar(
        () => confirmacoes.isNotEmpty,
        porque: 'a confirmação da visão',
      );
      expect(confirmacoes, hasLength(1));
      await sub.cancel();
      await detector.dispose();
      gerador.parent.deleteSync(recursive: true);
    });

    test('emite o frame do preview junto da leitura', () async {
      final jpeg = base64Encode(<int>[0xFF, 0xD8, 0xFF, 0xD9]);
      final gerador = _executavel(
        '#!/bin/sh\n'
        'echo \'{"pill": 1, "no_pill": 0, "frame": "$jpeg"}\'\n'
        'sleep 0.2\n',
      );
      final config = ConfiguracaoVisao(
        ativo: true,
        python: gerador.path,
        script: 'ignorado',
        modelo: 'm',
        camera: 0,
        conf: 0.5,
        frames: 30,
        minPilulas: 1,
      );
      final detector = DetectorConsumoProcesso(config);
      final quadros = <Uint8List>[];
      final sub = detector.quadros.listen(quadros.add);
      detector.iniciar();
      await _esperar(() => quadros.isNotEmpty, porque: 'o frame do preview');
      expect(quadros.first, <int>[0xFF, 0xD8, 0xFF, 0xD9]);
      await sub.cancel();
      await detector.dispose();
      gerador.parent.deleteSync(recursive: true);
    });

    test(
      'passa os argumentos do contrato (câmera e preview) ao script',
      () async {
        final dir = Directory.systemTemp.createTempSync('visao');
        final args = File('${dir.path}/args.txt');
        final gerador = File('${dir.path}/gerador.sh')
          ..writeAsStringSync(
            '#!/bin/sh\n'
            'printf "%s\\n" "\$@" > "${args.path}"\n'
            'echo \'{"pill": 1, "no_pill": 0}\'\n'
            'sleep 0.2\n',
          );
        Process.runSync('chmod', ['+x', gerador.path]);

        final config = ConfiguracaoVisao(
          ativo: true,
          python: gerador.path,
          script: 'ignorado',
          modelo: 'best_ncnn_model',
          camera: 1,
          conf: 0.5,
          frames: 30,
          minPilulas: 1,
          previewFps: 2,
        );
        final detector = DetectorConsumoProcesso(config);
        detector.iniciar();
        await _esperar(
          () => args.existsSync() && args.readAsLinesSync().length >= 14,
          porque: 'os argumentos do script',
        );
        final linhas = args.readAsStringSync().trim().split('\n');
        expect(
          linhas,
          containsAllInOrder(<String>[
            '--modelo',
            'best_ncnn_model',
            '--camera',
            '1',
            '--largura',
            '3280',
            '--altura',
            '2464',
            '--conf',
            '0.5',
            '--ndjson',
            '--preview',
            '--preview-fps',
            '2.0',
          ]),
        );
        await detector.dispose();
        dir.deleteSync(recursive: true);
      },
    );

    test('não confirma quando as leituras variam', () async {
      final gerador = _executavel(
        '#!/bin/sh\n'
        'echo \'{"pill": 1, "no_pill": 0}\'\n'
        'echo \'{"pill": 2, "no_pill": 0}\'\n'
        'echo \'{"pill": 3, "no_pill": 0}\'\n'
        'echo \'{"pill": 4, "no_pill": 0}\'\n',
      );
      final config = ConfiguracaoVisao(
        ativo: true,
        python: gerador.path,
        script: 'ignorado',
        modelo: 'm',
        camera: 0,
        conf: 0.5,
        frames: 3,
        minPilulas: 1,
      );
      final detector = DetectorConsumoProcesso(config);
      final confirmacoes = <void>[];
      final sub = detector.confirmacoes.listen(confirmacoes.add);
      detector.iniciar();
      await Future<void>.delayed(const Duration(milliseconds: 500));
      expect(confirmacoes, isEmpty);
      await sub.cancel();
      await detector.dispose();
      gerador.parent.deleteSync(recursive: true);
    });

    test('expõe stderr e o encerramento do processo como avisos', () async {
      final gerador = _executavel(
        '#!/bin/sh\n'
        'echo "erro de camera" >&2\n'
        'echo "linha solta"\n'
        'exit 1\n',
      );
      final config = ConfiguracaoVisao(
        ativo: true,
        python: gerador.path,
        script: 'ignorado',
        modelo: 'm',
        camera: 0,
        conf: 0.5,
        frames: 3,
        minPilulas: 1,
      );
      final detector = DetectorConsumoProcesso(config);
      final avisos = <String>[];
      final sub = detector.avisos.listen(avisos.add);
      detector.iniciar();
      expect(detector.ativo, isTrue);

      await _esperar(
        () => avisos.any((a) => a.contains('erro de camera')),
        porque: 'o stderr da câmera',
      );
      await _esperar(
        () => avisos.any((a) => a.contains('encerrou')),
        porque: 'o aviso de encerramento',
      );
      expect(avisos.any((a) => a.contains('linha solta')), isFalse);

      detector.parar();
      expect(detector.ativo, isFalse);
      await sub.cancel();
      await detector.dispose();
      gerador.parent.deleteSync(recursive: true);
    });

    test('logs do libcamera e do modelo não viram aviso', () {
      expect(
        linhaStderrEhErro(
          '[0:27:17.075313078] [2202]  INFO RPI pipeline_base.cpp:1123 Using configuration file',
        ),
        isFalse,
      );
      expect(linhaStderrEhErro('Loading best_ncnn_model for NCNN inference...'), isFalse);
      expect(linhaStderrEhErro('Traceback (most recent call last):'), isTrue);
      expect(linhaStderrEhErro('RuntimeError: Nenhuma camera encontrada pelo libcamera'), isTrue);
      expect(
        linhaStderrEhErro('[0:01:02.1] [99] ERROR V4L2 v4l2_videodevice.cpp:1 Failed to allocate'),
        isTrue,
      );
    });

    test('reabre a câmera quando o processo cai antes do 1º frame', () async {
      final dir = Directory.systemTemp.createTempSync('visao');
      final contador = File('${dir.path}/n.txt')..writeAsStringSync('');
      // 1ª execução falha; a 2ª entrega leitura.
      final gerador = File('${dir.path}/gerador.sh')
        ..writeAsStringSync(
          '#!/bin/sh\n'
          'echo x >> "${contador.path}"\n'
          'if [ \$(wc -l < "${contador.path}") -lt 2 ]; then\n'
          '  echo "RuntimeError: Failed to allocate buffers" >&2; exit 1\n'
          'fi\n'
          'echo \'{"pill": 2, "no_pill": 0}\'\n'
          'sleep 1\n',
        );
      Process.runSync('chmod', ['+x', gerador.path]);
      final detector = DetectorConsumoProcesso(
        ConfiguracaoVisao(
          ativo: true,
          python: gerador.path,
          script: 'ignorado',
          modelo: 'm',
          camera: 0,
          conf: 0.5,
          frames: 1,
          minPilulas: 1,
          esperaNovaTentativa: const Duration(milliseconds: 50),
        ),
      );
      final avisos = <String>[];
      final leituras = <Leitura>[];
      final s1 = detector.avisos.listen(avisos.add);
      final s2 = detector.leituras.listen(leituras.add);
      detector.iniciar();
      await _esperar(() => leituras.isNotEmpty, porque: 'a leitura da 2ª tentativa');
      expect(avisos.any((a) => a.contains('abrindo de novo')), isTrue);
      expect(leituras.single.pill, 2);
      await s1.cancel();
      await s2.cancel();
      await detector.dispose();
      dir.deleteSync(recursive: true);
    });

    test('desiste depois de maxTentativas sem frame', () async {
      final gerador = _executavel('#!/bin/sh\necho "erro fatal" >&2\nexit 1\n');
      final detector = DetectorConsumoProcesso(
        ConfiguracaoVisao(
          ativo: true,
          python: gerador.path,
          script: 'ignorado',
          modelo: 'm',
          camera: 0,
          conf: 0.5,
          frames: 1,
          minPilulas: 1,
          maxTentativas: 2,
          esperaNovaTentativa: const Duration(milliseconds: 20),
        ),
      );
      final avisos = <String>[];
      final sub = detector.avisos.listen(avisos.add);
      detector.iniciar();
      await _esperar(
        () => avisos.any((a) => a.contains('não abriu após 2 tentativas')),
        porque: 'a desistência',
      );
      await sub.cancel();
      await detector.dispose();
      gerador.parent.deleteSync(recursive: true);
    });

    test('falha ao abrir o processo não quebra (OK manual segue)', () async {
      final config = ConfiguracaoVisao(
        ativo: true,
        python: '/caminho/que/nao/existe/python',
        script: 'x',
        modelo: 'm',
        camera: 0,
        conf: 0.5,
        frames: 3,
        minPilulas: 1,
      );
      final detector = DetectorConsumoProcesso(config);
      final confirmacoes = <void>[];
      final sub = detector.confirmacoes.listen(confirmacoes.add);
      detector.iniciar();
      await Future<void>.delayed(const Duration(milliseconds: 200));
      expect(confirmacoes, isEmpty);
      await sub.cancel();
      await detector.dispose();
    });
  });
}
