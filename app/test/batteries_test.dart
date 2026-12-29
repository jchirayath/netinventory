// Unit tests for the Batteries-tab view logic, and a render of the tab.
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:netinventory/api.dart';
import 'package:netinventory/batteries.dart';
import 'package:netinventory/theme.dart';

void main() {
  final devices = [
    {'device': 'Flume Sensor', 'pct': 10, 'label': 'low', 'battery': '2x AA', 'next_due': '2026-01-01'},
    {'device': 'Front Door Lock', 'pct': 45, 'label': '', 'battery': '4x AA', 'next_due': ''},
    {'device': 'H5101_4670', 'pct': null, 'battery': ''},
  ];

  test('colour follows the level bands, grey with no reading', () {
    expect(batteryColor(5), Brand.weak);
    expect(batteryColor(20), Brand.weak);
    expect(batteryColor(50), Brand.fair);
    expect(batteryColor(51), Brand.good);
    expect(batteryColor(null), Brand.offline);
  });

  test('level text shows a differing label only', () {
    expect(batteryLevelText(devices[0]), '10% (low)');
    expect(batteryLevelText(devices[1]), '45%');
    expect(batteryLevelText({'pct': 100, 'label': '100'}), '100%');
    expect(batteryLevelText(devices[2]), 'no reading');
  });

  test('a word-only level shows the word, not a percentage', () {
    final blink = {'pct': 100, 'label': 'ok', 'coarse': true};
    expect(batteryLevelText(blink), 'OK');
    expect(batteryLevelText({'pct': 10, 'label': 'low', 'coarse': true}), 'Low');
    expect(batteryCoarse(blink), isTrue);
    expect(batteryCoarse(devices[1]), isFalse);
  });

  test('a possibly dead battery reads so, counts as low and due, in red', () {
    final cam = {'pct': 100, 'label': 'ok', 'coarse': true, 'online': false,
        'possibly_dead': true};
    expect(batteryLevelText(cam), 'Possibly dead battery');
    expect(batteryLow(cam), isTrue);
    expect(batteryDue(cam, '2026-12-29'), isTrue);
    expect(batteryColorOf(cam), Brand.weak);
    expect(batteryColorOf({'pct': 100}), batteryColor(100));
  });

  test('offline text: time today, date before, nothing when online or unchecked', () {
    final cam = {'online': false, 'offline_since': '2026-11-29T09:20:56'};
    expect(batteryOfflineText(cam, '2026-11-29'), 'offline since today 09:20');
    expect(batteryOfflineText(cam, '2026-11-30'), 'offline since yesterday 09:20');
    expect(batteryOfflineText({'online': false, 'offline_since': ''}, '2026-11-29'), 'offline');
    expect(batteryOfflineText({'online': true}, '2026-11-29'), '');
    expect(batteryOfflineText({'online': null}, '2026-11-29'), '');
    expect(batteryOfflineText(devices[0], '2026-11-29'), '');
  });

  test('filter matches device and battery type, keeps order', () {
    expect(filterBatteries(devices, '').length, 3);
    expect(filterBatteries(devices, 'aa').map((d) => d['device']),
        ['Flume Sensor', 'Front Door Lock']);
    expect(filterBatteries(devices, 'LOCK').single['device'], 'Front Door Lock');
  });

  test('due on or after the expected date; blank never due', () {
    expect(batteryDue(devices[0], '2026-01-01'), isTrue);
    expect(batteryDue(devices[0], '2025-12-31'), isFalse);
    expect(batteryDue(devices[1], '2099-01-01'), isFalse);
  });

  test('low count ignores devices without a reading', () {
    expect(lowBatteryCount(devices), 1);
  });

  test('isoDate pads', () {
    expect(isoDate(DateTime(2026, 3, 7)), '2026-03-07');
  });

  testWidgets('tab renders rows, search, and a device sheet', (tester) async {
    tester.view.physicalSize = const Size(390 * 3, 844 * 3); // phone width
    tester.view.devicePixelRatio = 3;
    addTearDown(tester.view.reset);
    await tester.pumpWidget(MaterialApp(
      theme: buildTheme(Brightness.dark),
      home: Scaffold(
        body: BatteriesTab(
          api: Api('http://127.0.0.1:1'),
          data: {
            'devices': devices,
            'log': [
              {'Id': 'a1', 'Date': '2026-11-11', 'Device': 'Flume Sensor', 'Event': 'replaced',
               'Battery': '2x AA', 'Level': '', 'Notes': 'Energizer', 'Source': 'manual'}
            ],
            'events': ['replaced', 'charged', 'checked', 'note'],
          },
          onChanged: () async {},
        ),
      ),
    ));
    expect(find.text('Flume Sensor'), findsOneWidget);
    expect(find.text('10% (low)'), findsOneWidget);
    // group by type from the menu: a header per type appears
    await tester.tap(find.byTooltip('Group by'));
    await tester.pumpAndSettle();
    await tester.tap(find.text('Group: Type').last);
    await tester.pumpAndSettle();
    expect(find.text('(no type)'), findsOneWidget);
    await tester.tap(find.byTooltip('Group by'));
    await tester.pumpAndSettle();
    await tester.tap(find.text('Group: None').last);
    await tester.pumpAndSettle();
    expect(find.text('no reading'), findsOneWidget);
    await tester.enterText(find.byType(TextField).first, 'lock');
    await tester.pump();
    expect(find.text('Flume Sensor'), findsNothing);
    await tester.enterText(find.byType(TextField).first, '');
    await tester.pump();
    await tester.tap(find.text('Flume Sensor'));
    await tester.pumpAndSettle();
    expect(find.text('Alerts at'), findsOneWidget);
    await tester.scrollUntilVisible(find.text('Change log'), 80,
        scrollable: find.byType(Scrollable).last);
    expect(find.text('Change log'), findsOneWidget);
    // the sheet's list builds lazily: bring the entry into view first
    await tester.scrollUntilVisible(find.textContaining('Energizer'), 80,
        scrollable: find.byType(Scrollable).last);
    expect(find.textContaining('Energizer'), findsOneWidget);
    // the test client answers every request with 400: a failed history
    // load is shown as a failure, not as "no readings"
    expect(find.textContaining('History unavailable'), findsOneWidget);
    await tester.tap(find.text('Edit details'));
    await tester.pumpAndSettle();
    expect(find.text('Track its battery'), findsOneWidget);
    await tester.tap(find.text('Cancel'));
    await tester.pumpAndSettle();
  });

  testWidgets('a view-only user gets no edit controls', (tester) async {
    tester.view.physicalSize = const Size(390 * 3, 844 * 3);
    tester.view.devicePixelRatio = 3;
    addTearDown(tester.view.reset);
    await tester.pumpWidget(MaterialApp(
      theme: buildTheme(Brightness.dark),
      home: Scaffold(
        body: BatteriesTab(
          api: Api('http://127.0.0.1:1'),
          canEdit: false,
          data: {
            'devices': devices,
            'log': [
              {'Id': 'a1', 'Date': '2026-11-11', 'Device': 'Flume Sensor', 'Event': 'replaced',
               'Battery': '2x AA', 'Level': '', 'Notes': 'Energizer', 'Source': 'manual'}
            ],
          },
          onChanged: () async {},
        ),
      ),
    ));
    expect(find.text('Log'), findsNothing);
    await tester.tap(find.text('Flume Sensor'));
    await tester.pumpAndSettle();
    expect(find.text('Change log'), findsOneWidget);
    expect(find.text('Edit details'), findsNothing);
    expect(find.text('Log change'), findsNothing);
    await tester.scrollUntilVisible(find.textContaining('Energizer'), 80,
        scrollable: find.byType(Scrollable).last);
    expect(find.byTooltip('Edit'), findsNothing);
    expect(find.byTooltip('Delete'), findsNothing);
  });

  test('grouping by room: headers in order, unknown last, collapse keeps the header', () {
    final rows = [
      {'device': 'Garage door', 'name': 'Garage Door Lock', 'room': 'Garage', 'type': 'lock',
       'app_label': 'Smart Life (Tuya)', 'pct': 100},
      {'device': 'U-Bolt WiFi Smart Lock', 'name': 'Garage Lock', 'room': 'Garage', 'type': 'lock',
       'app_label': 'U-tec (U-Bolt)', 'pct': null},
      {'device': 'Front Door', 'name': 'Front Door Contact', 'room': 'Entry', 'type': 'sensor',
       'app_label': 'Samsung SmartThings', 'pct': 0},
      {'device': 'H5101_4670', 'name': 'H5101_4670', 'room': '', 'type': '', 'app_label': 'Govee'},
    ];
    final g = groupBatteries(rows, 'room');
    expect(g.where((r) => r['__grp'] != null).map((r) => r['__grp']),
        ['Entry', 'Garage', '(no room)']);
    expect(g.length, 7); // 3 headers + 4 devices
    final collapsed = groupBatteries(rows, 'room', collapsed: {'room:Garage'});
    expect(collapsed.length, 5);
    expect(groupBatteries(rows, ''), rows);
    // the two garage locks are told apart by name, and found by app or room
    expect(filterBatteries(rows, 'u-tec').single['name'], 'Garage Lock');
    expect(filterBatteries(rows, 'garage').length, 2);
    expect(batteryName({'device': 'Garage door', 'name': ''}), 'Garage door');
  });

  test('level readings from /api/battery: oldest first, bad rows skipped', () {
    final r = levelReadings({
      'history': [
        {'Time': '2026-11-12T08:36:00', 'Pct': '33', 'Level': '33', 'Provider': 'ha'},
        {'Time': '2026-11-11T23:27:40', 'Pct': '100', 'Level': 'ok', 'Provider': 'blink'},
        {'Time': 'junk', 'Pct': '50'},
        {'Time': '2026-11-12T09:00:00', 'Pct': ''},
      ]
    });
    expect(r.map((e) => e.pct), [100, 33]);
    expect(r.first.label, 'ok');
    expect(r.last.by, 'ha');
    expect(levelReadings(null), isEmpty);
    expect(levelReadings({'history': null}), isEmpty);
  });

  test('write result flags', () {
    expect(const WriteResult(403, {'view_only': true}).viewOnly, isTrue);
    expect(const WriteResult(403, {}).viewOnly, isFalse);
    expect(const WriteResult(200, {}).ok, isTrue);
    expect(const WriteResult(400, {'error': 'device is required'}).error,
        'device is required');
    expect(const WriteResult(0, {}).error, 'HTTP 0');
  });

  test('each battery: newest first, so far vs lasted, drain and type', () {
    final lines = batteryCycleLines({
      'cycles': [
        {'from': '2026-01-01', 'to': '2026-03-01', 'days': 59, 'event': 'charged',
         'battery': 'Li-ion pack', 'ongoing': false, 'per_month': 45.8},
        {'from': '2026-03-01', 'to': '', 'days': 1, 'event': 'charged',
         'battery': '', 'ongoing': true, 'per_month': null},
      ]
    }, now: DateTime(2026, 6, 1));
    expect(lines, [
      'Mar 1 charged · 1 day so far',
      'Jan 1 charged · lasted 59 days · ~45.8 pts/month · Li-ion pack',
    ]);
    expect(batteryCycleLines({}), isEmpty);
  });
}
