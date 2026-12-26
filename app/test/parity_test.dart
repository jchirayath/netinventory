// Pure helpers behind the web-parity screens: last seen, history timeline,
// health, possible matches, people, guests and battery forecasts.
import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:netinventory/api.dart';
import 'package:netinventory/batteries.dart';
import 'package:netinventory/history.dart';
import 'package:netinventory/insights.dart';
import 'package:netinventory/main.dart';
import 'package:netinventory/people.dart';
import 'package:netinventory/theme.dart';

void main() {
  final now = DateTime(2026, 11, 30, 18, 0);

  group('last seen', () {
    test('matches the web wording', () {
      expect(seenText('2026-11-30T10:12:00', now), 'today 10:12');
      expect(seenText('2026-11-29T23:15:42', now), 'yesterday 23:15');
      expect(seenText('2026-11-27T23:15:00', now), 'Nov 27 23:15 (3d ago)');
      expect(seenText('2026-07-14', now), 'Jul 14');               // 139 days: no "ago"
      expect(seenText('2025-12-01T08:00:00', now), 'Dec 1 2025 08:00');
      expect(seenText('', now), '');
    });
    test('online is now, else last_seen_at, else LastSeen', () {
      expect(deviceSeen({'Status': 'online', 'last_seen_at': '2026-11-01'}, now), 'now');
      expect(deviceSeen({'Status': 'offline', 'last_seen_at': '2026-11-30T07:37:46'}, now), 'today 07:37');
      expect(deviceSeen({'Status': 'offline', 'LastSeen': '2026-11-29'}, now), 'yesterday');
    });
    test('durations', () {
      expect(durText(null), '—');
      expect(durText(20000), '<1 min');
      expect(durText(4 * 60000), '4 min');
      expect(durText(3.5 * 3600000), '3.5 h');
      expect(durText(2 * 86400000), '2.0 days');
    });
  });

  group('timeline', () {
    test('spans clip to each day and to now', () {
      final spans = parseSpans([
        ['2026-11-29T22:00:00', '2026-11-30T06:00:00'], // across midnight
        ['2026-11-30T12:00:00', null], // still online
      ], now);
      final today = daySegments(spans, DateTime(2026, 11, 30), now);
      expect(today.length, 2);
      expect(today[0].$1, 0);
      expect(today[0].$2, closeTo(.25, 1e-9));
      expect(today[1].$1, closeTo(.5, 1e-9));
      expect(today[1].$2, closeTo(.75, 1e-9)); // ends at now (18:00)
      final y = daySegments(spans, DateTime(2026, 11, 29), now);
      expect(y.single.$1, closeTo(22 / 24, 1e-9));
      expect(y.single.$2, closeTo(1, 1e-9));
    });
    test('event kinds and signal parsing', () {
      expect(eventKind('back'), ('up', 'online'));
      expect(eventKind('leave'), ('down', 'offline'));
      expect(eventKind('join'), ('new', 'first seen'));
      expect(parseSignal([
        ['2026-11-30T10:00:00', -61],
        ['bad'],
        ['2026-11-30T10:30:00', -70]
      ]).map((p) => p.$2), [-61, -70]);
    });
  });

  group('health', () {
    final h = [
      {'source': 'scan', 'label': 'Network scan', 'state': 'ok', 'last_ok': '2026-11-30T17:58:00', 'count': 98},
      {'source': 'gateway', 'label': 'Gateway', 'state': 'idle', 'last_try': '2026-11-22T10:00:00'},
      {
        'source': 'smartthings', 'label': 'SmartThings', 'state': 'failing',
        'failing_since': '2026-11-29T14:24:00', 'last_ok': '2026-11-28T10:00:00', 'message': '401'
      },
    ];
    test('failing first, then idle; ok left out', () {
      expect(troubledSources(h).map((x) => x['source']), ['smartthings', 'gateway']);
    });
    test('lines', () {
      expect(healthLine(h[2], now), 'failing since yesterday 14:24 (last worked Nov 28 10:00 (2d ago))');
      expect(healthLine(h[1], now), 'not read since Nov 22 10:00 (8d ago): its data is old');
      expect(healthLine(h[0], now), 'OK, today 17:58 · 98 found');
    });
  });

  test('pairs: carried names and look-alikes', () {
    final p = parsePairs([
      {
        'kind': 'carried', 'name': "Sam's Phone", 'macs': ['02:00:5E:00:53:21'],
        'host': 'sams-phone', 'confidence': 'unconfirmed', 'from': '02:00:5E:00:53:20',
        'rows': [{'MAC': '02:00:5E:00:53:21'}]
      },
      {'name': 'Work Laptop', 'macs': ['00:00:5E:00:53:10', '00:00:5E:00:53:11'], 'host': 'WORKLAPTOP1',
        'confidence': 'strong', 'rows': []},
      'junk',
    ]);
    expect(p.length, 2);
    expect(p[0].carried, isTrue);
    expect(p[0].why, contains('02:00:5E:00:53:20'));
    expect(p[1].carried, isFalse);
    expect(p[1].macs.length, 2);
    expect(p[1].why, 'Both report the network name “WORKLAPTOP1” (strong).');
  });

  group('people', () {
    final people = [
      {'person': 'Alex', 'home': true, 'tracked': true, 'since': '2026-11-30T17:40:00', 'days': 7,
        'devices': [{'device': 'Alex iPhone'}]},
      {'person': 'Sam', 'home': false, 'tracked': true, 'since': '2026-11-28T08:05:00', 'days': 7,
        'devices': [{'device': "Sam's Phone"}]},
      {'person': 'Guest', 'home': false, 'tracked': false, 'since': null, 'devices': []},
    ];
    test('summary and since', () {
      expect(peopleSummary(people), 'Home now: Alex');
      expect(peopleSummary([]), 'No people yet.');
      expect(personSince(people[0], now), 'arrived today 17:40');
      expect(personSince(people[1], now), 'left Nov 28 08:05 (2d ago)');
      expect(personSince(people[2], now), startsWith('Mark a phone'));
    });
    test('the picker offers unowned names, phones first', () {
      final devices = [
        {'Device': 'Office Plug'}, {'Device': 'Alex iPhone'}, {'Device': 'Apple Watch'},
        {'Device': ''}, {'Device': 'Office Plug'},
      ];
      expect(unownedDevices(devices, people), ['Apple Watch', 'Office Plug']);
    });
  });

  test('guests can be hidden', () {
    final devs = [
      {'IP': '10.0.0.2', 'Status': 'online', 'guest': true, 'Device': ''},
      {'IP': '10.0.0.3', 'Status': 'online', 'guest': false, 'Device': 'NAS'},
    ];
    expect(viewRows(devs).length, 2);
    expect(viewRows(devs, hideGuests: true).map((d) => d['IP']), ['10.0.0.3']);
  });

  test('battery forecast text and due', () {
    final s = {'forecast': {'date': '2027-05-24', 'days': 175, 'per_month': 12.9, 'at': 20}, 'next_due': '2027-01-01'};
    final now = DateTime(2026, 11, 30);
    expect(batteryForecastText(s, now: now), 'reaches 20% around May 24 2027 (falling ~12.9 points a month)');
    expect(batteryNextText(s, now: now), '~May 24 2027');
    expect(batteryNextText({'next_due': '2026-12-01'}, now: now), 'next ~tomorrow');
    expect(batteryNextText({}), '');
    // the web's dayAt wording
    expect(dayText('2026-11-21', now), 'Nov 21');
    expect(dayText('2026-11-29', now), 'yesterday');
    expect(dayText('', now), '');
    expect(batteryDue(s, '2026-11-30'), isFalse);
    expect(batteryDue({'forecast': {'date': '2026-12-05', 'days': 5}}, '2026-11-30'), isTrue);
  });

  testWidgets('People, health and matches render at phone width', (tester) async {
    tester.view.physicalSize = const Size(390 * 3, 844 * 3);
    tester.view.devicePixelRatio = 3;
    addTearDown(tester.view.reset);
    final people = [
      {
        'person': 'Alex', 'home': true, 'tracked': true, 'since': '2026-11-30T17:40:00', 'days': 7,
        'now': '2026-11-30T18:00:00', 'spans': [['2026-11-30T07:00:00', null]],
        'devices': [
          {'device': 'Alex iPhone', 'presence': true, 'status': 'online', 'last_seen_at': '',
            'macs': ['AA:BB:CC:00:00:01']}
        ]
      },
    ];
    for (final edit in [true, false]) {
      await tester.pumpWidget(MaterialApp(
        theme: buildTheme(Brightness.dark),
        home: Scaffold(
          body: Column(children: [
            HealthBanner(health: [
              {'source': 'gateway', 'label': 'Gateway', 'state': 'failing',
                'failing_since': '2026-11-29T14:24:00'}
            ]),
            PairsBanner(
                api: Api('http://127.0.0.1:1'),
                pairs: [
                  {'name': 'Work Laptop', 'macs': ['00:00:5E:00:53:10', '00:00:5E:00:53:11'],
                    'host': 'WORKLAPTOP1', 'confidence': 'strong',
                    'rows': [{'MAC': '00:00:5E:00:53:10', 'Device': 'Work Laptop', 'link': 'Wired'}]}
                ],
                canEdit: edit,
                onChanged: () async {}),
            Expanded(
              child: PeopleTab(
                  api: Api('http://127.0.0.1:1'),
                  people: people,
                  devices: const [],
                  error: null,
                  canEdit: edit,
                  onChanged: () async {}),
            ),
          ]),
        ),
      ));
      expect(find.textContaining('Gateway'), findsOneWidget);
      expect(find.textContaining('1 possible match'), findsOneWidget);
      expect(find.text('Home now: Alex'), findsOneWidget);
      expect(find.text('Add person'), edit ? findsOneWidget : findsNothing);
      await tester.tap(find.textContaining('1 possible match'));
      await tester.pumpAndSettle();
      expect(find.text('Link as one device'), edit ? findsOneWidget : findsNothing);
      expect(find.textContaining('Not the same'), findsOneWidget);
      expect(tester.takeException(), isNull);
      Navigator.of(tester.element(find.textContaining('Not the same'))).pop();
      await tester.pumpAndSettle();
    }
  });
}
