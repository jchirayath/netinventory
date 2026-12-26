// Status tab: is each data source working (GET /api/status), and the
// Sources view (GET /api/sources): turn one off or pause it, pick the copy
// that runs it, check it now, set up its account. The same as the website's
// Status and Sources pages.
import 'package:flutter/material.dart';

import 'api.dart';
import 'edit.dart';
import 'history.dart';
import 'theme.dart';

// --- Pure helpers (unit-tested) ----------------------------------------------

const _short = {'scanner': 'the Mac', 'hub': 'the Pi', 'web': 'the website'};
String nodeName(String n) => _short[n] ?? (n.isEmpty ? 'each copy' : n);

/// Sources failing or out of date (the Status tab's badge).
int troubledCount(List health) =>
    health.cast<Map>().where((h) => h['state'] == 'failing' || h['state'] == 'idle').length;

/// "All 14 sources working", or "2 need attention: Gateway, Tuya".
String statusSummary(List sources) {
  final ss = sources.cast<Map>();
  if (ss.isEmpty) return 'No sources yet.';
  final bad = ss.where((s) => s['state'] == 'failing' || s['state'] == 'idle').toList();
  final off = ss.where((s) => s['state'] == 'off' || s['state'] == 'paused').length;
  final on = ss.length - off;
  final tail = off > 0 ? ' ($off off or paused)' : '';
  if (bad.isEmpty) return 'All $on sources working$tail';
  return '${bad.length} need attention: ${bad.map((s) => s['label']).join(', ')}$tail';
}

/// One source's status line on the Status view.
String healthLine(Map h, DateTime now) {
  String when(String? s) => (s == null || s.isEmpty) ? 'never' : seenText(s, now);
  switch (h['state']) {
    case 'off':
      return 'Turned off on the Sources page';
    case 'paused':
      return 'Paused on the Sources page';
    case 'failing':
      final last = '${h['last_ok'] ?? ''}';
      return 'Failing since ${when(h['failing_since'])}${last.isEmpty ? '' : ' · last worked ${when(last)}'}';
    case 'idle':
      return 'No news since ${when(h['last_try'])}: what it shows is out of date';
  }
  final n = h['count'];
  return 'Working · checked ${when(h['last_try'])}${n != null && h['kind'] != 'system' ? ' · $n found' : ''}';
}

/// "On", "Off", "Paused until 12-02 09:00".
String sourceStateText(Map s) {
  switch (s['state']) {
    case 'off':
      return 'Off';
    case 'paused':
      final u = '${s['paused_until'] ?? ''}'.replaceFirst('T', ' ');
      return 'Paused until ${u.length >= 16 ? u.substring(5, 16) : u}';
  }
  return 'On';
}

/// "Set up", "Partly set up", "Not set up", "Not heard from" ('' for none).
String setupText(String setup) => const {
      'ready': 'Set up',
      'partial': 'Partly set up',
      'none': 'Not set up',
      'unknown': 'Not heard from'
    }[setup] ??
    '';

/// The copy whose account this user can set for s: where it runs if this
/// copy stores accounts for them, the Pi through the website's relay, else
/// this copy, or null (the page explains where instead).
String? accountTarget(Map s, Map meta) {
  final here = '${meta['node'] ?? ''}';
  final canCred = meta['can_credential'] == true, canRelay = meta['can_relay'] == true;
  if (canCred && s['runs_on'] == here) return here;
  if (canRelay && s['runs_on'] == 'hub') return 'hub';
  return canCred ? here : null;
}

// --- Tab -----------------------------------------------------------------------


/// The Status page's sections, in the web's order and wording.
const statusGroups = [
  ('network', 'Home network'),
  ('cloud', 'Integrations'),
  ('people', 'Presence (for People)'),
  ('system', 'System'),
];

/// [sources] split into [statusGroups] (each keeping the agent's order);
/// a kind the app doesn't know goes under System. Empty groups are left out.
List<(String, List<Map>)> groupSources(List<Map> sources) {
  final known = {for (final g in statusGroups) g.$1};
  return [
    for (final (k, title) in statusGroups)
      if (sources.any((s) => (known.contains(s['kind']) ? s['kind'] : 'system') == k))
        (title, sources.where((s) => (known.contains(s['kind']) ? s['kind'] : 'system') == k).toList()),
  ];
}

class StatusTab extends StatefulWidget {
  final Api api;
  final bool canEdit;
  const StatusTab({super.key, required this.api, required this.canEdit});
  @override
  State<StatusTab> createState() => _StatusTabState();
}

class _StatusTabState extends State<StatusTab> {
  int _view = 0; // 0 status, 1 sources
  Map<String, dynamic>? _status, _sources, _traffic;
  String? _error;
  final Set<String> _busy = {};

  @override
  void initState() {
    super.initState();
    _load();
  }

  @override
  void didUpdateWidget(StatusTab old) {
    super.didUpdateWidget(old);
    if (old.api != widget.api) _load();
  }

  Future<void> _load() async {
    try {
      final r = await Future.wait([widget.api.status(), widget.api.sources()]);
      // traffic is optional: an agent without it shows the other views
      final t = await widget.api.traffic().catchError((_) => <String, dynamic>{});
      if (!mounted) return;
      setState(() {
        _status = r[0];
        _sources = r[1];
        _traffic = t;
        _error = null;
      });
    } on ApiError catch (e) {
      if (mounted) setState(() => _error = e.notFound ? 'this agent is older than the Status page' : '$e');
    } catch (e) {
      if (mounted) setState(() => _error = '$e');
    }
  }

  Future<void> _write(Future<WriteResult> w, String done, {String? busy}) async {
    if (busy != null) setState(() => _busy.add(busy));
    final r = await w;
    if (busy != null && mounted) setState(() => _busy.remove(busy));
    if (!mounted) return;
    final ok = r.ok || r.status == 202;
    say(context, ok ? (r.status == 202 ? '$done (asked; it runs at the copy\'s next check)' : done)
        : 'Failed: ${explainWrite(r)}');
    await _load();
  }

  @override
  Widget build(BuildContext context) {
    if (_error != null) {
      return Center(
          child: Padding(
              padding: const EdgeInsets.all(20),
              child: Text('Status unavailable: $_error', style: TextStyle(color: Brand.offline))));
    }
    if (_status == null || _sources == null) return const Center(child: CircularProgressIndicator());
    return RefreshIndicator(
      onRefresh: _load,
      child: ListView(padding: const EdgeInsets.fromLTRB(14, 10, 14, 24), children: [
        SegmentedButton<int>(
          segments: const [
            ButtonSegment(value: 0, label: Text('Status'), icon: Icon(Icons.monitor_heart_outlined, size: 17)),
            ButtonSegment(value: 1, label: Text('Sources'), icon: Icon(Icons.tune_rounded, size: 17)),
            ButtonSegment(value: 2, label: Text('Traffic'), icon: Icon(Icons.swap_vert_rounded, size: 17)),
          ],
          selected: {_view},
          onSelectionChanged: (v) => setState(() => _view = v.first),
        ),
        const SizedBox(height: 12),
        ...(_view == 0
            ? _statusView(context)
            : _view == 1
                ? _sourcesView(context)
                : _trafficView(context)),
      ]),
    );
  }

  // ── Status ──────────────────────────────────────────────────────────────────

  List<Widget> _statusView(BuildContext context) {
    final st = _status!;
    final now = DateTime.tryParse('${st['now'] ?? ''}') ?? DateTime.now();
    final sources = (st['sources'] as List? ?? const []).cast<Map>();
    final bad = sources.any((s) => s['state'] == 'failing' || s['state'] == 'idle');
    return [
      Row(children: [
        Expanded(
            child: Text(statusSummary(sources),
                style: TextStyle(fontSize: 13, color: bad ? Brand.weak : null, fontWeight: bad ? FontWeight.w600 : null))),
        if (widget.canEdit)
          '${st['pending_all'] ?? ''}'.isNotEmpty
              ? Text('Refresh all asked', style: TextStyle(fontSize: 12, color: Brand.fair))
              : TextButton(
                  onPressed: () => _write(widget.api.refresh('*'), 'Asked every copy to read its sources'),
                  child: const Text('Refresh all')),
      ]),
      if ('${st['version'] ?? ''}'.isNotEmpty)
        Text('${nodeName('${st['node'] ?? ''}').replaceFirst('the ', 'The ')} runs version ${st['version']}',
            style: TextStyle(fontSize: 11.5, color: Brand.offline)),
      const SizedBox(height: 6),
      for (final (title, list) in groupSources(sources)) ...[
        Padding(
          padding: const EdgeInsets.only(top: 12, bottom: 2),
          child: Text(title, style: const TextStyle(fontSize: 14, fontWeight: FontWeight.w700)),
        ),
        for (final s in list) _healthRow(s, now),
      ],
      const SizedBox(height: 10),
      _internetCard(Map<String, dynamic>.from(st['internet'] as Map? ?? {}), now),
    ];
  }

  Widget _dot(String state) => Container(
      width: 9,
      height: 9,
      margin: const EdgeInsets.only(top: 4),
      decoration: BoxDecoration(
          shape: BoxShape.circle,
          color: switch (state) {
            'ok' => Brand.good,
            'failing' => Brand.weak,
            'idle' => Brand.fair,
            _ => Brand.offline,
          }));

  Widget _healthRow(Map h, DateTime now) {
    final src = '${h['source']}';
    final state = '${h['state']}';
    final msg = '${h['message'] ?? ''}';
    final canCheck = widget.canEdit && h['refreshable'] == true;
    return Container(
      padding: const EdgeInsets.symmetric(vertical: 8),
      decoration: BoxDecoration(border: Border(bottom: BorderSide(color: Brand.line))),
      child: Row(crossAxisAlignment: CrossAxisAlignment.start, children: [
        _dot(state),
        const SizedBox(width: 10),
        Expanded(
          child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
            Text('${h['label']}', style: const TextStyle(fontSize: 14, fontWeight: FontWeight.w600)),
            Text(healthLine(h, now),
                style: TextStyle(fontSize: 12, color: state == 'failing' ? Brand.weak : Brand.offline)),
            if (msg.isNotEmpty && (state != 'ok' || h['kind'] != 'cloud'))
              Text(msg, style: TextStyle(fontSize: 11.5, color: state == 'failing' ? Brand.weak : Brand.offline)),
            if ('${h['runs_on'] ?? ''}'.isNotEmpty)
              Text('on ${h['runs_on']}', style: TextStyle(fontSize: 11, color: Brand.offline)),
          ]),
        ),
        if (canCheck)
          _busy.contains(src)
              ? const Padding(
                  padding: EdgeInsets.all(8), child: SizedBox(width: 14, height: 14, child: CircularProgressIndicator(strokeWidth: 2)))
              : '${h['pending'] ?? ''}'.isNotEmpty
                  ? Padding(padding: const EdgeInsets.only(top: 6), child: Text('asked', style: TextStyle(fontSize: 11.5, color: Brand.fair)))
                  : TextButton(
                      onPressed: () => _write(widget.api.refresh(src), 'Checked ${h['label']}', busy: src),
                      child: const Text('Check now')),
      ]),
    );
  }

  Widget _internetCard(Map<String, dynamic> i, DateTime now) {
    final known = i['known'] == true, up = i['up'] == true;
    final outages = (i['outages'] as List? ?? const []).cast<Map>();
    final speed = i['speed_last'] as List?;
    return Container(
      padding: const EdgeInsets.all(12),
      decoration: BoxDecoration(
          color: Brand.surface, borderRadius: BorderRadius.circular(10), border: Border.all(color: Brand.line)),
      child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
        const Text('Internet', style: TextStyle(fontSize: 15, fontWeight: FontWeight.w700)),
        const SizedBox(height: 4),
        if (!known)
          Text('Not checked yet.', style: TextStyle(fontSize: 12.5, color: Brand.offline))
        else ...[
          Text(up ? 'Up' : 'Down',
              style: TextStyle(fontSize: 20, fontWeight: FontWeight.w700, color: up ? Brand.good : Brand.weak)),
          Text('since ${seenText('${i['since'] ?? ''}', now)} · ${i['uptime_pct']}% up over ${i['days']} days',
              style: TextStyle(fontSize: 12, color: Brand.offline)),
          if (speed != null && speed.length > 1)
            Text('Download ${speed[1]} Mbit/s (${seenText('${speed[0]}', now)})', style: const TextStyle(fontSize: 12.5)),
          const SizedBox(height: 4),
          if (outages.isEmpty)
            Text('No outages in that time.', style: TextStyle(fontSize: 12, color: Brand.offline))
          else
            for (final o in outages.take(6))
              Text(
                  '${'${o['start']}'.replaceFirst('T', ' ').substring(0, 16)} · ${o['end'] == null ? 'still down' : '${o['minutes']} min'}',
                  style: const TextStyle(fontSize: 12)),
        ],
      ]),
    );
  }

  // ── Traffic ─────────────────────────────────────────────────────────────────

  List<Widget> _trafficView(BuildContext context) {
    final t = _traffic ?? {};
    if (t.isEmpty) return [Text('Traffic unavailable on this copy.', style: TextStyle(color: Brand.offline))];
    final places = (t['places'] as List? ?? const []).cast<Map>();
    final run = '${t['runs_on'] ?? ''}';
    final w = places.firstWhere((p) => p['node'] == run, orElse: () => const {});
    final by = t['by'] as Map? ?? const {};
    final issues = (t['issues'] as List? ?? const []).cast<Map>();
    final bad = (t['devices'] as List? ?? const []).cast<Map>().where((d) => d['worst'] != 'info').toList();
    final now = DateTime.now();
    final sevColor = {'high': Brand.weak, 'medium': Brand.fair, 'low': Brand.teal};
    return [
      Container(
        padding: const EdgeInsets.all(12),
        decoration: BoxDecoration(
            color: Brand.surface, borderRadius: BorderRadius.circular(10), border: Border.all(color: Brand.line)),
        child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
          Text.rich(TextSpan(style: const TextStyle(fontSize: 13.5), children: [
            const TextSpan(text: 'Captured by '),
            TextSpan(text: nodeName(run), style: const TextStyle(fontWeight: FontWeight.w700)),
            if ('${w['host'] ?? ''}'.isNotEmpty) TextSpan(text: ' (${w['host']}${'${w['ip'] ?? ''}'.isEmpty ? '' : ' · ${w['ip']}'})'),
          ])),
          Text(
              [
                if ('${w['capture'] ?? ''}'.isNotEmpty) '${w['capture']}',
                if ('${t['every'] ?? ''}'.isNotEmpty) 'a sample every ${t['every']}',
                if (t['state'] == 'off') 'turned off on Sources',
                if (t['state'] == 'paused') 'paused on Sources',
                if ('${by['label'] ?? ''}'.isNotEmpty) 'last sample by ${by['label']}',
              ].join(' · '),
              style: TextStyle(fontSize: 12, color: Brand.offline)),
          if (widget.canEdit) ...[
            const SizedBox(height: 6),
            Row(children: [
              const Text('Captured by ', style: TextStyle(fontSize: 12.5)),
              Flexible(
                child: DropdownButton<String>(
                  value: places.any((p) => p['node'] == run) ? run : null,
                  isDense: true,
                  isExpanded: true,
                  items: [
                    for (final p in places)
                      DropdownMenuItem(
                        value: '${p['node']}',
                        enabled: p['can'] == true || p['node'] == run,
                        child: Text('${nodeName('${p['node']}')}${p['can'] == true ? '' : ' · ${p['why']}'}',
                            style: TextStyle(fontSize: 13, color: p['can'] == true ? null : Brand.offline)),
                      ),
                  ],
                  onChanged: (v) {
                    if (v == null || v == run) return;
                    _write(widget.api.sourceSet('traffic', runsOn: v), '${nodeName(v)} takes the samples now');
                  },
                ),
              ),
              const SizedBox(width: 8),
              FilledButton.tonal(
                  onPressed: t['can_run'] == true
                      ? () => _write(widget.api.trafficRun(), 'Capture started')
                      : null,
                  child: const Text('Run now')),
            ]),
          ],
        ]),
      ),
      const SizedBox(height: 10),
      if ('${t['captured_at'] ?? ''}'.isEmpty)
        Text('No sample yet.', style: TextStyle(color: Brand.offline))
      else ...[
        Text(
            'Listened ${(t['seconds'] as num? ?? 0).round()} s on ${t['where'] ?? ''} · '
            '${seenText('${t['captured_at']}', now)} · ${t['frames'] ?? 0} packets',
            style: TextStyle(fontSize: 12.5, color: Brand.offline)),
        const SizedBox(height: 8),
        Text('Devices to look at (${bad.length})', style: const TextStyle(fontSize: 14, fontWeight: FontWeight.w700)),
        if (bad.isEmpty)
          Text('No device is misbehaving in this sample.', style: TextStyle(fontSize: 12.5, color: Brand.offline))
        else
          for (final d in bad)
            Padding(
              padding: const EdgeInsets.symmetric(vertical: 3),
              child: Text(
                  '${d['name'] ?? d['mac']} · ${(d['issues'] as List? ?? const []).map((i) => (i as Map)['title']).join(', ')}',
                  style: const TextStyle(fontSize: 12.5)),
            ),
        const SizedBox(height: 8),
        Text('Issues (${issues.length})', style: const TextStyle(fontSize: 14, fontWeight: FontWeight.w700)),
        for (final i in issues)
          Container(
            margin: const EdgeInsets.only(top: 6),
            padding: const EdgeInsets.fromLTRB(10, 6, 10, 6),
            decoration: BoxDecoration(
              color: Brand.surface,
              borderRadius: BorderRadius.circular(8),
              border: Border(left: BorderSide(color: sevColor[i['severity']] ?? Brand.offline, width: 3)),
            ),
            child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
              Text('${i['title']}', style: const TextStyle(fontSize: 13, fontWeight: FontWeight.w600)),
              Text('${i['detail'] ?? ''}', style: TextStyle(fontSize: 12, color: Brand.offline)),
              if ('${i['fix'] ?? ''}'.isNotEmpty) Text('Fix: ${i['fix']}', style: TextStyle(fontSize: 12, color: Brand.teal)),
            ]),
          ),
      ],
    ];
  }

  // ── Sources ─────────────────────────────────────────────────────────────────

  List<Widget> _sourcesView(BuildContext context) {
    final meta = _sources!;
    final list = (meta['sources'] as List? ?? const []).cast<Map>();
    final now = DateTime.tryParse('${meta['now'] ?? ''}') ?? DateTime.now();
    return [
      Text(
          'Each source runs on one copy (the Mac, the Pi or the website). Accounts stay on the copy that runs '
          'the source; from here you can set up the website\'s, and the Pi\'s through the website.',
          style: TextStyle(fontSize: 12, color: Brand.offline)),
      const SizedBox(height: 8),
      for (final s in list) _sourceCard(context, s, meta, now),
    ];
  }

  Widget _pill(String text, Color c) => Container(
        margin: const EdgeInsets.only(left: 6),
        padding: const EdgeInsets.symmetric(horizontal: 7, vertical: 1),
        decoration: BoxDecoration(color: c.withValues(alpha: .15), borderRadius: BorderRadius.circular(10)),
        child: Text(text, style: TextStyle(fontSize: 11, color: c, fontWeight: FontWeight.w600)),
      );

  Widget _sourceCard(BuildContext context, Map s, Map meta, DateTime now) {
    final src = '${s['source']}';
    final state = '${s['state']}';
    final h = s['health'] as Map?;
    final setup = '${s['setup'] ?? ''}';
    final target = accountTarget(s, meta);
    final where = (s['where'] as List? ?? const []).cast<Map>();
    final relay = s['relay'] as Map?;
    return Container(
      margin: const EdgeInsets.only(bottom: 10),
      padding: const EdgeInsets.fromLTRB(12, 10, 12, 8),
      decoration: BoxDecoration(
          color: Brand.surface, borderRadius: BorderRadius.circular(10), border: Border.all(color: Brand.line)),
      child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
        Row(children: [
          Expanded(child: Text('${s['label']}', style: const TextStyle(fontSize: 14.5, fontWeight: FontWeight.w700))),
          if (s['account'] == true) _pill(setupText(setup), setup == 'ready' ? Brand.offline : Brand.fair),
          _pill(sourceStateText(s), state == 'on' ? Brand.good : state == 'paused' ? Brand.fair : Brand.weak),
        ]),
        const SizedBox(height: 3),
        Text('${s['about'] ?? ''}', style: TextStyle(fontSize: 12, color: Brand.offline)),
        const SizedBox(height: 4),
        _runsOn(s, where),
        if (state == 'on' && h != null) ...[
          const SizedBox(height: 2),
          Text(healthLine(h, now),
              style: TextStyle(fontSize: 12, color: h['state'] == 'failing' ? Brand.weak : Brand.offline)),
          if (h['state'] == 'failing' && '${h['message'] ?? ''}'.isNotEmpty)
            Text('${h['message']}', style: TextStyle(fontSize: 11.5, color: Brand.weak)),
        ],
        if (relay != null)
          Text(
              relay['state'] == 'waiting'
                  ? 'Waiting for the Pi to collect the account'
                  : 'The Pi collected the account ${seenText('${relay['at'] ?? ''}', now)}',
              style: TextStyle(fontSize: 12, color: Brand.fair)),
        if ('${s['note'] ?? ''}'.isNotEmpty)
          Text('“${s['note']}”', style: TextStyle(fontSize: 12, fontStyle: FontStyle.italic, color: Brand.offline)),
        if (widget.canEdit)
          Wrap(spacing: 2, children: [
            TextButton(
                onPressed: () => _write(widget.api.sourceSet(src, enabled: state == 'off'),
                    state == 'off' ? '${s['label']} is on' : '${s['label']} is off'),
                child: Text(state == 'off' ? 'Turn on' : 'Turn off')),
            if (state == 'paused')
              TextButton(
                  onPressed: () => _write(widget.api.sourceSet(src, pause: ''), '${s['label']} resumed'),
                  child: const Text('Resume'))
            else if (state == 'on')
              PopupMenuButton<String>(
                tooltip: 'Pause',
                onSelected: (p) => _write(widget.api.sourceSet(src, pause: p), '${s['label']} paused'),
                itemBuilder: (_) => const [
                  PopupMenuItem(value: '1h', child: Text('Pause for 1 hour')),
                  PopupMenuItem(value: '1d', child: Text('Pause for 1 day')),
                  PopupMenuItem(value: '1w', child: Text('Pause for 1 week')),
                ],
                child: const Padding(
                    padding: EdgeInsets.symmetric(horizontal: 12, vertical: 10), child: Text('Pause…')),
              ),
            if (s['refreshable'] == true)
              TextButton(
                  onPressed: () => _write(widget.api.refresh(src), 'Checked ${s['label']}', busy: src),
                  child: const Text('Check now')),
            if (s['account'] == true && target != null)
              TextButton(
                  onPressed: () => _account(context, s, target),
                  child: Text('${setupOn(where, target) == 'ready' ? 'Edit account' : 'Set up'} on ${nodeName(target)}')),
          ]),
      ]),
    );
  }

  String setupOn(List<Map> where, String node) =>
      '${where.firstWhere((w) => w['node'] == node, orElse: () => const {})['setup'] ?? ''}';

  Widget _runsOn(Map s, List<Map> where) {
    final src = '${s['source']}';
    final label = src == 'email' ? 'Sent by' : 'Runs on';
    final run = '${s['runs_on'] ?? ''}';
    if (s['fixed'] == true || !widget.canEdit) {
      return Text('$label ${s['runs_on_label']}${s['fixed'] == true ? ' (part of the network scan)' : ''}',
          style: const TextStyle(fontSize: 12.5));
    }
    final items = <DropdownMenuItem<String>>[
      if (src == 'email') const DropdownMenuItem(value: '', child: Text('each copy sends its own')),
      for (final w in where)
        DropdownMenuItem(
          value: '${w['node']}',
          enabled: w['can'] == true || w['node'] == run,
          child: Text('${nodeName('${w['node']}')}${w['can'] == true ? '' : ' · ${w['why']}'}',
              style: TextStyle(fontSize: 13, color: w['can'] == true ? null : Brand.offline)),
        ),
    ];
    return Row(children: [
      Text('$label ', style: const TextStyle(fontSize: 12.5)),
      Flexible(
        child: DropdownButton<String>(
          value: items.any((i) => i.value == run) ? run : null,
          isDense: true,
          isExpanded: true,
          items: items,
          onChanged: (v) {
            if (v == null || v == run) return;
            _write(widget.api.sourceSet(src, runsOn: v), '${s['label']}: ${v.isEmpty ? 'each copy' : nodeName(v)}');
          },
        ),
      ),
    ]);
  }

  Future<void> _account(BuildContext context, Map s, String target) async {
    final fields = (s['fields'] as List? ?? const []).cast<Map>();
    final have = ((s['fields_by_node'] as Map?)?[target] as List?)?.map((e) => '$e').toSet() ?? <String>{};
    final ctrls = {for (final f in fields) '${f['name']}': TextEditingController()};
    final relayed = target != '${_sources!['node']}';
    final go = await showDialog<bool>(
      context: context,
      builder: (c) => AlertDialog(
        scrollable: true,
        title: Text('${s['label']} on ${nodeName(target)}', style: const TextStyle(fontSize: 17)),
        content: SizedBox(
          width: 380,
          child: Column(crossAxisAlignment: CrossAxisAlignment.start, mainAxisSize: MainAxisSize.min, children: [
            if (relayed)
              Padding(
                padding: const EdgeInsets.only(bottom: 8),
                child: Text(
                    'It goes to the Pi over its own secure connection; the website keeps it in memory only until '
                    'the Pi collects it, then forgets it.',
                    style: TextStyle(fontSize: 12, color: Brand.offline)),
              ),
            for (final f in fields)
              TextField(
                controller: ctrls['${f['name']}'],
                obscureText: f['secret'] == true,
                autocorrect: false,
                enableSuggestions: false,
                decoration: InputDecoration(
                    labelText: '${f['prompt']}',
                    hintText: (f['set'] == true || have.contains('${f['name']}')) ? 'stored: leave blank to keep' : null),
              ),
            const SizedBox(height: 6),
            Text('Changing a server or account needs the secrets typed again.',
                style: TextStyle(fontSize: 11.5, color: Brand.offline)),
          ]),
        ),
        actions: [
          TextButton(onPressed: () => Navigator.pop(c, false), child: const Text('Cancel')),
          FilledButton(onPressed: () => Navigator.pop(c, true), child: const Text('Save')),
        ],
      ),
    );
    final values = {for (final e in ctrls.entries) if (e.value.text.trim().isNotEmpty) e.key: e.value.text};
    for (final c in ctrls.values) {
      c.dispose();
    }
    if (go != true || values.isEmpty) return;
    await _write(widget.api.sourceCredentials('${s['source']}', values, target),
        relayed ? 'Sent to the Pi' : 'Saved ${s['label']}');
  }
}
