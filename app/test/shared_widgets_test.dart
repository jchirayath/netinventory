// The widgets every tab shares: one look for one thing. Fictional data only.
import 'dart:io';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:netinventory/board.dart';
import 'package:netinventory/api.dart';
import 'package:netinventory/theme.dart';
import 'package:netinventory/widgets.dart';

Widget app(Widget w) =>
    MaterialApp(theme: buildTheme(Brightness.dark), home: Scaffold(body: w));

void main() {
  test('a status has one colour; gone and unknown are grey', () {
    expect([for (final s in ['online', 'offline', 'defunct', '', null]) statusColor(s)],
        [Brand.good, Brand.fair, Brand.offline, Brand.offline, Brand.offline]);
  });

  test('no tab draws its own dot, search box or tag', () {
    for (final f in Directory('lib').listSync().whereType<File>()) {
      if (!f.path.endsWith('.dart') || f.path.endsWith('widgets.dart')) continue;
      final s = f.readAsStringSync();
      expect(s.contains('BoxShape.circle'), isFalse, reason: f.path);
      expect(s.contains('Icons.search_rounded'), isFalse, reason: f.path);
    }
  });

  testWidgets('the search box shows its filter again, follows it, and clears', (t) async {
    var text = 'lamp', shown = true;
    late StateSetter set;
    await t.pumpWidget(app(StatefulBuilder(builder: (c, s) {
      set = s;
      return shown
          ? SearchField(text: text, hint: 'Search…', onChanged: (v) => s(() => text = v))
          : const SizedBox();
    })));
    expect(find.text('lamp'), findsOneWidget);
    await t.enterText(find.byType(TextField), 'plug ');
    await t.pump();
    expect(find.text('plug '), findsOneWidget); // the space being typed stays
    set(() => shown = false); // to another tab and back
    await t.pump();
    set(() => shown = true);
    await t.pump();
    expect(find.text('plug '), findsOneWidget);
    set(() => text = 'hub'); // e.g. the tree's undo arrow
    await t.pump();
    expect(find.text('hub'), findsOneWidget);
    await t.tap(find.byTooltip('Clear search'));
    await t.pump();
    expect(text, '');
    expect(find.byTooltip('Clear search'), findsNothing);
  });

  testWidgets('a long group name is cut short on a phone', (t) async {
    t.view.physicalSize = const Size(320 * 3, 600 * 3);
    t.view.devicePixelRatio = 3;
    addTearDown(t.view.reset);
    var taps = 0;
    await t.pumpWidget(app(GroupHeader(
        label: 'The long corridor behind the workshop and the store room',
        note: 'Ground floor', count: '12 devices', alert: '2 low', collapsed: true,
        onTap: () => taps++)));
    expect(t.takeException(), isNull); // no overflow
    await t.tap(find.text('2 low'));
    expect(taps, 1);
  });

  testWidgets('a tab that could not load has a Retry', (t) async {
    var tries = 0;
    await t.pumpWidget(app(RoomsTab(
        api: Api('http://127.0.0.1:1'), board: const {}, error: 'no route', canEdit: false,
        onChanged: () async => tries++)));
    expect(find.textContaining('no route'), findsOneWidget);
    await t.tap(find.text('Retry'));
    expect(tries, 1);
  });
}
