// Microsoft (Entra ID) sign-in for agents behind it, such as net.aspl.net.
//
// An agent that needs it says so at /.well-known/netinv-auth: the issuer, the
// app's public client id, its redirect URI and the scopes. The app signs in
// with the system browser sheet (AppAuth: authorization code + PKCE, no
// secret), keeps the refresh token in the Keychain per host, and sends the ID
// token as a bearer token. The gate in front of the agent checks it; the
// agent itself never sees it. A LAN agent has no such file (404), so nothing
// changes there.
import 'dart:convert';

import 'package:flutter_appauth/flutter_appauth.dart';
import 'package:http/http.dart' as http;

import 'settings.dart';

class AuthConfig {
  final String issuer;
  final String clientId;
  final String redirectUri;
  final List<String> scopes;
  const AuthConfig(this.issuer, this.clientId, this.redirectUri, this.scopes);

  /// Null unless every field is there and the issuer is https.
  static AuthConfig? fromJson(Object? j) {
    if (j is! Map) return null;
    final iss = '${j['issuer'] ?? ''}', id = '${j['client_id'] ?? ''}';
    final redirect = '${j['redirect_uri'] ?? ''}';
    final scopes = (j['scopes'] is List)
        ? (j['scopes'] as List).map((s) => '$s').toList()
        : const ['openid', 'profile', 'offline_access'];
    if (!iss.startsWith('https://') || id.isEmpty || redirect.isEmpty) {
      return null;
    }
    return AuthConfig(iss, id, redirect, scopes);
  }

  Map<String, dynamic> toJson() => {
        'issuer': issuer,
        'client_id': clientId,
        'redirect_uri': redirectUri,
        'scopes': scopes,
      };
}

/// The agent's sign-in settings; null when it has none (a LAN agent).
/// Throws when the agent can't be reached, so a cached copy can be used.
Future<AuthConfig?> discoverAuth(String base, {http.Client? client}) async {
  final c = client ?? http.Client();
  try {
    final r = await c
        .get(Uri.parse('$base/.well-known/netinv-auth'))
        .timeout(const Duration(seconds: 6));
    if (r.statusCode != 200) return null;
    try {
      return AuthConfig.fromJson(jsonDecode(r.body));
    } on FormatException {
      return null; // an HTML page (a proxy's login): not a sign-in config
    }
  } finally {
    if (client == null) c.close();
  }
}

/// A sign-in failure in words. Microsoft's errors carry an AADSTS code; the
/// common ones get a plain reading, the rest keep the code to look up.
String signInErrorText(Object e) {
  final s = '$e';
  final code = RegExp(r'AADSTS(\d+)').firstMatch(s)?.group(1);
  if (code == '65001' || s.contains('consent_required')) {
    return 'Microsoft has no consent for this app yet. A tenant admin '
        'grants it once (Enterprise applications → netinventory mobile → '
        'Permissions → Grant admin consent), then sign in again.';
  }
  if (code == '50105' || code == '50020') {
    return 'This account isn\'t allowed into this app (AADSTS$code).';
  }
  if (s.toLowerCase().contains('cancel')) return 'Sign-in was cancelled.';
  if (code != null) return 'Microsoft refused the sign-in (AADSTS$code).';
  return s.split('\n').first;
}

/// The claims of a JWT, unverified (the gate verifies; the app only reads
/// the expiry and the user's name). Null if it isn't a JWT.
Map<String, dynamic>? jwtClaims(String token) {
  final parts = token.split('.');
  if (parts.length != 3) return null;
  try {
    final d = jsonDecode(utf8.decode(base64Url.decode(base64Url.normalize(parts[1]))));
    return d is Map<String, dynamic> ? d : null;
  } catch (_) {
    return null;
  }
}

class Tokens {
  final String idToken;
  final String refreshToken;
  const Tokens(this.idToken, this.refreshToken);

  Map<String, dynamic> get _claims => jwtClaims(idToken) ?? const {};

  DateTime? get expiry {
    final e = _claims['exp'];
    return e is int ? DateTime.fromMillisecondsSinceEpoch(e * 1000) : null;
  }

  /// Good for at least two more minutes.
  bool freshAt(DateTime now) {
    final e = expiry;
    return e != null && e.isAfter(now.add(const Duration(minutes: 2)));
  }

  String get user => '${_claims['preferred_username'] ?? _claims['email'] ?? _claims['name'] ?? ''}';

  String toJson() => jsonEncode({'id': idToken, 'refresh': refreshToken});
  static Tokens? fromJson(String? s) {
    if (s == null || s.isEmpty) return null;
    try {
      final j = jsonDecode(s) as Map;
      final id = '${j['id'] ?? ''}';
      return id.isEmpty ? null : Tokens(id, '${j['refresh'] ?? ''}');
    } catch (_) {
      return null;
    }
  }
}

/// Where tokens come from: AppAuth in the app, a fake in tests.
abstract class TokenSource {
  Future<Tokens> signIn(AuthConfig c);
  Future<Tokens> refresh(AuthConfig c, String refreshToken);
}

class AppAuthSource implements TokenSource {
  static const _appAuth = FlutterAppAuth();

  @override
  Future<Tokens> signIn(AuthConfig c) async {
    final r = await _appAuth.authorizeAndExchangeCode(AuthorizationTokenRequest(
      c.clientId,
      c.redirectUri,
      issuer: c.issuer,
      scopes: c.scopes,
      promptValues: const ['select_account'],
    ));
    return _tokens(r, null);
  }

  @override
  Future<Tokens> refresh(AuthConfig c, String refreshToken) async {
    final r = await _appAuth.token(TokenRequest(
      c.clientId,
      c.redirectUri,
      issuer: c.issuer,
      scopes: c.scopes,
      refreshToken: refreshToken,
    ));
    return _tokens(r, refreshToken);
  }

  Tokens _tokens(TokenResponse r, String? oldRefresh) {
    final id = r.idToken;
    if (id == null || id.isEmpty) throw StateError('no ID token in the answer');
    return Tokens(id, r.refreshToken ?? oldRefresh ?? '');
  }
}

/// One host's sign-in: its config, its tokens (in the Keychain), and a
/// bearer token on demand.
class EntraSession {
  final String host;
  final AuthConfig config;
  final SecretStore store;
  final TokenSource source;
  Tokens? _t;
  Future<String?>? _refreshing; // one refresh at a time

  EntraSession(this.host, this.config, this.store, {TokenSource? source})
      : source = source ?? AppAuthSource();

  String get _key => 'auth:$host';
  bool get signedIn => _t != null;
  String get user => _t?.user ?? '';

  Future<void> load() async {
    try {
      _t = Tokens.fromJson(await store.read(_key));
    } catch (_) {
      _t = null;
    }
  }

  Future<void> _save(Tokens? t) async {
    _t = t;
    try {
      if (t == null) {
        await store.delete(_key);
      } else {
        await store.write(_key, t.toJson());
      }
    } catch (_) {
      // kept for this session only
    }
  }

  /// A valid ID token, refreshed quietly when it's about to expire; null
  /// when the user has to sign in (never signed in, or the refresh failed).
  Future<String?> token({DateTime? now}) async {
    final t = _t;
    if (t == null) return null;
    if (t.freshAt(now ?? DateTime.now())) return t.idToken;
    if (t.refreshToken.isEmpty) return null;
    return _refreshing ??= () async {
      try {
        final n = await source.refresh(config, t.refreshToken);
        await _save(n);
        return n.idToken;
      } catch (_) {
        await _save(null); // revoked or expired: sign in again
        return null;
      } finally {
        _refreshing = null;
      }
    }();
  }

  /// Interactive: the system sign-in sheet. Throws if the user cancels.
  Future<void> signIn() async => _save(await source.signIn(config));

  /// The token was refused (expired early, revoked): drop it.
  Future<void> invalidate() => _save(null);

  Future<void> signOut() => _save(null);
}
