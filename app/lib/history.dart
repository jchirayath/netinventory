// One device's comings and goings (GET /api/history?mac=), as the web
// dialog shows them: stat tiles, a per-day online timeline, the Wi-Fi
// signal over time, and recent events. Also the shared "last seen" wording.
import 'package:flutter/material.dart';

import 'api.dart';
import 'theme.dart';

// --- Pure helpers (unit-tested) ----------------------------------------------

const _months = [
  'Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun',
  'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec',
];
const _weekdays = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];

/// A timestamp ('YYYY-MM-DD' or 'YYYY-MM-DDTHH:MM:SS', local time) as the
/// web pages say it: "today 10:12", "yesterday 23:15", "Nov 27 23:15 (3d
/// ago)", with the year when it isn't this one. '' for no timestamp.
String seenText(String? s, DateTime now) {
  if (s == null || s.isEmpty) return '';
  final t = DateTime.tryParse(s.length > 10 ? s : '${s}T00:00:00');
  if (t == null) return s;
  final day = DateTime(t.year, t.month, t.day);
  final today = DateTime(now.year, now.month, now.day);
  final dd = (today.difference(day).inHours / 24).round();
  final hm = s.length >= 16 ? ' ${s.substring(11, 16)}' : '';
  if (dd == 0) return 'today$hm';
  if (dd == 1) return 'yesterday$hm';
  return '${_months[t.month - 1]} ${t.day}'
      '${t.year != now.year ? ' ${t.year}' : ''}$hm'
      '${dd >= 0 && dd < 60 ? ' (${dd}d ago)' : ''}';
}

/// A day with no time of day, past or coming, as the web's dayAt says it:
/// "today", "yesterday", "tomorrow", "Nov 21", "Sep 19 2027" (the year when
/// it isn't this one). For battery changes and when one is due. '' for none.
String dayText(String? s, DateTime now) {
  if (s == null || s.length < 10) return s ?? '';
  final t = DateTime.tryParse(s.substring(0, 10));
  if (t == null) return s;
  final dd = (DateTime(now.year, now.month, now.day).difference(t).inHours / 24).round();
  if (dd == 0) return 'today';
  if (dd == 1) return 'yesterday';
  if (dd == -1) return 'tomorrow';
  return '${_months[t.month - 1]} ${t.day}${t.year != now.year ? ' ${t.year}' : ''}';
}

/// A device row's last seen: "now" when online, else [seenText] of its
/// last_seen_at (or LastSeen's date from an older agent).
String deviceSeen(Map d, DateTime now) => d['Status'] == 'online'
    ? 'now'
    : seenText('${d['last_seen_at'] ?? d['LastSeen'] ?? ''}', now);

/// A duration in milliseconds as "<1 min", "12 min", "3.5 h", "2.0 days".
String durText(num? ms) {
  if (ms == null) return '—';
  final m = (ms / 60000).round();
  if (m < 1) return '<1 min';
  if (m < 60) return '$m min';
  final h = m / 60;
  if (h < 24) return h < 10 ? '${h.toStringAsFixed(1)} h' : '${h.round()} h';
  final d = h / 24;
  return d < 10 ? '${d.toStringAsFixed(1)} days' : '${d.round()} days';
}

/// Online periods [[start, end|null]] as DateTimes; an open one ends [now].
List<(DateTime, DateTime)> parseSpans(List? spans, DateTime now) {
  final out = <(DateTime, DateTime)>[];
  for (final s in spans ?? const []) {
    if (s is! List || s.isEmpty) continue;
    final a = DateTime.tryParse('${s[0]}');
    if (a == null) continue;
    final b = s.length > 1 && s[1] != null ? DateTime.tryParse('${s[1]}') : null;
    out.add((a, b ?? now));
  }
  return out;
}

/// The parts of [day] (midnight to midnight) each span covers, as fractions
/// of the day [(from, to)], clipped to [now].
List<(double, double)> daySegments(
    List<(DateTime, DateTime)> spans, DateTime day, DateTime now) {
  final start = DateTime(day.year, day.month, day.day);
  final end = DateTime(day.year, day.month, day.day + 1);
  const dayMs = 86400000.0;
  final out = <(double, double)>[];
  for (final (a, b0) in spans) {
    final b = b0.isAfter(now) ? now : b0;
    if (!b.isAfter(start) || !a.isBefore(end)) continue;
    final s = a.isBefore(start) ? start : a;
    final e = b.isAfter(end) ? end : b;
    if (!e.isAfter(s)) continue;
    out.add((s.difference(start).inMilliseconds / dayMs,
        e.difference(start).inMilliseconds / dayMs));
  }
  return out;
}

/// An event's kind as the web shows it: ('up'|'down'|'new'|'other', label).
(String, String) eventKind(String e) => switch (e) {
      'back' || 'online' => ('up', 'online'),
      'join' => ('new', 'first seen'),
      'leave' || 'offline' => ('down', 'offline'),
      'update' => ('other', 'changed'),
      _ => ('other', e),
    };

/// Signal readings [[time, rssi]] -> (time, dBm), oldest first.
List<(DateTime, int)> parseSignal(List? sig) {
  final out = <(DateTime, int)>[];
  for (final p in sig ?? const []) {
    if (p is! List || p.length < 2) continue;
    final t = DateTime.tryParse('${p[0]}');
    final v = p[1];
    if (t != null && v is num) out.add((t, v.toInt()));
  }
  return out;
}

// --- Widget ------------------------------------------------------------------

/// The history of one of [macs] (chips switch between a wired and a Wi-Fi
/// MAC), starting with [initial] or the first.
class DeviceHistory extends StatefulWidget {
  final Api api;
  final List<String> macs;
  final String? initial;
  final int days; // timeline rows
  const DeviceHistory(
      {super.key, required this.api, required this.macs, this.initial, this.days = 14});

  @override
  State<DeviceHistory> createState() => _DeviceHistoryState();
}

class _DeviceHistoryState extends State<DeviceHistory> {
  late String _mac;
  late Future<Map<String, dynamic>> _load;

  @override
  void initState() {
    super.initState();
    _mac = widget.initial != null && widget.macs.contains(widget.initial)
        ? widget.initial!
        : (widget.macs.isEmpty ? '' : widget.macs.first);
    _load = _fetch();
  }

  Future<Map<String, dynamic>> _fetch() =>
      _mac.isEmpty ? Future.value(const {}) : widget.api.history(_mac);

  void _pick(String m) => setState(() {
        _mac = m;
        _load = _fetch();
      });

  @override
  Widget build(BuildContext context) {
    final muted = TextStyle(fontSize: 12, color: Brand.offline);
    if (_mac.isEmpty) {
      return Text('No network address of its own, so no online history.', style: muted);
    }
    return Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
      if (widget.macs.length > 1) ...[
        Wrap(spacing: 6, runSpacing: 6, children: [
          for (final m in widget.macs)
            ChoiceChip(
              label: Text(m, style: const TextStyle(fontSize: 11, fontFamily: 'Menlo')),
              selected: m == _mac,
              showCheckmark: false,
              visualDensity: VisualDensity.compact,
              onSelected: (_) => _pick(m),
            ),
        ]),
        const SizedBox(height: 8),
      ],
      FutureBuilder<Map<String, dynamic>>(
        future: _load,
        builder: (c, snap) {
          if (snap.hasError) {
            return Text(
                snap.error is ApiError && (snap.error as ApiError).notFound
                    ? 'This agent keeps no history (update it to see one).'
                    : 'History unavailable: ${snap.error}',
                style: muted);
          }
          final h = snap.data;
          if (h == null) {
            return const Padding(
                padding: EdgeInsets.all(8),
                child: SizedBox(
                    width: 16, height: 16, child: CircularProgressIndicator(strokeWidth: 2)));
          }
          return _body(h);
        },
      ),
    ]);
  }

  Widget _section(String t) => Padding(
        padding: const EdgeInsets.only(top: 12, bottom: 5),
        child: Text(t,
            style: TextStyle(
                fontSize: 11.5, fontWeight: FontWeight.w700, color: Brand.offline)),
      );

  Widget _body(Map<String, dynamic> h) {
    final now = DateTime.tryParse('${h['now'] ?? ''}') ?? DateTime.now();
    final st = (h['stats'] as Map?) ?? const {};
    final tiles = <(String, String)>[
      ('Online, ${h['days'] ?? 30} days', '${st['online_pct'] ?? 0}%'),
      ('Visits', '${st['visits'] ?? 0}'),
      ('Typical visit',
          durText(st['median_visit_s'] == null ? null : (st['median_visit_s'] as num) * 1000)),
      ('Last seen',
          h['status'] == 'online'
              ? 'now'
              : (seenText('${h['last_seen_at'] ?? h['last_seen'] ?? ''}', now).isEmpty
                  ? '—'
                  : seenText('${h['last_seen_at'] ?? h['last_seen'] ?? ''}', now))),
      ('First seen', '${h['first_seen'] ?? ''}'.isEmpty ? '—' : '${h['first_seen']}'.split('T').first),
    ];
    final spans = parseSpans(h['spans'] as List?, now);
    final signal = parseSignal(h['signal'] as List?);
    final events = ((h['events'] as List?) ?? const [])
        .cast<Map>()
        .where((e) => e['Event'] != 'update' || '${e['IP'] ?? ''}'.isNotEmpty)
        .take(40)
        .toList();
    return Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
      Wrap(spacing: 6, runSpacing: 6, children: [
        for (final (k, v) in tiles)
          Container(
            width: 96,
            padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 6),
            decoration: BoxDecoration(
                color: Brand.ink,
                borderRadius: BorderRadius.circular(8),
                border: Border.all(color: Brand.line)),
            child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
              Text(k.toUpperCase(),
                  maxLines: 1,
                  overflow: TextOverflow.ellipsis,
                  style: TextStyle(fontSize: 8.5, letterSpacing: .4, color: Brand.offline)),
              const SizedBox(height: 2),
              Text(v,
                  maxLines: 1,
                  overflow: TextOverflow.ellipsis,
                  style: const TextStyle(fontSize: 13, fontWeight: FontWeight.w600)),
            ]),
          ),
      ]),
      _section('Online, last ${widget.days} days'),
      Timeline(spans: spans, now: now, days: widget.days),
      if (signal.length > 1) ...[
        _section('Wi-Fi signal, last ${h['days'] ?? 30} days'),
        SignalChart(points: signal, start: DateTime.tryParse('${h['start'] ?? ''}'), now: now),
      ],
      _section('Events'),
      if (events.isEmpty)
        Text('No events logged for this device.',
            style: TextStyle(fontSize: 12, color: Brand.offline))
      else
        for (final e in events) _eventRow(e, now),
    ]);
  }

  Widget _eventRow(Map e, DateTime now) {
    final (k, label) = eventKind('${e['Event']}');
    final c = switch (k) {
      'up' => Brand.good,
      'down' => Brand.offline,
      'new' => Brand.teal,
      _ => Brand.fair,
    };
    final t = DateTime.tryParse('${e['Timestamp']}');
    return Padding(
      padding: const EdgeInsets.symmetric(vertical: 2),
      child: Row(children: [
        SizedBox(
          width: 118,
          child: Text(
              t == null
                  ? '${e['Timestamp']}'
                  : '${_weekdays[t.weekday - 1]}, ${_months[t.month - 1]} ${t.day} '
                      '${'${e['Timestamp']}'.length >= 16 ? '${e['Timestamp']}'.substring(11, 16) : ''}',
              style: const TextStyle(fontSize: 11.5)),
        ),
        Container(
          padding: const EdgeInsets.symmetric(horizontal: 6, vertical: 1),
          decoration:
              BoxDecoration(color: c.withValues(alpha: .15), borderRadius: BorderRadius.circular(8)),
          child: Text(label, style: TextStyle(fontSize: 10.5, color: c, fontWeight: FontWeight.w600)),
        ),
        const SizedBox(width: 8),
        Expanded(
            child: Text('${e['IP'] ?? ''}',
                style: TextStyle(fontSize: 11, color: Brand.offline))),
      ]),
    );
  }
}

/// One row per day, newest first, with a bar for each online period.
class Timeline extends StatelessWidget {
  final List<(DateTime, DateTime)> spans;
  final DateTime now;
  final int days;
  const Timeline({super.key, required this.spans, required this.now, this.days = 7});

  @override
  Widget build(BuildContext context) {
    final rows = <Widget>[];
    for (var i = 0; i < days; i++) {
      final day = DateTime(now.year, now.month, now.day - i);
      final segs = daySegments(spans, day, now);
      rows.add(Padding(
        padding: const EdgeInsets.symmetric(vertical: 1.5),
        child: Row(children: [
          SizedBox(
            width: 74,
            child: Text('${_weekdays[day.weekday - 1]}, ${_months[day.month - 1]} ${day.day}',
                style: TextStyle(fontSize: 10, color: Brand.offline)),
          ),
          Expanded(
            child: LayoutBuilder(builder: (c, box) {
              final w = box.maxWidth;
              return Container(
                height: 10,
                decoration: BoxDecoration(
                    color: Brand.ink, borderRadius: BorderRadius.circular(3)),
                child: Stack(children: [
                  for (final (a, b) in segs)
                    Positioned(
                      left: a * w,
                      width: ((b - a) * w).clamp(2.0, w),
                      top: 0,
                      bottom: 0,
                      child: Container(
                        decoration: BoxDecoration(
                            color: (b - a) * 1440 < 15 ? Brand.tealSoft.withValues(alpha: .6) : Brand.teal,
                            borderRadius: BorderRadius.circular(2)),
                      ),
                    ),
                ]),
              );
            }),
          ),
        ]),
      ));
    }
    return Column(children: [
      ...rows,
      Padding(
        padding: const EdgeInsets.only(left: 74, top: 2),
        child: Row(
          mainAxisAlignment: MainAxisAlignment.spaceBetween,
          children: [
            for (final l in ['0:00', '6:00', '12:00', '18:00', '24:00'])
              Text(l, style: TextStyle(fontSize: 9, color: Brand.offline)),
          ],
        ),
      ),
    ]);
  }
}

/// Signal over time over good / fair / weak bands, with a one-line summary.
class SignalChart extends StatelessWidget {
  final List<(DateTime, int)> points;
  final DateTime? start;
  final DateTime now;
  const SignalChart({super.key, required this.points, this.start, required this.now});

  @override
  Widget build(BuildContext context) {
    final vals = points.map((p) => p.$2).toList();
    final avg = (vals.reduce((a, b) => a + b) / vals.length).round();
    final worst = vals.reduce((a, b) => a < b ? a : b);
    final best = vals.reduce((a, b) => a > b ? a : b);
    return Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
      SizedBox(
        height: 90,
        width: double.infinity,
        child: CustomPaint(
            painter: _SignalPainter(points, start ?? points.first.$1, now)),
      ),
      const SizedBox(height: 3),
      Text('now ${vals.last} dBm · average $avg · worst $worst · best $best '
          '(${vals.length} readings; above −67 good, below −75 weak)',
          style: TextStyle(fontSize: 10.5, color: Brand.offline)),
    ]);
  }
}

class _SignalPainter extends CustomPainter {
  final List<(DateTime, int)> pts;
  final DateTime t0, t1;
  _SignalPainter(this.pts, this.t0, this.t1);

  @override
  void paint(Canvas canvas, Size size) {
    final lo = [-90, ...pts.map((p) => p.$2)].reduce((a, b) => a < b ? a : b).toDouble();
    final hi = [-40, ...pts.map((p) => p.$2)].reduce((a, b) => a > b ? a : b).toDouble();
    final span = t1.difference(t0).inMilliseconds.toDouble();
    double x(DateTime t) => span <= 0 ? 0 : t.difference(t0).inMilliseconds / span * size.width;
    double y(num v) => (hi - v) / (hi - lo) * size.height;
    void band(double a, double b, Color c) {
      final top = y(a.clamp(lo, hi)), bot = y(b.clamp(lo, hi));
      canvas.drawRect(Rect.fromLTRB(0, top, size.width, bot),
          Paint()..color = c.withValues(alpha: .08));
    }

    band(hi, -67, Brand.good);
    band(-67, -75, Brand.fair);
    band(-75, lo, Brand.weak);
    final path = Path();
    for (var i = 0; i < pts.length; i++) {
      final px = x(pts[i].$1), py = y(pts[i].$2);
      i == 0 ? path.moveTo(px, py) : path.lineTo(px, py);
    }
    canvas.drawPath(
        path,
        Paint()
          ..color = Brand.teal
          ..style = PaintingStyle.stroke
          ..strokeWidth = 1.6);
  }

  @override
  bool shouldRepaint(_SignalPainter old) => old.pts != pts;
}
