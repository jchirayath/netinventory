// Settings persistence, rooms board and activity view logic. Fictional data
// only (RFC 7042 MACs, RFC 5737 IPs).
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:netinventory/activity.dart';
import 'package:netinventory/api.dart';
import 'package:netinventory/board.dart';
import 'package:netinventory/settings.dart';
import 'package:shared_preferences/shared_preferences.dart';

final board = {
  'rooms': ['Living Room', 'Kitchen'],
  'types': ['light', 'smart-plug'],
  'apps': [
    {'key': 'acme', 'label': 'Acme Home'},
  ],
  'room_info': [
    {'room': 'Living Room', 'floor': 'Downstairs', 'aliases': ''},
  ],
  'devices': [
    {'id': 'Lamp', 'name': 'Lamp', 'room': 'Living Room', 'type': 'light', 'app': 'acme', 'status': 'online',
     'ip': '192.0.2.10', 'macs': ['00:00:5E:00:53:10']},
    {'id': 'kettle', 'name': 'kettle', 'room': 'Kitchen', 'type': 'smart-plug', 'app': '', 'status': 'offline',
     'ip': '192.0.2.11', 'macs': ['00:00:5E:00:53:11']},
    {'id': 'Attic Fan', 'name': 'Attic Fan', 'room': 'Attic', 'type': '', 'app': '', 'status': '',
     'ip': '', 'macs': []},
    {'id': 'Floor Lamp', 'name': 'Floor Lamp', 'room': 'Living Room', 'type': 'light', 'app': '', 'status': 'online',
     'ip': '192.0.2.12', 'macs': ['00:00:5E:00:53:12']},
  ],
};

void main() {
  group('settings', () {
    setUp(() => SharedPreferences.setMockInitialValues({}));

    test('normalizeHost adds a scheme and drops trailing slashes', () {
      expect(normalizeHost(' 192.0.2.4:8787/ '), 'http://192.0.2.4:8787');
      expect(normalizeHost('https://net.example.org//'), 'https://net.example.org');
      expect(normalizeHost('  '), '');
    });

    test('pushRecent puts the host first, once, and keeps five', () {
      final r = pushRecent(['a', 'b', 'c', 'd', 'e'], 'c');
      expect(r, ['c', 'a', 'b', 'd', 'e']);
      expect(pushRecent(r, 'f'), ['f', 'c', 'a', 'b', 'd']);
    });

    test('host and per-host passcode survive a reload', () async {
      final keys = MemoryStore();
      final s = await Settings.load(secrets: keys);
      expect(s.host, defaultHost);
      expect(s.passcode, '');

      await s.useHost('192.0.2.4:8787', passcode: 'pi-secret');
      await s.useHost('http://192.0.2.9:8787', passcode: 'mac-secret');

      final again = await Settings.load(secrets: keys);
      expect(again.host, 'http://192.0.2.9:8787');
      expect(again.passcode, 'mac-secret');
      expect(again.recent.take(2), ['http://192.0.2.9:8787', 'http://192.0.2.4:8787']);

      await again.useHost('http://192.0.2.4:8787'); // no passcode given: the saved one
      expect(again.passcode, 'pi-secret');
    });

    test('passcodes stay out of shared preferences', () async {
      final s = await Settings.load(secrets: MemoryStore());
      await s.useHost('192.0.2.4:8787', passcode: 'pi-secret');
      final prefs = await SharedPreferences.getInstance();
      for (final k in prefs.getKeys()) {
        expect('${prefs.get(k)}', isNot(contains('pi-secret')));
      }
    });

    test('an empty passcode forgets it; forgetHost drops host and passcode', () async {
      final keys = MemoryStore();
      final s = await Settings.load(secrets: keys);
      await s.useHost('192.0.2.4:8787', passcode: 'x');
      await s.savePasscode('');
      expect(keys.data, isEmpty);
      await s.savePasscode('y');
      await s.useHost('192.0.2.9:8787', passcode: '');
      await s.forgetHost('http://192.0.2.4:8787');
      expect(s.recent, isNot(contains('http://192.0.2.4:8787')));
      expect(keys.data, isEmpty);
    });

    test('a broken keychain still loads, with no passcode', () async {
      final s = await Settings.load(secrets: _BrokenStore());
      expect(s.passcode, '');
      await s.savePasscode('kept for the session');
      expect(s.passcode, 'kept for the session');
    });
  });

  group('rooms board', () {
    test('sections follow room order, sort by name, put unknown rooms last', () {
      final s = roomSections(board);
      expect(s.map((e) => e.key), ['Living Room', 'Kitchen', unassigned]);
      expect(s.first.value.map((d) => d['name']), ['Floor Lamp', 'Lamp']);
      expect(s.last.value.single['name'], 'Attic Fan');
    });

    test('search matches name, type, app, IP and MAC; empty rooms drop out', () {
      expect(roomSections(board, q: 'kettle').single.key, 'Kitchen');
      expect(roomSections(board, q: 'acme').single.value.single['name'], 'Lamp');
      expect(roomSections(board, q: '53:12').single.value.single['name'], 'Floor Lamp');
      expect(roomSections(board, q: 'nothing'), isEmpty);
    });

    test('labels', () {
      expect(typeLabel('smart-plug'), 'Smart plug');
      expect(typeLabel(''), 'No type');
      expect(typeLabel('tv'), 'TV');
      expect(appLabel(board, 'acme'), 'Acme Home');
      expect(appLabel(board, ''), 'No app');
      expect(floorOf(board, 'Living Room'), 'Downstairs');
      expect(floorOf(board, 'Kitchen'), '');
    });

    test('boardDeviceForMac ignores case and misses cleanly', () {
      expect(boardDeviceForMac(board, '00:00:5e:00:53:11')!['name'], 'kettle');
      expect(boardDeviceForMac(board, '00:00:5E:00:53:99'), isNull);
      expect(boardDeviceForMac(board, ''), isNull);
      expect(boardDeviceForMac({}, '00:00:5E:00:53:11'), isNull);
    });
  });

  testWidgets('rooms tab: sections, search, and the edit sheet', (tester) async {
    await tester.pumpWidget(MaterialApp(
      home: Scaffold(
        body: RoomsTab(api: Api('http://192.0.2.1:9'), board: board, onChanged: () async {}),
      ),
    ));
    expect(find.text('Living Room'), findsOneWidget);
    expect(find.text('Downstairs'), findsOneWidget);
    expect(find.text(unassigned), findsOneWidget);

    await tester.enterText(find.byType(TextField), '53:11');
    await tester.pump();
    expect(find.text('Living Room'), findsNothing);
    expect(find.text('kettle'), findsOneWidget);

    await tester.tap(find.text('kettle'));
    await tester.pumpAndSettle();
    expect(find.widgetWithText(TextField, 'kettle'), findsOneWidget); // the Name field
    expect(find.text('Smart plug'), findsWidgets);
    expect(find.text('Save'), findsOneWidget);
  });

  group('activity', () {
    test('monitors: alerting, then on, then off', () {
      final m = sortMonitors([
        {'Device': 'b', 'enabled': false},
        {'Device': 'a', 'enabled': true},
        {'Device': 'z', 'enabled': true, 'alerting': true},
      ]);
      expect(m.map((x) => x['Device']), ['z', 'a', 'b']);
    });

    test('events newest first, limited', () {
      final e = recentEvents([
        {'Timestamp': '2026-11-01T10:00:00'},
        {'Timestamp': '2026-11-03T10:00:00'},
        {'Timestamp': '2026-11-02T10:00:00'},
      ], limit: 2);
      expect(e.map((x) => x['Timestamp']), ['2026-11-03T10:00:00', '2026-11-02T10:00:00']);
    });

    test('event titles fall back from name to hostname to MAC', () {
      expect(eventTitle({'Event': 'join', 'Device': 'Lamp'}), 'Lamp joined');
      expect(eventTitle({'Event': 'leave', 'Device': '', 'Hostname': 'acme-bulb'}), 'acme-bulb left');
      expect(eventTitle({'Event': 'back', 'MAC': '00:00:5E:00:53:10'}), '00:00:5E:00:53:10 came back');
      expect(eventTitle({'Event': 'odd', 'Device': 'Lamp'}), 'Lamp: odd');
    });

    test('ago', () {
      final now = DateTime(2026, 11, 16, 12);
      expect(ago('2026-11-16T11:59:40', now), 'just now');
      expect(ago('2026-11-16T11:05:00', now), '55m ago');
      expect(ago('2026-11-16T02:00:00', now), '10h ago');
      expect(ago('2026-11-13T12:00:00', now), '3d ago');
      expect(ago('2026-10-01T12:00:00', now), '2026-10-01');
      expect(ago('garbage', now), 'garbage');
    });
  });
}

class _BrokenStore implements SecretStore {
  @override
  Future<String?> read(String key) => throw Exception('no keychain');
  @override
  Future<void> write(String key, String value) => throw Exception('no keychain');
  @override
  Future<void> delete(String key) => throw Exception('no keychain');
}
