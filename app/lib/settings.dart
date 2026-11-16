// What the app remembers between launches: the agent it talks to, the last
// few agents used (for a quick switch between, say, the Pi at home and this
// Mac), and each agent's edit passcode. Hosts live in shared preferences;
// passcodes only in the Keychain, one per host, readable after the first
// unlock and never synced to iCloud or other devices.
import 'package:flutter_secure_storage/flutter_secure_storage.dart';
import 'package:shared_preferences/shared_preferences.dart';

/// The first host on a fresh install; `--dart-define=NETINV_HOST=...` points
/// a development build elsewhere (a demo agent, say).
const defaultHost = String.fromEnvironment('NETINV_HOST',
    defaultValue: 'http://127.0.0.1:8787');
const maxRecentHosts = 5;

/// Where passcodes are kept. The Keychain in the app; a map in tests.
abstract class SecretStore {
  Future<String?> read(String key);
  Future<void> write(String key, String value);
  Future<void> delete(String key);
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
}

class MemoryStore implements SecretStore {
  final Map<String, String> data = {};
  @override
  Future<String?> read(String key) async => data[key];
  @override
  Future<void> write(String key, String value) async => data[key] = value;
  @override
  Future<void> delete(String key) async => data.remove(key);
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
  String passcode;

  Settings._(this._prefs, this._secrets, this.host, this.recent, this.passcode);

  static String _secretKey(String host) => 'passcode:$host';

  static Future<Settings> load({SecretStore? secrets}) async {
    final prefs = await SharedPreferences.getInstance();
    final store = secrets ?? KeychainStore();
    final host = prefs.getString('host') ?? defaultHost;
    final recent = prefs.getStringList('recentHosts') ?? [host];
    return Settings._(
      prefs,
      store,
      host,
      recent,
      await _readSecret(store, host),
    );
  }

  static Future<String> _readSecret(SecretStore s, String host) async {
    try {
      return await s.read(_secretKey(host)) ?? '';
    } catch (_) {
      return ''; // no Keychain (tests, an unsigned build): ask when needed
    }
  }

  /// Switch to [rawHost]; its saved passcode comes with it unless [passcode]
  /// is given (an empty one forgets it).
  Future<void> useHost(String rawHost, {String? passcode}) async {
    final h = normalizeHost(rawHost);
    if (h.isEmpty) return;
    host = h;
    recent = pushRecent(recent, h);
    await _prefs.setString('host', h);
    await _prefs.setStringList('recentHosts', recent);
    if (passcode != null) {
      await savePasscode(passcode);
    } else {
      this.passcode = await _readSecret(_secrets, h);
    }
  }

  Future<void> savePasscode(String code) async {
    passcode = code;
    try {
      if (code.isEmpty) {
        await _secrets.delete(_secretKey(host));
      } else {
        await _secrets.write(_secretKey(host), code);
      }
    } catch (_) {
      // kept for this session only
    }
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

  /// Drop a host from the quick-switch list, with its passcode and sign-in.
  Future<void> forgetHost(String h) async {
    recent = recent.where((x) => x != h).toList();
    await _prefs.setStringList('recentHosts', recent);
    await setAuthConfig(h, null);
    try {
      await _secrets.delete(_secretKey(h));
      await _secrets.delete('auth:$h');
    } catch (_) {}
  }
}
