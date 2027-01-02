// Client for the JSON API served by `netinv serve`.
import 'dart:async' show TimeoutException;
import 'dart:convert';
import 'dart:io' show HttpClient;

import 'package:flutter/foundation.dart' show debugPrint;
import 'package:http/http.dart' as http;
import 'package:http/io_client.dart';

/// Result of a write: the HTTP status (0 = the agent was unreachable) and the
/// decoded body, so callers can show the agent's own error message.
class WriteResult {
  final int status;
  final Map<String, dynamic> body;
  const WriteResult(this.status, this.body);
  bool get ok => status == 200;

  /// The Entra gate in front of the agent wants a (new) sign-in.
  bool get needsSignIn => status == 401 && body['error'] == signInAgain;

  /// The server lets this user view but not edit (403 `view_only`).
  bool get viewOnly => status == 403 && body['view_only'] == true;
  String get error => '${body['error'] ?? 'HTTP $status'}';
}

/// What the gate in front of net.aspl.net answers a bearer token it refuses.
const signInAgain = 'sign in again';

/// The agent sits behind Microsoft sign-in and there is no valid token.
class SignInRequired implements Exception {
  const SignInRequired();
  @override
  String toString() => 'Sign in with Microsoft to reach this agent';
}

/// A read the agent answered with something other than 200. [status] lets a
/// caller tell "this agent doesn't have that endpoint" (404, an older
/// version) from a real failure that the user should see.
class ApiError implements Exception {
  final int status;
  final String path;

  /// The agent's own words, when it gave any.
  final String said;
  const ApiError(this.status, [this.path = '', this.said = '']);
  bool get notFound => status == 404;
  @override
  String toString() => said.isNotEmpty ? said : 'HTTP $status${path.isEmpty ? '' : ' from $path'}';
}

/// A read that got no answer at all.
class Unreachable implements Exception {
  final String path, why;
  const Unreachable(this.path, this.why);
  @override
  String toString() => '$why ($path)';
}

/// A failed request, in the device's console: which one, and why. Never the
/// query, the body or a token.
/// Of an exception only its message, without addresses: the text of a
/// ClientException ends with the full URL, device names included.
void _logFailure(String method, String path, Object why) {
  final text = why is String
      ? why
      : why is http.ClientException
          ? why.message
          : '${why.runtimeType}';
  final safe = text.split('\n').first.replaceAll(RegExp(r'(https?://|uri=)\S+'), '…');
  debugPrint('netinv-api: $method ${path.split('?').first} failed: $safe');
}

/// The "error" of a JSON answer, or ''.
String _errorIn(String body) {
  try {
    final j = jsonDecode(body);
    return j is Map && j['error'] is String ? j['error'] as String : '';
  } on FormatException {
    return ''; // a proxy's HTML page
  }
}

/// Who the server says this user is, from GET /api/me.
class Me {
  final bool canEdit;
  final String user;
  const Me(this.canEdit, this.user);

  /// What an older agent without /api/me means: edits are offered, and the
  /// server may still refuse one (its error is shown).
  static const unknown = Me(true, '');
}

class Api {
  String base;

  /// For an agent behind Microsoft sign-in: a bearer token, or null when the
  /// user must sign in. Unset for a LAN agent.
  Future<String?> Function()? bearer;

  /// Told when the gate refuses the token, so it can be dropped.
  Future<void> Function()? onSignInRefused;
  Api(this.base, {this.bearer, this.onSignInRefused});

  Future<Map<String, String>> _auth() async {
    if (bearer == null) return const {};
    final t = await bearer!();
    if (t == null) throw const SignInRequired();
    return {'Authorization': 'Bearer $t'};
  }

  // Reads share their connections: a new one for each of the 11 requests of a
  // refresh means 11 TLS handshakes every 15 seconds. They are kept a little
  // longer than that gap (the default is exactly as long).
  late final http.Client _reads = () {
    final c = http.Client();
    return c is IOClient
        ? IOClient(HttpClient()..idleTimeout = const Duration(seconds: 45))
        : c;
  }();

  /// What each path answered last, with its tag: sent back, an unchanged
  /// answer comes as an empty 304. An older agent sends no tag.
  final Map<String, (String tag, String body)> _had = {};

  Future<http.Response> _read(String path) async {
    final had = _had[path];
    final uri = Uri.parse('$base$path');
    final headers = {
      ...await _auth(),
      if (had != null) 'If-None-Match': had.$1,
    };
    try {
      return await _reads.get(uri, headers: headers);
    } on http.ClientException {
      // A kept connection may have died unnoticed (the phone slept, the agent
      // restarted). Reading twice is harmless; an edit is never repeated.
      return await _reads.get(uri, headers: headers);
    }
  }

  static bool _refused(http.Response r) =>
      r.statusCode == 401 && r.body.contains('"$signInAgain"');

  /// Reads that fail now, and why: an outage is logged once per path, not at
  /// every refresh.
  final Map<String, String> _failing = {};
  void _readFailed(String path, Object why) {
    if (_failing[path] == '$why') return;
    _failing[path] = '$why';
    _logFailure('GET', path, why);
  }

  Future<dynamic> _get(String path) async {
    final what = path.split('?').first;
    final http.Response r;
    try {
      r = await _read(path).timeout(const Duration(seconds: 6));
    } on TimeoutException {
      _readFailed(path, 'no answer in 6 s');
      throw Unreachable(what, 'no answer in 6 seconds');
    } on SignInRequired {
      rethrow;
    } catch (e) {
      _readFailed(path, e);
      throw Unreachable(what, 'could not reach the agent');
    }
    if (_refused(r)) {
      await onSignInRefused?.call();
      throw const SignInRequired();
    }
    if (r.statusCode < 400) _failing.remove(path);
    final had = _had[path];
    if (r.statusCode == 304 && had != null) return jsonDecode(had.$2);
    if (r.statusCode != 200) {
      // a 404 is an older agent without that page, not a failure
      if (r.statusCode != 404) _readFailed(path, 'HTTP ${r.statusCode}');
      throw ApiError(r.statusCode, what, _errorIn(r.body));
    }
    final tag = r.headers['etag'];
    if (tag != null && !path.contains('?')) _had[path] = (tag, r.body);
    return jsonDecode(r.body);
  }

  Future<WriteResult> _post(String path, Map<String, dynamic> body) async {
    try {
      final r = await http
          .post(Uri.parse('$base$path'),
              headers: {
                'Content-Type': 'application/json',
                ...await _auth(),
              },
              body: jsonEncode(body))
          .timeout(const Duration(seconds: 8));
      if (_refused(r)) await onSignInRefused?.call();
      Map<String, dynamic> j = {};
      try {
        final d = jsonDecode(r.body);
        if (d is Map<String, dynamic>) j = d;
      } on FormatException {
        // not JSON (a proxy's HTML error page): the status alone tells the caller
      }
      if (r.statusCode >= 400) _logFailure('POST', path, 'HTTP ${r.statusCode}');
      return WriteResult(r.statusCode, j);
    } on SignInRequired {
      return const WriteResult(401, {'error': signInAgain});
    } on TimeoutException {
      _logFailure('POST', path, 'no answer in 8 s');
      // it may have been saved all the same: say what is known
      return const WriteResult(0, {'error': 'no answer in 8 seconds; check whether it was saved'});
    } catch (e) {
      _logFailure('POST', path, e);
      return const WriteResult(0, {'error': 'could not reach the agent'});
    }
  }

  /// Whether this user may edit. An older agent (404) is [Me.unknown].
  Future<Me> me() async {
    try {
      final j = await _get('/api/me');
      if (j is! Map) return Me.unknown;
      return Me(j['can_edit'] != false, '${j['user'] ?? ''}');
    } on ApiError catch (e) {
      if (e.notFound) return Me.unknown;
      rethrow;
    }
  }

  Future<Map<String, dynamic>> summary() async =>
      (await _get('/api/summary')) as Map<String, dynamic>;
  Future<List<dynamic>> devices() async =>
      (await _get('/api/devices')) as List<dynamic>;
  Future<List<dynamic>> alerts() async =>
      (await _get('/api/alerts')) as List<dynamic>;

  /// {devices: [...summaries], log: [...entries], events: [...]}.
  Future<Map<String, dynamic>> batteries() async =>
      (await _get('/api/batteries')) as Map<String, dynamic>;

  /// {summary, log, history} for one device.
  Future<Map<String, dynamic>> battery(String device) async =>
      (await _get('/api/battery?device=${Uri.encodeQueryComponent(device)}'))
          as Map<String, dynamic>;

  /// {rooms, types, platforms, apps, devices, room_info, infra}: where every
  /// device lives, for the rooms board.
  Future<Map<String, dynamic>> board() async =>
      (await _get('/api/board')) as Map<String, dynamic>;

  /// Watched devices with their state (up, battery, alerting).
  Future<List<dynamic>> monitors() async =>
      (await _get('/api/monitors')) as List<dynamic>;

  /// Joins, departures and other changes, oldest first.
  Future<List<dynamic>> events() async =>
      (await _get('/api/events')) as List<dynamic>;

  /// Board edits, keyed by the board's device id. An empty room or type
  /// clears it; an empty app says the device is in no app.
  Future<WriteResult> setRoom(String id, String room) =>
      _post('/api/room', {'id': id, 'room': room});
  Future<WriteResult> setType(String id, String type) =>
      _post('/api/type', {'id': id, 'type': type});
  Future<WriteResult> setApp(String id, String app) =>
      _post('/api/app', {'id': id, 'app': app.isEmpty ? 'none' : app});

  /// The hub a device connects through ('' = none) and its protocol key
  /// ('' = not set).
  Future<WriteResult> setLink(String id, String via, String protocol) =>
      _post('/api/link', {'id': id, 'via': via, 'protocol': protocol});

  /// A device with no MAC of its own (a Zigbee bulb, a leak sensor) added
  /// under hub [via]; the answer carries its new id.
  Future<WriteResult> addLinked(
    String name,
    String via, {
    String protocol = '',
    String room = '',
  }) => _post('/api/link-add', {
    'name': name,
    'via': via,
    'protocol': protocol,
    'room': room,
  });

  /// One friendly name everywhere; the answer carries the new id and any
  /// naming-rule warnings.
  Future<WriteResult> renameBoard(String id, String name) =>
      _post('/api/rename', {'id': id, 'name': name});

  /// Rename a scanned device by MAC (403 not allowed to edit, 404 unknown
  /// MAC, 0 the agent was unreachable).
  Future<WriteResult> setName(String mac, String name) =>
      _post('/api/name', {'mac': mac, 'name': name});

  /// One MAC's comings and goings: {spans, stats, events, signal, ...}.
  Future<Map<String, dynamic>> history(String mac) async =>
      (await _get('/api/history?mac=${Uri.encodeQueryComponent(mac)}'))
          as Map<String, dynamic>;

  /// MACs that look like one device, and names carried to new private
  /// addresses (kind 'carried') that want confirming.
  Future<List<dynamic>> pairs() async =>
      (await _get('/api/pairs')) as List<dynamic>;

  /// Each data source: state ok / failing / idle, since when, why.
  Future<List<dynamic>> health() async =>
      (await _get('/api/health')) as List<dynamic>;

  /// Each person: home or away, since, their devices, online periods.
  Future<List<dynamic>> people() async =>
      (await _get('/api/people')) as List<dynamic>;

  // The Status tab: how each source is doing, and the Sources view.
  Future<Map<String, dynamic>> status() async =>
      (await _get('/api/status')) as Map<String, dynamic>;
  Future<Map<String, dynamic>> sources() async =>
      (await _get('/api/sources')) as Map<String, dynamic>;

  /// Check a source now ('*': every copy reads all of its); 202 = asked.
  Future<WriteResult> refresh(String source) => _post('/api/refresh', {'source': source});

  /// Turn a source on or off, pause it ('1h', '1d', '1w'; '' resumes), pick
  /// the copy that runs it ('' for Email alerts: each copy sends its own).
  Future<WriteResult> sourceSet(String source, {bool? enabled, String? pause, String? runsOn, String? note}) =>
      _post('/api/source-set', {
        'source': source,
        'enabled': ?enabled,
        'pause': ?pause,
        'runs_on': ?runsOn,
        'note': ?note,
      });

  // Traffic: the last sample, who captures it, and Run now (202 = asked of
  // the copy that captures, or started here).
  Future<Map<String, dynamic>> traffic() async =>
      (await _get('/api/traffic')) as Map<String, dynamic>;
  Future<WriteResult> trafficRun() => _post('/api/traffic-run', {});

  // Sync to apps: what can be pushed where, previews and pushes (202 = asked).
  Future<Map<String, dynamic>> pushInfo() async =>
      (await _get('/api/push')) as Map<String, dynamic>;
  Future<WriteResult> push(String app, String mode,
          {bool apply = false, String device = '', bool createAreas = false}) =>
      _post('/api/push', {
        'app': app,
        'mode': mode,
        'apply': apply,
        'device': device,
        'create_areas': createAreas,
      });

  // Help: the docs on this copy, and one doc's markdown.
  Future<List<dynamic>> helpIndex() async => (await _get('/api/help')) as List<dynamic>;
  Future<Map<String, dynamic>> helpDoc(String id) async =>
      (await _get('/api/help/${Uri.encodeComponent(id)}')) as Map<String, dynamic>;

  /// Store an account on `node` (the website itself, or the Pi through it: 202).
  Future<WriteResult> sourceCredentials(String source, Map<String, String> fields, String node) =>
      _post('/api/source-credentials', {'source': source, 'fields': fields, 'node': node});

  /// Name several MACs as one device (all or nothing).
  Future<WriteResult> linkMacs(List<String> macs, String name) =>
      _post('/api/name', {'macs': macs, 'name': name});

  /// Hide a suggested match for everyone ("Not the same"; 2-8 MACs).
  Future<WriteResult> dismissPair(List<String> macs) =>
      _post('/api/pair-dismiss', {'macs': macs});

  /// Keep ('confirm') or clear ('undo') a name carried to a new address.
  Future<WriteResult> settleCarried(String mac, String action) =>
      _post('/api/carried', {'mac': mac, 'action': action});

  /// People edits: assign a device to a person, unassign it, or say whether
  /// it counts for home / away.
  Future<WriteResult> assignDevice(String person, String device) =>
      _post('/api/person', {'action': 'assign', 'person': person, 'device': device});
  Future<WriteResult> unassignDevice(String device) =>
      _post('/api/person', {'action': 'unassign', 'device': device});
  Future<WriteResult> setPresence(String device, bool on) =>
      _post('/api/person', {'action': 'presence', 'device': device, 'on': on});

  /// Log a battery change: device, event, date, battery, level, notes.
  Future<WriteResult> logBattery(Map<String, dynamic> entry) =>
      _post('/api/battery-log', entry);
  Future<WriteResult> editBattery(String id, Map<String, dynamic> entry) =>
      _post('/api/battery-edit', {'id': id, ...entry});
  Future<WriteResult> deleteBattery(String id) =>
      _post('/api/battery-delete', {'id': id});

  /// Name, room and type of a battery device, and whether its battery is
  /// tracked (saved to the agent's home.csv / monitors.csv).
  Future<WriteResult> setBatteryDevice(String device,
          {required String name,
          required String room,
          required String type,
          required bool tracked}) =>
      _post('/api/battery-device',
          {'device': device, 'name': name, 'room': room, 'type': type, 'tracked': tracked});
}
