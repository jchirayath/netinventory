// Batteries tab: each battery device's level, last change and log, and a
// form to log a change. Data comes from /api/batteries (netinv battery.py).
import 'package:flutter/material.dart';

import 'api.dart';
import 'edit.dart';
import 'history.dart';
import 'theme.dart';

// --- Pure view logic (unit-tested without a running app) -------------------

Color batteryColor(int? pct) => pct == null
    ? Brand.offline
    : pct <= 20
        ? Brand.weak
        : pct <= 50
            ? Brand.fair
            : Brand.good;

int? batteryPct(Map s) => s['pct'] is int ? s['pct'] as int : null;

/// The device's own low level ([s]['threshold'], default 20%).
int batteryThreshold(Map s) => s['threshold'] is int ? s['threshold'] as int : 20;

/// Offline for hours while its app still says 'ok' ([s]['possibly_dead'],
/// netinv battery.possibly_dead): its battery has likely run out.
bool batteryPossiblyDead(Map s) => s['possibly_dead'] == true;

/// At or below its own low level, or possibly dead.
bool batteryLow(Map s) =>
    batteryPossiblyDead(s) ||
    (batteryPct(s) != null && batteryPct(s)! <= batteryThreshold(s));

/// The level colour, red for a possibly dead battery whatever it last said.
Color batteryColorOf(Map s) => batteryPossiblyDead(s) ? Brand.weak : batteryColor(batteryPct(s));

/// Tracked by itself this week (the agent's auto-tracking): shown as new.
bool batteryNew(Map s) => '${s['new'] ?? ''}'.isNotEmpty;

/// A raw cloud or Bluetooth id with no room ('H5101_4670'): worth naming.
bool batteryNeedsName(Map s) =>
    '${s['room'] ?? ''}'.isEmpty &&
    batteryName(s) == '${s['device']}' &&
    RegExp(r'^H\d{4}_|_[0-9A-F]{4}$').hasMatch('${s['device']}');

/// One level reading from battery_history.csv.
class LevelReading {
  final DateTime time;
  final int pct;
  final String label, by;
  const LevelReading(this.time, this.pct, this.label, this.by);
}

/// The readings in a GET /api/battery answer ({history: [{Time, Pct, Level,
/// Provider}]}), oldest first, skipping rows with no usable time or percent.
List<LevelReading> levelReadings(Map? battery) {
  final out = <LevelReading>[];
  for (final h in (battery?['history'] as List?) ?? const []) {
    if (h is! Map) continue;
    final t = DateTime.tryParse('${h['Time'] ?? ''}');
    final p = int.tryParse('${h['Pct'] ?? ''}');
    if (t == null || p == null) continue;
    out.add(LevelReading(t, p.clamp(0, 100), '${h['Level'] ?? ''}', '${h['Provider'] ?? ''}'));
  }
  out.sort((a, b) => a.time.compareTo(b.time));
  return out;
}

/// Level over time, with 20% and 50% guide lines.
class LevelChart extends StatelessWidget {
  final List<LevelReading> readings;
  const LevelChart(this.readings, {super.key});
  @override
  Widget build(BuildContext context) => SizedBox(
      height: 90, width: double.infinity, child: CustomPaint(painter: _LevelPainter(readings)));
}

class _LevelPainter extends CustomPainter {
  final List<LevelReading> r;
  _LevelPainter(this.r);
  @override
  void paint(Canvas c, Size s) {
    final guide = Paint()
      ..color = Brand.line
      ..strokeWidth = 1;
    double y(int p) => (1 - p / 100) * (s.height - 4) + 2;
    for (final p in [0, 20, 50, 100]) {
      c.drawLine(Offset(0, y(p)), Offset(s.width, y(p)), guide);
    }
    if (r.isEmpty) return;
    final t0 = r.first.time.millisecondsSinceEpoch.toDouble();
    var span = r.last.time.millisecondsSinceEpoch - t0;
    if (span < 3600000) span = 3600000;
    double x(LevelReading e) => (e.time.millisecondsSinceEpoch - t0) / span * s.width;
    final line = Paint()
      ..color = batteryColor(r.last.pct)
      ..strokeWidth = 2
      ..style = PaintingStyle.stroke;
    final path = Path()..moveTo(x(r.first), y(r.first.pct));
    for (final e in r.skip(1)) {
      path.lineTo(x(e), y(e.pct));
    }
    c.drawPath(path, line);
    if (r.length == 1) c.drawCircle(Offset(x(r.first), y(r.first.pct)), 3, line);
  }

  @override
  bool shouldRepaint(_LevelPainter old) => old.r != r;
}

/// Devices whose name, room, type, app, model or battery type contains [q]
/// (case-insensitive), keeping the agent's order (worst level first).
List<Map> filterBatteries(List devices, String q) {
  final needle = q.trim().toLowerCase();
  return devices
      .map((d) => d as Map)
      .where((d) =>
          needle.isEmpty ||
          [d['device'], d['name'], d['room'], d['type'], d['app_label'], d['model'],
                  d['battery']]
              .map((v) => '${v ?? ''}')
              .join(' ')
              .toLowerCase()
              .contains(needle))
      .toList();
}

/// The name to show: the friendly home.csv name, else the monitor's.
String batteryName(Map s) =>
    '${s['name'] ?? ''}'.isNotEmpty ? '${s['name']}' : '${s['device']}';

const batteryGroups = {'': 'None', 'room': 'Room', 'type': 'Type', 'app_label': 'App'};

/// Rows for the list: with [groupBy] ('room' / 'type' / 'app_label'), a
/// header map {'__grp': label, 'items': [...]} before each group's devices
/// (groups sorted by name, '(no room)' and the like last; a collapsed group
/// keeps only its header). Without, just [devices].
List groupBatteries(List<Map> devices, String groupBy, {Set<String> collapsed = const {}}) {
  if (groupBy.isEmpty) return devices;
  final none = '(no ${batteryGroups[groupBy]!.toLowerCase()})';
  final groups = <String, List<Map>>{};
  for (final d in devices) {
    final k = '${d[groupBy] ?? ''}';
    groups.putIfAbsent(k.isEmpty ? none : k, () => []).add(d);
  }
  final keys = groups.keys.toList()
    ..sort((a, b) => a == none
        ? 1
        : b == none
            ? -1
            : a.toLowerCase().compareTo(b.toLowerCase()));
  return [
    for (final k in keys) ...[
      {'__grp': k, 'items': groups[k]!},
      if (!collapsed.contains('$groupBy:$k')) ...groups[k]!,
    ]
  ];
}

/// "84%", "10% (low)", or "no reading". Blink and Flume report only a word
/// ([s]['coarse']): that word, "OK" or "Low", never a made-up "100%".
String batteryLevelText(Map s) {
  final p = batteryPct(s);
  if (p == null) return 'no reading';
  if (batteryPossiblyDead(s)) return 'Possibly dead battery';
  final label = '${s['label'] ?? ''}';
  if (s['coarse'] == true && label.isNotEmpty) {
    return label.length <= 2 ? label.toUpperCase() : label[0].toUpperCase() + label.substring(1);
  }
  // a number that only repeats the percent ('22.0') adds nothing
  return label.isNotEmpty && double.tryParse(label) == null ? '$p% ($label)' : '$p%';
}

/// True when the level is only a word, so a bar would mislead.
bool batteryCoarse(Map s) => s['coarse'] == true && batteryPct(s) != null;

/// "offline since today 09:20" / "offline since Nov 24 08:00 (2d ago)" (as
/// the web says it), "offline", or '' when online or not checked. A camera
/// can read OK and be offline.
String batteryOfflineText(Map s, String today) {
  if (s['online'] != false) return '';
  final t = '${s['offline_since'] ?? ''}';
  if (t.length < 10) return 'offline';
  final now = DateTime.tryParse('${today}T12:00:00') ?? DateTime.now();
  return 'offline since ${seenText(t, now)}';
}

/// True when the expected next change ([s]['next_due'], YYYY-MM-DD) is
/// today or past, or the level forecast is a week off or less.
bool batteryDue(Map s, String today) {
  if (batteryPossiblyDead(s)) return true;
  final f = s['forecast'];
  if (f is Map && f['days'] is int && (f['days'] as int) <= 7) return true;
  final due = '${s['next_due'] ?? ''}';
  return due.isNotEmpty && due.compareTo(today) <= 0;
}

/// "reaches 20% around 2027-05-24 (falling ~12.9 points a month)" from the
/// level trend's [s]['forecast'] ({date, days, per_month, at}), or ''.
String batteryForecastText(Map s, {DateTime? now}) {
  final f = s['forecast'];
  if (f is! Map || f['date'] == null) return '';
  return 'reaches ${f['at'] ?? 20}% around ${dayText('${f['date']}', now ?? DateTime.now())}'
      '${f['per_month'] != null ? ' (falling ~${f['per_month']} points a month)' : ''}';
}

/// One line per battery, newest first, from [s]['cycles'] ({from, to, days,
/// event, battery, ongoing, per_month}): "2026-12-21 charged · 30 days so
/// far · ~12.5 pts/month". Shrinking days or a faster drain from one to the
/// next is a pack wearing out.
List<String> batteryCycleLines(Map s, {DateTime? now}) {
  final c = s['cycles'];
  if (c is! List) return const [];
  return [
    for (final x in c.reversed.whereType<Map>())
      [
        '${dayText('${x['from'] ?? ''}', now ?? DateTime.now())} ${x['event'] ?? ''}',
        x['ongoing'] == true
            ? '${x['days']} day${x['days'] == 1 ? '' : 's'} so far'
            : 'lasted ${x['days']} day${x['days'] == 1 ? '' : 's'}',
        if (x['per_month'] != null) '~${x['per_month']} pts/month',
        if ('${x['battery'] ?? ''}'.isNotEmpty) '${x['battery']}',
      ].join(' · '),
  ];
}

/// When to expect the next change: the forecast date ("~2027-05-24"), else
/// the average gap's next_due, else ''.
String batteryNextText(Map s, {DateTime? now}) {
  final n = now ?? DateTime.now();
  final f = s['forecast'];
  if (f is Map && f['date'] != null) return '~${dayText('${f['date']}', n)}';
  final due = '${s['next_due'] ?? ''}';
  return due.isEmpty ? '' : 'next ~${dayText(due, n)}';
}

/// Devices at or below their own low level (the tab's badge, as the web's).
int lowBatteryCount(List devices) => devices.where((d) => batteryLow(d as Map)).length;

String isoDate(DateTime d) =>
    '${d.year.toString().padLeft(4, '0')}-${d.month.toString().padLeft(2, '0')}-${d.day.toString().padLeft(2, '0')}';

// --- Widget -----------------------------------------------------------------

class BatteriesTab extends StatefulWidget {
  final Api api;
  final Map<String, dynamic> data; // /api/batteries
  final String? error; // the load failed: say so, not "no devices"
  final Future<void> Function() onChanged;

  /// False for a view-only user: no Log, Edit details or entry edits.
  final bool canEdit;
  const BatteriesTab(
      {super.key,
      required this.api,
      required this.data,
      this.error,
      required this.onChanged,
      this.canEdit = true});

  @override
  State<BatteriesTab> createState() => _BatteriesTabState();
}

class _BatteriesTabState extends State<BatteriesTab> {
  String _q = '';
  String _groupBy = '';
  final Set<String> _collapsed = {};

  List get _devices => (widget.data['devices'] as List?) ?? const [];
  List get _log => (widget.data['log'] as List?) ?? const [];
  List<String> get _events =>
      ((widget.data['events'] as List?) ?? const ['replaced', 'charged', 'checked', 'note'])
          .map((e) => '$e')
          .toList();

  void _say(String msg) =>
      ScaffoldMessenger.of(context).showSnackBar(SnackBar(content: Text(msg)));

  String _explain(WriteResult r) => explainWrite(r);

  Future<void> _openForm({String device = '', Map? entry}) async {
    final s = _devices.cast<Map>().where((x) => x['device'] == device);
    final initialDevice = '${entry?['Device'] ?? device}';
    TextEditingController? devField; // the Autocomplete's own field
    final bat = TextEditingController(
        text: entry?['Battery'] ?? (s.isNotEmpty ? '${s.first['battery'] ?? ''}' : ''));
    final lvl = TextEditingController(text: entry?['Level'] ?? '');
    final notes = TextEditingController(text: entry?['Notes'] ?? '');
    var event = '${entry?['Event'] ?? 'replaced'}';
    var date = DateTime.tryParse('${entry?['Date'] ?? ''}') ?? DateTime.now();
    final names = {
      ..._devices.map((d) => '${(d as Map)['device']}'),
      ..._log.map((e) => '${(e as Map)['Device']}'),
    }.toList()
      ..sort();

    final saved = await showDialog<bool>(
      context: context,
      builder: (c) => StatefulBuilder(
        builder: (c, setD) => AlertDialog(
          title: Text(entry == null ? 'Log battery change' : 'Edit entry'),
          content: SizedBox(
            width: 360,
            child: SingleChildScrollView(
              child: Column(mainAxisSize: MainAxisSize.min, children: [
                Autocomplete<String>(
                  initialValue: TextEditingValue(text: initialDevice),
                  optionsBuilder: (v) => names.where(
                      (n) => n.toLowerCase().contains(v.text.toLowerCase())),
                  fieldViewBuilder: (c, ctrl, focus, onSubmit) {
                    devField = ctrl;
                    return TextField(
                        controller: ctrl,
                        focusNode: focus,
                        decoration: const InputDecoration(labelText: 'Device'));
                  },
                ),
                const SizedBox(height: 8),
                Row(children: [
                  Expanded(
                    child: DropdownButtonFormField<String>(
                      initialValue: _events.contains(event) ? event : _events.first,
                      decoration: const InputDecoration(labelText: 'What happened'),
                      items: [
                        for (final e in _events)
                          DropdownMenuItem(value: e, child: Text(e))
                      ],
                      onChanged: (v) => setD(() => event = v ?? event),
                    ),
                  ),
                  const SizedBox(width: 10),
                  TextButton.icon(
                    icon: const Icon(Icons.event_rounded, size: 18),
                    label: Text(isoDate(date)),
                    onPressed: () async {
                      final d = await showDatePicker(
                          context: c,
                          initialDate: date,
                          firstDate: DateTime(2000),
                          lastDate: DateTime.now());
                      if (d != null) setD(() => date = d);
                    },
                  ),
                ]),
                TextField(
                    controller: bat,
                    decoration: const InputDecoration(
                        labelText: 'Battery', hintText: 'e.g. 2x CR123A')),
                TextField(
                    controller: lvl,
                    keyboardType: TextInputType.number,
                    decoration: const InputDecoration(
                        labelText: 'Level % (optional)')),
                TextField(
                    controller: notes,
                    maxLines: 3,
                    minLines: 1,
                    decoration: const InputDecoration(labelText: 'Notes')),
              ]),
            ),
          ),
          actions: [
            TextButton(
                onPressed: () => Navigator.pop(c, false), child: const Text('Cancel')),
            FilledButton(
                onPressed: () => Navigator.pop(c, true), child: const Text('Save')),
          ],
        ),
      ),
    );
    if (saved != true || !mounted) return;
    final body = {
      'device': (devField?.text ?? initialDevice).trim(),
      'event': event,
      'date': isoDate(date),
      'battery': bat.text.trim(),
      'level': lvl.text.trim(),
      'notes': notes.text.trim(),
    };
    final r = await (entry == null
        ? widget.api.logBattery(body)
        : widget.api.editBattery('${entry['Id']}', body));
    if (!mounted) return;
    if (r.ok) {
      _say(entry == null
          ? 'Logged $event for ${body['device']}'
          : 'Updated ${body['device']}');
      await widget.onChanged();
    } else {
      _say('Not saved: ${_explain(r)}');
    }
  }

  Future<void> _editDetails(Map s) async {
    final device = '${s['device']}';
    final name = TextEditingController(text: batteryName(s));
    final rooms = ((widget.data['rooms'] as List?) ?? const []).map((r) => '$r').toList();
    final types = ((widget.data['types'] as List?) ?? const []).map((t) => '$t').toList();
    var room = rooms.contains('${s['room']}') ? '${s['room']}' : '';
    var type = types.contains('${s['type']}') ? '${s['type']}' : '';
    var tracked = s['tracked'] == true;
    final saved = await showDialog<bool>(
      context: context,
      builder: (c) => StatefulBuilder(
        builder: (c, setD) => AlertDialog(
          title: const Text('Edit details'),
          content: SizedBox(
            width: 360,
            child: Column(mainAxisSize: MainAxisSize.min, children: [
              if (batteryName(s) != device)
                Align(
                    alignment: Alignment.centerLeft,
                    child: Text(device, style: TextStyle(fontSize: 12, color: Brand.offline))),
              TextField(
                  controller: name,
                  decoration: const InputDecoration(
                      labelText: 'Name', hintText: 'e.g. Office Humidor Thermometer')),
              DropdownButtonFormField<String>(
                initialValue: room,
                decoration: const InputDecoration(labelText: 'Room'),
                items: [
                  const DropdownMenuItem(value: '', child: Text('(none)')),
                  for (final r in rooms) DropdownMenuItem(value: r, child: Text(r)),
                ],
                onChanged: (v) => setD(() => room = v ?? ''),
              ),
              DropdownButtonFormField<String>(
                initialValue: type,
                decoration: const InputDecoration(labelText: 'Type'),
                items: [
                  const DropdownMenuItem(value: '', child: Text('(none)')),
                  for (final t in types) DropdownMenuItem(value: t, child: Text(t)),
                ],
                onChanged: (v) => setD(() => type = v ?? ''),
              ),
              SwitchListTile(
                contentPadding: EdgeInsets.zero,
                title: const Text('Track its battery'),
                subtitle: const Text('Alert at 20%. Off for plugged-in devices.'),
                value: tracked,
                onChanged: (v) => setD(() => tracked = v),
              ),
            ]),
          ),
          actions: [
            TextButton(onPressed: () => Navigator.pop(c, false), child: const Text('Cancel')),
            FilledButton(onPressed: () => Navigator.pop(c, true), child: const Text('Save')),
          ],
        ),
      ),
    );
    if (saved != true || !mounted) return;
    final r = await widget.api.setBatteryDevice(device,
        name: name.text.trim(), room: room, type: type, tracked: tracked);
    if (!mounted) return;
    _say(r.ok ? 'Saved ${name.text.trim()}' : 'Not saved: ${_explain(r)}');
    if (r.ok) await widget.onChanged();
  }

  Future<void> _delete(Map e) async {
    final yes = await showDialog<bool>(
      context: context,
      builder: (c) => AlertDialog(
        title: const Text('Delete entry?'),
        content: Text('The ${e['Event']} entry for ${e['Device']} on ${e['Date']}.'),
        actions: [
          TextButton(
              onPressed: () => Navigator.pop(c, false), child: const Text('Cancel')),
          FilledButton(
              onPressed: () => Navigator.pop(c, true), child: const Text('Delete')),
        ],
      ),
    );
    if (yes != true || !mounted) return;
    final r = await widget.api.deleteBattery('${e['Id']}');
    if (!mounted) return;
    _say(r.ok ? 'Deleted' : 'Not deleted: ${_explain(r)}');
    if (r.ok) await widget.onChanged();
  }

  void _showDevice(Map s) {
    final name = '${s['device']}'; // the monitor's name: what log entries use
    final entries = _log.cast<Map>().where((e) => e['Device'] == name).toList();
    final cs = Theme.of(context).colorScheme;
    // Full level history; an older agent without /api/battery shows none,
    // any other failure is shown as one (null readings + the error).
    String? readingsError;
    final readings = widget.api
        .battery(name)
        .then((m) => levelReadings(m))
        .catchError((Object e) {
      if (e is! ApiError || !e.notFound) readingsError = '$e';
      return <LevelReading>[];
    });
    showModalBottomSheet(
      context: context,
      isScrollControlled: true,
      builder: (c) => DraggableScrollableSheet(
        expand: false,
        initialChildSize: .6,
        builder: (c, scroll) => ListView(
          controller: scroll,
          padding: const EdgeInsets.fromLTRB(18, 14, 18, 24),
          children: [
            Row(children: [
              Expanded(
                child: Text(batteryName(s),
                    style: const TextStyle(fontSize: 17, fontWeight: FontWeight.w700)),
              ),
              if (widget.canEdit)
              TextButton.icon(
                icon: const Icon(Icons.edit_rounded, size: 16),
                label: const Text('Edit details'),
                onPressed: () {
                  Navigator.pop(c);
                  _editDetails(s);
                },
              ),
            ]),
            if ('${s['model'] ?? ''}'.isNotEmpty)
              Text('${s['model']}',
                  style: TextStyle(fontSize: 12, color: cs.onSurface.withValues(alpha: .55))),
            const SizedBox(height: 10),
            _levelBar(s, width: 220),
            if (batteryOfflineText(s, isoDate(DateTime.now())).isNotEmpty)
              Padding(
                padding: const EdgeInsets.only(top: 6),
                child: Text(batteryOfflineText(s, isoDate(DateTime.now())),
                    style: TextStyle(
                        fontSize: 12.5, color: Brand.weak, fontWeight: FontWeight.w700)),
              ),
            const SizedBox(height: 10),
            _kv('Room', '${s['room'] ?? ''}'),
            _kv('Type', '${s['type'] ?? ''}'),
            _kv('App', '${s['app_label'] ?? ''}'),
            if (batteryName(s) != name) _kv('Monitor', name),
            _kv('Battery', '${s['battery'] ?? ''}'),
            _kv('Last changed', dayText('${s['last_changed'] ?? ''}', DateTime.now())),
            _kv('Days since', s['days_since'] == null ? '' : '${s['days_since']}'),
            _kv('Lasts about',
                s['avg_days'] == null ? '' : '${s['avg_days']} days'),
            _kv('Next due', dayText('${s['next_due'] ?? ''}', DateTime.now())),
            if (batteryForecastText(s).isNotEmpty)
              _kv('Forecast', batteryForecastText(s)),
            _kv('Alerts at',
                s['tracked'] == true ? '${batteryThreshold(s)}%' : 'not tracked'),
            _kv('Reported by', '${s['provider'] ?? ''}'),
            if (batteryCycleLines(s).isNotEmpty) ...[
              const SizedBox(height: 12),
              const Text('Each battery',
                  style: TextStyle(fontSize: 14, fontWeight: FontWeight.w600)),
              const SizedBox(height: 4),
              for (final l in batteryCycleLines(s))
                Padding(
                  padding: const EdgeInsets.symmetric(vertical: 2),
                  child: Text(l, style: const TextStyle(fontSize: 12.5)),
                ),
            ],
            const SizedBox(height: 12),
            FutureBuilder<List<LevelReading>>(
              future: readings,
              builder: (c, snap) {
                final r = snap.data;
                if (r == null) return const LinearProgressIndicator(minHeight: 2);
                final muted = TextStyle(fontSize: 12, color: cs.onSurface.withValues(alpha: .6));
                String when(DateTime t) => t.toIso8601String().replaceFirst('T', ' ').substring(0, 16);
                return Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
                  const Text('Level over time',
                      style: TextStyle(fontSize: 14, fontWeight: FontWeight.w600)),
                  const SizedBox(height: 6),
                  if (r.isEmpty)
                    Text(
                        readingsError != null
                            ? 'History unavailable: $readingsError'
                            : 'No level readings yet.',
                        style: TextStyle(fontSize: 12.5, color: Brand.offline))
                  else ...[
                    LevelChart(r),
                    Row(children: [
                      Text(when(r.first.time).substring(0, 10), style: muted),
                      const Spacer(),
                      Text(when(r.last.time).substring(0, 10), style: muted),
                    ]),
                    ExpansionTile(
                      tilePadding: EdgeInsets.zero,
                      title: Text('${r.length} level reading${r.length == 1 ? '' : 's'}',
                          style: const TextStyle(fontSize: 13)),
                      children: [
                        for (final e in r.reversed)
                          Padding(
                            padding: const EdgeInsets.symmetric(vertical: 2),
                            child: Row(children: [
                              SizedBox(width: 130, child: Text(when(e.time), style: muted)),
                              SizedBox(
                                  width: 50,
                                  child: Text('${e.pct}%',
                                      style: TextStyle(
                                          fontSize: 12.5, color: batteryColor(e.pct)))),
                              Text(e.label != '${e.pct}' ? e.label : '', style: muted),
                              const Spacer(),
                              Text(e.by, style: muted),
                            ]),
                          ),
                      ],
                    ),
                  ],
                  const SizedBox(height: 8),
                ]);
              },
            ),
            Row(children: [
              const Text('Change log',
                  style: TextStyle(fontSize: 14, fontWeight: FontWeight.w600)),
              const Spacer(),
              if (widget.canEdit)
              FilledButton.tonalIcon(
                icon: const Icon(Icons.add_rounded, size: 18),
                label: const Text('Log change'),
                onPressed: () {
                  Navigator.pop(c);
                  _openForm(device: name);
                },
              ),
            ]),
            const SizedBox(height: 6),
            if (entries.isEmpty)
              Text('Nothing logged yet.',
                  style: TextStyle(fontSize: 12.5, color: Brand.offline)),
            for (final e in entries)
              ListTile(
                dense: true,
                contentPadding: EdgeInsets.zero,
                title: Text(
                    '${e['Date']}  ·  ${e['Event']}'
                    '${'${e['Battery']}'.isNotEmpty ? '  ·  ${e['Battery']}' : ''}'
                    '${'${e['Level']}'.isNotEmpty ? '  ·  ${e['Level']}%' : ''}',
                    style: const TextStyle(fontSize: 13)),
                subtitle: '${e['Notes']}'.isEmpty && e['Source'] != 'auto'
                    ? null
                    : Text(
                        '${e['Source'] == 'auto' ? '(detected) ' : ''}${e['Notes']}',
                        style: TextStyle(
                            fontSize: 12, color: cs.onSurface.withValues(alpha: .6))),
                trailing: !widget.canEdit ? null : Row(mainAxisSize: MainAxisSize.min, children: [
                  IconButton(
                      tooltip: 'Edit',
                      icon: const Icon(Icons.edit_rounded, size: 17),
                      onPressed: () {
                        Navigator.pop(c);
                        _openForm(entry: e);
                      }),
                  IconButton(
                      tooltip: 'Delete',
                      icon: const Icon(Icons.delete_outline_rounded, size: 18),
                      onPressed: () {
                        Navigator.pop(c);
                        _delete(e);
                      }),
                ]),
              ),
          ],
        ),
      ),
    );
  }

  Widget _kv(String k, String v) => Padding(
        padding: const EdgeInsets.symmetric(vertical: 2),
        child: Row(children: [
          SizedBox(
              width: 100,
              child: Text(k, style: TextStyle(color: Brand.offline, fontSize: 12.5))),
          Expanded(child: Text(v.isEmpty ? '—' : v, style: const TextStyle(fontSize: 13))),
        ]),
      );

  Widget _levelBar(Map s, {double width = 64}) {
    final p = batteryPct(s);
    final color = batteryColorOf(s);
    return Row(mainAxisSize: MainAxisSize.min, children: [
      // A word-only level ('OK') gets no bar: a full one would claim 100%.
      // 'Possibly dead battery' is long: it takes the bar's room too.
      batteryCoarse(s)
          ? SizedBox(width: batteryPossiblyDead(s) ? 0 : width)
          : ClipRRect(
              borderRadius: BorderRadius.circular(4),
              child: SizedBox(
                width: width,
                height: 8,
                child: LinearProgressIndicator(
                  value: (p ?? 0) / 100,
                  backgroundColor: Brand.line,
                  valueColor: AlwaysStoppedAnimation(color),
                ),
              ),
            ),
      const SizedBox(width: 8),
      Text(batteryLevelText(s),
          style: TextStyle(
              fontSize: 12.5,
              color: p == null ? Brand.offline : color,
              fontWeight: batteryLow(s) ? FontWeight.w700 : FontWeight.w500)),
    ]);
  }

  Widget _groupHeader(String label, List<Map> items) {
    final cs = Theme.of(context).colorScheme;
    final id = '$_groupBy:$label';
    final low = lowBatteryCount(items);
    return InkWell(
      onTap: () => setState(() => _collapsed.contains(id) ? _collapsed.remove(id) : _collapsed.add(id)),
      child: Container(
        color: Brand.surfaceAlt,
        padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 8),
        child: Row(children: [
          Icon(_collapsed.contains(id) ? Icons.chevron_right_rounded : Icons.expand_more_rounded,
              size: 18),
          const SizedBox(width: 4),
          Text(label, style: const TextStyle(fontSize: 13, fontWeight: FontWeight.w700)),
          const SizedBox(width: 10),
          Text('${items.length} device${items.length == 1 ? '' : 's'}',
              style: TextStyle(fontSize: 12, color: cs.onSurface.withValues(alpha: .55))),
          if (low > 0) ...[
            const SizedBox(width: 8),
            Text('$low low',
                style: TextStyle(
                    fontSize: 12, color: Brand.weak, fontWeight: FontWeight.w600)),
          ],
        ]),
      ),
    );
  }

  @override
  Widget build(BuildContext context) {
    final rows = groupBatteries(filterBatteries(_devices, _q), _groupBy, collapsed: _collapsed);
    final today = isoDate(DateTime.now());
    final cs = Theme.of(context).colorScheme;
    return Column(children: [
      Padding(
        padding: const EdgeInsets.fromLTRB(12, 6, 12, 6),
        child: Row(children: [
          Expanded(
            child: TextField(
              decoration: const InputDecoration(
                  isDense: true,
                  prefixIcon: Icon(Icons.search_rounded, size: 18),
                  hintText: 'Search batteries…'),
              onChanged: (v) => setState(() => _q = v),
            ),
          ),
          const SizedBox(width: 6),
          PopupMenuButton<String>(
            tooltip: 'Group by',
            initialValue: _groupBy,
            onSelected: (v) => setState(() => _groupBy = v),
            itemBuilder: (c) => [
              for (final e in batteryGroups.entries)
                PopupMenuItem(value: e.key, child: Text('Group: ${e.value}')),
            ],
            child: Padding(
              padding: const EdgeInsets.symmetric(horizontal: 6, vertical: 8),
              child: Row(mainAxisSize: MainAxisSize.min, children: [
                const Icon(Icons.segment_rounded, size: 18),
                const SizedBox(width: 4),
                Text(batteryGroups[_groupBy]!, style: const TextStyle(fontSize: 12.5)),
              ]),
            ),
          ),
          if (widget.canEdit) ...[
            const SizedBox(width: 6),
            FilledButton.icon(
              icon: const Icon(Icons.battery_charging_full_rounded, size: 18),
              label: const Text('Log'),
              onPressed: () => _openForm(),
            ),
          ],
        ]),
      ),
      const Divider(),
      Expanded(
        child: rows.isEmpty
            ? Center(
                child: Padding(
                  padding: const EdgeInsets.all(24),
                  child: Text(
                      widget.error != null
                          ? "Couldn't load batteries (${widget.error}).\nRefresh to try again."
                          : _devices.isEmpty
                              ? 'No battery devices yet.\nOn the agent: netinv monitor suggest --apply'
                              : 'No batteries match',
                      textAlign: TextAlign.center,
                      style: TextStyle(color: Brand.offline, fontSize: 13)),
                ),
              )
            : RefreshIndicator(
                onRefresh: widget.onChanged,
                child: ListView.separated(
                  padding: EdgeInsets.zero,
                  itemCount: rows.length,
                  separatorBuilder: (c, i) => const Divider(),
                  itemBuilder: (c, i) {
                    final row = rows[i] as Map;
                    if (row['__grp'] != null) {
                      return _groupHeader('${row['__grp']}', (row['items'] as List).cast<Map>());
                    }
                    final s = row;
                    final due = batteryDue(s, today);
                    final last = dayText('${s['last_changed'] ?? ''}', DateTime.now());
                    final off = batteryOfflineText(s, today);
                    // Offline first (an OK battery can hide it), then where and
                    // what, so two 'Garage door' locks read differently.
                    final sub = [
                      if (off.isNotEmpty) off,
                      if ('${s['room'] ?? ''}'.isNotEmpty && _groupBy != 'room') '${s['room']}',
                      if ('${s['room'] ?? ''}'.isEmpty && _groupBy != 'room') 'no room',
                      if ('${s['app_label'] ?? ''}'.isNotEmpty && _groupBy != 'app_label')
                        '${s['app_label']}',
                      if ('${s['battery'] ?? ''}'.isNotEmpty) '${s['battery']}',
                      last.isEmpty ? 'no change logged' : 'changed $last',
                      if (batteryNextText(s).isNotEmpty) batteryNextText(s),
                    ].join('  ·  ');
                    return InkWell(
                      onTap: () => _showDevice(s),
                      child: Container(
                        height: Brand.rowH + 4,
                        padding: const EdgeInsets.symmetric(horizontal: 14),
                        decoration: BoxDecoration(
                          border: Border(
                              left: BorderSide(
                                  color: batteryColorOf(s), width: 2.5)),
                        ),
                        child: Row(children: [
                          Expanded(
                            child: Column(
                              mainAxisAlignment: MainAxisAlignment.center,
                              crossAxisAlignment: CrossAxisAlignment.start,
                              children: [
                                Row(children: [
                                  Flexible(
                                    child: Text(batteryName(s),
                                        maxLines: 1,
                                        overflow: TextOverflow.ellipsis,
                                        style: const TextStyle(
                                            fontSize: 13.5, fontWeight: FontWeight.w600)),
                                  ),
                                  if (batteryNew(s)) const _Tag('new'),
                                  if (batteryNeedsName(s) && widget.canEdit)
                                    const _Tag('name it', muted: true),
                                ]),
                                const SizedBox(height: 2),
                                Text(sub,
                                    maxLines: 1,
                                    overflow: TextOverflow.ellipsis,
                                    style: TextStyle(
                                        fontSize: 11.5,
                                        fontWeight: off.isNotEmpty ? FontWeight.w600 : null,
                                        color: off.isNotEmpty
                                            ? Brand.weak
                                            : due
                                                ? Brand.fair
                                                : cs.onSurface.withValues(alpha: .45))),
                              ],
                            ),
                          ),
                          const SizedBox(width: 10),
                          _levelBar(s),
                        ]),
                      ),
                    );
                  },
                ),
              ),
      ),
    ]);
  }
}


/// A small mark after a battery's name: 'new' (tracked by itself this week),
/// 'name it' (a raw id with no room), as on the web page.
class _Tag extends StatelessWidget {
  final String text;
  final bool muted;
  const _Tag(this.text, {this.muted = false});
  @override
  Widget build(BuildContext context) {
    final c = muted ? Brand.offline : Brand.teal;
    return Container(
      margin: const EdgeInsets.only(left: 6),
      padding: const EdgeInsets.symmetric(horizontal: 6, vertical: 1),
      decoration: BoxDecoration(
          color: c.withValues(alpha: .15), borderRadius: BorderRadius.circular(8)),
      child: Text(text, style: TextStyle(fontSize: 10.5, fontWeight: FontWeight.w700, color: c)),
    );
  }
}
