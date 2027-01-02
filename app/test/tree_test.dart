// The Tree tab: what goes under what (the same cases as the web's, in
// engine/tests/test_tree.py), and the tab at phone width.
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:netinventory/api.dart';
import 'package:netinventory/tree.dart';

Map<String, dynamic> dev(String id, String room, String type, List<String> apps,
        {String via = '', String protocol = '', String status = 'online', Map names = const {},
        List linked = const []}) =>
    {
      'id': id, 'device': id, 'name': id, 'room': room, 'type': type, 'status': status,
      'app': apps.isEmpty ? '' : apps.first, 'app_set': true, 'in_apps': apps, 'apps': names,
      'via': via, 'via_id': via, 'protocol': protocol, 'macs': [], 'ip': '', 'linked': linked,
    };

Map<String, dynamic> board() => {
  'rooms': ['Office', 'Den'],
  'types': ['light', 'plug', 'hub'],
  'protocols': [{'key': 'zigbee', 'label': 'Zigbee'}],
  'apps': [
    {'key': 'hue', 'label': 'Philips Hue'},
    {'key': 'ha', 'label': 'Home Assistant'},
    {'key': 'kasa', 'label': 'Kasa'},
  ],
  'devices': [
    dev('Bridge', 'Office', 'hub', ['hue'],
        linked: [{'id': 'Den Bulb', 'name': 'Den Bulb'}, {'id': 'Office Bulb', 'name': 'Office Bulb'}]),
    dev('Office Bulb', 'Office', 'light', ['hue'], via: 'Bridge', protocol: 'zigbee'),
    dev('Den Bulb', 'Den', 'light', ['hue'], via: 'Bridge'),
    dev('Plug', 'Den', 'plug', ['kasa', 'ha'], status: 'offline', names: {'kasa': 'Desk'}),
    dev('Thing', '', 'TODO', []),
  ],
};

/// The same with a Sense monitor ('Thing') and three loads.
Map<String, dynamic> senseBoard() {
  final b = board();
  final m = (b['devices'] as List).cast<Map>().firstWhere((d) => d['id'] == 'Thing');
  m..['app'] = 'sense'..['in_apps'] = ['sense'];
  return b..['sense'] = [
    for (final (n, room, un) in [('Heat 12', '', true), ('Microwave', 'Den', false), ('Dryer', '', false)])
      {'id': 'sense:$n', 'name': n, 'room': room, 'via_id': 'Thing', 'unidentified': un},
  ];
}

/// 'Name (n)' for a branch, 'name' for a device, '~name' for one shown only
/// under its hub; children in brackets.
String show(TreeView v, [Map? b]) {
  String one(TreeNode n) {
    final t = n.d == null ? '${n.name} (${n.n})' : '${n.ctx ? '~' : ''}${n.name}';
    return n.kids.isEmpty ? t : '$t[${n.kids.map(one).join(', ')}]';
  }

  return buildTree(b ?? board(), v).$1.map(one).join('; ');
}

void main() {
  test('by room, linked devices under their hub', () {
    expect(show(const TreeView()),
        'Office (2)[Bridge[~Den Bulb, Office Bulb]]; Den (2)[Den Bulb, Plug]; No room (1)[Thing]');
  });
  test('by app: under each app, and a filter keeps one branch', () {
    expect(show(const TreeView(by: 'app')),
        'Home Assistant (1)[Plug]; Kasa (1)[Plug]; Philips Hue (3)[Bridge[Den Bulb, Office Bulb]]; No app (1)[Thing]');
    expect(show(const TreeView().filter('app', 'kasa')), 'Kasa (1)[Plug]');
  });
  test('lights, then by app', () {
    expect(show(const TreeView(by: 'type', then: 'app', filters: {'type': 'light'})),
        'Light (2)[Philips Hue (2)[Den Bulb, Office Bulb]]');
  });
  test('by hub; a match brings its hub, not the hub’s other devices', () {
    expect(show(const TreeView(by: 'hub')),
        'Bridge[Den Bulb, Office Bulb]; Not through a hub (2)[Plug, Thing]');
    expect(show(const TreeView(by: 'hub', filters: {'room': 'Den', 'type': 'light'})),
        '~Bridge[Den Bulb]');
  });
  test('search takes every word, and what apps call it', () {
    expect(show(const TreeView(q: 'hue den')), 'Den (1)[Den Bulb]');
    expect(show(const TreeView(q: 'desk')), 'Den (1)[Plug]');
    expect(show(const TreeView(q: 'nothing here')), '');
  });
  test('devices linked to each other still show', () {
    final b = board();
    for (final d in (b['devices'] as List).cast<Map>()) {
      if (d['id'] == 'Plug') d['via_id'] = 'Thing';
      if (d['id'] == 'Thing') d['via_id'] = 'Plug';
    }
    expect(show(const TreeView(), b), contains('Plug'));
    expect(show(const TreeView(by: 'hub'), b), contains('Plug'));
  });
  test('an older agent without links or in_apps', () {
    final b = board();
    for (final d in (b['devices'] as List).cast<Map>()) {
      d..remove('via_id')..remove('linked')..remove('in_apps');
    }
    expect(show(const TreeView(by: 'app', filters: {'app': 'kasa'}), b), 'Kasa (1)[Plug]');
  });
  test('Sense appliances: under the monitor, in their rooms, unidentified last', () {
    final b = senseBoard(), s = withSense(b);
    expect(show(const TreeView(by: 'app', filters: {'app': 'sense'}), s),
        'sense (4)[Thing[Dryer, Microwave, Heat 12]]');
    expect(show(const TreeView(filters: {'room': 'Den'}), s), 'Den (3)[Den Bulb, Microwave, Plug]');
    expect((b['devices'] as List).length, 5); // the board itself is not changed
    expect(show(const TreeView(), b), isNot(contains('Microwave')));
    final old = board();
    expect(identical(withSense(old), old), isTrue); // an older agent sends none
  });
  test('rails say which lines carry on below', () {
    final rows = flatten(buildTree(board(), const TreeView()).$1, (_, _) => true);
    expect(rows.map((r) => r.node.name).take(4), ['Office', 'Bridge', 'Den Bulb', 'Office Bulb']);
    expect(rows[2].rails, [true, false]);
    expect((rows[2].last, rows[3].last), (false, true));
  });

  testWidgets('tab: chips jump, back returns, filter and collapse', (tester) async {
    tester.view.physicalSize = const Size(390, 800);
    tester.view.devicePixelRatio = 1;
    addTearDown(tester.view.reset);
    await tester.pumpWidget(MaterialApp(
      home: Scaffold(
        body: TreeTab(api: Api('http://192.0.2.1:9'), board: board(), onChanged: () async {}, canEdit: false),
      ),
    ));
    expect(find.text('5 devices'), findsOneWidget);
    expect(find.text('Thing'), findsOneWidget); // few devices: branches start open
    await tester.tap(find.text('Kasa'));
    await tester.pumpAndSettle();
    expect(find.textContaining('1 of 5 devices'), findsOneWidget);
    expect(find.text('Thing'), findsNothing);
    await tester.tap(find.byTooltip('Back to the last view'));
    await tester.pumpAndSettle();
    expect(find.text('5 devices'), findsOneWidget);
    await tester.tap(find.text('Office').first); // the branch
    await tester.pumpAndSettle();
    expect(find.text('Bridge'), findsNothing);
    await tester.tap(find.widgetWithText(FilterChip, 'Any type'));
    await tester.pumpAndSettle();
    await tester.tap(find.text('Light  (2)'));
    await tester.pumpAndSettle();
    expect(find.textContaining('2 of 5 devices'), findsOneWidget);
    await tester.enterText(find.byType(TextField), 'office');
    await tester.pumpAndSettle();
    expect(find.textContaining('of 5 devices'), findsOneWidget);
    await tester.tap(find.text('Office Bulb')); // view only: its read-only sheet
    await tester.pumpAndSettle();
    expect(find.textContaining('via Bridge (Zigbee)'), findsOneWidget);
    expect(tester.takeException(), isNull);
  });

  testWidgets('tab: Sense appliances show, explain themselves, and can be hidden', (tester) async {
    tester.view.physicalSize = const Size(390, 1400);
    tester.view.devicePixelRatio = 1;
    addTearDown(tester.view.reset);
    await tester.pumpWidget(MaterialApp(
      home: Scaffold(
        body: TreeTab(api: Api('http://192.0.2.1:9'), board: senseBoard(), onChanged: () async {}),
      ),
    ));
    expect(find.text('5 devices + 3 Sense appliances'), findsOneWidget);
    await tester.tap(find.text('Microwave').first);
    await tester.pumpAndSettle();
    expect(find.textContaining('from its power use'), findsOneWidget); // not the edit sheet
    expect(find.text('Save'), findsNothing);
    await tester.tapAt(const Offset(10, 10));
    await tester.pumpAndSettle();
    final chip = find.widgetWithText(FilterChip, 'Sense appliances');
    await tester.ensureVisible(chip);
    await tester.tap(chip);
    await tester.pumpAndSettle();
    expect(find.text('5 devices'), findsOneWidget);
    expect(find.text('Microwave'), findsNothing);
    expect(tester.takeException(), isNull);
  });
}
