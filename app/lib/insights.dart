// Above the device list: data sources that stopped working (/api/health)
// and devices that look like one device (/api/pairs), as on the web page.
import 'package:flutter/material.dart';

import 'api.dart';
import 'edit.dart';
import 'history.dart';
import 'theme.dart';

// --- Pure helpers (unit-tested) ----------------------------------------------

/// One source's state in words: "failing since today 14:24 (last worked
/// Nov 28 10:00 (2d ago))", "not read since …: its data is old", "OK, …".
String healthLine(Map h, DateTime now) {
  String when(Object? s) => '${s ?? ''}'.isEmpty ? 'never' : seenText('$s', now);
  return switch ('${h['state']}') {
    'failing' => 'failing since ${when(h['failing_since'])}'
        '${'${h['last_ok'] ?? ''}'.isNotEmpty ? ' (last worked ${when(h['last_ok'])})' : ''}',
    'idle' => 'not read since ${when(h['last_try'])}: its data is old',
    _ => 'OK, ${when(h['last_ok'])}${h['count'] != null ? ' · ${h['count']} found' : ''}',
  };
}

/// Sources that aren't OK, failing before idle.
List<Map> troubledSources(List health) => health
    .cast<Map>()
    .where((h) => h['state'] == 'failing' || h['state'] == 'idle')
    .toList()
  ..sort((a, b) => (a['state'] == 'failing' ? 0 : 1).compareTo(b['state'] == 'failing' ? 0 : 1));

/// A suggestion from /api/pairs, normalised.
class PairSuggestion {
  final bool carried; // a name carry_names gave a new private address
  final String name, host, confidence, from;
  final List<String> macs;
  final List<Map> rows;
  const PairSuggestion(
      {required this.carried,
      required this.name,
      required this.host,
      required this.confidence,
      required this.from,
      required this.macs,
      required this.rows});

  factory PairSuggestion.fromJson(Map j) => PairSuggestion(
        carried: j['kind'] == 'carried',
        name: '${j['name'] ?? ''}',
        host: '${j['host'] ?? ''}',
        confidence: '${j['confidence'] ?? ''}',
        from: '${j['from'] ?? ''}',
        macs: [for (final m in (j['macs'] as List?) ?? const []) '$m'],
        rows: ((j['rows'] as List?) ?? const []).cast<Map>(),
      );

  /// What the user is being asked about, in one sentence.
  String get why => carried
      ? 'A new private address got this name because it sent the same network '
          'name “$host” as $from. Anything can send that name: confirm it is this device.'
      : 'Both report the network name “$host” ($confidence).';
}

List<PairSuggestion> parsePairs(List j) =>
    [for (final p in j) if (p is Map) PairSuggestion.fromJson(p)];

// --- Widgets -----------------------------------------------------------------

/// A red line per failing source, amber per idle one; tap for all sources.
class HealthBanner extends StatelessWidget {
  final List health;
  const HealthBanner({super.key, required this.health});

  @override
  Widget build(BuildContext context) {
    final bad = troubledSources(health);
    if (bad.isEmpty) return const SizedBox.shrink();
    final now = DateTime.now();
    final failing = bad.any((h) => h['state'] == 'failing');
    final c = failing ? Brand.weak : Brand.fair;
    return InkWell(
      onTap: () => _showAll(context, now),
      child: Container(
        width: double.infinity,
        margin: const EdgeInsets.fromLTRB(14, 8, 14, 0),
        padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 7),
        decoration: BoxDecoration(
            color: c.withValues(alpha: .08),
            borderRadius: BorderRadius.circular(8),
            border: Border.all(color: c.withValues(alpha: .45))),
        child: Row(crossAxisAlignment: CrossAxisAlignment.start, children: [
          Icon(failing ? Icons.error_outline_rounded : Icons.schedule_rounded, size: 16, color: c),
          const SizedBox(width: 8),
          Expanded(
            child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
              for (final h in bad)
                Text.rich(
                  TextSpan(children: [
                    TextSpan(
                        text: '${h['label'] ?? h['source']}: ',
                        style: TextStyle(fontWeight: FontWeight.w600, color: c)),
                    TextSpan(text: healthLine(h, now)),
                  ]),
                  style: const TextStyle(fontSize: 12),
                ),
            ]),
          ),
          Icon(Icons.chevron_right_rounded, size: 16, color: Brand.offline),
        ]),
      ),
    );
  }

  void _showAll(BuildContext context, DateTime now) => showDialog(
        context: context,
        builder: (c) => AlertDialog(
          title: const Text('Data sources', style: TextStyle(fontSize: 17)),
          scrollable: true,
          content: SizedBox(
            width: 360,
            child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
              for (final h in health.cast<Map>())
                Padding(
                  padding: const EdgeInsets.symmetric(vertical: 4),
                  child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
                    Text('${h['label'] ?? h['source']}',
                        style: const TextStyle(fontSize: 13, fontWeight: FontWeight.w600)),
                    Text(healthLine(h, now),
                        style: TextStyle(
                            fontSize: 12,
                            color: switch ('${h['state']}') {
                              'failing' => Brand.weak,
                              'idle' => Brand.fair,
                              _ => Brand.good,
                            })),
                    if (h['state'] != 'ok' && '${h['message'] ?? ''}'.isNotEmpty)
                      Text('${h['message']}', style: TextStyle(fontSize: 11.5, color: Brand.offline)),
                  ]),
                ),
            ]),
          ),
          actions: [TextButton(onPressed: () => Navigator.pop(c), child: const Text('Close'))],
        ),
      );
}

/// "N possible matches" that opens a sheet to link, dismiss, confirm or undo.
class PairsBanner extends StatefulWidget {
  final Api api;
  final List pairs;
  final bool canEdit;
  final Future<void> Function() onChanged;
  const PairsBanner(
      {super.key, required this.api, required this.pairs, required this.canEdit, required this.onChanged});

  @override
  State<PairsBanner> createState() => _PairsBannerState();
}

class _PairsBannerState extends State<PairsBanner> {
  final Set<String> _hidden = {}; // dismissed locally (viewers)

  List<PairSuggestion> get _shown =>
      parsePairs(widget.pairs).where((p) => !_hidden.contains(p.macs.join(','))).toList();

  @override
  Widget build(BuildContext context) {
    final p = _shown;
    if (p.isEmpty) return const SizedBox.shrink();
    return InkWell(
      onTap: () => _sheet(context),
      child: Container(
        width: double.infinity,
        margin: const EdgeInsets.fromLTRB(14, 8, 14, 0),
        padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 7),
        decoration: BoxDecoration(
            color: Brand.fair.withValues(alpha: .08),
            borderRadius: BorderRadius.circular(8),
            border: Border.all(color: Brand.fair.withValues(alpha: .35))),
        child: Row(children: [
          Icon(Icons.link_rounded, size: 16, color: Brand.fair),
          const SizedBox(width: 8),
          Expanded(
            child: Text(
                '${p.length} possible match${p.length == 1 ? '' : 'es'}: devices that look like '
                'one device on two connections or addresses',
                style: const TextStyle(fontSize: 12)),
          ),
          Icon(Icons.chevron_right_rounded, size: 16, color: Brand.offline),
        ]),
      ),
    );
  }

  Future<void> _act(BuildContext sheet, Future<WriteResult> Function() write, String done) async {
    final r = await write();
    if (!mounted) return;
    if (sheet.mounted) Navigator.pop(sheet);
    say(context, r.ok ? done : 'Failed: ${explainWrite(r)}');
    if (r.ok) await widget.onChanged();
  }

  void _sheet(BuildContext context) => showModalBottomSheet(
        context: context,
        isScrollControlled: true,
        showDragHandle: true,
        builder: (c) => SafeArea(
          child: ConstrainedBox(
            constraints: BoxConstraints(maxHeight: MediaQuery.of(c).size.height * .8),
            child: ListView(
              shrinkWrap: true,
              padding: const EdgeInsets.fromLTRB(16, 0, 16, 16),
              children: [
                for (final p in _shown) _card(c, p),
                if (!widget.canEdit)
                  Padding(
                      padding: const EdgeInsets.only(top: 8),
                      child: Row(children: const [ViewOnlyNote()])),
              ],
            ),
          ),
        ),
      );

  Widget _card(BuildContext sheet, PairSuggestion p) {
    final ctrl = TextEditingController(text: p.name);
    return Container(
      margin: const EdgeInsets.only(bottom: 10),
      padding: const EdgeInsets.all(10),
      decoration: BoxDecoration(
          color: Brand.surfaceAlt, borderRadius: BorderRadius.circular(9), border: Border.all(color: Brand.line)),
      child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
        for (final r in p.rows)
          Text(
              '${'${r['Device'] ?? ''}'.isNotEmpty ? r['Device'] : ('${r['Hostname'] ?? ''}'.isNotEmpty ? r['Hostname'] : '(unnamed)')}'
              '  ·  ${r['MAC']}  ·  ${'${r['link'] ?? ''}'.isEmpty ? 'link unknown' : r['link']}'
              '${'${r['IP'] ?? ''}'.isNotEmpty ? '  ·  ${r['IP']}' : ''}',
              style: const TextStyle(fontSize: 12.5)),
        const SizedBox(height: 4),
        Text(p.why, style: TextStyle(fontSize: 11.5, color: Brand.offline)),
        if (widget.canEdit) ...[
          const SizedBox(height: 8),
          if (p.carried)
            Wrap(spacing: 8, children: [
              FilledButton(
                  onPressed: () => _act(sheet, () => widget.api.settleCarried(p.macs.first, 'confirm'),
                      'Kept the name ${p.name}'),
                  child: const Text('Confirm')),
              OutlinedButton(
                  onPressed: () =>
                      _act(sheet, () => widget.api.settleCarried(p.macs.first, 'undo'), 'Name removed'),
                  child: const Text('Undo')),
            ])
          else ...[
            TextField(
                controller: ctrl,
                maxLength: 64,
                decoration: const InputDecoration(labelText: 'Name for the linked device', counterText: '')),
            const SizedBox(height: 6),
            Wrap(spacing: 8, children: [
              FilledButton(
                  onPressed: () {
                    final n = ctrl.text.trim();
                    if (n.isEmpty) return;
                    _act(sheet, () => widget.api.linkMacs(p.macs, n), 'Linked as $n');
                  },
                  child: const Text('Link as one device')),
              OutlinedButton(
                  onPressed: () => _act(sheet, () => widget.api.dismissPair(p.macs), 'Hidden for everyone'),
                  child: const Text('Not the same')),
            ]),
          ],
        ] else if (!p.carried)
          Align(
            alignment: Alignment.centerLeft,
            child: TextButton(
                onPressed: () {
                  setState(() => _hidden.add(p.macs.join(',')));
                  Navigator.pop(sheet);
                },
                child: const Text('Not the same (hide here)')),
          ),
      ]),
    );
  }
}
