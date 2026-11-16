// Activity tab: what needs attention (alerts), the watched devices
// (monitors) and what changed on the network (events), one segment each.
import 'package:flutter/material.dart';

import 'theme.dart';

// --- Pure view logic (unit-tested without a running app) -------------------

/// Monitors that are alerting first, then on, then off; by name within each.
List<Map> sortMonitors(List monitors) {
  int rank(Map m) => m['alerting'] == true ? 0 : (m['enabled'] == true ? 1 : 2);
  return monitors.cast<Map>().toList()..sort((a, b) {
    final r = rank(a).compareTo(rank(b));
    return r != 0
        ? r
        : '${a['Device']}'.toLowerCase().compareTo(
            '${b['Device']}'.toLowerCase(),
          );
  });
}

/// Newest first, at most [limit].
List<Map> recentEvents(List events, {int limit = 200}) {
  final l = events.cast<Map>().toList()
    ..sort((a, b) => '${b['Timestamp']}'.compareTo('${a['Timestamp']}'));
  return l.take(limit).toList();
}

String eventTitle(Map e) {
  final who = '${e['Device'] ?? ''}'.isNotEmpty
      ? '${e['Device']}'
      : '${e['Hostname'] ?? ''}'.isNotEmpty
      ? '${e['Hostname']}'
      : '${e['MAC'] ?? 'A device'}';
  return switch ('${e['Event']}') {
    'join' => '$who joined',
    'leave' => '$who left',
    'back' => '$who came back',
    'update' => '$who changed',
    final other => '$who: $other',
  };
}

/// "just now", "5m ago", "3h ago", "2d ago", or the date for older ones.
String ago(String stamp, DateTime now) {
  final t = DateTime.tryParse(stamp);
  if (t == null) return stamp;
  final d = now.difference(t);
  if (d.inMinutes < 1) return 'just now';
  if (d.inHours < 1) return '${d.inMinutes}m ago';
  if (d.inDays < 1) return '${d.inHours}h ago';
  if (d.inDays < 14) return '${d.inDays}d ago';
  return stamp.split('T').first;
}

// --- Tab -------------------------------------------------------------------

class ActivityTab extends StatefulWidget {
  final List alerts;
  final List monitors;
  final List events;
  final Future<void> Function() onRefresh;
  const ActivityTab({
    super.key,
    required this.alerts,
    required this.monitors,
    required this.events,
    required this.onRefresh,
  });

  @override
  State<ActivityTab> createState() => _ActivityTabState();
}

class _ActivityTabState extends State<ActivityTab> {
  int _seg = 0;

  @override
  Widget build(BuildContext context) {
    final alerting = widget.monitors
        .where((m) => (m as Map)['alerting'] == true)
        .length;
    return Column(
      children: [
        Padding(
          padding: const EdgeInsets.fromLTRB(14, 10, 14, 10),
          child: SizedBox(
            width: double.infinity,
            child: SegmentedButton<int>(
              showSelectedIcon: false,
              segments: [
                ButtonSegment(
                  value: 0,
                  label: Text('Alerts (${widget.alerts.length})'),
                ),
                ButtonSegment(
                  value: 1,
                  label: Text(
                    alerting > 0 ? 'Monitors ($alerting!)' : 'Monitors',
                  ),
                ),
                const ButtonSegment(value: 2, label: Text('Events')),
              ],
              selected: {_seg},
              onSelectionChanged: (s) => setState(() => _seg = s.first),
            ),
          ),
        ),
        const Divider(),
        Expanded(
          child: RefreshIndicator(
            onRefresh: widget.onRefresh,
            child: switch (_seg) {
              0 => _alerts(),
              1 => _monitors(),
              _ => _events(),
            },
          ),
        ),
      ],
    );
  }

  Widget _empty(IconData icon, Color color, String title, String sub) =>
      ListView(
        children: [
          const SizedBox(height: 90),
          Icon(icon, size: 32, color: color),
          const SizedBox(height: 10),
          Center(child: Text(title, style: const TextStyle(fontSize: 14))),
          const SizedBox(height: 4),
          Center(
            child: Text(
              sub,
              textAlign: TextAlign.center,
              style: TextStyle(fontSize: 12, color: Brand.offline),
            ),
          ),
        ],
      );

  Widget _row({
    required Color color,
    required IconData icon,
    required String title,
    required String sub,
    Widget? trailing,
  }) {
    final cs = Theme.of(context).colorScheme;
    return Container(
      padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 10),
      decoration: BoxDecoration(
        border: Border(
          left: BorderSide(color: color, width: 2.5),
          bottom: BorderSide(color: Brand.line),
        ),
      ),
      child: Row(
        children: [
          Container(
            width: 30,
            height: 30,
            decoration: BoxDecoration(
              color: color.withValues(alpha: .14),
              borderRadius: BorderRadius.circular(8),
            ),
            child: Icon(icon, size: 17, color: color),
          ),
          const SizedBox(width: 11),
          Expanded(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Text(
                  title,
                  style: const TextStyle(
                    fontSize: 14,
                    height: 1.25,
                    fontWeight: FontWeight.w600,
                  ),
                ),
                const SizedBox(height: 2),
                Text(
                  sub,
                  style: TextStyle(
                    fontSize: 12,
                    height: 1.25,
                    color: cs.onSurface.withValues(alpha: .5),
                  ),
                ),
              ],
            ),
          ),
          if (trailing != null) ...[const SizedBox(width: 8), trailing],
        ],
      ),
    );
  }

  Widget _tag(String text, Color color) => Container(
    padding: const EdgeInsets.symmetric(horizontal: 6, vertical: 2),
    decoration: BoxDecoration(
      color: color.withValues(alpha: .16),
      borderRadius: BorderRadius.circular(4),
    ),
    child: Text(
      text,
      style: TextStyle(
        fontSize: 10.5,
        color: color,
        fontWeight: FontWeight.w600,
      ),
    ),
  );

  Widget _alerts() {
    if (widget.alerts.isEmpty) {
      return _empty(
        Icons.check_circle_rounded,
        Brand.good,
        'No alerts',
        'Every device is behaving.',
      );
    }
    Color cl(String s) =>
        s == 'high' ? Brand.weak : (s == 'med' ? Brand.fair : Brand.offline);
    IconData ic(String s) => s == 'high'
        ? Icons.error_rounded
        : (s == 'med' ? Icons.warning_rounded : Icons.info_rounded);
    return ListView(
      children: [
        for (final a in widget.alerts.cast<Map>())
          _row(
            color: cl('${a['severity']}'),
            icon: ic('${a['severity']}'),
            title: '${a['device']}',
            sub: [
              '${a['desc']}',
              [
                if ('${a['ip'] ?? ''}'.isNotEmpty) a['ip'],
                if (a['rssi'] != null) '${a['rssi']} dBm',
              ].join('  ·  '),
            ].where((s) => s.isNotEmpty).join('\n'),
            trailing: _tag('${a['rule']}', cl('${a['severity']}')),
          ),
      ],
    );
  }

  Widget _monitors() {
    if (widget.monitors.isEmpty) {
      return _empty(
        Icons.visibility_off_rounded,
        Brand.offline,
        'No monitors',
        'Watch devices with: netinv monitor suggest',
      );
    }
    final now = DateTime.now();
    return ListView(
      children: [
        for (final m in sortMonitors(widget.monitors))
          () {
            final on = m['enabled'] == true;
            final alerting = m['alerting'] == true;
            final color = !on
                ? Brand.offline
                : alerting
                ? Brand.weak
                : Brand.good;
            final pct = m['battery'] is Map
                ? (m['battery'] as Map)['pct']
                : null;
            return _row(
              color: color,
              icon: alerting
                  ? Icons.priority_high_rounded
                  : pct != null
                  ? Icons.battery_std_rounded
                  : Icons.sensors_rounded,
              title: '${m['Device']}',
              sub: [
                on ? '${m['status']}' : 'off',
                'check: ${m['check']}',
                if ('${m['last_ok'] ?? ''}'.isNotEmpty)
                  'seen ${ago('${m['last_ok']}', now)}',
              ].join('  ·  '),
              trailing: alerting
                  ? _tag('alert', Brand.weak)
                  : (!on ? _tag('off', Brand.offline) : null),
            );
          }(),
      ],
    );
  }

  Widget _events() {
    final ev = recentEvents(widget.events);
    if (ev.isEmpty) {
      return _empty(
        Icons.history_rounded,
        Brand.offline,
        'No events yet',
        'Joins and departures appear once the watch job runs.',
      );
    }
    final now = DateTime.now();
    return ListView(
      children: [
        for (final e in ev)
          _row(
            color: switch ('${e['Event']}') {
              'join' => Brand.teal,
              'back' => Brand.good,
              'leave' => Brand.fair,
              _ => Brand.offline,
            },
            icon: switch ('${e['Event']}') {
              'join' => Icons.login_rounded,
              'back' => Icons.replay_rounded,
              'leave' => Icons.logout_rounded,
              _ => Icons.edit_rounded,
            },
            title: eventTitle(e),
            sub: [
              ago('${e['Timestamp']}', now),
              if ('${e['IP'] ?? ''}'.isNotEmpty) '${e['IP']}',
              if ('${e['Band'] ?? ''}'.isNotEmpty) '${e['Band']}',
            ].join('  ·  '),
          ),
      ],
    );
  }
}
