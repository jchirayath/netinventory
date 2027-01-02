<p align="center">
  <img src="../assets/brand/netinventory-icon.png" alt="netinventory" width="96" height="96">
</p>

<h1 align="center">netinventory-app</h1>

macOS + iOS companion for [netinventory](https://github.com/jchirayath/netinventory).
Flutter app over the JSON API served by `netinv serve`. It shows your network
inventory (a searchable device list you can group, sort and filter by status,
band, category and signal), a rollup summary, a **Rooms** tab (every device by
room, as on the web rooms board), a **Tree** tab (the same devices by room, app,
type or hub), a **Batteries** tab for levels and battery
changes, and an **Activity** tab with alerts, monitors and the event history.
Names, rooms, types, apps and battery entries are written back when the agent
lets you edit; otherwise the app is view only. The app remembers its agent.

<p align="center">
  <img src="../assets/screenshots/app-devices.png" alt="Device list" width="820">
</p>

## Model

The Python engine (netinventory) is the **agent**: it scans on a Mac and can
serve from a Raspberry Pi (`netinv serve` exposes
`/api/devices|summary|alerts|events|monitors|batteries|board`). This app is the
**viewer**:

- **macOS**: talks to the local agent at `http://127.0.0.1:8787`.
- **iOS**: can't scan (sandbox); tap the host chip in the header and point it at
  the agent's address: the Mac's LAN IP, or the Pi behind a proxy
  (`http://<pi>/netinv`; a path prefix works).

The host is saved, and the last five hosts used are offered in the host dialog
for a one-tap switch (the Pi at home, this Mac). Sign-in tokens are kept in
the Keychain (this device only, never synced), not in preferences.

**Away from home**, use `https://net.aspl.net`. It sits behind Microsoft
(Entra ID) sign-in: the app reads the sign-in settings the host publishes at
`/.well-known/netinv-auth`, shows **Sign in with Microsoft**, and signs in
with the system browser sheet (`ASWebAuthenticationSession` via
flutter_web_auth_2; authorization code + PKCE, no client secret, redirect
`msauth.com.aspl.net.netinventory://auth`). The code exchange is done in
`auth.dart` rather than by AppAuth: Entra answers on `…://auth/` (trailing
slash), which AppAuth's exact redirect match silently drops, so the sign-in
never finished. It keeps the refresh token in the Keychain per host,
refreshes the ID token before it expires (a refresh that fails for want of
network keeps the sign-in; one Microsoft refuses asks you to sign in again),
and sends it as a bearer token; betty's gate checks it and strips it before
the request reaches the agent. The first sign-in needs the app consented in
Entra once (Enterprise applications → netinventory mobile → Grant admin
consent); without it Microsoft returns AADSTS65001 and the app says so. Only members
of the Entra "netinventory editors" group may edit there; everyone else
signs in view only. Sign out
from the host dialog. A LAN agent publishes no sign-in settings, so nothing
changes there. The betty side (the `oauth2-proxy-netinv` gate) lives in the
podcasthost repo; see `docs/architecture.md`.

## Run

```bash
# on the Mac, start the agent API:
cd ../engine && python3 netinv.py serve        # http://127.0.0.1:8787

# the app:
flutter run -d macos        # or: flutter run -d <iphone>
```

Renaming a device or logging a battery change from the app needs the agent's
opt-in write path: `netinv serve --allow-write`. Without it the write returns
403 and the app says so rather than failing silently. Who may edit is the
agent's call: the app asks `GET /api/me` (`{"can_edit", "user"}`) on each
refresh and, when editing isn't allowed, hides the edit controls and shows
**View only** in the header. An older agent without `/api/me` is treated as
editable, and a write it refuses shows its reason. A refused write (403
`{"error", "view_only": true}`) shows the agent's message.

The tabs follow the web pages' order (Devices, Rooms, Tree, Batteries, People,
then Activity and Status), and the strip under the header is the tab's own
summary, as each web page has one.

The **Tree** tab branches every device by room, app, type or hub, and again by
a second one if you like (lights, then by app), as the web's `/tree` does.
Devices that connect through a hub sit under it; one that belongs on another
branch is in italics. Tap a chip on a device (an app, type, room or hub) for
everything there, and the undo arrow to go back; tap the device to open it.
The appliances Sense detects show here too (a ring instead of a status dot),
from the agent's `/api/board`; the **Sense appliances** chip hides them.

The **Batteries** tab lists battery devices worst first, with level, battery
type, last change and next expected change. Devices the agent began tracking
on its own this week are marked *new*; a raw Bluetooth id with no room says
*name it*. Each shows its name, room, type,
app and model ("Garage Door Lock · Garage · lock · Smart Life"). The list
groups by room, type or app, and filters as you type. Tap one for its history:
a chart of its level over time, every level reading, and its change log
(edit or delete entries). **Log change** records a replacement, charge,
check or note. **Edit details** sets a device's name, room and type (for a
Flume sensor or a Govee Bluetooth thermometer nothing names) or stops
tracking a plugged-in device.

The **Rooms** tab lists devices under each room (with its floor and an online
count), devices with no known room last, and searches names, types, apps, IPs
and MACs. Tap a device to change its name, room, type and app; each change is
the same write the web rooms board makes (`/api/rename`, `/api/room`,
`/api/type`, `/api/app`). The device sheet on the Devices tab shows the room,
type and app too, with the same **Edit**.

The **Activity** tab has three segments: **Alerts** (`/api/alerts`),
**Monitors** (each watched device's state, alerting ones first; they are set
up with `netinv monitor`) and **Events** (joins, departures and changes,
newest first). Its badge counts high-severity alerts plus alerting monitors.

## The interface

Built for taking in a whole subnet at a glance rather than for browsing, so it
is deliberately dense — 52px rows, a single-line control bar, and a stat strip
in place of a chrome-heavy app bar.

- **Stat strip** — devices / online / weak / unnamed, straight off `/api/summary`.
- **Category glyphs** — 18 device categories mapped to an icon in a tinted tile
  (plus a fallback), so the list is scannable without reading a word
  (`categoryIcon` in `theme.dart`). The tint derives from the category name, so
  a kind of device always looks the same.
- **Signal meter** — a four-bar meter coloured good / fair / weak beside the dBm
  reading and band. Wired devices show `—`.
- **Weak** devices get a red left edge; **offline** rows dim and carry a status
  tag; **unnamed** devices carry an `unnamed` tag so they are easy to hunt down.
- **Tabular figures** on IPs, MACs and dBm so the columns line up vertically.
- **Grouping** by band / category / status / signal, with collapsible headers
  showing per-group counts and average RSSI.
- Dark theme by default; a light theme is built and switchable via `themeMode`.

<p align="center">
  <img src="../assets/screenshots/app-device-detail.png" alt="Device detail and rename" width="820">
</p>

Tap any row for the detail sheet: the full record, a plain-language reading of
the signal ("Weak — likely cause of drops & failed DHCP"), and inline rename.

## Layout

```
lib/
├── main.dart      → view logic (group/sort/filter — unit-tested), screens
├── api.dart       → API client: host, reads and writes (WriteResult), /api/me
├── settings.dart  → saved host, recent hosts; drops passcodes older versions kept
├── auth.dart      → Microsoft sign-in: discovery, AppAuth, tokens in the Keychain, refresh
├── edit.dart      → error wording for refused writes, the View only note
├── board.dart     → Rooms tab, its section/search logic, the device edit sheet
├── activity.dart  → Activity tab: alerts, monitors, events
├── batteries.dart → Batteries tab, its grouping/filtering logic, log and details forms
├── theme.dart     → brand tokens, light/dark themes, category → icon/tint
└── widgets.dart   → BrandMark, SignalBars, StatPill, CategoryBadge
```

The pure view-logic functions at the top of `main.dart` (`viewRows`,
`passDevice`, `cmpDevice`, `grpKey`, `deviceName`, `ipNum`) are deliberately
top-level and widget-free so `test/view_logic_test.dart` can exercise them with
no running app and no network. Keep them that way.

The control bar switches to a stacked layout below 900px — the single-row
version overflows on a phone.

## Icons

App icons are generated from the same geometry as `BrandMark`, so the in-app
logo and the launcher icon cannot drift apart. After changing the mark, redraw
both sets — 7 macOS sizes (16→1024, alpha) and 15 iOS sizes (opaque, **no**
alpha, as the App Store requires) — and leave the filenames in each
`AppIcon.appiconset/Contents.json` unchanged.

## Signing

Uses Apple Developer team `VKUYJ3BS76`, bundle `com.aspl.net.netinventory`
(same account as the other apps). `flutter build macos/ios` compiles and
ad-hoc-signs from the CLI; for a team-signed + notarized build, open
`macos/Runner.xcworkspace` (or `ios/Runner.xcworkspace`) in Xcode once so
automatic signing registers the App ID.

## TestFlight

The App Store build defaults to `https://net.aspl.net`, so it works away
from home on first launch. Signing is manual: the team's Apple Distribution
certificate (in the Keychain) and the `netinventory App Store` profile,
which the App Store Connect API key can recreate (the key may not use
Apple's cloud-managed certificates, so automatic export fails). The key
comes from the environment (`ASC_KEY_ID`, `ASC_ISSUER_ID`, `ASC_KEY_FILE`)
and is never committed. Bump the build number each upload.

```bash
flutter build ipa --release --dart-define=NETINV_HOST=https://net.aspl.net --build-number=N
xcodebuild -exportArchive -archivePath build/ios/archive/Runner.xcarchive \
  -exportPath build/ios/ipa -exportOptionsPlist ios/ExportOptions.plist
cd ios && fastlane beta
```

(`flutter build ipa` archives fine and then fails its own export for want
of an Xcode account; the `xcodebuild -exportArchive` step is the one that
signs.) `fastlane beta` stops before uploading if App Store Connect already
has that build number. altool sometimes prints "UPLOAD SUCCEEDED" and
still ends with an error (a missing resume file); the lane then looks for
the build in App Store Connect for up to ten minutes and passes only if it
arrives. `Info.plist` declares `ITSAppUsesNonExemptEncryption = false`
(HTTPS only), so builds don't wait on the export-compliance question.

## Tests

```bash
flutter analyze
flutter test          # view logic, battery grouping, a build smoke test
NETINV_E2E=http://127.0.0.1:8787 flutter test test/api_e2e_test.dart   # opt-in, against a live agent
```

CI runs both on every push. The smoke test asserts the string `netinventory`
renders, so keep the wordmark a plain `Text` — wrapping it in `Text.rich` or
`RichText` makes `find.text` miss it.

## Screenshots

Point the engine at throwaway data before capturing anything — never publish a
shot of a real scan:

```bash
mkdir -p /tmp/demo && cp ../engine/devices.example.csv /tmp/demo/devices.csv
NETINV_HOME=/tmp/demo python3 ../engine/netinv.py serve
```

`screencapture` cannot grab the native macOS window without Screen Recording
permission; `flutter build web` in a scratch copy and shooting that in a browser
is the reliable route. For iPhone shots, build for the simulator against the
demo agent and open on a given tab (0 Devices, 1 Rooms, 2 Batteries,
3 Activity), then `xcrun simctl io booted screenshot shot.png`:

```bash
flutter build ios --simulator --debug \
  --dart-define=NETINV_HOST=http://127.0.0.1:8799 --dart-define=NETINV_TAB=1
```

## Requirements

- Flutter 3.41+
- macOS entitlements: `app-sandbox` + `network.client`
- iOS 15+: `NSAllowsLocalNetworking` + Local Network usage (set in Info.plist)
