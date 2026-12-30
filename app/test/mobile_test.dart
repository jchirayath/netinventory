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

    test('host and recent hosts survive a reload', () async {
      final keys = MemoryStore();
      final s = await Settings.load(secrets: keys);
      expect(s.host, defaultHost);

      await s.useHost('192.0.2.4:8787');
      await s.useHost('http://192.0.2.9:8787');

      final again = await Settings.load(secrets: keys);
      expect(again.host, 'http://192.0.2.9:8787');
      expect(again.recent.take(2), ['http://192.0.2.9:8787', 'http://192.0.2.4:8787']);
    });

    test('passcodes saved by older versions are deleted once on load', () async {
      final keys = MemoryStore()
        ..data.addAll({
          'passcode:http://192.0.2.4:8787': 'pi-secret',
          'passcode:http://192.0.2.9:8787': 'mac-secret',
          'auth:http://192.0.2.9:8787': 'refresh-token',
        });
      await Settings.load(secrets: keys);
      expect(keys.data.keys, ['auth:http://192.0.2.9:8787']);
      // only once: a later load leaves the store alone
      keys.data['passcode:x'] = 'y';
      await Settings.load(secrets: keys);
      expect(keys.data, contains('passcode:x'));
    });

    test('forgetHost drops the host and its sign-in', () async {
      final keys = MemoryStore();
      final s = await Settings.load(secrets: keys);
      await s.useHost('192.0.2.4:8787');
      keys.data['auth:http://192.0.2.4:8787'] = 't';
      await s.useHost('192.0.2.9:8787');
      await s.forgetHost('http://192.0.2.4:8787');
      expect(s.recent, isNot(contains('http://192.0.2.4:8787')));
      expect(keys.data, isEmpty);
    });

    test('a broken keychain still loads', () async {
      final s = await Settings.load(secrets: _BrokenStore());
      await s.useHost('192.0.2.4:8787');
      expect(s.host, 'http://192.0.2.4:8787');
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

    test('linked devices: hub and protocol, with or without a MAC', () {
      final b = {
        'protocols': [
          {'key': 'zigbee', 'label': 'Zigbee'},
        ],
        'hubs': ['Hub'],
        'devices': [
          {
            'id': 'Hub', 'device': 'Hub', 'name': 'Garage Hub', 'via': '', 'protocol': '',
            'linked': [
              {'id': 'name:Leak', 'name': 'Leak', 'protocol': 'zigbee', 'own_mac': false},
            ],
          },
          {'id': 'name:Leak', 'device': '', 'name': 'Leak', 'via': 'Hub', 'protocol': 'zigbee', 'linked': []},
          {'id': 'Plug', 'device': 'Plug', 'name': 'Desk Plug', 'via': '', 'protocol': '', 'linked': []},
          {'id': 'mac:x', 'device': '', 'name': '', 'unnamed': true, 'linked': []},
        ],
      };
      final devs = (b['devices'] as List).cast<Map>();
      expect(protocolLabel(b, 'zigbee'), 'Zigbee');
      expect(protocolLabel(b, ''), '');
      expect(linkLine(b, devs[1]), 'via Hub (Zigbee)');
      expect(linkLine(b, devs[0]), '1 connected');
      expect(linkLine(b, devs[2]), '');
      // none, hubs first, then other networked devices; never itself or a MAC-only card
      expect(hubChoices(b, devs[1]).keys, ['', 'Hub', 'Plug']);
      expect(hubChoices(b, devs[0]).keys, ['', 'Plug']);
      expect(hubChoices(b, devs[1])['Hub'], 'Garage Hub (Hub)');
      expect(hubChoices(b, {'id': 'z', 'via': 'Gone Hub'}).keys.last, 'Gone Hub');
      expect(boardDevice(b, 'name:Leak')?['name'], 'Leak');
      expect(roomSections({...b, 'rooms': []}, q: 'zigbee').single.value.single['name'], 'Leak');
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
  @override
  Future<Iterable<String>> keys() => throw Exception('no keychain');
}
