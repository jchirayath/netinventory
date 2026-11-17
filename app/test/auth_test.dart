// Microsoft sign-in plumbing, with a fake token source and fake HTTP. All
// identifiers are made up.
import 'dart:convert';

import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:netinventory/api.dart';
import 'package:netinventory/auth.dart';
import 'package:netinventory/settings.dart';

const issuer = 'https://login.example.com/00000000-0000-0000-0000-000000000000/v2.0';
const cfg = AuthConfig(issuer, 'client-1', 'msauth.example://auth', ['openid', 'offline_access']);

String jwt(Map<String, dynamic> claims) {
  String part(Map m) => base64Url.encode(utf8.encode(jsonEncode(m))).replaceAll('=', '');
  return '${part({'alg': 'none'})}.${part(claims)}.sig';
}

String idToken(DateTime exp, {String user = 'pat@example.com'}) =>
    jwt({'exp': exp.millisecondsSinceEpoch ~/ 1000, 'preferred_username': user});

class FakeSource implements TokenSource {
  int signIns = 0, refreshes = 0;
  bool failRefresh = false, offline = false;
  DateTime exp = DateTime.now().add(const Duration(hours: 1));
  @override
  Future<Tokens> signIn(AuthConfig c) async {
    signIns++;
    return Tokens(idToken(exp), 'refresh-$signIns');
  }

  @override
  Future<Tokens> refresh(AuthConfig c, String refreshToken) async {
    refreshes++;
    if (failRefresh) throw const SignInError('invalid_grant: AADSTS70008');
    if (offline) throw Exception('no route to host');
    return Tokens(idToken(exp), 'refresh-r$refreshes');
  }
}

void main() {
  group('config', () {
    test('needs https issuer, client id and redirect', () {
      expect(AuthConfig.fromJson({'issuer': issuer, 'client_id': 'c', 'redirect_uri': 'x://y'})!.scopes,
          contains('openid'));
      expect(AuthConfig.fromJson({'issuer': 'http://x', 'client_id': 'c', 'redirect_uri': 'x://y'}), isNull);
      expect(AuthConfig.fromJson({'issuer': issuer, 'redirect_uri': 'x://y'}), isNull);
      expect(AuthConfig.fromJson('nope'), isNull);
      expect(AuthConfig.fromJson(cfg.toJson())!.clientId, 'client-1');
    });

    test('discovery: config, none on 404 or HTML, throws when unreachable', () async {
      final c = MockClient((r) async => switch (r.url.host) {
            'gated.example' => http.Response(jsonEncode(cfg.toJson()), 200),
            'login.example' => http.Response('<html>sign in</html>', 200),
            'down.example' => throw http.ClientException('no route'),
            _ => http.Response('', 404),
          });
      expect((await discoverAuth('https://gated.example', client: c))!.issuer, issuer);
      expect(await discoverAuth('http://192.0.2.4:8787', client: c), isNull);
      expect(await discoverAuth('https://login.example', client: c), isNull);
      expect(discoverAuth('https://down.example', client: c), throwsA(isA<http.ClientException>()));
    });
  });

  group('tokens', () {
    test('claims, expiry, freshness, user', () {
      final now = DateTime(2026, 11, 16, 12);
      final t = Tokens(idToken(now.add(const Duration(minutes: 30))), 'r');
      expect(t.user, 'pat@example.com');
      expect(t.freshAt(now), isTrue);
      expect(t.freshAt(now.add(const Duration(minutes: 29))), isFalse); // under 2 min left
      expect(jwtClaims('not-a-jwt'), isNull);
      expect(Tokens('x.y.z', 'r').expiry, isNull);
      expect(Tokens.fromJson(t.toJson())!.refreshToken, 'r');
      expect(Tokens.fromJson('garbage'), isNull);
    });

    test('session: sign in, saved in the store, refreshed once when stale', () async {
      final store = MemoryStore(), src = FakeSource();
      final s = EntraSession('https://gated.example', cfg, store, source: src);
      await s.load();
      expect(await s.token(), isNull);

      await s.signIn();
      expect(s.user, 'pat@example.com');
      expect(store.data.keys, ['auth:https://gated.example']);

      final again = EntraSession('https://gated.example', cfg, store, source: src);
      await again.load();
      expect(again.signedIn, isTrue);
      expect(await again.token(), isNotNull);
      expect(src.refreshes, 0);

      final later = DateTime.now().add(const Duration(hours: 2));
      final both = await Future.wait([again.token(now: later), again.token(now: later)]);
      expect(both.every((t) => t != null), isTrue);
      expect(src.refreshes, 1, reason: 'concurrent callers share one refresh');
    });

    test('no network keeps the sign-in for a later retry', () async {
      final store = MemoryStore(), src = FakeSource();
      final s = EntraSession('h', cfg, store, source: src);
      await s.signIn();
      src.offline = true;
      final later = DateTime.now().add(const Duration(hours: 2));
      expect(await s.token(now: later), isNull);
      expect(s.signedIn, isTrue);
      src.offline = false;
      expect(await s.token(now: later), isNotNull);
    });

    test('a refused refresh signs out', () async {
      final store = MemoryStore(), src = FakeSource();
      final s = EntraSession('h', cfg, store, source: src);
      await s.signIn();
      src.failRefresh = true;
      expect(await s.token(now: DateTime.now().add(const Duration(hours: 2))), isNull);
      expect(s.signedIn, isFalse);
      expect(store.data, isEmpty);
    });
  });

  group('pkce flow', () {
    final p = Pkce('dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk', 'st-1', 'n-1');

    test('challenge is the RFC 7636 example', () {
      expect(p.challenge, 'E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM');
      expect(Pkce.random().verifier.length, 64);
    });

    test('authorize URL carries the request', () {
      final u = authorizeUrl(Uri.parse('https://login.example.com/authorize'), cfg, p);
      expect(u.queryParameters['code_challenge'], p.challenge);
      expect(u.queryParameters['redirect_uri'], 'msauth.example://auth');
      expect(u.queryParameters['scope'], 'openid offline_access');
      expect(u.queryParameters['state'], 'st-1');
    });

    test('callback: code, refusal, wrong state; any path or slash', () {
      expect(codeFromCallback('msauth.example://auth?code=abc&state=st-1', p), 'abc');
      expect(codeFromCallback('msauth.example://auth/?code=abc&state=st-1', p), 'abc');
      expect(() => codeFromCallback('msauth.example://auth?code=abc&state=other', p),
          throwsA(isA<SignInError>()));
      expect(
          () => codeFromCallback(
              'msauth.example://auth?error=consent_required&error_description=AADSTS65001%3A+no+consent&state=st-1',
              p),
          throwsA(predicate((Object e) => signInErrorText(e).contains('Grant admin consent'))));
    });

    test('token request: tokens, nonce check, error text', () async {
      final idt = jwt({'exp': 9999999999, 'nonce': 'n-1'});
      final c = MockClient((r) async => r.bodyFields['code'] == 'good'
          ? http.Response(jsonEncode({'id_token': idt, 'refresh_token': 'r1'}), 200)
          : http.Response(jsonEncode({'error': 'invalid_grant', 'error_description': 'AADSTS70008: expired'}), 400));
      final ep = Uri.parse('https://login.example.com/token');
      final t = await tokenRequest(ep, {'code': 'good'}, c, nonce: 'n-1');
      expect(t.refreshToken, 'r1');
      expect(tokenRequest(ep, {'code': 'good'}, c, nonce: 'other'), throwsA(isA<SignInError>()));
      expect(tokenRequest(ep, {'code': 'bad'}, c),
          throwsA(predicate((e) => '$e'.contains('AADSTS70008'))));
      final kept = await tokenRequest(ep, {'code': 'good'},
          MockClient((r) async => http.Response(jsonEncode({'id_token': idt}), 200)),
          oldRefresh: 'old');
      expect(kept.refreshToken, 'old');
    });
  });

  test('sign-in errors in words', () {
    expect(signInErrorText(Exception('invalid_grant: AADSTS65001: The user or administrator has not consented')),
        contains('Grant admin consent'));
    expect(signInErrorText(Exception('AADSTS50076: MFA')), contains('AADSTS50076'));
    expect(signInErrorText(Exception('User cancelled flow')), 'Sign-in was cancelled.');
    expect(signInErrorText('line one\nline two'), 'line one');
  });

  group('api with a bearer', () {
    test('sends the token; the gate refusing it means sign in again', () async {
      final seen = <String?>[];
      var refused = 0;
      final c = MockClient((r) async {
        seen.add(r.headers['Authorization']);
        return r.headers['Authorization'] == 'Bearer good'
            ? http.Response('{"total":1}', 200)
            : http.Response('{"error":"$signInAgain"}', 401);
      });
      await http.runWithClient(() async {
        final api = Api('https://gated.example', bearer: () async => 'good');
        expect((await api.summary())['total'], 1);

        final bad = Api('https://gated.example',
            bearer: () async => 'stale', onSignInRefused: () async => refused++);
        await expectLater(bad.summary(), throwsA(isA<SignInRequired>()));
        final w = await bad.setRoom('Lamp', 'Kitchen');
        expect(w.needsSignIn, isTrue);
        expect(w.needsPasscode, isFalse);

        final none = Api('https://gated.example', bearer: () async => null);
        await expectLater(none.summary(), throwsA(isA<SignInRequired>()));
        expect((await none.setRoom('Lamp', 'Kitchen')).needsSignIn, isTrue);
      }, () => c);
      expect(seen, ['Bearer good', 'Bearer stale', 'Bearer stale']);
      expect(refused, 2);
    });

    test("the agent's own 401 still means passcode", () async {
      final c = MockClient((r) async => http.Response('{"error":"passcode required","auth":true}', 401));
      await http.runWithClient(() async {
        final w = await Api('http://192.0.2.4:8787').setRoom('Lamp', 'Kitchen');
        expect(w.needsPasscode, isTrue);
        expect(w.needsSignIn, isFalse);
      }, () => c);
    });
  });
}
