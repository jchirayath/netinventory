// The Status tab's pure helpers (status.dart), and that it renders.
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:netinventory/status.dart';

void main() {
  final now = DateTime(2026, 12, 1, 12);

  test('summary counts what needs attention and what is off', () {
    expect(statusSummary([]), 'No sources yet.');
    expect(
        statusSummary([
          {'label': 'Scan', 'state': 'ok'},
          {'label': 'Wyze', 'state': 'off'},
        ]),
        'All 1 sources working (1 off or paused)');
    expect(
        statusSummary([
          {'label': 'Gateway', 'state': 'failing'},
          {'label': 'Tuya', 'state': 'idle'},
          {'label': 'Scan', 'state': 'ok'},
        ]),
        '2 need attention: Gateway, Tuya');
    expect(troubledCount([{'state': 'failing'}, {'state': 'ok'}, {'state': 'idle'}, {'state': 'off'}]), 2);
  });

  test('health lines', () {
    expect(healthLine({'state': 'off'}, now), 'Turned off on the Sources page');
    expect(healthLine({'state': 'failing', 'failing_since': ''}, now), startsWith('Failing since never'));
    expect(healthLine({'state': 'ok', 'last_try': '', 'count': 4, 'kind': 'cloud'}, now), contains('4 found'));
    expect(healthLine({'state': 'ok', 'last_try': '', 'count': 4, 'kind': 'system'}, now), isNot(contains('found')));
  });

  test('state and setup text', () {
    expect(sourceStateText({'state': 'on'}), 'On');
    expect(sourceStateText({'state': 'paused', 'paused_until': '2026-12-02T09:00:00'}), 'Paused until 12-02 09:00');
    expect(setupText('ready'), 'Set up');
    expect(setupText('builtin'), '');
    expect(nodeName('hub'), 'the Pi');
    expect(nodeName(''), 'each copy');
  });

  test('whose account this user can set', () {
    final web = {'node': 'web', 'can_credential': true, 'can_relay': true};
    expect(accountTarget({'runs_on': 'web'}, web), 'web');
    expect(accountTarget({'runs_on': 'hub'}, web), 'hub');      // through the website
    expect(accountTarget({'runs_on': 'scanner'}, web), 'web');   // prepare it here
    expect(accountTarget({'runs_on': 'hub'}, {'node': 'web'}), isNull);  // view only
  });

  testWidgets('the helpers render in a card', (tester) async {
    await tester.pumpWidget(MaterialApp(
        home: Scaffold(body: Text(statusSummary([{'label': 'Scan', 'state': 'ok'}])))));
    expect(find.text('All 1 sources working'), findsOneWidget);
  });

  test('sources group as the web Status page does', () {
    final g = groupSources([
      {'name': 'Backups', 'kind': 'system'},
      {'name': 'Blink', 'kind': 'cloud'},
      {'name': 'Network scan', 'kind': 'network'},
      {'name': 'HA: cast', 'kind': 'people'},
      {'name': 'Odd', 'kind': 'new-kind'},
    ]);
    expect(g.map((x) => x.$1).toList(),
        ['Home network', 'Integrations', 'Presence (for People)', 'System']);
    expect(g.last.$2.map((s) => s['name']).toList(), ['Backups', 'Odd']);
    expect(groupSources([]), isEmpty);
  });
}
