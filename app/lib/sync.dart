// Sync to apps: send the board's names and rooms to Tuya, Kasa, Home
// Assistant or SmartThings, as on the website's Rooms page. A preview first
// (what would change), then the push itself; the copy that holds the app's
// account does the work, so both are requests (202) that show up below.
import 'dart:async';

import 'package:flutter/material.dart';

import 'api.dart';
import 'history.dart';
import 'theme.dart';

// --- Pure helpers (unit-tested) ----------------------------------------------

/// "Tuya · names · preview" for a result or a waiting request.
String pushTitle(Map r, Map<String, String> labels) {
  final app = '${r['app'] ?? r['App'] ?? ''}';
  final mode = '${r['mode'] ?? r['Mode'] ?? ''}';
  final apply = r['apply'] ?? r['Apply'];
  final applied = apply == true || '$apply'.toLowerCase() == 'true' || '$apply' == '1';
  final dev = '${r['device'] ?? r['Device'] ?? ''}';
  return [labels[app] ?? app, mode, applied ? 'applied' : 'preview', if (dev.isNotEmpty) dev].join(' · ');
}

/// Why an app can't be pushed to right now, or null when it can.
String? pushBlocked(Map a) {
  if (a['state'] == 'off') return 'turned off on Sources';
  if (a['ready'] != true) return 'no account stored on ${a['runs_on_label'] ?? 'its copy'}';
  return null;
}

// --- Sheet -------------------------------------------------------------------

Future<void> showSyncToApps(BuildContext context, Api api, {bool canEdit = true}) =>
    showModalBottomSheet(
      context: context,
      isScrollControlled: true,
      showDragHandle: true,
      builder: (_) => FractionallySizedBox(heightFactor: .88, child: _SyncSheet(api: api, canEdit: canEdit)),
    );

class _SyncSheet extends StatefulWidget {
  final Api api;
  final bool canEdit;
  const _SyncSheet({required this.api, required this.canEdit});
  @override
  State<_SyncSheet> createState() => _SyncSheetState();
}

class _SyncSheetState extends State<_SyncSheet> {
  Map<String, dynamic>? _info;
  String? _error;
  String _app = '', _mode = '';
  bool _createAreas = false, _busy = false;
  Timer? _poll;

  @override
  void initState() {
    super.initState();
    _load();
  }

  @override
  void dispose() {
    _poll?.cancel();
    super.dispose();
  }

  Future<void> _load() async {
    try {
      final j = await widget.api.pushInfo();
      if (!mounted) return;
      setState(() {
        _info = j;
        _error = null;
        final apps = (j['apps'] as List? ?? const []).cast<Map>();
        if (apps.isNotEmpty && !apps.any((a) => a['app'] == _app)) {
          _app = '${apps.first['app']}';
          _mode = '${((apps.first['modes'] as List?) ?? const []).cast<Map>().firstOrNull?['mode'] ?? ''}';
        }
      });
      // while something waits, look again so its result appears by itself
      _poll?.cancel();
      if ((j['pending'] as List? ?? const []).isNotEmpty) {
        _poll = Timer(const Duration(seconds: 5), _load);
      }
    } on ApiError catch (e) {
      if (mounted) setState(() => _error = e.notFound ? 'This copy has no Sync to apps yet (update netinventory on it).' : '$e');
    } catch (e) {
      if (mounted) setState(() => _error = '$e');
    }
  }

  Future<void> _send(bool apply) async {
    if (apply) {
      final ok = await showDialog<bool>(
        context: context,
        builder: (c) => AlertDialog(
          title: const Text('Apply to the app?'),
          content: const Text('This renames devices (or moves them to rooms) in the app itself. '
              'Run a preview first to see what would change.'),
          actions: [
            TextButton(onPressed: () => Navigator.pop(c, false), child: const Text('Cancel')),
            FilledButton(onPressed: () => Navigator.pop(c, true), child: const Text('Apply')),
          ],
        ),
      );
      if (ok != true) return;
    }
    setState(() => _busy = true);
    final r = await widget.api.push(_app, _mode, apply: apply, createAreas: _createAreas);
    if (!mounted) return;
    setState(() => _busy = false);
    final ok = r.status == 200 || r.status == 202;
    ScaffoldMessenger.of(context).showSnackBar(SnackBar(
        content: Text(ok ? (apply ? 'Asked to apply; the result appears below' : 'Asked for a preview; it appears below') : r.error)));
    if (ok) _load();
  }

  @override
  Widget build(BuildContext context) {
    final info = _info;
    if (_error != null) {
      return Padding(padding: const EdgeInsets.all(20), child: Text(_error!, style: TextStyle(color: Brand.weak)));
    }
    if (info == null) return const Center(child: CircularProgressIndicator());
    final apps = (info['apps'] as List? ?? const []).cast<Map>();
    final labels = {for (final a in apps) '${a['app']}': '${a['label']}'};
    final cur = apps.firstWhere((a) => a['app'] == _app, orElse: () => const {});
    final modes = (cur['modes'] as List? ?? const []).cast<Map>();
    final blocked = cur.isEmpty ? 'pick an app' : pushBlocked(cur);
    final pending = (info['pending'] as List? ?? const []).cast<Map>();
    final results = (info['results'] as List? ?? const []).cast<Map>();
    final now = DateTime.now();
    return ListView(padding: const EdgeInsets.fromLTRB(16, 0, 16, 24), children: [
      const Text('Sync to apps', style: TextStyle(fontSize: 18, fontWeight: FontWeight.w700)),
      const SizedBox(height: 4),
      Text('Send the names and rooms set here to the apps themselves. A preview lists what would change; '
          'Apply makes the change. The copy that holds the app\'s account does it, so a result takes a moment.',
          style: TextStyle(fontSize: 12.5, color: Brand.offline)),
      const SizedBox(height: 12),
      if (widget.canEdit) ...[
        Wrap(spacing: 6, runSpacing: 6, children: [
          for (final a in apps)
            ChoiceChip(
              label: Text('${a['label']}'),
              selected: a['app'] == _app,
              onSelected: (_) => setState(() {
                _app = '${a['app']}';
                _mode = '${((a['modes'] as List?) ?? const []).cast<Map>().firstOrNull?['mode'] ?? ''}';
              }),
            ),
        ]),
        if (cur.isNotEmpty) ...[
          const SizedBox(height: 8),
          Text('Runs on ${cur['runs_on_label'] ?? cur['runs_on']}', style: TextStyle(fontSize: 12, color: Brand.offline)),
          const SizedBox(height: 6),
          Wrap(spacing: 6, children: [
            for (final m in modes)
              ChoiceChip(
                label: Text('${m['label']}'),
                selected: m['mode'] == _mode,
                onSelected: (_) => setState(() => _mode = '${m['mode']}'),
              ),
          ]),
          if (_app == 'ha' && _mode == 'areas')
            CheckboxListTile(
              contentPadding: EdgeInsets.zero,
              dense: true,
              value: _createAreas,
              onChanged: (v) => setState(() => _createAreas = v ?? false),
              title: const Text('Create areas Home Assistant doesn\'t have yet'),
            ),
        ],
        if (blocked != null)
          Padding(
              padding: const EdgeInsets.only(top: 6),
              child: Text('Can\'t send: $blocked', style: TextStyle(fontSize: 12, color: Brand.fair))),
        const SizedBox(height: 10),
        Row(children: [
          OutlinedButton(
              onPressed: _busy || blocked != null || _mode.isEmpty ? null : () => _send(false),
              child: const Text('Preview')),
          const SizedBox(width: 8),
          FilledButton(
              onPressed: _busy || blocked != null || _mode.isEmpty ? null : () => _send(true),
              child: const Text('Apply')),
        ]),
        const SizedBox(height: 16),
      ],
      if (pending.isNotEmpty) ...[
        const Text('Waiting', style: TextStyle(fontSize: 14, fontWeight: FontWeight.w700)),
        for (final p in pending)
          ListTile(
            dense: true,
            contentPadding: EdgeInsets.zero,
            leading: const SizedBox(width: 16, height: 16, child: CircularProgressIndicator(strokeWidth: 2)),
            title: Text(pushTitle(p, labels), style: const TextStyle(fontSize: 13)),
            subtitle: Text('asked ${seenText('${p['Requested'] ?? ''}', now)}', style: const TextStyle(fontSize: 11.5)),
          ),
        const SizedBox(height: 8),
      ],
      const Text('Results', style: TextStyle(fontSize: 14, fontWeight: FontWeight.w700)),
      if (results.isEmpty)
        Text('Nothing sent yet.', style: TextStyle(fontSize: 12.5, color: Brand.offline)),
      for (final r in results.take(10))
        Theme(
          data: Theme.of(context).copyWith(dividerColor: Colors.transparent),
          child: ExpansionTile(
            dense: true,
            tilePadding: EdgeInsets.zero,
            leading: Icon(r['ok'] == true ? Icons.check_circle_rounded : Icons.error_rounded,
                size: 18, color: r['ok'] == true ? Brand.good : Brand.weak),
            title: Text(pushTitle(r, labels), style: const TextStyle(fontSize: 13)),
            subtitle: Text(
                [seenText('${r['at'] ?? ''}', now), if ('${r['by'] ?? ''}'.isNotEmpty) 'by ${r['by']}'].join(' · '),
                style: const TextStyle(fontSize: 11.5)),
            children: [
              if ((r['lines'] as List? ?? const []).isEmpty)
                Text('The output is shown to editors only.', style: TextStyle(fontSize: 12, color: Brand.offline))
              else
                Container(
                  width: double.infinity,
                  padding: const EdgeInsets.all(8),
                  decoration: BoxDecoration(color: Brand.surfaceAlt, borderRadius: BorderRadius.circular(6)),
                  child: SelectableText((r['lines'] as List).join('\n'),
                      style: const TextStyle(fontFamily: 'Menlo', fontSize: 11)),
                ),
            ],
          ),
        ),
    ]);
  }
}
