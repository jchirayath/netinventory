// A refresh that fails must not cost an edit, and a host switch must not
// leave the old host's rows behind. Fictional data only.
import 'dart:async';
import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:netinventory/api.dart';
import 'package:netinventory/main.dart';
import 'package:shared_preferences/shared_preferences.dart';

class Agent {
  bool down = false, boardDown = false, signedOut = false;
  Completer<void>? hold; // answers wait for it
  final posts = <String>[], gets = <String>[];
  String deviceName = 'Desk Lamp';

  Future<http.Response> call(http.Request r) async {
    if (r.method == 'POST') {
      posts.add('${r.url.host} ${r.url.path} ${r.body}');
      return http.Response('{"ok": true}', 200);
    }
    gets.add(r.url.path);
    final name = r.url.host == '192.0.2.99' ? 'Other Lamp' : deviceName;
    await hold?.future;
    if (down) throw http.ClientException('no route to host');
    if (signedOut) return http.Response('{"error": "sign in again"}', 401);
    final body = switch (r.url.path) {
      '/api/summary' => {'total': 1, 'online': 1},
      '/api/devices' => [
          {'MAC': '00:00:5E:00:53:10', 'Device': name, 'IP': '192.0.2.10', 'Vendor': 'Acme',
           'Status': 'online', 'signal': '', 'band': 'Ethernet', 'category': 'light'},
        ],
      '/api/alerts' || '/api/monitors' || '/api/events' || '/api/people' || '/api/pairs' ||
      '/api/health' => [],
      '/api/me' => {'can_edit': true},
      '/api/board' when !boardDown => {
          'rooms': ['Den'], 'types': ['light'], 'apps': [], 'room_info': [],
          'devices': [
            {'id': name, 'name': name, 'device': name, 'room': 'Den', 'type': 'light', 'app': '',
             'status': 'online', 'ip': '192.0.2.10', 'macs': ['00:00:5E:00:53:10']},
          ],
        },
      '/api/batteries' => {'devices': [], 'log': []},
      _ => null,
    };
    return body == null
        ? http.Response('{}', r.url.path == '/api/board' ? 500 : 404)
        : http.Response(jsonEncode(body), 200);
  }
}

void main() {
  void home(String what, Future<void> Function(WidgetTester t, Agent a) body) {
    testWidgets(what, (t) async {
      SharedPreferences.setMockInitialValues({'passcodesDropped': true}); // no Keychain here
      t.view.physicalSize = const Size(1000 * 3, 1800 * 3);
      t.view.devicePixelRatio = 3;
      addTearDown(t.view.reset);
      final a = Agent();
      await http.runWithClient(() async {
        await t.pumpWidget(const MaterialApp(home: HomePage()));
        await settle(t);
        await body(t, a);
        await t.pumpWidget(const SizedBox()); // stops its timer
      }, () => MockClient(a.call));
    });
  }

  home('an edit sheet saves after a refresh failed behind it', (t, a) async {
    await t.tap(find.text('Rooms'));
    await settle(t);
    await t.tap(find.text('Desk Lamp'));
    await settle(t);
    await t.enterText(find.widgetWithText(TextField, 'Desk Lamp'), 'New Lamp');
    a.down = true;
    await t.pump(const Duration(seconds: 16)); // the timer's refresh
    await settle(t);
    expect(find.textContaining("Couldn't refresh"), findsOneWidget);
    await t.tap(find.text('Save'));
    await settle(t);
    expect(a.posts, hasLength(1));
    expect(a.posts.single, allOf(contains('/api/rename'), contains('New Lamp')));
    expect(find.text('Saved'), findsOneWidget);
  });

  home('a failed refresh keeps the tab, and Retry clears the notice', (t, a) async {
    a.down = true;
    await t.pump(const Duration(seconds: 16));
    await settle(t);
    expect(find.text('Desk Lamp'), findsWidgets);
    expect(find.textContaining('Cannot reach the agent'), findsNothing);
    a.down = false;
    await t.tap(find.text('Retry'));
    await settle(t);
    expect(find.textContaining("Couldn't refresh"), findsNothing);
  });

  home('the rooms board failing alone keeps the last one', (t, a) async {
    await t.tap(find.text('Rooms'));
    a.boardDown = true;
    await t.pump(const Duration(seconds: 16));
    await settle(t);
    expect(find.text('Desk Lamp'), findsOneWidget);
    expect(find.textContaining("Couldn't refresh"), findsOneWidget);
  });

  home('an expired sign-in offers to sign in without closing the tab', (t, a) async {
    a.signedOut = true;
    await t.pump(const Duration(seconds: 16));
    await settle(t);
    expect(find.text('Desk Lamp'), findsWidgets);
    expect(find.text('Sign in'), findsOneWidget);
  });

  home('switching hosts drops the old rows at once', (t, a) async {
    expect(find.text('Desk Lamp'), findsWidgets);
    await t.tap(find.textContaining('127.0.0.1').first);
    await settle(t);
    await t.enterText(find.byType(TextField).last, '192.0.2.99:8787');
    a.hold = Completer();
    await t.tap(find.text('Save'));
    await t.pump(const Duration(seconds: 1));
    await t.pump(const Duration(seconds: 7)); // sign-in discovery gives up
    await t.pump(const Duration(milliseconds: 100));
    expect(find.text('Desk Lamp'), findsNothing);
    a.hold!.complete();
    a.hold = null;
    await settle(t);
    expect(find.text('Other Lamp'), findsWidgets);
    expect(find.text('Desk Lamp'), findsNothing);
  });

  home('an older answer never replaces a newer one', (t, a) async {
    final slow = a.hold = Completer();
    await t.tap(find.byTooltip('Refresh'));
    await t.pump(); // asked while the lamp still had its old name
    a.hold = null;
    a.deviceName = 'New Lamp';
    final list = t.widget<RefreshIndicator>(find.byType(RefreshIndicator));
    unawaited(list.onRefresh());
    await settle(t);
    expect(find.text('New Lamp'), findsWidgets);
    slow.complete();
    await settle(t);
    expect(find.text('New Lamp'), findsWidgets);
    expect(find.text('Desk Lamp'), findsNothing);
  });

  home('no polling while hidden, and fresh data on coming back', (t, a) async {
    Future<int> during(Duration d) async {
      a.gets.clear();
      await t.pump(d);
      await settle(t);
      return a.gets.where((p) => p == '/api/devices').length;
    }

    expect(await during(const Duration(seconds: 15)), 1);
    for (final s in [AppLifecycleState.inactive, AppLifecycleState.hidden, AppLifecycleState.paused]) {
      t.binding.handleAppLifecycleStateChanged(s);
    }
    expect(await during(const Duration(seconds: 60)), 0);
    for (final s in [AppLifecycleState.hidden, AppLifecycleState.inactive, AppLifecycleState.resumed]) {
      t.binding.handleAppLifecycleStateChanged(s);
    }
    expect(await during(Duration.zero), 1);
    expect(await during(const Duration(seconds: 15)), 1);
  });

  home('a slow refresh is not piled onto', (t, a) async {
    a.gets.clear();
    final slow = a.hold = Completer();
    await t.pump(const Duration(seconds: 15));
    await t.pump(const Duration(seconds: 1));
    expect(a.gets.where((p) => p == '/api/devices'), hasLength(1));
    slow.complete();
    a.hold = null;
    await settle(t);
  });

  test('an unchanged answer is not sent again, a dropped connection is retried', () async {
    final tags = <String?>[];
    var drop = true, clients = 0;
    await http.runWithClient(() async {
      final api = Api('http://192.0.2.1:8787');
      expect(await api.devices(), [1]);
      expect(await api.devices(), [1]);
      expect(await api.devices(), [1]);
      expect(tags, [null, null, 'W/"a"', 'W/"a"']); // the first was dropped
      expect(clients, 1);
      drop = true;
      expect((await api.setName('m', 'n')).status, 0); // an edit is not repeated
    }, () {
      clients++;
      return MockClient((r) async {
        if (r.method == 'GET') tags.add(r.headers['If-None-Match']);
        if (drop) {
          drop = false;
          throw http.ClientException('connection closed');
        }
        return r.headers['If-None-Match'] == 'W/"a"'
            ? http.Response('', 304)
            : http.Response('[1]', 200, headers: {'etag': 'W/"a"'});
      });
    });
  });
}

/// pumpAndSettle would wait out the 15 s timer's spinner; a second is enough.
Future<void> settle(WidgetTester t) async {
  for (var i = 0; i < 10; i++) {
    await t.pump(const Duration(milliseconds: 100));
  }
}
