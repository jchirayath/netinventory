// The website features brought to the app: the address map, Sync to apps
// and Help. All addresses and names are made up.
import 'package:flutter_test/flutter_test.dart';
import 'package:netinventory/addrmap.dart';
import 'package:netinventory/help.dart';
import 'package:netinventory/sync.dart';

void main() {
  group('address map', () {
    final devs = [
      {'IP': '10.9.8.2', 'Status': 'online', 'Device': 'Router', 'MAC': 'a'},
      {'IP': '10.9.8.3', 'Status': 'online', 'Device': '', 'MAC': 'b'},
      {'IP': '10.9.8.3', 'Status': 'offline', 'Device': 'Old', 'MAC': 'c'},
      {'IP': '10.9.8.4', 'Status': 'defunct', 'Device': 'Gone', 'MAC': 'd'},
      {'IP': '172.16.0.5', 'Status': 'online', 'Device': 'Elsewhere', 'MAC': 'e'},
      {'IP': 'junk', 'Status': 'online'},
    ];

    test('the home /24 is where most online devices are', () {
      expect(homePrefix(devs), '10.9.8');
      expect(homePrefix(const []), isNull);
    });

    test('an online device wins an address over an offline one', () {
      final by = devicesByHost(devs, '10.9.8');
      expect(by.keys.toSet(), {2, 3, 4});
      expect(by[3]!['MAC'], 'b');
    });

    test('cell states', () {
      final by = devicesByHost(devs, '10.9.8');
      expect(cellState(0, null), 'edge');
      expect(cellState(255, null), 'edge');
      expect(cellState(2, by[2]), 'online');
      expect(cellState(3, by[3]), 'unnamed');
      expect(cellState(4, by[4]), 'gone');
      expect(cellState(9, null), 'free');
      expect(cellState(5, {'Status': 'offline'}), 'offline');
    });
  });

  group('sync to apps', () {
    test('titles for results and waiting requests', () {
      final labels = {'tuya': 'Tuya'};
      expect(pushTitle({'app': 'tuya', 'mode': 'names', 'apply': false}, labels), 'Tuya · names · preview');
      expect(pushTitle({'App': 'kasa', 'Mode': 'names', 'Apply': '1', 'Device': 'Lamp'}, labels),
          'kasa · names · applied · Lamp');
    });

    test('why an app is blocked', () {
      expect(pushBlocked({'state': 'off', 'ready': true}), contains('turned off'));
      expect(pushBlocked({'state': 'on', 'ready': false, 'runs_on_label': 'the hub'}), contains('the hub'));
      expect(pushBlocked({'state': 'on', 'ready': true}), isNull);
    });
  });

  group('help markdown', () {
    test('blocks', () {
      final b = parseMarkdown('# Title\n\nSome text\nwrapped.\n\n- one\n  more\n  - sub\n\n```\ncode here\n```\n'
          '| a | b |\n|---|---|\n| 1 | 2 |\n');
      expect(b.map((x) => x.kind).toList(), ['h1', 'p', 'li', 'li', 'code', 'code']);
      expect(b[1].text, 'Some text wrapped.');
      expect(b[2].text, 'one more');
      expect(b[3].indent, 1);
      expect(b[4].text, 'code here');
      expect(b[5].text, '| a | b |\n| 1 | 2 |');
    });

    test('inline marks', () {
      expect(inlineRuns('a **b** `c` [d](http://x) e'),
          [('', 'a '), ('b', 'b'), ('', ' '), ('code', 'c'), ('', ' '), ('', 'd'), ('', ' e')]);
    });
  });
}
