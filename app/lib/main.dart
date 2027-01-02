// netinventory — macOS/iOS companion. Reads the JSON API served by
// `netinv serve` (default http://127.0.0.1:8787). On iPhone, point Host at the
// agent's LAN IP (`netinv serve --lan`). Whether this user may edit comes
// from the agent (/api/me); the host is remembered (settings.dart).
import 'dart:async';
import 'dart:convert';
import 'package:flutter/material.dart';

import 'activity.dart';
import 'api.dart';
import 'auth.dart';
import 'batteries.dart';
import 'board.dart';
import 'edit.dart';
import 'history.dart';
import 'insights.dart';
import 'people.dart';
import 'addrmap.dart';
import 'help.dart';
import 'status.dart';
import 'settings.dart';
import 'theme.dart';
import 'tree.dart';
import 'widgets.dart';

void main() => runApp(const NetInvApp());

// --- Pure device-table view logic (group / sort / filter) -----------------
// Extracted as top-level functions so they can be unit-tested without a
// running app or network. The Devices tab delegates to these.

/// What every page calls a device: the Rooms board's name (home_name), else
/// its network name, else its hostname.
String deviceName(Map d) => (d['home_name'] as String?)?.isNotEmpty == true
    ? d['home_name']
    : (d['Device'] as String?)?.isNotEmpty == true
        ? d['Device']
        : (d['Hostname'] as String?)?.isNotEmpty == true
            ? d['Hostname']
            : '(unnamed)';

/// Its network name when that differs from [deviceName], else ''.
String networkName(Map d) {
  final net = '${d['Device'] ?? ''}';
  return net.isNotEmpty && net.toLowerCase() != deviceName(d).toLowerCase() ? net : '';
}

int ipNum(String ip) =>
    ip.split('.').fold(0, (a, p) => a * 256 + (int.tryParse(p) ?? 0));

bool passDevice(Map d,
    {String filter = '',
    bool onlyWeak = false,
    bool onlyOffline = false,
    bool onlyUnnamed = false,
    bool hideDefunct = false,
    bool hideGuests = false}) {
  final q = filter.toLowerCase();
  if (q.isNotEmpty && !jsonEncode(d).toLowerCase().contains(q)) return false;
  if (onlyWeak && d['signal'] != 'weak') return false;
  if (onlyOffline && d['Status'] != 'offline') return false;
  if (onlyUnnamed && '${d['Device'] ?? ''}'.trim().isNotEmpty) return false;
  if (hideDefunct && d['Status'] == 'defunct') return false;
  if (hideGuests && d['guest'] == true) return false;
  return true;
}

int cmpDevice(Map a, Map b, String sortKey, bool sortAsc) {
  // gone devices sink below the live ones, unless sorting by status (as the web)
  if (sortKey != 'Status') {
    final z = (a['Status'] == 'defunct' ? 1 : 0) - (b['Status'] == 'defunct' ? 1 : 0);
    if (z != 0) return z;
  }
  int r;
  switch (sortKey) {
    case 'Name':
      r = deviceName(a).toLowerCase().compareTo(deviceName(b).toLowerCase());
      break;
    case 'signal':
      final x = a['rssi'], y = b['rssi']; // nulls (wired) always sort last
      if (x == null && y == null) {
        r = 0;
      } else if (x == null) {
        return 1;
      } else if (y == null) {
        return -1;
      } else {
        r = (x as int).compareTo(y as int);
      }
      break;
    case 'Status':
      r = '${a['Status']}'.compareTo('${b['Status']}');
      break;
    default: // IP; no address last
      final na = '${a['IP'] ?? ''}'.isEmpty, nb = '${b['IP'] ?? ''}'.isEmpty;
      if (na != nb) return na ? 1 : -1;
      r = ipNum('${a['IP']}').compareTo(ipNum('${b['IP']}'));
  }
  return sortAsc ? r : -r;
}

String grpKey(Map d, String groupBy) {
  switch (groupBy) {
    case 'band':
      return (d['band'] as String?)?.isNotEmpty == true ? d['band'] : '(none)';
    case 'category':
      return (d['category'] as String?)?.isNotEmpty == true
          ? d['category']
          : '(uncategorized)';
    case 'Status':
      return '${d['Status']}';
    case 'signal':
      return const {
            'good': 'Good signal',
            'fair': 'Fair signal',
            'weak': 'Weak signal'
          }['${d['signal']}'] ??
          'Wired / no signal';
    default:
      return '';
  }
}

int grpOrder(String label, String groupBy) => groupBy == 'signal'
    ? const {
          'Good signal': 0,
          'Fair signal': 1,
          'Weak signal': 2,
          'Wired / no signal': 3
        }[label] ??
        9
    : 0;

/// Flattened rows: group-header maps ({'__grp':label,'items':[...]}) interleaved
/// with device maps (respecting [collapsed]); or just sorted devices when
/// [groupBy] is empty.
List viewRows(List devices,
    {String groupBy = '',
    String sortKey = 'IP',
    bool sortAsc = true,
    String filter = '',
    bool onlyWeak = false,
    bool onlyOffline = false,
    bool onlyUnnamed = false,
    bool hideDefunct = false,
    bool hideGuests = false,
    Set<String> collapsed = const {}}) {
  final list = devices
      .map((d) => d as Map)
      .where((d) => passDevice(d,
          filter: filter,
          onlyWeak: onlyWeak,
          onlyOffline: onlyOffline,
          onlyUnnamed: onlyUnnamed,
          hideDefunct: hideDefunct,
          hideGuests: hideGuests))
      .toList()
    ..sort((a, b) => cmpDevice(a, b, sortKey, sortAsc));
  if (groupBy.isEmpty) return list;
  final groups = <String, List<Map>>{};
  for (final d in list) {
    groups.putIfAbsent(grpKey(d, groupBy), () => []).add(d);
  }
  final keys = groups.keys.toList()
    ..sort((a, b) => groupBy == 'signal'
        ? grpOrder(a, groupBy).compareTo(grpOrder(b, groupBy))
        : a.toLowerCase().compareTo(b.toLowerCase()));
  final rows = [];
  for (final k in keys) {
    rows.add({'__grp': k, 'items': groups[k]!});
    if (!collapsed.contains('$groupBy:$k')) rows.addAll(groups[k]!);
  }
  return rows;
}

class NetInvApp extends StatelessWidget {
  const NetInvApp({super.key});
  @override
  Widget build(BuildContext context) {
    return MaterialApp(
      title: 'netinventory',
      debugShowCheckedModeBanner: false,
      theme: buildTheme(Brightness.light),
      darkTheme: buildTheme(Brightness.dark),
      themeMode: ThemeMode.system, // light or dark, as the phone is set
      home: const HomePage(),
    );
  }
}

class HomePage extends StatefulWidget {
  const HomePage({super.key});
  @override
  State<HomePage> createState() => _HomePageState();
}

class _HomePageState extends State<HomePage> {
  Api _api = Api(defaultHost);
  Settings? _settings; // null until loaded, or when there's no storage
  EntraSession? _auth; // the host is behind Microsoft sign-in
  bool _needSignIn = false;
  String? _signInError; // why the last sign-in failed, kept on screen
  Map<String, dynamic> _summary = {};
  List<dynamic> _devices = [];
  List<dynamic> _alerts = [];
  Map<String, dynamic> _batteries = {};
  String? _batteryError; // batteries failed to load (not just absent)
  Map<String, dynamic> _board = {};
  String? _boardError;
  List<dynamic> _monitors = [];
  List<dynamic> _events = [];
  List<dynamic> _people = [];
  String? _peopleError;
  List<dynamic> _pairs = [];
  List<dynamic> _health = [];
  bool _canEdit = true; // from /api/me; an older agent lets the server decide
  String _filter = '';
  String? _error;
  bool _loading = false;
  // This host's data is on screen. From then on a failed refresh is a line
  // above the tab, never a page in its place: that would close an edit sheet's
  // tab under it, and its Save would go nowhere.
  bool _loaded = false;
  DateTime? _loadedAt;
  // --dart-define=NETINV_TAB=n opens on tab n (screenshots)
  int _tab = const int.fromEnvironment('NETINV_TAB');
  Timer? _timer;
  AppLifecycleListener? _life;
  int _asked = 0; // refreshes started; only the newest one's answer is shown

  // Devices-table view state (group / sort / quick filters)
  String _groupBy = ''; // '', band, category, Status, signal
  String _sortKey = 'IP'; // IP, Name, signal, Status
  bool _sortAsc = true;
  bool _onlyWeak = false,
      _onlyOffline = false,
      _onlyUnnamed = false,
      _hideDefunct = false,
      _hideGuests = false;
  final Set<String> _collapsed = {};

  @override
  void initState() {
    super.initState();
    // No polling while nobody can see it; fresh data on coming back.
    _life = AppLifecycleListener(
      onHide: () => _timer?.cancel(),
      onShow: () {
        if (_timer == null) return; // still starting
        _refresh();
        _poll();
      },
    );
    _start();
  }

  void _poll() {
    _timer?.cancel();
    _timer = Timer.periodic(const Duration(seconds: 15), (_) {
      if (!_loading) _refresh(); // a slow one is still under way
    });
  }

  Future<void> _start() async {
    try {
      final s = await Settings.load();
      if (!mounted) return;
      _settings = s;
      await _connect(s);
    } catch (_) {
      // no preferences store (tests): this session uses the default host
    }
    _refresh();
    if (mounted) _poll();
  }

  /// Point the client at the saved host. A host that publishes sign-in
  /// settings (net.aspl.net) gets a Microsoft session; when it can't be
  /// asked, the settings it published last time are used.
  Future<void> _connect(Settings s) async {
    final host = s.host;
    AuthConfig? cfg;
    try {
      cfg = await discoverAuth(host);
      await s.setAuthConfig(
          host, cfg == null ? null : jsonEncode(cfg.toJson()));
    } catch (_) {
      final cached = s.authConfig(host);
      cfg = cached == null ? null : AuthConfig.fromJson(jsonDecode(cached));
    }
    EntraSession? auth;
    if (cfg != null) {
      auth = EntraSession(host, cfg, s.secrets);
      await auth.load();
    }
    if (!mounted || s.host != host) return;
    _auth = auth;
    _needSignIn = false;
    _api = Api(host,
        bearer: auth?.token,
        onSignInRefused: auth?.invalidate);
  }

  Future<void> _signIn() async {
    final a = _auth;
    if (a == null) return;
    try {
      await a.signIn();
    } catch (e) {
      debugPrint('netinv-auth: sign-in failed: ${'$e'.split('\n').first}');
      if (mounted) setState(() => _signInError = signInErrorText(e));
      return;
    }
    if (!mounted) return;
    setState(() {
      _needSignIn = false;
      _signInError = null;
    });
    _refresh();
  }

  @override
  void dispose() {
    _timer?.cancel();
    _life?.dispose();
    super.dispose();
  }

  /// An endpoint an older agent may not have: absent (404) is an empty
  /// value, any other failure is an error to show in its tab.
  Future<(T, String?)> _optional<T>(Future<T> Function() get, T empty) async {
    try {
      return (await get(), null);
    } on ApiError catch (e) {
      return (empty, e.notFound ? null : '$e');
    } catch (e) {
      return (empty, '$e');
    }
  }

  Future<void> _refresh() async {
    if (!mounted) return;
    setState(() => _loading = true);
    final api = _api;
    // Started later wins: an answer from before an edit must not undo what
    // the refresh after it shows.
    final n = ++_asked;
    bool current() => mounted && api == _api && n == _asked;
    try {
      // all at once: none needs another's answer
      final first = Future.wait([api.summary(), api.devices(), api.alerts()]);
      final b = _optional(api.batteries, <String, dynamic>{});
      final bd = _optional(api.board, <String, dynamic>{});
      final m = _optional(api.monitors, <dynamic>[]);
      final ev = _optional(api.events, <dynamic>[]);
      final pp = _optional(api.people, <dynamic>[]);
      final pr = _optional(api.pairs, <dynamic>[]);
      final hl = _optional(api.health, <dynamic>[]);
      // a failed /api/me keeps what we knew; the server still has the say
      final me = api.me().then<Me?>((m) => m).catchError((_) => null);
      final core = await first;
      final (bat, batErr) = await b;
      final (board, boardErr) = await bd;
      final (mons, _) = await m;
      final (events, _) = await ev;
      final (people, peopleErr) = await pp;
      final (pairs, _) = await pr;
      final (health, _) = await hl;
      final who = await me;
      if (!current()) return;
      setState(() {
        _summary = core[0] as Map<String, dynamic>;
        _devices = core[1] as List<dynamic>;
        _alerts = core[2] as List<dynamic>;
        // a tab whose own request failed keeps what it had
        if (batErr == null || _batteries.isEmpty) _batteries = bat;
        _batteryError = batErr;
        if (boardErr == null || _board.isEmpty) _board = board;
        _boardError = boardErr;
        _monitors = mons;
        _events = events;
        if (peopleErr == null || _people.isEmpty) _people = people;
        _peopleError = peopleErr;
        _pairs = pairs;
        _health = health;
        if (who != null) _canEdit = who.canEdit;
        _error = null;
        _needSignIn = false;
        _loaded = true;
        _loadedAt = DateTime.now();
      });
    } on SignInRequired {
      if (current()) {
        setState(() {
          _needSignIn = true;
          _error = null;
        });
      }
    } catch (e) {
      if (current()) setState(() => _error = '$e');
    } finally {
      if (mounted && n == _asked) setState(() => _loading = false);
    }
  }

  Future<void> _editHost() async {
    final ctrl = TextEditingController(text: _api.base);
    final recent = [...?_settings?.recent];
    final v = await showDialog<String>(
      context: context,
      builder: (c) => StatefulBuilder(
        builder: (c, set) => AlertDialog(
          title: const Text('Agent host'),
          content: SingleChildScrollView(
            child: Column(
                mainAxisSize: MainAxisSize.min,
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  TextField(
                    controller: ctrl,
                    keyboardType: TextInputType.url,
                    autocorrect: false,
                    decoration: const InputDecoration(
                        helperText:
                            'e.g. http://192.168.1.10:8787 (the agent on your LAN)'),
                  ),
                  if (_auth != null) ...[
                    const SizedBox(height: 14),
                    Row(children: [
                      Icon(Icons.verified_user_rounded,
                          size: 16,
                          color: _auth!.signedIn ? Brand.good : Brand.offline),
                      const SizedBox(width: 6),
                      Expanded(
                        child: Text(
                            _auth!.signedIn
                                ? 'Signed in with Microsoft as ${_auth!.user}'
                                : 'This host needs Microsoft sign-in',
                            style: const TextStyle(fontSize: 12.5)),
                      ),
                      if (_auth!.signedIn)
                        TextButton(
                            onPressed: () => Navigator.pop(c, '!signout'),
                            child: const Text('Sign out')),
                    ]),
                  ],
                  if (recent.length > 1) ...[
                    const SizedBox(height: 14),
                    Text('Recent',
                        style: TextStyle(fontSize: 12, color: Brand.offline)),
                    const SizedBox(height: 4),
                    Wrap(spacing: 6, runSpacing: 6, children: [
                      for (final h in recent)
                        InputChip(
                          label:
                              Text(h.replaceFirst(RegExp(r'^https?://'), '')),
                          // '@host': a tap on a recent host
                          onPressed: () => Navigator.pop(c, '@$h'),
                          onDeleted: h == _api.base
                              ? null
                              : () async {
                                  await _settings?.forgetHost(h);
                                  set(() => recent.remove(h));
                                },
                        ),
                    ]),
                  ],
                ]),
          ),
          actions: [
            TextButton(
                onPressed: () => Navigator.pop(c),
                child: const Text('Cancel')),
            FilledButton(
                onPressed: () => Navigator.pop(c, ctrl.text.trim()),
                child: const Text('Save')),
          ],
        ),
      ),
    );
    if (v == null || v.isEmpty) return;
    if (v == '!signout') {
      await _auth?.signOut();
      if (!mounted) return;
      setState(() {
        // a new client: an answer still on its way is dropped, not shown
        _api = Api(_api.base,
            bearer: _auth?.token, onSignInRefused: _auth?.invalidate);
        _clearData();
        _needSignIn = true;
      });
      return;
    }
    final pick = v.startsWith('@');
    final host = pick ? v.substring(1) : normalizeHost(v);
    final s = _settings;
    if (s != null) {
      await s.useHost(host);
      await _connect(s);
      if (!mounted) return;
    } else {
      _api = Api(host);
    }
    setState(_clearData);
    _refresh();
  }

  /// Forget everything fetched, before another host (or nobody signed in):
  /// a row left from the old host would send its edit to the new one.
  void _clearData() {
    _summary = {};
    _devices = [];
    _alerts = [];
    _batteries = {};
    _board = {};
    _monitors = [];
    _events = [];
    _people = [];
    _pairs = [];
    _health = [];
    _batteryError = _boardError = _peopleError = _error = null;
    _canEdit = true;
    _loaded = false;
    _loadedAt = null;
  }

  /// Why the tab on screen shows older data than it should, or null.
  String? get _staleReason =>
      _error ??
      switch (_tab) {
        1 || 6 when _board.isNotEmpty => _boardError,
        2 when _batteries.isNotEmpty => _batteryError,
        4 when _people.isNotEmpty => _peopleError,
        _ => null,
      };

  Widget _staleBar() {
    final t = _loadedAt;
    final at = t == null
        ? ''
        : ' Showing ${t.hour.toString().padLeft(2, '0')}:${t.minute.toString().padLeft(2, '0')}.';
    return Container(
      width: double.infinity,
      color: Brand.fair.withValues(alpha: .12),
      padding: const EdgeInsets.fromLTRB(14, 2, 6, 2),
      child: Row(children: [
        Expanded(
          child: Text(
              _needSignIn
                  ? _signInError ?? 'Your sign-in has expired.$at'
                  : "Couldn't refresh.$at\n$_staleReason",
              maxLines: 3,
              overflow: TextOverflow.ellipsis,
              style: const TextStyle(fontSize: 12)),
        ),
        TextButton(
            onPressed: _needSignIn ? _signIn : _refresh,
            child: Text(_needSignIn ? 'Sign in' : 'Retry')),
      ]),
    );
  }

  int get _weakCount =>
      _devices.where((d) => (d as Map)['signal'] == 'weak').length;

  @override
  Widget build(BuildContext context) {
    // Light or dark as the phone is set. Reading the theme here also rebuilds
    // this page (and so every tab) when the phone switches.
    Brand.light = Theme.of(context).brightness == Brightness.light;
    return Scaffold(
      body: SafeArea(
        child: Column(children: [
          _header(),
          if (_loaded) _statStrip(),  // this tab's summary, like the web's
          const Divider(),
          if (_loaded && (_needSignIn || _staleReason != null)) _staleBar(),
          Expanded(
            child: !_loaded
                ? _needSignIn
                    ? _signInView()
                    : _error != null
                        ? _errorView()
                        : const Center(child: CircularProgressIndicator())
                : switch (_tab) {
                    0 => _deviceList(),
                    1 => RoomsTab(
                        api: _api,
                        board: _board,
                        error: _board.isEmpty ? _boardError : null,
                        canEdit: _canEdit,
                        onChanged: _refresh),
                    6 => TreeTab(
                        api: _api,
                        board: _board,
                        error: _board.isEmpty ? _boardError : null,
                        canEdit: _canEdit,
                        onChanged: _refresh),
                    2 => BatteriesTab(
                        api: _api,
                        data: _batteries,
                        error: _batteryError,
                        canEdit: _canEdit,
                        onChanged: _refresh),
                    5 => StatusTab(api: _api, canEdit: _canEdit),
                    4 => PeopleTab(
                        api: _api,
                        people: _people,
                        devices: _devices,
                        error: _people.isEmpty ? _peopleError : null,
                        canEdit: _canEdit,
                        onChanged: _refresh),
                    _ => ActivityTab(
                        alerts: _alerts,
                        monitors: _monitors,
                        events: _events,
                        onRefresh: _refresh),
                  },
          ),
        ]),
      ),
      bottomNavigationBar: _bottomBar(),
    );
  }

  // ── chrome ────────────────────────────────────────────────────────────────

  Widget _header() {
    final cs = Theme.of(context).colorScheme;
    return Padding(
      padding: const EdgeInsets.fromLTRB(14, 10, 10, 8),
      child: Row(children: [
        const BrandMark(size: 30),
        const SizedBox(width: 10),
        Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          mainAxisSize: MainAxisSize.min,
          children: [
            const Text('netinventory',
                style: TextStyle(
                    fontSize: 16.5,
                    height: 1.1,
                    fontWeight: FontWeight.w700,
                    letterSpacing: -.2)),
            if (_canEdit)
              Text('home network inventory',
                  style: TextStyle(
                      fontSize: 11,
                      height: 1.2,
                      color: cs.onSurface.withValues(alpha: .5)))
            else
              const ViewOnlyNote(),
          ],
        ),
        const Spacer(),
        _hostChip(),
        IconButton(
          onPressed: () => Navigator.push(context, MaterialPageRoute(builder: (_) => HelpScreen(api: _api))),
          tooltip: 'Help',
          visualDensity: VisualDensity.compact,
          icon: const Icon(Icons.help_outline_rounded, size: 19),
        ),
        IconButton(
          onPressed: _loading ? null : _refresh,
          tooltip: 'Refresh',
          visualDensity: VisualDensity.compact,
          icon: _loading
              ? const SizedBox(
                  width: 15,
                  height: 15,
                  child: CircularProgressIndicator(strokeWidth: 2))
              : const Icon(Icons.refresh_rounded, size: 19),
        ),
      ]),
    );
  }

  Widget _hostChip() {
    final cs = Theme.of(context).colorScheme;
    final host = _api.base.replaceFirst(RegExp(r'^https?://'), '');
    return InkWell(
      onTap: _editHost,
      borderRadius: BorderRadius.circular(8),
      child: Container(
        padding: const EdgeInsets.symmetric(horizontal: 9, vertical: 6),
        decoration: BoxDecoration(
          color: cs.surface,
          borderRadius: BorderRadius.circular(8),
          border: Border.all(color: Brand.line),
        ),
        child: Row(mainAxisSize: MainAxisSize.min, children: [
          Container(
            width: 6,
            height: 6,
            decoration: BoxDecoration(
                shape: BoxShape.circle,
                color: _error == null ? Brand.good : Brand.weak),
          ),
          const SizedBox(width: 7),
          Text(host,
              style: TextStyle(
                  fontSize: 11.5, color: cs.onSurface.withValues(alpha: .75))),
        ]),
      ),
    );
  }

  /// The tab's summary line, as each web page has one under its title: the
  /// device counts on Devices, battery counts on Batteries, none elsewhere.
  Widget _statStrip() {
    if (_tab == 2) return _batteryStrip();
    if (_tab != 0) return const SizedBox(height: 4);
    final s = _summary;
    if (s.isEmpty) return const SizedBox(height: 4);
    // scrolls sideways where four pills don't fit (a phone)
    return SingleChildScrollView(
      scrollDirection: Axis.horizontal,
      padding: const EdgeInsets.fromLTRB(14, 0, 14, 10),
      child: Row(children: [
        StatPill(
            value: '${s['total'] ?? 0}',
            label: 'devices',
            color: Brand.teal,
            icon: Icons.lan_rounded),
        const SizedBox(width: 8),
        StatPill(
            value: '${s['online'] ?? 0}',
            label: 'online',
            color: Brand.good,
            icon: Icons.circle),
        const SizedBox(width: 8),
        StatPill(
            value: '$_weakCount',
            label: 'weak',
            color: Brand.weak,
            icon: Icons.wifi_rounded),
        const SizedBox(width: 8),
        StatPill(
            value: '${s['unnamed'] ?? 0}',
            label: 'unnamed',
            color: Brand.fair,
            icon: Icons.help_outline_rounded),
      ]),
    );
  }

  Widget _batteryStrip() {
    final all = ((_batteries['devices'] as List?) ?? const []).cast<Map>();
    if (all.isEmpty) return const SizedBox(height: 4);
    final low = all.where((d) => d['tracked'] == true && batteryLow(d)).length;
    final off = all.where((d) => d['online'] == false).length;
    final fresh = all.where(batteryNew).length;
    return SingleChildScrollView(
      scrollDirection: Axis.horizontal,
      padding: const EdgeInsets.fromLTRB(14, 0, 14, 10),
      child: Row(children: [
        StatPill(
            value: '${all.length}',
            label: 'batteries',
            color: Brand.teal,
            icon: Icons.battery_std_rounded),
        const SizedBox(width: 8),
        StatPill(value: '$low', label: 'low', color: Brand.weak, icon: Icons.battery_alert_rounded),
        const SizedBox(width: 8),
        StatPill(value: '$off', label: 'offline', color: Brand.fair, icon: Icons.cloud_off_rounded),
        if (fresh > 0) ...[
          const SizedBox(width: 8),
          StatPill(value: '$fresh', label: 'new', color: Brand.good, icon: Icons.fiber_new_rounded),
        ],
      ]),
    );
  }

  Widget _bottomBar() {
    final cs = Theme.of(context).colorScheme;
    final attention = _alerts.where((a) => a['severity'] == 'high').length +
        _monitors.where((m) => (m as Map)['alerting'] == true).length;
    Widget item(int i, IconData icon, String label, {int badge = 0}) {
      final on = _tab == i;
      return Expanded(
        child: InkWell(
          onTap: () => setState(() => _tab = i),
          child: Padding(
            padding: const EdgeInsets.symmetric(vertical: 7),
            child: Column(mainAxisSize: MainAxisSize.min, children: [
              Row(mainAxisSize: MainAxisSize.min, children: [
                Icon(icon,
                    size: 21,
                    color: on ? cs.primary : cs.onSurface.withValues(alpha: .5)),
                if (badge > 0) ...[
                  const SizedBox(width: 3),
                  Container(
                    padding:
                        const EdgeInsets.symmetric(horizontal: 5, vertical: 1),
                    decoration: BoxDecoration(
                        color: Brand.weak,
                        borderRadius: BorderRadius.circular(20)),
                    child: Text('$badge',
                        style: const TextStyle(
                            fontSize: 10,
                            color: Colors.white,
                            fontWeight: FontWeight.w700)),
                  ),
                ],
              ]),
              const SizedBox(height: 3),
              Text(label,
                  style: TextStyle(
                      fontSize: 11,
                      fontWeight: on ? FontWeight.w600 : FontWeight.w400,
                      color:
                          on ? cs.primary : cs.onSurface.withValues(alpha: .6))),
            ]),
          ),
        ),
      );
    }

    return Container(
      decoration: BoxDecoration(
        border: Border(top: BorderSide(color: Brand.line)),
        color: cs.surface,
      ),
      child: SafeArea(
        top: false,
        child: Row(children: [
          // the web's order: Devices, Rooms, Tree, Batteries, People, then the rest
          item(0, Icons.lan_rounded, 'Devices'),
          item(1, Icons.meeting_room_rounded, 'Rooms'),
          item(6, Icons.account_tree_rounded, 'Tree'),
          item(2, Icons.battery_std_rounded, 'Batteries',
              badge: lowBatteryCount(((_batteries['devices'] as List?) ?? const [])
                  .where((d) => (d as Map)['tracked'] == true)
                  .toList())),
          item(4, Icons.people_alt_rounded, 'People'),
          item(3, Icons.notifications_rounded, 'Activity', badge: attention),
          item(5, Icons.monitor_heart_rounded, 'Status', badge: troubledCount(_health)),
        ]),
      ),
    );
  }

  Widget _signInView() => Center(
        child: Padding(
          padding: const EdgeInsets.all(24),
          child: Column(mainAxisSize: MainAxisSize.min, children: [
            Icon(Icons.lock_person_rounded, size: 38, color: Brand.teal),
            const SizedBox(height: 12),
            Text(
                '${_api.base.replaceFirst(RegExp(r'^https?://'), '')} '
                'is behind Microsoft sign-in',
                textAlign: TextAlign.center,
                style: const TextStyle(fontSize: 15)),
            const SizedBox(height: 6),
            Text('Sign in with your work account. The app stays signed in '
                'on this device until you sign out.',
                textAlign: TextAlign.center,
                style: TextStyle(fontSize: 12, color: Brand.offline)),
            const SizedBox(height: 16),
            FilledButton.icon(
                onPressed: _signIn,
                icon: const Icon(Icons.login_rounded, size: 18),
                label: const Text('Sign in with Microsoft')),
            if (_signInError != null) ...[
              const SizedBox(height: 14),
              Text(_signInError!,
                  textAlign: TextAlign.center,
                  style: TextStyle(fontSize: 12, color: Brand.weak)),
            ],
          ]),
        ),
      );

  Widget _errorView() => Center(
        child: Padding(
          padding: const EdgeInsets.all(24),
          child: Column(mainAxisSize: MainAxisSize.min, children: [
            Icon(Icons.cloud_off_rounded, size: 36, color: Brand.offline),
            const SizedBox(height: 12),
            Text('Cannot reach the agent\n$_error',
                textAlign: TextAlign.center),
            const SizedBox(height: 8),
            Text(
                'Check the agent is running (netinv serve --lan) and this device is '
                'on the same network, or tap the host above to change it.',
                textAlign: TextAlign.center,
                style: TextStyle(fontSize: 12, color: Brand.offline)),
            const SizedBox(height: 14),
            FilledButton(onPressed: _refresh, child: const Text('Retry')),
          ]),
        ),
      );

  // ── signal helpers ────────────────────────────────────────────────────────

  Color _signalColor(String sig) => sig == 'good'
      ? Brand.good
      : (sig == 'fair' ? Brand.fair : Brand.weak);

  String _signalReading(String sig) => sig == 'good'
      ? 'Good — solid link'
      : (sig == 'fair'
          ? 'Fair — usable but can drop under load'
          : 'Weak — likely cause of drops & failed DHCP');

  // ── device detail ─────────────────────────────────────────────────────────

  void _showDevice(Map<String, dynamic> d) {
    final name = deviceName(d);
    final rssi = d['rssi'];
    final sig = '${d['signal']}';
    final ctrl = TextEditingController(text: '${d['Device'] ?? ''}');
    // On the rooms board too: room, type and app can be edited with the name.
    final b = boardDeviceForMac(_board, '${d['MAC']}');
    final api = _api, board = _board; // an edit goes to the host it came from
    showDialog(
      context: context,
      builder: (c) => AlertDialog(
        scrollable: true,
        title: Row(children: [
          CategoryBadge(category: '${d['category']}'),
          const SizedBox(width: 10),
          Expanded(
              child: Text(name, style: const TextStyle(fontSize: 17))),
        ]),
        content: SizedBox(
          width: 340,
          child: Column(
            mainAxisSize: MainAxisSize.min,
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              _kv('IP', '${d['IP']}'),
              _kv('MAC', '${d['MAC']}'),
              _kv('Vendor', '${d['Vendor']}'),
              _kv('Category', '${d['category']}'),
              _kv('Link', '${d['band']}'),
              _kv('Status', '${d['Status']}'),
              _kv('Last seen', deviceSeen(d, DateTime.now())),
              if (b != null) ...[
                _kv('Room', '${b['room'] ?? ''}'),
                _kv('Type', typeLabel('${b['type'] ?? ''}')),
                _kv('App', appLabel(_board, '${b['app'] ?? ''}')),
              ],
              const Divider(height: 20),
              if (rssi != null) ...[
                Row(children: [
                  SignalBars(signal: sig, rssi: rssi as int),
                  const SizedBox(width: 8),
                  Text('dBm',
                      style: TextStyle(
                          fontSize: 12, color: _signalColor(sig))),
                ]),
                const SizedBox(height: 5),
                Text(_signalReading(sig),
                    style:
                        TextStyle(fontSize: 12.5, color: _signalColor(sig))),
              ] else
                Text('No Wi-Fi signal reported (wired, or off the gateway).',
                    style: TextStyle(fontSize: 12.5, color: Brand.offline)),
              const Divider(height: 20),
              DeviceHistory(
                  api: _api,
                  macs: {
                    '${d['MAC']}',
                    for (final m in (b?['macs'] as List?) ?? const []) '$m'
                  }.toList(),
                  initial: '${b?['last_mac'] ?? d['MAC']}'),
              if (b == null && _canEdit) ...[
                const Divider(height: 20),
                TextField(
                  controller: ctrl,
                  decoration: const InputDecoration(
                    labelText: 'Device name',
                    hintText: 'e.g. Living Room TV',
                  ),
                  onSubmitted: (v) => _rename(c, api, d, v),
                ),
              ],
            ],
          ),
        ),
        actions: [
          TextButton(
              onPressed: () => Navigator.pop(c), child: const Text('Close')),
          if (!_canEdit)
            const SizedBox.shrink()
          else if (b != null)
            FilledButton(
                onPressed: () async {
                  Navigator.pop(c);
                  if (await editBoardDevice(context, api, board, b)) {
                    _refresh();
                  }
                },
                child: const Text('Edit'))
          else
            FilledButton(
                onPressed: () => _rename(c, api, d, ctrl.text),
                child: const Text('Save name')),
        ],
      ),
    );
  }

  Future<void> _rename(BuildContext dialogCtx, Api api, Map<String, dynamic> d,
      String name) async {
    Navigator.pop(dialogCtx);
    final r = await api.setName('${d['MAC']}', name.trim());
    if (!mounted) return;
    if (r.ok) {
      setState(() => d['Device'] = name.trim()); // optimistic
      _refresh(); // authoritative refresh (also updates summary/unnamed count)
    }
    say(
        context,
        r.ok
            ? (name.trim().isEmpty
                ? 'Name cleared'
                : 'Renamed to "${name.trim()}"')
            : 'Rename failed: ${explainWrite(r)}');
  }

  Widget _kv(String k, String v) => Padding(
        padding: const EdgeInsets.symmetric(vertical: 2),
        child: Row(crossAxisAlignment: CrossAxisAlignment.start, children: [
          SizedBox(
              width: 76,
              child: Text(k,
                  style: TextStyle(color: Brand.offline, fontSize: 12.5))),
          Expanded(child: Text(v.isEmpty ? '—' : v,
              style: const TextStyle(fontSize: 13))),
        ]),
      );

  // ── devices tab ───────────────────────────────────────────────────────────

  Widget _deviceList() {
    final rows = viewRows(_devices,
        groupBy: _groupBy,
        sortKey: _sortKey,
        sortAsc: _sortAsc,
        filter: _filter,
        onlyWeak: _onlyWeak,
        onlyOffline: _onlyOffline,
        onlyUnnamed: _onlyUnnamed,
        hideDefunct: _hideDefunct,
        hideGuests: _hideGuests,
        collapsed: _collapsed);
    return Column(children: [
      PairsBanner(api: _api, pairs: _pairs, canEdit: _canEdit, onChanged: _refresh),
      AddressMap(
          devices: _devices,
          alertMacs: {for (final a in _alerts.cast<Map>()) '${a['mac']}'},
          onOpen: _showDevice),
      _controlBar(),
      const Divider(),
      Expanded(
        child: rows.isEmpty
            ? Center(
                child: Text('No devices match those filters',
                    style: TextStyle(color: Brand.offline, fontSize: 13)))
            : RefreshIndicator(
                onRefresh: _refresh,
                child: ListView.separated(
                  padding: EdgeInsets.zero,
                  itemCount: rows.length,
                  separatorBuilder: (c, i) => const Divider(),
                  itemBuilder: (c, i) {
                    final row = rows[i];
                    if (row is Map && row['__grp'] != null) {
                      return _groupHeader(row['__grp'] as String,
                          (row['items'] as List).cast<Map>());
                    }
                    return _deviceTile(row as Map<String, dynamic>);
                  },
                ),
              ),
      ),
    ]);
  }

  Widget _deviceTile(Map<String, dynamic> d) {
    final cs = Theme.of(context).colorScheme;
    final offline = d['Status'] != 'online';
    final unnamed = '${d['Device'] ?? ''}'.trim().isEmpty;
    final weak = d['signal'] == 'weak';
    return InkWell(
      onTap: () => _showDevice(d),
      child: Container(
        height: Brand.rowH,
        padding: const EdgeInsets.symmetric(horizontal: 14),
        decoration: BoxDecoration(
          border: weak
              ? Border(left: BorderSide(color: Brand.weak, width: 2.5))
              : null,
        ),
        child: Row(children: [
          CategoryBadge(category: '${d['category']}', dim: offline),
          const SizedBox(width: 11),
          Expanded(
            child: Column(
              mainAxisAlignment: MainAxisAlignment.center,
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Row(children: [
                  Flexible(
                    child: Text(deviceName(d),
                        maxLines: 1,
                        overflow: TextOverflow.ellipsis,
                        style: TextStyle(
                            fontSize: 13.5,
                            height: 1.2,
                            fontWeight: FontWeight.w600,
                            color: offline
                                ? cs.onSurface.withValues(alpha: .45)
                                : cs.onSurface)),
                  ),
                  if (d['guest'] == true) ...[
                    const SizedBox(width: 6),
                    _tag('guest', Brand.teal),
                  ] else if (unnamed) ...[
                    const SizedBox(width: 6),
                    _tag('unnamed', Brand.fair),
                  ],
                  if (offline) ...[
                    const SizedBox(width: 6),
                    _tag('${d['Status']}', Brand.offline),
                  ],
                ]),
                const SizedBox(height: 2),
                Text(
                    [
                      if (offline && deviceSeen(d, DateTime.now()).isNotEmpty)
                        'seen ${deviceSeen(d, DateTime.now())}',
                      if ('${d['room'] ?? ''}'.isNotEmpty) '${d['room']}',
                      if (networkName(d).isNotEmpty) networkName(d),
                      '${d['IP']}'.isEmpty ? '—' : '${d['IP']}',
                      '${d['MAC']}',
                      if ('${d['Vendor']}'.isNotEmpty) '${d['Vendor']}',
                    ].join('  ·  '),
                    maxLines: 1,
                    overflow: TextOverflow.ellipsis,
                    style: TextStyle(
                        fontSize: 11.5,
                        height: 1.2,
                        color: cs.onSurface.withValues(alpha: .45),
                        fontFeatures: const [FontFeature.tabularFigures()])),
              ],
            ),
          ),
          const SizedBox(width: 10),
          SizedBox(
            width: 92,
            child: Column(
              mainAxisAlignment: MainAxisAlignment.center,
              crossAxisAlignment: CrossAxisAlignment.end,
              children: [
                SignalBars(
                    signal: '${d['signal']}', rssi: d['rssi'] as int?),
                const SizedBox(height: 3),
                Text('${d['band']}',
                    style: TextStyle(
                        fontSize: 11,
                        height: 1.1,
                        color: cs.onSurface.withValues(alpha: .45))),
              ],
            ),
          ),
        ]),
      ),
    );
  }

  Widget _tag(String text, Color color) => Container(
        padding: const EdgeInsets.symmetric(horizontal: 5, vertical: 1),
        decoration: BoxDecoration(
            color: color.withValues(alpha: .16),
            borderRadius: BorderRadius.circular(4)),
        child: Text(text,
            style: TextStyle(
                fontSize: 9.5, color: color, fontWeight: FontWeight.w600)),
      );

  Widget _groupHeader(String label, List<Map> items) {
    final key = '$_groupBy:$label';
    final collapsed = _collapsed.contains(key);
    final online = items.where((d) => d['Status'] == 'online').length;
    final rssis =
        items.map((d) => d['rssi']).where((v) => v != null).cast<int>().toList();
    final avg = rssis.isEmpty
        ? null
        : (rssis.reduce((a, b) => a + b) / rssis.length).round();
    final cs = Theme.of(context).colorScheme;
    return InkWell(
      onTap: () => setState(() =>
          collapsed ? _collapsed.remove(key) : _collapsed.add(key)),
      child: Container(
        color: Brand.surfaceAlt,
        padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 7),
        child: Row(children: [
          Icon(collapsed ? Icons.chevron_right_rounded : Icons.expand_more_rounded,
              size: 17, color: Brand.teal),
          const SizedBox(width: 5),
          Text(label,
              style: const TextStyle(
                  fontSize: 12, fontWeight: FontWeight.w700, letterSpacing: .2)),
          const SizedBox(width: 9),
          Expanded(
            child: Text(
              '${items.length} device${items.length == 1 ? '' : 's'} · $online online'
              '${avg != null ? ' · avg $avg dBm' : ''}',
              style: TextStyle(
                  fontSize: 11, color: cs.onSurface.withValues(alpha: .45)),
            ),
          ),
        ]),
      ),
    );
  }

  Widget _controlBar() {
    Widget chip(String label, bool on, VoidCallback tap) => FilterChip(
          label: Text(label),
          selected: on,
          showCheckmark: false,
          onSelected: (_) => setState(tap),
          visualDensity: VisualDensity.compact,
          materialTapTargetSize: MaterialTapTargetSize.shrinkWrap,
        );
    final search = TextField(
      style: const TextStyle(fontSize: 13),
      decoration: const InputDecoration(
        prefixIcon: Icon(Icons.search_rounded, size: 17),
        prefixIconConstraints: BoxConstraints(minWidth: 34, minHeight: 30),
        hintText: 'Search devices…',
      ),
      onChanged: (v) => setState(() => _filter = v),
    );
    final group = _dropdown('Group', _groupBy, const {
      '': 'none',
      'band': 'Band',
      'category': 'Category',
      'Status': 'Status',
      'signal': 'Signal',
    }, (v) => setState(() {
          _groupBy = v;
          _collapsed.clear();
        }));
    final sort = _dropdown('Sort', _sortKey, const {
      'IP': 'IP',
      'Name': 'Name',
      'signal': 'Signal',
      'Status': 'Status',
    }, (v) => setState(() => _sortKey = v));
    final sortDir = IconButton(
      tooltip: _sortAsc ? 'Ascending' : 'Descending',
      visualDensity: VisualDensity.compact,
      icon: Icon(
          _sortAsc ? Icons.arrow_upward_rounded : Icons.arrow_downward_rounded,
          size: 16),
      onPressed: () => setState(() => _sortAsc = !_sortAsc),
    );
    final chips = [
      chip('Weak', _onlyWeak, () => _onlyWeak = !_onlyWeak),
      chip('Offline', _onlyOffline, () => _onlyOffline = !_onlyOffline),
      chip('Unnamed', _onlyUnnamed, () => _onlyUnnamed = !_onlyUnnamed),
      chip('Hide defunct', _hideDefunct, () => _hideDefunct = !_hideDefunct),
      chip('Hide guests', _hideGuests, () => _hideGuests = !_hideGuests),
    ];

    // One row in a Mac window; search over a wrapped control row on a phone.
    return Padding(
      padding: const EdgeInsets.fromLTRB(14, 10, 14, 10),
      child: LayoutBuilder(builder: (ctx, box) {
        if (box.maxWidth >= 900) {
          return Row(children: [
            SizedBox(width: 230, child: search),
            const SizedBox(width: 10),
            group,
            const SizedBox(width: 8),
            sort,
            sortDir,
            const Spacer(),
            Flexible(
              child: Wrap(
                  spacing: 6,
                  alignment: WrapAlignment.end,
                  children: chips),
            ),
          ]);
        }
        return Column(children: [
          search,
          const SizedBox(height: 8),
          Wrap(
            spacing: 6,
            runSpacing: 6,
            crossAxisAlignment: WrapCrossAlignment.center,
            children: [group, sort, sortDir, ...chips],
          ),
        ]);
      }),
    );
  }

  Widget _dropdown(String label, String value, Map<String, String> opts,
          ValueChanged<String> onChanged) =>
      Row(mainAxisSize: MainAxisSize.min, children: [
        Text('$label ',
            style: TextStyle(fontSize: 11.5, color: Brand.offline)),
        DropdownButton<String>(
          value: value,
          isDense: true,
          underline: const SizedBox.shrink(),
          borderRadius: BorderRadius.circular(9),
          style: TextStyle(
              fontSize: 12.5, color: Theme.of(context).colorScheme.onSurface),
          items: opts.entries
              .map((e) =>
                  DropdownMenuItem(value: e.key, child: Text(e.value)))
              .toList(),
          onChanged: (v) => onChanged(v ?? value),
        ),
      ]);
}
