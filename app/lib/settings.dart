// What the app remembers between launches: the agent it talks to, the last
// few agents used (for a quick switch between, say, the Pi at home and this
// Mac). Hosts live in shared preferences; sign-in tokens only in the
// Keychain, readable after the first unlock and never synced to iCloud or
// other devices.
import 'package:flutter_secure_storage/flutter_secure_storage.dart';
import 'package:shared_preferences/shared_preferences.dart';

/// The first host on a fresh install; `--dart-define=NETINV_HOST=...` points
/// a development build elsewhere (a demo agent, say).
const defaultHost = String.fromEnvironment('NETINV_HOST',
    defaultValue: 'http://127.0.0.1:8787');
const maxRecentHosts = 5;

/// Where secrets (sign-in tokens) are kept. The Keychain in the app; a map in tests.
abstract class SecretStore {
  Future<String?> read(String key);
  Future<void> write(String key, String value);
  Future<void> delete(String key);

  /// Every key held, so stale entries can be cleaned out.
  Future<Iterable<String>> keys();
}

class KeychainStore implements SecretStore {
  static const _s = FlutterSecureStorage(
    iOptions: IOSOptions(
      accessibility: KeychainAccessibility.first_unlock_this_device,
    ),
    // The data-protection keychain needs a keychain-access-groups
    // entitlement (and so a signed build) on macOS; the login keychain
    // works in the sandbox as is.
    mOptions: MacOsOptions(
      accessibility: KeychainAccessibility.first_unlock_this_device,
      usesDataProtectionKeychain: false,
    ),
  );
  @override
  Future<String?> read(String key) => _s.read(key: key);
  @override
  Future<void> write(String key, String value) =>
      _s.write(key: key, value: value);
  @override
  Future<void> delete(String key) => _s.delete(key: key);
  @override
  Future<Iterable<String>> keys() async => (await _s.readAll()).keys;
}

class MemoryStore implements SecretStore {
  final Map<String, String> data = {};
  @override
  Future<String?> read(String key) async => data[key];
  @override
  Future<void> write(String key, String value) async => data[key] = value;
  @override
  Future<void> delete(String key) async => data.remove(key);
  @override
  Future<Iterable<String>> keys() async => data.keys.toList();
}

/// "http://192.0.2.4:8787/" and "192.0.2.4:8787" are the same agent.
String normalizeHost(String raw) {
  var h = raw.trim();
  if (h.isEmpty) return '';
  if (!RegExp(r'^https?://', caseSensitive: false).hasMatch(h)) h = 'http://$h';
  while (h.endsWith('/')) {
    h = h.substring(0, h.length - 1);
  }
  return h;
}

/// [host] first, then the others in [recent] order, at most [maxRecentHosts].
List<String> pushRecent(List<String> recent, String host) =>
    [host, ...recent.where((h) => h != host)].take(maxRecentHosts).toList();

class Settings {
  final SharedPreferences _prefs;
  final SecretStore _secrets;
  String host;
  List<String> recent;

  Settings._(this._prefs, this._secrets, this.host, this.recent);

  static Future<Settings> load({SecretStore? secrets}) async {
    final prefs = await SharedPreferences.getInstance();
    final store = secrets ?? KeychainStore();
    final host = prefs.getString('host') ?? defaultHost;
    final recent = prefs.getStringList('recentHosts') ?? [host];
    await dropPasscodes(prefs, store);
    return Settings._(prefs, store, host, recent);
  }

  /// Agents no longer take an edit passcode (who may edit is decided by
  /// the server). Delete any the app saved before, once; best-effort.
  static Future<void> dropPasscodes(
      SharedPreferences prefs, SecretStore store) async {
    if (prefs.getBool('passcodesDropped') == true) return;
    try {
      for (final k in [...await store.keys()]) {
        if (k.startsWith('passcode:')) await store.delete(k);
      }
    } catch (_) {
      // no Keychain (tests, an unsigned build): nothing to clean
    }
    await prefs.setBool('passcodesDropped', true);
  }

  /// Switch to [rawHost].
  Future<void> useHost(String rawHost) async {
    final h = normalizeHost(rawHost);
    if (h.isEmpty) return;
    host = h;
    recent = pushRecent(recent, h);
    await _prefs.setString('host', h);
    await _prefs.setStringList('recentHosts', recent);
  }

  /// Where sign-in tokens are kept too.
  SecretStore get secrets => _secrets;

  /// The last sign-in settings a host published (public values, so plain
  /// preferences), so the app knows to sign in even when the host can't be
  /// asked right now. Null for a host without sign-in.
  String? authConfig(String h) => _prefs.getString('authConfig:$h');
  Future<void> setAuthConfig(String h, String? json) async {
    if (json == null) {
      await _prefs.remove('authConfig:$h');
    } else {
      await _prefs.setString('authConfig:$h', json);
    }
  }

  /// Drop a host from the quick-switch list, with its sign-in.
  Future<void> forgetHost(String h) async {
    recent = recent.where((x) => x != h).toList();
    await _prefs.setStringList('recentHosts', recent);
    await setAuthConfig(h, null);
    try {
      await _secrets.delete('auth:$h');
    } catch (_) {}
  }
}
