// Microsoft (Entra ID) sign-in for agents behind it, such as net.aspl.net.
//
// An agent that needs it says so at /.well-known/netinv-auth: the issuer, the
// app's public client id, its redirect URI and the scopes. The app signs in
// with the system browser sheet (authorization code + PKCE, no
// secret), keeps the refresh token in the Keychain per host, and sends the ID
// token as a bearer token. The gate in front of the agent checks it; the
// agent itself never sees it. A LAN agent has no such file (404), so nothing
// changes there.
import 'dart:convert';
import 'dart:math';

import 'package:crypto/crypto.dart';
import 'package:flutter/foundation.dart' show debugPrint;
import 'package:flutter_web_auth_2/flutter_web_auth_2.dart';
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

/// Where tokens come from: the system sign-in sheet in the app, a fake in
/// tests.
abstract class TokenSource {
  Future<Tokens> signIn(AuthConfig c);
  Future<Tokens> refresh(AuthConfig c, String refreshToken);
}

class SignInError implements Exception {
  final String message;
  const SignInError(this.message);
  @override
  String toString() => message;
}

/// One sign-in attempt's secrets: PKCE verifier, state and nonce.
class Pkce {
  final String verifier, state, nonce;
  Pkce(this.verifier, this.state, this.nonce);
  factory Pkce.random() => Pkce(_rand(64), _rand(24), _rand(24));

  String get challenge =>
      base64Url.encode(sha256.convert(ascii.encode(verifier)).bytes).replaceAll('=', '');

  static String _rand(int n) {
    const chars = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~';
    final r = Random.secure();
    return List.generate(n, (_) => chars[r.nextInt(chars.length)]).join();
  }
}

/// The issuer's endpoints, from its OpenID configuration.
Future<(Uri, Uri)> oidcEndpoints(String issuer, http.Client c) async {
  final r = await c
      .get(Uri.parse('$issuer/.well-known/openid-configuration'))
      .timeout(const Duration(seconds: 10));
  if (r.statusCode != 200) {
    throw SignInError('sign-in settings unavailable (${r.statusCode})');
  }
  final j = jsonDecode(r.body) as Map;
  return (Uri.parse('${j['authorization_endpoint']}'), Uri.parse('${j['token_endpoint']}'));
}

Uri authorizeUrl(Uri endpoint, AuthConfig c, Pkce p) => endpoint.replace(queryParameters: {
      'client_id': c.clientId,
      'response_type': 'code',
      'redirect_uri': c.redirectUri,
      'scope': c.scopes.join(' '),
      'state': p.state,
      'nonce': p.nonce,
      'code_challenge': p.challenge,
      'code_challenge_method': 'S256',
      'prompt': 'select_account',
    });

/// The authorization code from the redirect back to the app; throws on a
/// refusal (with Microsoft's AADSTS text) or a state that isn't ours.
String codeFromCallback(String callback, Pkce p) {
  final u = Uri.parse(callback);
  // Entra puts the answer in the query; take the fragment too, just in case.
  final q = {...Uri.splitQueryString(u.fragment), ...u.queryParameters};
  if (q['error'] != null) {
    throw SignInError('${q['error']}: ${q['error_description'] ?? ''}');
  }
  if (q['state'] != p.state) throw const SignInError('sign-in answer had the wrong state');
  final code = q['code'];
  if (code == null || code.isEmpty) throw const SignInError('no code in the sign-in answer');
  return code;
}

/// POST to the token endpoint; Tokens, or SignInError with Microsoft's text.
Future<Tokens> tokenRequest(Uri endpoint, Map<String, String> form, http.Client c,
    {String? oldRefresh, String? nonce}) async {
  final r = await c.post(endpoint, body: form).timeout(const Duration(seconds: 20));
  Map j;
  try {
    j = jsonDecode(r.body) as Map;
  } catch (_) {
    throw SignInError('token endpoint answered ${r.statusCode}');
  }
  if (r.statusCode != 200 || j['id_token'] == null) {
    throw SignInError('${j['error'] ?? r.statusCode}: ${j['error_description'] ?? ''}');
  }
  final id = '${j['id_token']}';
  if (nonce != null && jwtClaims(id)?['nonce'] != nonce) {
    throw const SignInError('ID token nonce mismatch');
  }
  return Tokens(id, '${j['refresh_token'] ?? oldRefresh ?? ''}');
}

/// Authorization code + PKCE in the system sign-in sheet
/// (ASWebAuthenticationSession), then the code exchange here, so every
/// failure comes back as an error instead of a sheet that closes silently.
class WebAuthSource implements TokenSource {
  final http.Client Function() _client;
  WebAuthSource({http.Client Function()? client}) : _client = client ?? http.Client.new;

  @override
  Future<Tokens> signIn(AuthConfig c) async {
    final h = _client();
    try {
      final (auth, token) = await oidcEndpoints(c.issuer, h);
      final p = Pkce.random();
      final callback = await FlutterWebAuth2.authenticate(
        url: authorizeUrl(auth, c, p).toString(),
        callbackUrlScheme: Uri.parse(c.redirectUri).scheme,
      );
      final code = codeFromCallback(callback, p);
      return await tokenRequest(token, {
        'grant_type': 'authorization_code',
        'client_id': c.clientId,
        'code': code,
        'redirect_uri': c.redirectUri,
        'code_verifier': p.verifier,
        'scope': c.scopes.join(' '),
      }, h, nonce: p.nonce);
    } finally {
      h.close();
    }
  }

  @override
  Future<Tokens> refresh(AuthConfig c, String refreshToken) async {
    final h = _client();
    try {
      final (_, token) = await oidcEndpoints(c.issuer, h);
      return await tokenRequest(token, {
        'grant_type': 'refresh_token',
        'client_id': c.clientId,
        'refresh_token': refreshToken,
        'scope': c.scopes.join(' '),
      }, h, oldRefresh: refreshToken);
    } finally {
      h.close();
    }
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
      : source = source ?? WebAuthSource();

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
      } on SignInError catch (e) {
        // Microsoft refused the refresh token (revoked, expired): sign in again.
        debugPrint('netinv-auth: refresh refused: $e');
        await _save(null);
        return null;
      } catch (e) {
        // No network or a timeout: keep the refresh token and try again later.
        debugPrint('netinv-auth: refresh failed, will retry: ${'$e'.split('\n').first}');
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
