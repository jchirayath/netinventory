// Rooms tab: every device by room, as on the web rooms board, and a sheet to
// change a device's name, room, type and app. Data comes from /api/board.
import 'package:flutter/material.dart';

import 'api.dart';
import 'edit.dart';
import 'sync.dart';
import 'theme.dart';

// --- Pure view logic (unit-tested without a running app) -------------------

const unassigned = 'No room';

/// "smart-plug" -> "Smart plug".
String typeLabel(String t) {
  if (t.isEmpty || t == 'TODO') return 'No type'; // the agent's placeholder, as the web says it
  if (t.length <= 2) return t.toUpperCase(); // tv, ap
  final s = t.replaceAll(RegExp(r'[-_]'), ' ');
  return s[0].toUpperCase() + s.substring(1);
}

String appLabel(Map board, String key) {
  if (key.isEmpty) return 'No app';
  for (final a in (board['apps'] as List?) ?? const []) {
    if ((a as Map)['key'] == key) return '${a['label']}';
  }
  return key;
}

String floorOf(Map board, String room) {
  for (final r in (board['room_info'] as List?) ?? const []) {
    if ((r as Map)['room'] == room) return '${r['floor'] ?? ''}';
  }
  return '';
}

/// 'zigbee' -> 'Zigbee', from the board's protocol list; '' stays ''.
String protocolLabel(Map board, String key) {
  if (key.isEmpty) return '';
  for (final p in (board['protocols'] as List?) ?? const []) {
    if ((p as Map)['key'] == key) return '${p['label']}';
  }
  return key;
}

/// How a device connects, for its tile: "via Hub (Zigbee)", or for a hub
/// "3 connected"; '' for neither.
String linkLine(Map board, Map d) {
  final via = '${d['via'] ?? ''}';
  final pr = protocolLabel(board, '${d['protocol'] ?? ''}');
  final n = ((d['linked'] as List?) ?? const []).length;
  return [
    if (via.isNotEmpty) 'via $via${pr.isEmpty ? '' : ' ($pr)'}',
    if (n > 0) '$n connected',
  ].join('  ·  ');
}

/// What the "Connects via" picker offers, in order: none, the board's hubs,
/// then every other networked device; keys are Device names (what home.csv
/// Via holds), values what the list shows. A current hub not in either list
/// is kept, so the picker can show it.
Map<String, String> hubChoices(Map board, Map d) {
  final devices = ((board['devices'] as List?) ?? const []).cast<Map>();
  String show(Map x) {
    final n = '${x['name'] ?? ''}', dev = '${x['device']}';
    return n.isNotEmpty && n != dev ? '$n ($dev)' : dev;
  }

  final hubIds = ((board['hubs'] as List?) ?? const []).map((h) => '$h').toSet();
  final out = <String, String>{'': 'Not linked to a hub'};
  final hubs = <MapEntry<String, String>>[], others = <MapEntry<String, String>>[];
  for (final x in devices) {
    final dev = '${x['device'] ?? ''}';
    if (dev.isEmpty || x['unnamed'] == true || x['id'] == d['id']) continue;
    (hubIds.contains('${x['id']}') ? hubs : others).add(MapEntry(dev, show(x)));
  }
  int byName(MapEntry<String, String> a, MapEntry<String, String> b) =>
      a.value.toLowerCase().compareTo(b.value.toLowerCase());
  hubs.sort(byName);
  others.sort(byName);
  for (final e in [...hubs, ...others]) {
    out.putIfAbsent(e.key, () => e.value);
  }
  final via = '${d['via'] ?? ''}';
  if (via.isNotEmpty) out.putIfAbsent(via, () => via);
  return out;
}

/// The board entry with this id, or null.
Map? boardDevice(Map board, String id) {
  for (final d in (board['devices'] as List?) ?? const []) {
    if ((d as Map)['id'] == id) return d;
  }
  return null;
}

bool boardMatch(Map d, String q) {
  if (q.isEmpty) return true;
  final s = q.toLowerCase();
  return [
    d['name'],
    d['room'],
    d['type'],
    d['app'],
    d['ip'],
    d['seen_as'],
    d['via'],
    d['protocol'],
    ...(d['macs'] as List? ?? []),
  ].any((v) => '${v ?? ''}'.toLowerCase().contains(s));
}

/// [(room, devices)] in the board's room order, devices by name, rooms with
/// no matching device left out, and devices with no room last.
List<MapEntry<String, List<Map>>> roomSections(Map board, {String q = ''}) {
  final rooms = ((board['rooms'] as List?) ?? const [])
      .map((r) => '$r')
      .toList();
  final by = <String, List<Map>>{};
  for (final d in (board['devices'] as List?) ?? const []) {
    final m = d as Map;
    if (!boardMatch(m, q)) continue;
    final r = '${m['room'] ?? ''}';
    by.putIfAbsent(rooms.contains(r) ? r : unassigned, () => []).add(m);
  }
  for (final l in by.values) {
    l.sort(
      (a, b) =>
          '${a['name']}'.toLowerCase().compareTo('${b['name']}'.toLowerCase()),
    );
  }
  return [
    for (final r in [...rooms, unassigned])
      if (by[r] != null) MapEntry(r, by[r]!),
  ];
}

/// The board's entry for a scanned device, by MAC; null if it isn't there.
Map? boardDeviceForMac(Map board, String mac) {
  final m = mac.toUpperCase();
  if (m.isEmpty) return null;
  for (final d in (board['devices'] as List?) ?? const []) {
    if (((d as Map)['macs'] as List? ?? []).any((x) => '$x'.toUpperCase() == m)) {
      return d;
    }
  }
  return null;
}

// --- Editing ---------------------------------------------------------------

/// Edit a board device's name, room, type and app. Each changed field is one
/// write, the name first since a rename changes the id the others use.
/// Returns true if anything was saved.
Future<bool> editBoardDevice(
  BuildContext context,
  Api api,
  Map board,
  Map d,
) async {
  final rooms = ((board['rooms'] as List?) ?? const [])
      .map((r) => '$r')
      .toList();
  final types = ((board['types'] as List?) ?? const [])
      .map((t) => '$t')
      .toList();
  final apps = ((board['apps'] as List?) ?? const []).cast<Map>();
  final name = TextEditingController(text: '${d['name'] ?? ''}');
  var room = rooms.contains(d['room']) ? '${d['room']}' : '';
  var type = types.contains(d['type']) ? '${d['type']}' : '';
  var app = apps.any((a) => a['key'] == d['app']) ? '${d['app']}' : '';
  final hubs = hubChoices(board, d);
  final protocols = <String, String>{
    '': 'Not set',
    for (final p in ((board['protocols'] as List?) ?? const []).cast<Map>())
      '${p['key']}': '${p['label']}',
  };
  final via0 = hubs.containsKey(d['via']) ? '${d['via']}' : '';
  final proto0 = protocols.containsKey(d['protocol']) ? '${d['protocol']}' : '';
  var via = via0, proto = proto0;
  // Only a device with a network row of its own can be a hub.
  final canHost = '${d['device'] ?? ''}'.isNotEmpty && d['unnamed'] != true;

  // true: save. A Map: open that device instead. 'add': add a device under this one.
  final go = await showModalBottomSheet<Object>(
    context: context,
    isScrollControlled: true,
    showDragHandle: true,
    builder: (c) => StatefulBuilder(
      builder: (c, set) => Padding(
        padding: EdgeInsets.fromLTRB(
          18,
          0,
          18,
          MediaQuery.of(c).viewInsets.bottom + 18,
        ),
        child: Column(
          mainAxisSize: MainAxisSize.min,
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            Text(
              '${d['name']}',
              style: const TextStyle(fontSize: 17, fontWeight: FontWeight.w700),
            ),
            const SizedBox(height: 4),
            Text(
              [
                if ('${d['ip'] ?? ''}'.isNotEmpty) d['ip'],
                ...(d['macs'] as List? ?? []),
                if ('${d['status'] ?? ''}'.isNotEmpty) d['status'],
              ].join('  ·  '),
              style: TextStyle(fontSize: 12, color: Brand.offline),
            ),
            const SizedBox(height: 14),
            TextField(
              controller: name,
              textCapitalization: TextCapitalization.words,
              decoration: const InputDecoration(
                labelText: 'Name',
                hintText: 'e.g. Kitchen Speaker',
              ),
            ),
            const SizedBox(height: 10),
            _picker('Room', room, {
              '': unassigned,
              for (final r in rooms) r: r,
            }, (v) => set(() => room = v)),
            _picker('Type', type, {
              '': 'No type',
              for (final t in types) t: typeLabel(t),
            }, (v) => set(() => type = v)),
            _picker('App', app, {
              '': 'No app',
              for (final a in apps) '${a['key']}': '${a['label']}',
            }, (v) => set(() => app = v)),
            _picker('Connects via', via, hubs, (v) => set(() => via = v)),
            _picker('Protocol', proto, protocols, (v) => set(() => proto = v)),
            if (via.isNotEmpty && '${d['device'] ?? ''}'.isEmpty)
              Padding(
                padding: const EdgeInsets.only(top: 6),
                child: Text(
                  'No MAC of its own: it shows its hub’s status.',
                  style: TextStyle(fontSize: 12, color: Brand.offline),
                ),
              ),
            ..._connected(board, d, (x) => Navigator.pop(c, x)),
            if (canHost)
              Align(
                alignment: Alignment.centerLeft,
                child: TextButton.icon(
                  onPressed: () => Navigator.pop(c, 'add'),
                  icon: const Icon(Icons.add_rounded, size: 18),
                  label: const Text('Add a connected device with no MAC'),
                ),
              ),
            const SizedBox(height: 16),
            FilledButton(
              onPressed: () => Navigator.pop(c, true),
              child: const Text('Save'),
            ),
          ],
        ),
      ),
    ),
  );
  // Save goes through even if the page behind the sheet is gone; only what
  // opens or says something more needs it.
  if (go != true && !context.mounted) return false;
  if (go is Map) return editBoardDevice(context, api, board, go);
  if (go == 'add') return addConnectedDevice(context, api, board, d);
  if (go != true) return false;

  var id = '${d['id']}';
  final steps = <(String, Future<WriteResult> Function())>[];
  final newName = name.text.trim();
  if (newName.isNotEmpty && newName != d['name']) {
    steps.add(('name', () => api.renameBoard(id, newName)));
  }
  if (room != (rooms.contains(d['room']) ? d['room'] : '')) {
    steps.add(('room', () => api.setRoom(id, room)));
  }
  if (type != (types.contains(d['type']) ? d['type'] : '')) {
    steps.add(('type', () => api.setType(id, type)));
  }
  if (app != (apps.any((a) => a['key'] == d['app']) ? d['app'] : '')) {
    steps.add(('app', () => api.setApp(id, app)));
  }
  if (via != via0 || proto != proto0) {
    steps.add(('link', () => api.setLink(id, via, proto)));
  }
  if (steps.isEmpty) return false;

  final warnings = <String>[];
  for (final (what, send) in steps) {
    final r = await send();
    if (!r.ok) {
      if (context.mounted) {
        say(context, 'Could not change the $what: ${explainWrite(r)}');
      }
      return what != steps.first.$1; // earlier steps did save
    }
    if (what == 'name') {
      id = '${r.body['id'] ?? id}';
      warnings.addAll(
        ((r.body['warnings'] as List?) ?? const []).map((w) => '$w'),
      );
    }
  }
  if (context.mounted) {
    say(context, warnings.isEmpty ? 'Saved' : 'Saved. ${warnings.join(' ')}');
  }
  return true;
}

/// A hub's "Connected devices" rows (empty for a device nothing connects
/// through); tapping one calls [open] with it.
List<Widget> _connected(Map board, Map d, ValueChanged<Map> open) {
  final linked = ((d['linked'] as List?) ?? const []).cast<Map>();
  if (linked.isEmpty) return const [];
  return [
    const SizedBox(height: 14),
    Text(
      'Connected devices (${linked.length})',
      style: const TextStyle(fontSize: 13, fontWeight: FontWeight.w700),
    ),
    for (final x in linked)
      InkWell(
        onTap: () {
          final full = boardDevice(board, '${x['id']}');
          if (full != null) open(full);
        },
        child: Padding(
          padding: const EdgeInsets.symmetric(vertical: 7),
          child: Row(children: [
            Container(
              width: 7,
              height: 7,
              decoration: BoxDecoration(
                shape: BoxShape.circle,
                color: x['status'] == 'online' ? Brand.good : Brand.weak,
              ),
            ),
            const SizedBox(width: 10),
            Expanded(child: Text('${x['name']}', overflow: TextOverflow.ellipsis)),
            Text(
              [
                protocolLabel(board, '${x['protocol'] ?? ''}'),
                x['own_mac'] == true ? 'own MAC' : 'no MAC',
              ].where((t) => t.isNotEmpty).join(' · '),
              style: TextStyle(fontSize: 12, color: Brand.offline),
            ),
          ]),
        ),
      ),
  ];
}

/// Add a device with no MAC of its own (a Zigbee bulb, a leak sensor) that
/// connects through [hub]; it starts in the hub's room. True if added.
Future<bool> addConnectedDevice(
  BuildContext context,
  Api api,
  Map board,
  Map hub,
) async {
  final name = TextEditingController();
  final protocols = <String, String>{
    '': 'Not set',
    for (final p in ((board['protocols'] as List?) ?? const []).cast<Map>())
      '${p['key']}': '${p['label']}',
  };
  var proto = '';
  final go = await showDialog<bool>(
    context: context,
    builder: (c) => StatefulBuilder(
      builder: (c, set) => AlertDialog(
        title: Text('Connected to ${hub['name'] ?? hub['device']}'),
        content: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            TextField(
              controller: name,
              autofocus: true,
              textCapitalization: TextCapitalization.words,
              decoration: const InputDecoration(
                labelText: 'Name',
                hintText: 'e.g. Kitchen Leak Sensor',
              ),
            ),
            _picker('Protocol', proto, protocols, (v) => set(() => proto = v)),
          ],
        ),
        actions: [
          TextButton(onPressed: () => Navigator.pop(c, false), child: const Text('Cancel')),
          FilledButton(onPressed: () => Navigator.pop(c, true), child: const Text('Add')),
        ],
      ),
    ),
  );
  final n = name.text.trim();
  if (go != true || n.isEmpty || !context.mounted) return false;
  final r = await api.addLinked(
    n,
    '${hub['device']}',
    protocol: proto,
    room: '${hub['room'] ?? ''}',
  );
  if (!context.mounted) return r.ok;
  say(context, r.ok ? 'Added $n' : 'Could not add it: ${explainWrite(r)}');
  return r.ok;
}

/// A read-only look at how a device connects, for a view-only user: its hub
/// and protocol, and for a hub what connects through it.
Future<void> showBoardDevice(BuildContext context, Map board, Map d) async {
  final other = await showModalBottomSheet<Map>(
    context: context,
    showDragHandle: true,
    builder: (c) => Padding(
      padding: const EdgeInsets.fromLTRB(18, 0, 18, 18),
      child: Column(
        mainAxisSize: MainAxisSize.min,
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Text(
            '${d['name']}',
            style: const TextStyle(fontSize: 17, fontWeight: FontWeight.w700),
          ),
          const SizedBox(height: 6),
          Text(
            [
              '${d['room'] ?? ''}'.isEmpty ? unassigned : '${d['room']}',
              typeLabel('${d['type'] ?? ''}'),
              if ('${d['ip'] ?? ''}'.isNotEmpty) '${d['ip']}',
              if (linkLine(board, d).isNotEmpty) linkLine(board, d),
            ].join('  ·  '),
            style: TextStyle(fontSize: 12.5, color: Brand.offline),
          ),
          ..._connected(board, d, (x) => Navigator.pop(c, x)),
          const SizedBox(height: 10),
          const ViewOnlyNote(),
        ],
      ),
    ),
  );
  if (other != null && context.mounted) await showBoardDevice(context, board, other);
}

Widget _picker(
  String label,
  String value,
  Map<String, String> opts,
  ValueChanged<String> onChanged,
) => Padding(
  padding: const EdgeInsets.only(top: 8),
  child: DropdownButtonFormField<String>(
    initialValue: value,
    isExpanded: true,
    decoration: InputDecoration(labelText: label),
    items: opts.entries
        .map((e) => DropdownMenuItem(value: e.key, child: Text(e.value)))
        .toList(),
    onChanged: (v) => onChanged(v ?? value),
  ),
);

// --- Tab -------------------------------------------------------------------

class RoomsTab extends StatefulWidget {
  final Api api;
  final Map<String, dynamic> board; // /api/board
  final String? error;
  final Future<void> Function() onChanged;

  /// False for a view-only user: devices open no edit sheet.
  final bool canEdit;
  const RoomsTab({
    super.key,
    required this.api,
    required this.board,
    this.error,
    required this.onChanged,
    this.canEdit = true,
  });

  @override
  State<RoomsTab> createState() => _RoomsTabState();
}

class _RoomsTabState extends State<RoomsTab> {
  String _q = '';
  final Set<String> _collapsed = {};

  @override
  Widget build(BuildContext context) {
    if (widget.error != null) {
      return Center(
        child: Text(
          'Could not load rooms: ${widget.error}',
          style: TextStyle(color: Brand.offline),
        ),
      );
    }
    if (widget.board.isEmpty) {
      return Center(
        child: Text(
          'This agent has no rooms board (update netinventory on it).',
          textAlign: TextAlign.center,
          style: TextStyle(color: Brand.offline),
        ),
      );
    }
    final sections = roomSections(widget.board, q: _q);
    final cs = Theme.of(context).colorScheme;
    return Column(
      children: [
        Padding(
          padding: const EdgeInsets.fromLTRB(14, 10, 14, 10),
          child: Row(children: [
            Expanded(
              child: TextField(
                style: const TextStyle(fontSize: 13),
                decoration: const InputDecoration(
                  prefixIcon: Icon(Icons.search_rounded, size: 17),
                  prefixIconConstraints: BoxConstraints(
                    minWidth: 34,
                    minHeight: 30,
                  ),
                  hintText: 'Search devices…',
                ),
                onChanged: (v) => setState(() => _q = v),
              ),
            ),
            const SizedBox(width: 8),
            OutlinedButton.icon(
              onPressed: () => showSyncToApps(context, widget.api, canEdit: widget.canEdit),
              icon: const Icon(Icons.sync_rounded, size: 16),
              label: const Text('Sync to apps'),
            ),
          ]),
        ),
        const Divider(),
        Expanded(
          child: RefreshIndicator(
            onRefresh: widget.onChanged,
            child: sections.isEmpty
                ? ListView(
                    children: [
                      const SizedBox(height: 80),
                      Center(
                        child: Text(
                          'Nothing matches',
                          style: TextStyle(color: Brand.offline),
                        ),
                      ),
                    ],
                  )
                : ListView(
                    padding: const EdgeInsets.only(bottom: 16),
                    children: [
                      for (final s in sections) ...[
                        _header(s.key, s.value, cs),
                        if (!_collapsed.contains(s.key) || _q.isNotEmpty)
                          for (final d in s.value) _tile(d, cs),
                      ],
                    ],
                  ),
          ),
        ),
      ],
    );
  }

  Widget _header(String room, List<Map> items, ColorScheme cs) {
    final floor = floorOf(widget.board, room);
    final online = items.where((d) => d['status'] == 'online').length;
    final collapsed = _collapsed.contains(room) && _q.isEmpty;
    return InkWell(
      onTap: () => setState(
        () => _collapsed.contains(room)
            ? _collapsed.remove(room)
            : _collapsed.add(room),
      ),
      child: Container(
        color: Brand.surfaceAlt,
        padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 9),
        child: Row(
          children: [
            Icon(
              collapsed
                  ? Icons.chevron_right_rounded
                  : Icons.expand_more_rounded,
              size: 18,
              color: Brand.teal,
            ),
            const SizedBox(width: 6),
            Text(
              room,
              style: const TextStyle(fontSize: 13, fontWeight: FontWeight.w700),
            ),
            if (floor.isNotEmpty) ...[
              const SizedBox(width: 8),
              Text(
                floor,
                style: TextStyle(
                  fontSize: 11.5,
                  color: cs.onSurface.withValues(alpha: .45),
                ),
              ),
            ],
            const Spacer(),
            Text(
              '${items.length} · $online online',
              style: TextStyle(
                fontSize: 11.5,
                color: cs.onSurface.withValues(alpha: .45),
              ),
            ),
          ],
        ),
      ),
    );
  }

  Widget _tile(Map d, ColorScheme cs) {
    final status = '${d['status'] ?? ''}';
    final color = status == 'online'
        ? Brand.good
        : status.isEmpty
        ? Brand.offline
        : Brand.weak;
    final sub = [
      typeLabel('${d['type'] ?? ''}'),
      if ('${d['app'] ?? ''}'.isNotEmpty) appLabel(widget.board, '${d['app']}'),
      if ('${d['ip'] ?? ''}'.isNotEmpty) '${d['ip']}',
      if (linkLine(widget.board, d).isNotEmpty) linkLine(widget.board, d),
    ].join('  ·  ');
    final hasLinks = '${d['via'] ?? ''}'.isNotEmpty ||
        ((d['linked'] as List?) ?? const []).isNotEmpty;
    return InkWell(
      onTap: !widget.canEdit
          ? (hasLinks ? () => showBoardDevice(context, widget.board, d) : null)
          : () async {
              if (await editBoardDevice(context, widget.api, widget.board, d)) {
                widget.onChanged();
              }
            },
      child: Container(
        padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 11),
        decoration: BoxDecoration(
          border: Border(bottom: BorderSide(color: Brand.line)),
        ),
        child: Row(
          children: [
            Container(
              width: 8,
              height: 8,
              decoration: BoxDecoration(shape: BoxShape.circle, color: color),
            ),
            const SizedBox(width: 12),
            Expanded(
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Text(
                    '${d['name']}',
                    maxLines: 1,
                    overflow: TextOverflow.ellipsis,
                    style: const TextStyle(
                      fontSize: 14.5,
                      fontWeight: FontWeight.w600,
                    ),
                  ),
                  const SizedBox(height: 2),
                  Text(
                    sub,
                    maxLines: 1,
                    overflow: TextOverflow.ellipsis,
                    style: TextStyle(
                      fontSize: 12,
                      color: cs.onSurface.withValues(alpha: .5),
                    ),
                  ),
                ],
              ),
            ),
            if (widget.canEdit)
              Icon(
                Icons.chevron_right_rounded,
                size: 18,
                color: cs.onSurface.withValues(alpha: .3),
              ),
          ],
        ),
      ),
    );
  }
}
