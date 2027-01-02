// The address map: the home /24's 256 addresses at a glance, as on the
// website's Devices page. Tap an address to open its device.
import 'package:flutter/material.dart';

import 'history.dart';
import 'theme.dart';

// --- Pure helpers (unit-tested) ----------------------------------------------

/// The /24 most online devices are on ("192.168.1"), or null.
String? homePrefix(List devices) {
  final count = <String, int>{};
  for (final d in devices.cast<Map>()) {
    final p = '${d['IP'] ?? ''}'.split('.');
    if (p.length == 4 && d['Status'] == 'online') {
      final k = p.take(3).join('.');
      count[k] = (count[k] ?? 0) + 1;
    }
  }
  if (count.isEmpty) return null;
  return (count.entries.toList()..sort((a, b) => b.value.compareTo(a.value))).first.key;
}

/// host number -> the device there (online beats offline beats gone).
Map<int, Map> devicesByHost(List devices, String prefix) {
  const rank = {'online': 0, 'offline': 1, 'defunct': 2};
  final out = <int, Map>{};
  for (final d in devices.cast<Map>()) {
    final p = '${d['IP'] ?? ''}'.split('.');
    if (p.length != 4 || p.take(3).join('.') != prefix) continue;
    final n = int.tryParse(p[3]);
    if (n == null || n < 0 || n > 255) continue;
    final cur = out[n];
    if (cur == null || (rank[d['Status']] ?? 3) < (rank[cur['Status']] ?? 3)) out[n] = d;
  }
  return out;
}

/// "online", "unnamed", "offline", "gone", "free" or "edge" for one address.
String cellState(int n, Map? d) {
  if (n == 0 || n == 255) return 'edge';
  if (d == null) return 'free';
  if (d['Status'] == 'online') return '${d['Device'] ?? ''}'.isEmpty ? 'unnamed' : 'online';
  return d['Status'] == 'defunct' ? 'gone' : 'offline';
}

// --- Widget --------------------------------------------------------------------

class AddressMap extends StatelessWidget {
  final List devices;
  final Set<String> alertMacs;
  final void Function(Map<String, dynamic>) onOpen;
  const AddressMap({super.key, required this.devices, required this.alertMacs, required this.onOpen});

  Color _color(String s) => switch (s) {
        'online' || 'unnamed' => Brand.good,
        'offline' => Brand.fair.withValues(alpha: .8),
        'gone' => Brand.offline.withValues(alpha: .6),
        _ => Brand.surfaceAlt,
      };

  @override
  Widget build(BuildContext context) {
    final prefix = homePrefix(devices);
    if (prefix == null) return const SizedBox.shrink();
    final by = devicesByHost(devices, prefix);
    final used = by.keys.where((n) => n > 0 && n < 255).length;
    final now = DateTime.now();
    return Card(
      margin: const EdgeInsets.fromLTRB(14, 0, 14, 8),
      elevation: 0,
      color: Brand.surface,
      clipBehavior: Clip.antiAlias, // a Material, so the tap highlight shows
      shape: RoundedRectangleBorder(
          borderRadius: BorderRadius.circular(10), side: BorderSide(color: Brand.line)),
      child: Theme(
        data: Theme.of(context).copyWith(dividerColor: Colors.transparent),
        child: ExpansionTile(
          dense: true,
          tilePadding: const EdgeInsets.symmetric(horizontal: 12),
          title: Text('Address map', style: const TextStyle(fontSize: 13.5, fontWeight: FontWeight.w600)),
          subtitle: Text('$prefix.0/24 · $used of 254 in use', style: TextStyle(fontSize: 11.5, color: Brand.offline)),
          childrenPadding: const EdgeInsets.fromLTRB(12, 0, 12, 10),
          children: [
            Wrap(spacing: 10, runSpacing: 2, children: [
              for (final (s, l) in [('online', 'online'), ('unnamed', 'unnamed'), ('offline', 'offline'), ('gone', 'long gone'), ('free', 'free')])
                Row(mainAxisSize: MainAxisSize.min, children: [
                  Container(width: 9, height: 9, decoration: BoxDecoration(color: _color(s), borderRadius: BorderRadius.circular(2))),
                  const SizedBox(width: 4),
                  Text(l, style: TextStyle(fontSize: 11, color: Brand.offline)),
                ]),
            ]),
            const SizedBox(height: 8),
            GridView.count(
              crossAxisCount: 16,
              mainAxisSpacing: 2,
              crossAxisSpacing: 2,
              shrinkWrap: true,
              physics: const NeverScrollableScrollPhysics(),
              children: [
                for (var n = 0; n < 256; n++)
                  Builder(builder: (_) {
                    final d = by[n];
                    final s = cellState(n, d);
                    final alert = d != null && alertMacs.contains(d['MAC']);
                    final name = d == null ? '' : '${d['Device'] ?? ''}'.isNotEmpty ? d['Device'] : (d['Hostname'] ?? d['MAC']);
                    final tip = s == 'edge'
                        ? '$prefix.$n: ${n == 0 ? 'the network' : 'broadcast'}'
                        : d == null
                            ? '$prefix.$n: free'
                            : '$prefix.$n: $name · ${d['Status'] == 'online' ? 'online' : 'last seen ${seenText('${d['last_seen_at'] ?? d['LastSeen'] ?? ''}', now)}'}';
                    return Tooltip(
                      message: tip,
                      child: GestureDetector(
                        onTap: d == null ? null : () => onOpen(Map<String, dynamic>.from(d)),
                        child: Container(
                          decoration: BoxDecoration(
                            color: s == 'edge' ? Colors.transparent : _color(s),
                            borderRadius: BorderRadius.circular(2),
                            border: alert
                                ? Border.all(color: Brand.weak, width: 1.5)
                                : s == 'unnamed'
                                    ? Border.all(color: Brand.surface, width: 2)
                                    : s == 'edge'
                                        ? Border.all(color: Brand.line)
                                        : null,
                          ),
                        ),
                      ),
                    );
                  }),
              ],
            ),
            const SizedBox(height: 4),
            Text('Tap an address to open its device; hold to see what it is.',
                style: TextStyle(fontSize: 11, color: Brand.offline)),
          ],
        ),
      ),
    );
  }
}
