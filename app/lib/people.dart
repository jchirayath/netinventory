// People tab: who's home, from the phones and watches they carry
// (GET /api/people); editors assign devices (POST /api/person).
import 'package:flutter/material.dart';

import 'api.dart';
import 'edit.dart';
import 'history.dart';
import 'theme.dart';

// --- Pure helpers (unit-tested) ----------------------------------------------

/// "Home now: Alex, Sam", "Nobody tracked is home", or "No people yet."
String peopleSummary(List people) {
  final ps = people.cast<Map>();
  if (ps.isEmpty) return 'No people yet.';
  final tracked = ps.where((p) => p['tracked'] == true).toList();
  final home = tracked.where((p) => p['home'] == true).map((p) => '${p['person']}').toList();
  if (home.isNotEmpty) return 'Home now: ${home.join(', ')}';
  return tracked.isEmpty ? 'Nobody tracked is home (no phone or watch counts yet)' : 'Nobody tracked is home';
}

/// "arrived today 17:40", "left Nov 28 08:05 (2d ago)", or why there's nothing.
String personSince(Map p, DateTime now) {
  if (p['tracked'] != true) return 'Mark a phone or watch "counts" to see when they come and go.';
  final s = '${p['since'] ?? ''}';
  if (s.isEmpty) return 'not seen in the last ${p['days'] ?? 7} days';
  return '${p['home'] == true ? 'arrived' : 'left'} ${seenText(s, now)}';
}

/// Named devices nobody owns yet, phones and watches first.
List<String> unownedDevices(List devices, List people) {
  final owned = {
    for (final p in people.cast<Map>())
      for (final d in ((p['devices'] as List?) ?? const []).cast<Map>()) '${d['device']}'
  };
  final names = {
    for (final d in devices.cast<Map>())
      if ('${d['Device'] ?? ''}'.isNotEmpty) '${d['Device']}'
  }.where((n) => !owned.contains(n)).toList();
  int carried(String n) => RegExp(r'phone|watch|pixel|galaxy|ipad', caseSensitive: false).hasMatch(n) ? 0 : 1;
  names.sort((a, b) {
    final r = carried(a).compareTo(carried(b));
    return r != 0 ? r : a.toLowerCase().compareTo(b.toLowerCase());
  });
  return names;
}

// --- Tab -----------------------------------------------------------------------

class PeopleTab extends StatelessWidget {
  final Api api;
  final List people; // /api/people
  final List devices; // /api/devices, for the device picker
  final String? error;
  final bool canEdit;
  final Future<void> Function() onChanged;
  const PeopleTab(
      {super.key,
      required this.api,
      required this.people,
      required this.devices,
      required this.error,
      required this.canEdit,
      required this.onChanged});

  Future<void> _write(BuildContext context, Future<WriteResult> w, String done) async {
    final r = await w;
    if (!context.mounted) return;
    say(context, r.ok ? done : 'Failed: ${explainWrite(r)}');
    if (r.ok) await onChanged();
  }

  @override
  Widget build(BuildContext context) {
    if (error != null) {
      return Center(child: Text('People unavailable: $error', style: TextStyle(color: Brand.offline)));
    }
    final now = DateTime.now();
    return RefreshIndicator(
      onRefresh: onChanged,
      child: ListView(padding: const EdgeInsets.fromLTRB(14, 10, 14, 20), children: [
        Row(children: [
          Expanded(child: Text(peopleSummary(people), style: const TextStyle(fontSize: 13))),
          if (canEdit)
            TextButton.icon(
                onPressed: () => _addPerson(context),
                icon: const Icon(Icons.person_add_alt_rounded, size: 17),
                label: const Text('Add person'))
          else
            const ViewOnlyNote(),
        ]),
        const SizedBox(height: 8),
        for (final p in people.cast<Map>()) _card(context, p, now),
      ]),
    );
  }

  Widget _card(BuildContext context, Map p, DateTime now) {
    final tracked = p['tracked'] == true, home = p['home'] == true;
    final devs = ((p['devices'] as List?) ?? const []).cast<Map>();
    final pnow = DateTime.tryParse('${p['now'] ?? ''}') ?? now;
    final chip = !tracked
        ? ('not tracked', Brand.offline)
        : home
            ? ('Home', Brand.good)
            : ('Away', Brand.offline);
    return Container(
      margin: const EdgeInsets.only(bottom: 10),
      padding: const EdgeInsets.fromLTRB(12, 10, 12, 10),
      decoration: BoxDecoration(
          color: Brand.surface, borderRadius: BorderRadius.circular(10), border: Border.all(color: Brand.line)),
      child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
        Row(children: [
          Text('${p['person']}', style: const TextStyle(fontSize: 15.5, fontWeight: FontWeight.w700)),
          const SizedBox(width: 8),
          Container(
            padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 1),
            decoration: BoxDecoration(
                color: chip.$2.withValues(alpha: .16), borderRadius: BorderRadius.circular(10)),
            child: Text(chip.$1,
                style: TextStyle(fontSize: 11.5, fontWeight: FontWeight.w600, color: chip.$2)),
          ),
        ]),
        const SizedBox(height: 3),
        Text(personSince(p, pnow), style: TextStyle(fontSize: 12, color: Brand.offline)),
        const SizedBox(height: 6),
        for (final d in devs) _deviceRow(context, p, d, pnow),
        if (canEdit)
          Align(
            alignment: Alignment.centerLeft,
            child: TextButton.icon(
                onPressed: () => _pickDevice(context, '${p['person']}'),
                icon: const Icon(Icons.add_rounded, size: 16),
                label: const Text('Add device')),
          ),
        if (tracked) ...[
          const SizedBox(height: 6),
          Text('At home, last ${p['days'] ?? 7} days',
              style: TextStyle(fontSize: 11.5, fontWeight: FontWeight.w700, color: Brand.offline)),
          const SizedBox(height: 4),
          Timeline(spans: parseSpans(p['spans'] as List?, pnow), now: pnow, days: (p['days'] as int?) ?? 7),
        ],
      ]),
    );
  }

  Widget _deviceRow(BuildContext context, Map p, Map d, DateTime now) {
    final online = d['status'] == 'online';
    final macs = [for (final m in (d['macs'] as List?) ?? const []) '$m'];
    return InkWell(
      onTap: () => showDialog(
        context: context,
        builder: (c) => AlertDialog(
          scrollable: true,
          title: Text('${d['device']}', style: const TextStyle(fontSize: 17)),
          content: SizedBox(width: 360, child: DeviceHistory(api: api, macs: macs)),
          actions: [TextButton(onPressed: () => Navigator.pop(c), child: const Text('Close'))],
        ),
      ),
      child: Padding(
        padding: const EdgeInsets.symmetric(vertical: 4),
        child: Row(children: [
          Container(
              width: 8,
              height: 8,
              decoration: BoxDecoration(
                  shape: BoxShape.circle,
                  color: online ? Brand.good : (d['status'] == 'offline' ? Brand.fair : Brand.offline))),
          const SizedBox(width: 8),
          Expanded(child: Text('${d['device']}', style: const TextStyle(fontSize: 13))),
          Text(online ? 'now' : seenText('${d['last_seen_at'] ?? ''}', now),
              style: TextStyle(fontSize: 11, color: Brand.offline)),
          if (canEdit) ...[
            const SizedBox(width: 4),
            Tooltip(
              message: 'counts for home / away',
              child: Checkbox(
                value: d['presence'] == true,
                visualDensity: VisualDensity.compact,
                onChanged: (v) => _write(context, api.setPresence('${d['device']}', v == true),
                    v == true ? '${d['device']} counts for home / away' : '${d['device']} no longer counts'),
              ),
            ),
            IconButton(
              tooltip: 'not theirs',
              visualDensity: VisualDensity.compact,
              icon: Icon(Icons.close_rounded, size: 16, color: Brand.offline),
              onPressed: () =>
                  _write(context, api.unassignDevice('${d['device']}'), 'Removed ${d['device']} from ${p['person']}'),
            ),
          ] else if (d['presence'] == true)
            Text('  · counts', style: TextStyle(fontSize: 11, color: Brand.offline)),
        ]),
      ),
    );
  }

  Future<String?> _chooseDevice(BuildContext context) => showDialog<String>(
        context: context,
        builder: (c) => SimpleDialog(
          title: const Text('Pick a device', style: TextStyle(fontSize: 16)),
          children: [
            for (final n in unownedDevices(devices, people))
              SimpleDialogOption(onPressed: () => Navigator.pop(c, n), child: Text(n)),
          ],
        ),
      );

  Future<void> _pickDevice(BuildContext context, String person) async {
    final dev = await _chooseDevice(context);
    if (dev == null || !context.mounted) return;
    await _write(context, api.assignDevice(person, dev), '$dev is now $person\'s');
  }

  Future<void> _addPerson(BuildContext context) async {
    final ctrl = TextEditingController();
    final name = await showDialog<String>(
      context: context,
      builder: (c) => AlertDialog(
        title: const Text('Add person', style: TextStyle(fontSize: 16)),
        content: TextField(
            controller: ctrl,
            maxLength: 40,
            autofocus: true,
            decoration: const InputDecoration(labelText: 'Name', counterText: '')),
        actions: [
          TextButton(onPressed: () => Navigator.pop(c), child: const Text('Cancel')),
          FilledButton(onPressed: () => Navigator.pop(c, ctrl.text.trim()), child: const Text('Next: a device')),
        ],
      ),
    );
    if (name == null || name.isEmpty || !context.mounted) return;
    await _pickDevice(context, name);
  }
}
