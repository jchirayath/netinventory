// A failed request says which one and why, on screen and in the console.
import 'package:flutter/foundation.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:netinventory/api.dart';

void main() {
  final lines = <String>[];
  final old = debugPrint;
  setUp(() {
    lines.clear();
    debugPrint = (String? m, {int? wrapWidth}) => lines.add('$m');
  });
  tearDown(() => debugPrint = old);

  Future<String> why(Future<Object?> Function(Api) f, MockClientHandler answer) =>
      http.runWithClient(() async {
        try {
          final r = await f(Api('http://192.0.2.1'));
          return r is WriteResult ? r.error : 'ok';
        } catch (e) {
          return '$e';
        }
      }, () => MockClient(answer));

  test('reads', () async {
    expect(await why((a) => a.board(), (_) async => http.Response('<html>', 502)),
        'HTTP 502 from /api/board');
    expect(await why((a) => a.board(), (_) async => http.Response('{"error": "its log says what"}', 500)),
        'its log says what');
    expect(await why((a) => a.battery('Back Door'), (r) async => throw http.ClientException('no route', r.url)),
        'could not reach the agent (/api/battery)');
    expect(lines, [
      'netinv-api: GET /api/board failed: HTTP 502',
      'netinv-api: GET /api/board failed: HTTP 500',
      'netinv-api: GET /api/battery failed: no route', // no device name
    ]);
  });

  test('a page an older agent lacks is not logged as a failure', () async {
    expect(await why((a) => a.status(), (_) async => http.Response('{}', 404)), contains('404'));
    expect(lines, isEmpty);
  });

  test('an outage is logged once, and again after it was over', () async {
    var down = true;
    await http.runWithClient(() async {
      final a = Api('http://192.0.2.1');
      Future<void> read() => a.devices().then((_) {}, onError: (_) {});
      await read();
      await read();
      expect(lines, hasLength(1));
      down = false;
      await read();
      down = true;
      await read();
      expect(lines, hasLength(2));
    }, () => MockClient((_) async => down ? throw http.ClientException('no route') : http.Response('[]', 200)));
  });

  test('no address, name or MAC in the console', () async {
    await why((a) => a.history('00:00:5E:00:53:10'),
        (r) async => throw http.ClientException('failed for ${r.url}', r.url));
    await why((a) => a.battery('Back Door'), (r) async => throw StateError('at ${r.url}'));
    expect(lines, ['netinv-api: GET /api/history failed: failed for …',
      'netinv-api: GET /api/battery failed: StateError']);
  });

  test('writes', () async {
    expect(await why((a) => a.setName('00:00:5E:00:53:10', 'Lamp'),
        (_) async => http.Response('{"error": "view only"}', 403)), 'view only');
    expect(lines, ['netinv-api: POST /api/name failed: HTTP 403']);
  });
}
