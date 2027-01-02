// Tree tab: every device as a tree, branching by room, app, type or hub, as on
// the web's /tree. Data comes from /api/board; the model follows the same rules
// as _TREE_JS in engine/netinv.py, so both show the same thing.
import 'package:flutter/material.dart';

import 'api.dart';
import 'board.dart';
import 'theme.dart';

// --- Pure view logic (unit-tested without a running app) -------------------

/// What a tree can branch by, besides the hub.
const treeDims = ['room', 'app', 'type'];

String boardLabel(Map d) {
  for (final k in ['name', 'device', 'seen_as', 'vendor']) {
    final v = '${d[k] ?? ''}';
    if (v.isNotEmpty) return v;
  }
  return 'Unknown device';
}

List<Map> _maps(dynamic l) => ((l as List?) ?? const []).cast<Map>();
List<String> _strings(dynamic l) =>
    ((l as List?) ?? const []).map((x) => '$x').toList();

/// By name, with the Sense loads nobody has identified last.
int _byLabel(Map a, Map b) {
  final ua = a['unidentified'] == true ? 1 : 0, ub = b['unidentified'] == true ? 1 : 0;
  return ua != ub
      ? ua - ub
      : boardLabel(a).toLowerCase().compareTo(boardLabel(b).toLowerCase());
}
String _viaId(Map d) => '${d['via_id'] ?? ''}';
bool _isHub(Map d) => _maps(d['linked']).isNotEmpty;

/// The board with the appliances Sense detects (board['sense'], absent on an
/// older agent) as devices connected through the Sense monitor. They exist only
/// in the tree, marked 'load'; [board] itself is not changed.
Map<String, dynamic> withSense(Map<String, dynamic> board) {
  final sense = _maps(board['sense']);
  if (sense.isEmpty) return board;
  final loads = [
    for (final s in sense)
      <String, dynamic>{
        'id': s['id'],
        'name': s['name'],
        'device': '',
        'room': s['room'],
        'type': 'appliance',
        'app': 'sense',
        'app_set': true,
        'in_apps': ['sense'],
        'via_id': s['via_id'],
        'via': switch (boardDevice(board, '${s['via_id']}')) {
          final Map hub => boardLabel(hub),
          _ => '',
        },
        'load': true,
        'unidentified': s['unidentified'] == true,
      },
  ];
  return {
    ...board,
    'devices': [
      for (final d in _maps(board['devices']))
        if (loads.any((l) => l['via_id'] == d['id']))
          {
            ...d,
            'linked': [
              ..._maps(d['linked']),
              for (final l in loads)
                if (l['via_id'] == d['id']) {'id': l['id'], 'name': l['name']},
            ],
          }
        else
          d,
      ...loads,
    ],
  };
}

/// The apps a device is in: its own, then each that also reports it.
List<String> inApps(Map d) {
  final l = _strings(d['in_apps']);
  final own = '${d['app'] ?? ''}';
  return l.isEmpty && own.isNotEmpty ? [own] : l;
}

/// The branches a device sits on for one dimension ('' = none).
List<String> branchesOf(Map board, Map d, String dim) {
  if (dim == 'app') {
    final a = inApps(d);
    return a.isEmpty ? [''] : a;
  }
  final v = '${d[dim] ?? ''}';
  return [_strings(board[dim == 'room' ? 'rooms' : 'types']).contains(v) ? v : ''];
}

String branchName(Map board, String dim, String key) => switch (dim) {
  'app' => appLabel(board, key),
  'type' => typeLabel(key),
  _ => key.isEmpty ? unassigned : key,
};

List<String> _order(Map board, String dim) {
  if (dim != 'app') return _strings(board[dim == 'room' ? 'rooms' : 'types']);
  final apps = _maps(board['apps']).toList()
    ..sort((a, b) =>
        '${a['label']}'.toLowerCase().compareTo('${b['label']}'.toLowerCase()));
  return [for (final a in apps) '${a['key']}'];
}

/// What the tree shows: branch [by], then [then] ('' = nothing), only devices
/// passing [filters] (dimension or 'hub' -> key, '' = none) and the search.
class TreeView {
  final String by, then, q;
  final Map<String, String> filters;
  const TreeView({
    this.by = 'room',
    this.then = '',
    this.q = '',
    this.filters = const {},
  });
  TreeView copy({String? by, String? then, String? q, Map<String, String>? filters}) {
    final b = by ?? this.by, t = then ?? this.then;
    return TreeView(
      by: b,
      then: t == b ? '' : t,
      q: q ?? this.q,
      filters: filters ?? this.filters,
    );
  }

  /// Everything on one branch, as a tap on a device's chip asks for.
  TreeView jump(String dim, String key) =>
      TreeView(by: dim, then: then == dim ? '' : then, filters: {dim: key});

  /// One more filter (null clears it); it also becomes what the tree branches by.
  TreeView filter(String dim, String? key) {
    final f = {...filters}..remove(dim);
    if (key == null) return copy(filters: f);
    return copy(by: dim, filters: {...f, dim: key});
  }
}

class TreeNode {
  final String key;

  /// A branch's dimension and key, or the device.
  final String dim, val, name;
  final Map? d;
  bool ctx; // shown only because its hub is here; not counted
  final bool under; // under its hub
  final int n, off;
  List<TreeNode> kids;
  TreeNode.branch(this.key, this.dim, this.val, this.name, List<Map> l, this.kids)
    : d = null,
      ctx = false,
      under = false,
      n = l.length,
      off = l.where((d) => d['status'] == 'offline').length;
  TreeNode.device(this.key, Map this.d, this.ctx, this.under, this.kids)
    : dim = '',
      val = '',
      name = boardLabel(d),
      n = 0,
      off = 0;
}

bool treeMatch(Map board, Map d, TreeView v) {
  for (final MapEntry(key: dim, value: k) in v.filters.entries) {
    if (dim == 'hub') {
      final ok = k.isEmpty
          ? '${d['via'] ?? ''}'.isEmpty && !_isHub(d)
          : _viaId(d) == k || d['id'] == k;
      if (!ok) return false;
    } else if (!branchesOf(board, d, dim).contains(k)) {
      return false;
    }
  }
  if (v.q.trim().isEmpty) return true;
  final hub = _viaId(d).isEmpty ? null : boardDevice(board, _viaId(d));
  final hay = [
    boardLabel(d),
    d['device'],
    d['room'],
    typeLabel('${d['type'] ?? ''}'),
    d['seen_as'],
    d['vendor'],
    d['via'],
    if (hub != null) boardLabel(hub),
    d['ip'],
    ..._strings(d['macs']),
    protocolLabel(board, '${d['protocol'] ?? ''}'),
    ...((d['apps'] as Map?) ?? const {}).values,
    ...inApps(d).map((k) => appLabel(board, k)),
  ].map((x) => '${x ?? ''}').join(' ').toLowerCase();
  return v.q.toLowerCase().trim().split(RegExp(r'\s+')).every(hay.contains);
}

/// Device nodes for one branch. What connects through a hub goes under it; a
/// linked device that isn't on this branch itself still shows there, as ctx.
List<TreeNode> _nest(Map board, List<Map> list, String key) {
  final here = {for (final d in list) d['id']}, placed = <dynamic>{};
  final linked = <String, List<Map>>{};
  for (final d in _maps(board['devices'])) {
    if (_viaId(d).isNotEmpty) linked.putIfAbsent(_viaId(d), () => []).add(d);
  }
  TreeNode make(Map d, String k, Set trail, bool under) {
    placed.add(d['id']);
    final id = '$k/${d['id']}', t = {...trail, d['id']};
    final kids = (linked['${d['id']}'] ?? const <Map>[])
        .where((x) => !t.contains(x['id']))
        .toList()
      ..sort(_byLabel);
    return TreeNode.device(id, d, !here.contains(d['id']), under, [
      for (final x in kids) make(x, id, t, true),
    ]);
  }

  final sorted = [...list]..sort(_byLabel);
  final out = [
    for (final d in sorted)
      if (!here.contains(_viaId(d))) make(d, key, {}, false),
  ];
  // two devices linked to each other have no top: start from either
  for (final d in sorted) {
    if (!placed.contains(d['id'])) out.add(make(d, key, {}, false));
  }
  return out;
}

List<TreeNode> _branch(
  Map board,
  List<Map> list,
  String dim,
  String then,
  String key, [
  String? only,
]) {
  final by = <String, List<Map>>{};
  for (final d in list) {
    for (final k in branchesOf(board, d, dim)) {
      if (only == null || k == only) by.putIfAbsent(k, () => []).add(d);
    }
  }
  final known = _order(board, dim);
  final keys = [
    ...known.where(by.containsKey),
    ...by.keys.where((k) => k.isNotEmpty && !known.contains(k)),
    if (by.containsKey('')) '',
  ];
  return [
    for (final k in keys)
      TreeNode.branch(
        '$key/$dim:$k',
        dim,
        k,
        branchName(board, dim, k),
        by[k]!,
        then.isNotEmpty && then != dim
            ? _branch(board, by[k]!, then, '', '$key/$dim:$k')
            : _nest(board, by[k]!, '$key/$dim:$k'),
      ),
  ];
}

/// The tree's top level, and how many devices match.
(List<TreeNode>, int) buildTree(Map board, TreeView v) {
  final devices = _maps(board['devices']);
  final list = [for (final d in devices) if (treeMatch(board, d, v)) d];
  if (v.by != 'hub') {
    return (_branch(board, list, v.by, v.then, v.by, v.filters[v.by]), list.length);
  }
  bool on(Map d) => _viaId(d).isNotEmpty || _isHub(d);
  final want = {for (final d in list) if (on(d)) d['id']};
  final rest = [for (final d in list) if (!on(d)) d];
  // a linked device brings its hub along, so it is never shown without it
  final needed = {for (final d in list) if (on(d)) _viaId(d)};
  final extra = {
    for (final d in devices)
      if (!want.contains(d['id']) && needed.contains(d['id'])) d['id'],
  };
  final kids = _nest(board, [
    for (final d in devices)
      if (want.contains(d['id']) || extra.contains(d['id'])) d,
  ], 'hub');
  void mark(TreeNode n) {
    n.ctx = !want.contains(n.d!['id']);
    n.kids.forEach(mark);
  }

  // hubs that only tag along show what matched, not everything they carry
  void prune(TreeNode n) {
    if (extra.contains(n.d!['id'])) {
      n.kids = [for (final k in n.kids) if (!k.ctx || k.kids.isNotEmpty) k];
    }
    n.kids.forEach(prune);
  }

  kids.forEach(mark);
  kids.forEach(prune);
  return (
    [
      ...kids,
      if (rest.isNotEmpty)
        TreeNode.branch(
          'hub/none',
          'hub',
          '',
          'Not through a hub',
          rest,
          v.then.isNotEmpty
              ? _branch(board, rest, v.then, '', 'hub/none')
              : _nest(board, rest, 'hub/none'),
        ),
    ],
    list.length,
  );
}

/// One line of the drawn tree. [rails]: for each level above, whether its
/// line carries on below this row.
class TreeRow {
  final TreeNode node;
  final List<bool> rails;
  final bool open, last;
  const TreeRow(this.node, this.rails, this.open, this.last);
  int get depth => rails.length;
}

/// The open part of the tree, top to bottom.
List<TreeRow> flatten(List<TreeNode> nodes, bool Function(TreeNode, int) isOpen) {
  final out = <TreeRow>[];
  void walk(List<TreeNode> l, List<bool> rails) {
    for (final n in l) {
      final last = identical(n, l.last);
      final open = n.kids.isNotEmpty && isOpen(n, rails.length);
      out.add(TreeRow(n, rails, open, last));
      if (open) walk(n.kids, [...rails, !last]);
    }
  }

  walk(nodes, const []);
  return out;
}

// --- Tab -------------------------------------------------------------------

const _pad = 12.0, _step = 20.0, _mid = 20.0; // _mid: the title's centre line

class TreeTab extends StatefulWidget {
  final Api api;
  final Map<String, dynamic> board; // /api/board
  final String? error;
  final Future<void> Function() onChanged;

  /// False for a view-only user: a device opens its read-only sheet.
  final bool canEdit;
  const TreeTab({
    super.key,
    required this.api,
    required this.board,
    this.error,
    required this.onChanged,
    this.canEdit = true,
  });

  @override
  State<TreeTab> createState() => _TreeTabState();
}

class _TreeTabState extends State<TreeTab> {
  bool _sense = true; // show the appliances Sense detects

  /// What the tree is drawn from; the sheets use widget.board, the inventory.
  Map<String, dynamic> _b = const {};
  TreeView _v = const TreeView();
  final List<TreeView> _back = [];
  final Map<String, bool> _open = {};
  bool? _all; // Expand all / Collapse all, until the view changes
  final _q = TextEditingController();
  final _scroll = ScrollController();

  @override
  void dispose() {
    _q.dispose();
    _scroll.dispose();
    super.dispose();
  }

  void _go(TreeView v, {bool remember = true}) => setState(() {
    if (remember) _back.add(_v);
    _v = v;
    _open.clear();
    _all = null;
    if (_q.text.trim() != v.q.trim()) _q.text = v.q;
    if (_scroll.hasClients) _scroll.jumpTo(0);
  });

  @override
  Widget build(BuildContext context) {
    final muted = TextStyle(color: Brand.offline);
    if (widget.error != null) {
      return Center(child: Text('Could not load the tree: ${widget.error}', style: muted));
    }
    if (widget.board.isEmpty) {
      return Center(
        child: Text(
          'This agent has no rooms board (update netinventory on it).',
          textAlign: TextAlign.center,
          style: muted,
        ),
      );
    }
    _b = _sense ? withSense(widget.board) : widget.board;
    final (tree, count) = buildTree(_b, _v);
    // With little to show, or one branch asked for, branches start open. Hubs
    // and second-level branches always do, but one with a lot connected (the
    // Sense monitor) waits for a tap.
    final few = count <= 30 ||
        (_v.by != 'hub' && tree.length <= 2) ||
        (_v.filters['hub'] ?? '').isNotEmpty;
    final rows = flatten(
      tree,
      (n, depth) => _open[n.key] ?? _all ?? (few || (n.d != null ? n.kids.length <= 12 : depth > 0)),
    );
    final total = _maps(widget.board['devices']).length;
    final loads = _maps(_b['devices']).length - total;
    final narrowed = _v.q.trim().isNotEmpty || _v.filters.isNotEmpty;
    return Column(
      children: [
        _controls(),
        _filters(narrowed),
        const Divider(),
        Expanded(
          child: RefreshIndicator(
            onRefresh: widget.onChanged,
            child: ListView.builder(
              controller: _scroll,
              physics: const AlwaysScrollableScrollPhysics(),
              padding: const EdgeInsets.only(bottom: 16),
              itemCount: rows.length + 1,
              itemBuilder: (c, i) => i > 0
                  ? _row(rows[i - 1])
                  : Padding(
                      padding: const EdgeInsets.fromLTRB(14, 8, 14, 4),
                      child: Text(
                        count == 0
                            ? 'Nothing matches'
                            : [
                                if (narrowed)
                                  '$count of ${total + loads} ${loads > 0 ? 'shown' : 'devices'}'
                                else
                                  '$total devices${loads > 0 ? ' + $loads Sense appliances' : ''}',
                                if (_v.by == 'app') 'each under every app that has it',
                              ].join('  ·  '),
                        style: muted.copyWith(fontSize: 12),
                      ),
                    ),
            ),
          ),
        ),
      ],
    );
  }

  Widget _controls() => Padding(
    padding: const EdgeInsets.fromLTRB(14, 8, 6, 6),
    child: Row(
      children: [
        Expanded(
          child: SegmentedButton<String>(
            showSelectedIcon: false,
            style: const ButtonStyle(
              visualDensity: VisualDensity.compact,
              padding: WidgetStatePropertyAll(EdgeInsets.symmetric(horizontal: 4)),
              textStyle: WidgetStatePropertyAll(TextStyle(fontSize: 13)),
            ),
            segments: const [
              ButtonSegment(value: 'room', label: Text('Room')),
              ButtonSegment(value: 'app', label: Text('App')),
              ButtonSegment(value: 'type', label: Text('Type')),
              ButtonSegment(value: 'hub', label: Text('Hub')),
            ],
            selected: {_v.by},
            onSelectionChanged: (s) => _go(_v.copy(by: s.first)),
          ),
        ),
        IconButton(
          tooltip: 'Back to the last view',
          visualDensity: VisualDensity.compact,
          onPressed: _back.isEmpty ? null : () => _go(_back.removeLast(), remember: false),
          icon: const Icon(Icons.undo_rounded, size: 20),
        ),
        IconButton(
          tooltip: _all == true ? 'Collapse all' : 'Expand all',
          visualDensity: VisualDensity.compact,
          onPressed: () => setState(() {
            _open.clear();
            _all = _all != true;
          }),
          icon: Icon(
            _all == true ? Icons.unfold_less_rounded : Icons.unfold_more_rounded,
            size: 20,
          ),
        ),
      ],
    ),
  );

  Widget _filters(bool narrowed) {
    Widget chip(String text, bool on, VoidCallback tap) => Padding(
      padding: const EdgeInsets.only(left: 6),
      child: FilterChip(
        label: Text(text),
        selected: on,
        showCheckmark: false,
        onSelected: (_) => tap(),
      ),
    );
    const words = {'app': 'App', 'type': 'Type', 'room': 'Room', 'hub': 'Hub'};
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Padding(
          padding: const EdgeInsets.symmetric(horizontal: 14),
          child: Row(
            children: [
              Expanded(
                child: TextField(
                  controller: _q,
                  style: const TextStyle(fontSize: 13),
                  decoration: const InputDecoration(
                    prefixIcon: Icon(Icons.search_rounded, size: 17),
                    prefixIconConstraints: BoxConstraints(minWidth: 34, minHeight: 30),
                    hintText: 'Search name, app, hub…',
                  ),
                  onChanged: (s) => _go(_v.copy(q: s), remember: false),
                ),
              ),
              const SizedBox(width: 2),
              chip(
                'Then by: ${words[_v.then]?.toLowerCase() ?? 'nothing'}',
                _v.then.isNotEmpty,
                _pickThen,
              ),
            ],
          ),
        ),
        SingleChildScrollView(
          scrollDirection: Axis.horizontal,
          padding: const EdgeInsets.fromLTRB(14, 2, 14, 4),
          child: Row(
            children: [
              Text('Only', style: TextStyle(fontSize: 12, color: Brand.offline)),
              for (final e in words.entries)
                chip(
                  _v.filters.containsKey(e.key)
                      ? _keyName(e.key, _v.filters[e.key]!)
                      : 'Any ${e.value.toLowerCase()}',
                  _v.filters.containsKey(e.key),
                  () => _pickFilter(e.key, e.value),
                ),
              if (_maps(widget.board['sense']).isNotEmpty)
                chip('Sense appliances', _sense, () => setState(() => _sense = !_sense)),
              if (narrowed)
                TextButton(
                  onPressed: () => _go(_v.copy(q: '', filters: {})),
                  child: const Text('Clear'),
                ),
            ],
          ),
        ),
      ],
    );
  }

  String _keyName(String dim, String key) {
    if (dim != 'hub') return branchName(widget.board, dim, key);
    if (key.isEmpty) return 'Not through a hub';
    final d = boardDevice(_b, key);
    return d == null ? key : boardLabel(d);
  }

  /// A list to pick from; the chosen key, or null if dismissed.
  Future<String?> _pick(String title, List<(String, String)> opts, String? cur) =>
      showModalBottomSheet<String>(
        context: context,
        showDragHandle: true,
        isScrollControlled: true,
        constraints: BoxConstraints(maxHeight: MediaQuery.of(context).size.height * .7),
        builder: (c) => SafeArea(
          child: Column(
            mainAxisSize: MainAxisSize.min,
            children: [
              Text(title, style: const TextStyle(fontSize: 15, fontWeight: FontWeight.w700)),
              const SizedBox(height: 6),
              Flexible(
                child: ListView(
                  shrinkWrap: true,
                  children: [
                    for (final (k, label) in opts)
                      ListTile(
                        dense: true,
                        title: Text(label, style: const TextStyle(fontSize: 14.5)),
                        trailing: k == cur ? Icon(Icons.check_rounded, color: Brand.teal) : null,
                        onTap: () => Navigator.pop(c, k),
                      ),
                  ],
                ),
              ),
            ],
          ),
        ),
      );

  Future<void> _pickThen() async {
    final t = await _pick('Then branch by', [
      ('', 'Nothing'),
      for (final d in treeDims)
        if (d != _v.by) (d, '${d[0].toUpperCase()}${d.substring(1)}'),
    ], _v.then);
    if (t != null && mounted) _go(_v.copy(then: t));
  }

  Future<void> _pickFilter(String dim, String word) async {
    const all = '*';
    final devices = _maps(_b['devices']);
    final List<(String, String)> opts;
    if (dim == 'hub') {
      final hubs = devices.where(_isHub).toList()..sort(_byLabel);
      opts = [
        for (final h in hubs)
          ('${h['id']}', '${boardLabel(h)}  (${_maps(h['linked']).length})'),
        ('', 'Not through a hub'),
      ];
    } else {
      final n = <String, int>{};
      for (final d in devices) {
        for (final k in branchesOf(widget.board, d, dim)) {
          n[k] = (n[k] ?? 0) + 1;
        }
      }
      opts = [
        for (final k in {..._order(widget.board, dim), ...n.keys.where((k) => k.isNotEmpty), ''})
          if (n[k] != null) (k, '${branchName(widget.board, dim, k)}  (${n[k]})'),
      ];
    }
    final k = await _pick('Show only', [
      (all, 'All ${word.toLowerCase()}s'),
      ...opts,
    ], _v.filters[dim] ?? all);
    if (k != null && mounted) _go(_v.filter(dim, k == all ? null : k));
  }

  Widget _row(TreeRow r) {
    final n = r.node, cs = Theme.of(context).colorScheme;
    void toggle() => setState(() => _open[n.key] = !r.open);
    final caret = Icon(
      r.open ? Icons.expand_more_rounded : Icons.chevron_right_rounded,
      size: 18,
      color: Brand.teal,
    );
    final dim = cs.onSurface.withValues(alpha: .5);
    final Widget body;
    if (n.d == null) {
      body = Semantics(
        button: true,
        expanded: r.open,
        child: InkWell(
          onTap: toggle,
          child: Padding(
            padding: EdgeInsets.fromLTRB(_pad + r.depth * _step, 10, 14, 10),
            child: Row(
              children: [
                SizedBox(width: 18, height: 20, child: caret),
                const SizedBox(width: 6),
                Expanded(
                  child: Text(
                    n.name,
                    maxLines: 1,
                    overflow: TextOverflow.ellipsis,
                    style: const TextStyle(fontSize: 14, fontWeight: FontWeight.w700),
                  ),
                ),
                if (n.off > 0)
                  Text('${n.off} offline  ', style: TextStyle(fontSize: 11.5, color: Brand.fair)),
                Text('${n.n}', style: TextStyle(fontSize: 12.5, color: dim)),
              ],
            ),
          ),
        ),
      );
    } else {
      final d = n.d!, status = '${d['status'] ?? ''}';
      final chips = _chips(n);
      body = InkWell(
        onTap: () => _openDevice(d),
        child: Padding(
          padding: EdgeInsets.only(left: _pad + r.depth * _step, top: 2, bottom: 6),
          child: Row(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              if (n.kids.isEmpty)
                const SizedBox(width: 18)
              else
                Semantics(
                  button: true,
                  expanded: r.open,
                  label: '${n.kids.length} connected to ${n.name}',
                  child: GestureDetector(
                    behavior: HitTestBehavior.opaque,
                    onTap: toggle,
                    child: SizedBox(width: 18, height: 36, child: caret),
                  ),
                ),
              const SizedBox(width: 4),
              Expanded(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    SizedBox(
                      height: 36,
                      child: Row(
                        children: [
                          Container(
                            width: 8,
                            height: 8,
                            decoration: BoxDecoration(
                              shape: BoxShape.circle,
                              // a ring: Sense can't say whether it is online
                              border: d['load'] == true
                                  ? Border.all(color: Brand.offline, width: 1.5)
                                  : null,
                              color: d['load'] == true
                                  ? null
                                  : status == 'online'
                                  ? Brand.good
                                  : status == 'offline'
                                  ? Brand.fair
                                  : Brand.offline,
                            ),
                          ),
                          const SizedBox(width: 9),
                          Flexible(
                            child: Text(
                              n.name,
                              maxLines: 1,
                              overflow: TextOverflow.ellipsis,
                              style: TextStyle(
                                fontSize: 14,
                                fontWeight: FontWeight.w600,
                                fontStyle: n.ctx ? FontStyle.italic : null,
                                color: n.ctx ? dim : null,
                              ),
                            ),
                          ),
                          if (n.kids.isNotEmpty)
                            Text(
                              '   ${n.kids.length} connected',
                              style: TextStyle(fontSize: 11.5, color: dim),
                            ),
                          const SizedBox(width: 14),
                        ],
                      ),
                    ),
                    if (chips.isNotEmpty)
                      SingleChildScrollView(
                        scrollDirection: Axis.horizontal,
                        padding: const EdgeInsets.only(left: 17, right: 14),
                        child: Row(children: chips),
                      ),
                  ],
                ),
              ),
            ],
          ),
        ),
      );
    }
    return CustomPaint(
      painter: _Rails(r, Brand.offline.withValues(alpha: .55), Brand.teal.withValues(alpha: .6)),
      child: body,
    );
  }

  /// What a device is part of, leaving out what its branch already says. A tap
  /// shows everything there.
  List<Widget> _chips(TreeNode n) {
    final d = n.d!, b = _b;
    bool said(String dim, [String? key]) =>
        !n.ctx && '${n.key}/'.contains(key == null ? '/$dim:' : '/$dim:$key/');
    Widget chip(String text, String dim, String key, {bool own = false, bool guess = false}) =>
        Padding(
          padding: const EdgeInsets.only(right: 6),
          child: Semantics(
            button: true,
            child: InkWell(
              borderRadius: BorderRadius.circular(13),
              onTap: () => _go(_v.jump(dim, key)),
              child: Container(
                height: 26,
                alignment: Alignment.center,
                padding: const EdgeInsets.symmetric(horizontal: 9),
                decoration: BoxDecoration(
                  borderRadius: BorderRadius.circular(13),
                  border: Border.all(color: Brand.line),
                ),
                child: Text(
                  guess ? '$text?' : text,
                  style: TextStyle(fontSize: 11.5, color: own ? Brand.teal : Brand.offline),
                ),
              ),
            ),
          ),
        );
    final pr = protocolLabel(b, '${d['protocol'] ?? ''}');
    final type = branchesOf(b, d, 'type').first, room = branchesOf(b, d, 'room').first;
    final hub = _viaId(d).isEmpty || n.under ? null : boardDevice(b, _viaId(d));
    return [
      if (d['unidentified'] == true)
        Padding(
          padding: const EdgeInsets.only(right: 8),
          child: Text(
            'not identified yet',
            style: TextStyle(fontSize: 11.5, color: Brand.offline),
          ),
        ),
      if (n.under && pr.isNotEmpty)
        Padding(
          padding: const EdgeInsets.only(right: 8),
          child: Text(pr, style: TextStyle(fontSize: 11.5, color: Brand.offline)),
        ),
      for (final k in inApps(d))
        if (!said('app', k) || (k == d['app'] && d['app_set'] == false))
          chip(
            appLabel(b, k),
            'app',
            k,
            own: k == d['app'],
            guess: k == d['app'] && d['app_set'] == false,
          ),
      if (type.isNotEmpty && !said('type')) chip(typeLabel(type), 'type', type),
      if (room.isNotEmpty && !said('room')) chip(room, 'room', room),
      if (hub != null) chip('via ${boardLabel(hub)}', 'hub', _viaId(d)),
    ];
  }

  Future<void> _openDevice(Map d) async {
    if (d['load'] == true) return _showLoad(d);
    if (!widget.canEdit) return showBoardDevice(context, widget.board, d);
    if (await editBoardDevice(context, widget.api, widget.board, d)) widget.onChanged();
  }

  /// An appliance Sense detects has nothing to edit here.
  Future<void> _showLoad(Map d) => showModalBottomSheet<void>(
    context: context,
    showDragHandle: true,
    builder: (c) => SafeArea(
      child: Padding(
        padding: const EdgeInsets.fromLTRB(18, 0, 18, 18),
        child: Column(
          mainAxisSize: MainAxisSize.min,
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            Text(
              boardLabel(d),
              style: const TextStyle(fontSize: 17, fontWeight: FontWeight.w700),
            ),
            const SizedBox(height: 6),
            Text(
              [
                '${d['room'] ?? ''}'.isEmpty ? unassigned : '${d['room']}',
                if ('${d['via']}'.isNotEmpty) 'via ${d['via']}',
                if (d['unidentified'] == true) 'not identified yet',
              ].join('  ·  '),
              style: TextStyle(fontSize: 12.5, color: Brand.offline),
            ),
            const SizedBox(height: 12),
            const Text(
              'Sense found this appliance from its power use. It is not a networked '
              'device, so it has no online status and is not in the inventory. Its name '
              'comes from the Sense app and its room from Home Assistant.',
              style: TextStyle(fontSize: 13.5, height: 1.4),
            ),
          ],
        ),
      ),
    ),
  );
}

/// A row's share of the tree's lines: the ones passing by, the elbow to this
/// row, and the start of the one to its children.
class _Rails extends CustomPainter {
  final TreeRow r;
  final Color line, link;
  const _Rails(this.r, this.line, this.link);

  @override
  void paint(Canvas canvas, Size size) {
    double x(int level) => _pad + level * _step + 9;
    Paint p(Color c) => Paint()
      ..color = c
      ..strokeWidth = 1.3
      ..style = PaintingStyle.stroke;
    final h = size.height, depth = r.depth;
    // rails[i] says whether the level-i ancestor has more siblings, which
    // hang from the line at level i-1.
    for (var i = 1; i < depth; i++) {
      if (r.rails[i]) canvas.drawLine(Offset(x(i - 1), 0), Offset(x(i - 1), h), p(line));
    }
    if (depth > 0) {
      final c = p(r.node.under ? link : line), x0 = x(depth - 1);
      final to = x(depth) + (r.node.kids.isEmpty ? 10 : -8);
      canvas.drawPath(
        Path()
          ..moveTo(x0, 0)
          ..lineTo(x0, _mid - 6)
          ..quadraticBezierTo(x0, _mid, x0 + 6, _mid)
          ..lineTo(to, _mid),
        c,
      );
      if (!r.last) canvas.drawLine(Offset(x0, _mid - 6), Offset(x0, h), c);
    }
    if (r.open) {
      canvas.drawLine(
        Offset(x(depth), _mid + 8),
        Offset(x(depth), h),
        p(r.node.d == null ? line : link),
      );
    }
  }

  @override
  bool shouldRepaint(_Rails old) => old.r != r || old.line != line || old.link != link;
}
