# Home device standard

One list of every smart-home device: which room it is in, what it is, and the
one name it has in every app. Home Assistant, SmartThings, Google Home, Alexa,
Apple Home and Smart Life are set up *from* this list, never edited first.

netinventory finds the devices (`devices.csv`, keyed by MAC). This standard adds
the layer on top: rooms, types and the canonical name.

## The registry

Two semicolon-separated files in the engine's data directory, next to
`devices.csv`. Both hold real household data, so both are git-ignored; the
`*.example.csv` files show the format with fictional devices.

**`rooms.csv`**: one row per room.

| Column | Rule | Example |
|---|---|---|
| `Room` | Title Case, unique, the word you would say aloud | `Family Room` |
| `Floor` | `Upstairs`, `Downstairs` or `Outside` (add one only if the house needs it) | `Downstairs` |
| `Aliases` | Other names people use, comma-separated (for voice apps) | `Den, TV Room` |

**`home.csv`**: one row per physical device that a person controls or watches.

| Column | Rule | Example |
|---|---|---|
| `Device` | The `Device` name in `devices.csv` (the join key; blank for devices with no network presence, e.g. Zigbee bulbs) | `Kasa Smart Switch (HS200) 2` |
| `Room` | A `Room` from `rooms.csv` (where it physically is) | `Family Room` |
| `Type` | One value from the type list below | `switch` |
| `Name` | The canonical name; see the naming rules | `Family Room Ceiling Light` |
| `Description` | Brand, model and what it controls (no semicolons). Brands live here, never in `Name` | `Kasa HS200 wall switch, 4 recessed cans` |
| `Native` | The app that manages it (its own cloud): a key from the app list below, or `none` for a device no app manages. Blank means "guess": the vendor cloud that reports it, else its name, hostname and vendor | `kasa` |
| `Expose` | Where it should appear, comma-separated: `ha`, `google`, `alexa`, `apple`, `smartthings` | `ha, google, alexa` |
| `AppNames` | For a device with no `Device` only: what each app calls it, `app=name; app=name`. Devices with a MAC keep theirs in `devices.csv` (`AppNames`), refreshed on every cloud run. The room board shows an app's name only where it differs from `Name` | `govee=H5054_A00A_Washer` |
| `Via` | Optional. The `Device` of the hub a device connects or pairs through. Each linked device keeps its own `Room`. With a blank `Device` (no MAC or IP of its own) the room board shows the hub's status, and the hub's IP only as the hub's; a device with its own MAC (a Blink camera on Wi-Fi, paired to a sync module) keeps its own | `Govee Hub (H5054 sensors)` |
| `Protocol` | Optional. How it talks to its hub: `zigbee`, `z-wave`, `thread`, `bluetooth`, `wifi`, `ethernet`, `rf` (433/900 MHz) or `proprietary`. Set it, the hub, and new devices with no MAC from a device's card (web) or sheet (app) | `zigbee` |

Devices that nobody controls (phones, laptops, the NAS, the router) stay in
`devices.csv` only. They need no room or type.

## Naming rules

1. **Room first, then the thing:** `Kitchen Ceiling Light`, `Driveway Camera`,
   `Landing Thermostat`. The name must start with the room (or one of its
   aliases).
2. **Say what it does, not what it is made by:** `Family Room Lamp`, not
   `Kasa Smart Plug (HS103) 2`. No brand, model number or brackets.
3. **Tell twins apart by position, not number:** `Garage Door Left` /
   `Garage Door Right`, `Patio Light Front` / `Patio Light Back`.
4. **A plug is named after what is plugged into it:** `Living Room Christmas
   Tree`, not `Living Room Plug`.
5. **Unique across the house**, Title Case, letters, digits and spaces only, at
   most 30 characters (Alexa and Google truncate long names).
6. **Avoid words the voice apps reserve:** do not name a device `Alexa`,
   `Google`, `Echo`, `Group`, `Scene`, `All` or `Everything`.

Because every app also knows the room, the room word does not have to be said
aloud in the room itself: "turn on the ceiling light" works on the kitchen
speaker.

## Types

Each type maps to what each app expects. Infrastructure types are never
exposed to voice apps (`netinv home check` enforces it).

| Type | Home Assistant | Google Home | Alexa | Apple Home |
|---|---|---|---|---|
| `light` | light | Light | Light | Lightbulb |
| `switch` | switch / light | Switch | Switch | Switch |
| `plug` | switch | Outlet | Plug | Outlet |
| `fan` | fan | Fan | Fan | Fan |
| `blind` | cover | Blinds | Blinds | Window Covering |
| `garage_door` | cover | Garage | Garage Door | Garage Door |
| `lock` | lock | Lock | Smart Lock | Lock |
| `thermostat` | climate | Thermostat | Thermostat | Thermostat |
| `camera` | camera | Camera | Camera | Camera |
| `doorbell` | camera / event | Doorbell | Doorbell | Doorbell |
| `sensor` | sensor / binary_sensor | Sensor | Contact / Motion sensor | Sensor |
| `speaker` | media_player | Speaker | Echo / Speaker | Speaker |
| `tv` | media_player | TV | TV | Television |
| `media_player` | media_player | Set-top / Streaming box | Streaming device | (not supported) |
| `sprinkler` | valve / switch | Sprinkler | (switch) | Irrigation |
| `pool` | sensor / switch | (sensor) | (sensor) | (sensor) |
| `energy` | sensor | (not exposed) | (not exposed) | (not exposed) |
| `appliance` | switch | (by device) | (by device) | (by device) |
| `hub` | (infrastructure) | | | |
| `network` | (infrastructure) | | | |

These are the built-in types. Types added on the room board (see
[Editing the lists](#editing-the-lists)) have no mapping above: say in the
device's `Description` what each app should treat it as.

## Apps

The apps that manage devices start as `APP_CATALOG` in `engine/home.py`: a key
(what `Native` holds), a label, the app's management portal and a match
pattern. The built-in list is below; see [Editing the lists](#editing-the-lists)
to change it. The room
board's **By app** tab has a column for each, with the portal one click away
in its header. Gear managed on the LAN (Onkyo, ASUS, OBi) has no cloud portal;
its cards link to the device's own page instead.

| Key | App | Key | App |
|---|---|---|---|
| `alexa` | Amazon Alexa | `myq` | myQ |
| `apple` | Apple | `obihai` | Obihai OBi (local) |
| `asus` | ASUS (local) | `onkyo` | Onkyo (local) |
| `bhyve` | Orbit B-hyve | `petcube` | Petcube |
| `blink` | Blink | `qnap` | QNAP |
| `ecobee` | ecobee | `roku` | Roku |
| `epson` | Epson Connect | `sense` | Sense |
| `feit` | Feit Electric | `smartlife` | Smart Life (Tuya) |
| `flume` | Flume | `smartthings` | Samsung SmartThings |
| `foscam` | Foscam | `solaredge` | SolarEdge |
| `google` | Google Home | `tesla` | Tesla |
| `govee` | Govee | `utec` | U-tec (U-Bolt) |
| `ha` | Home Assistant | `wansview` | Wansview |
| `harmony` | Logitech Harmony | `waterguru` | WaterGuru |
| `hue` | Philips Hue | `wemo` | Wemo |
| `iaqualink` | iAqualink | `wyze` | Wyze |
| `kasa` | Kasa (TP-Link) | `xfinity` | Xfinity |
| `lg` | LG ThinQ | | |

A device sits in its own app's column and in every app that reports it (a
Kasa plug also shows under Home Assistant). Where its app is only a guess the
card says so; drag it to the right column, or right-click > App, to set
`Native`. Every tab filters by room, type and app (the filters are kept per
browser, and `/rooms?type=camera&app=blink#room` links to a filtered view). The **Tree** page (`/tree`) shows the same devices
as branches by room, app, type or hub, with linked devices under their hub.

## Editing the lists

Rooms, types and apps can each be added, edited and deleted on the room board
(`netinv serve --allow-write`, `/rooms`), on their own tab:

- **Add**: type a name in the box at the top right and press **+ Room**,
  **+ Type** or **+ App**. A new app opens its edit form, for the portal and
  match.
- **Edit**: click ✎ in a column's header, or right-click the header.
  - Room: name, `Floor`, `Aliases`. A new name keeps the old one as an alias.
  - Type: name (stored lower_case, `pool_pump`) and whether it is
    infrastructure. Devices of a renamed type follow it; an `Expose` still at
    the type's default follows the infrastructure setting.
  - App: name, portal (`https://…`, `local`, or blank) and match (a regular
    expression run on name, hostname and vendor; blank means never guessed).
    The key does not change, since `Native` and the cloud connectors use it.
- **Delete**: right-click the header. A room's or a type's devices move to
  another one you pick, or to Unassigned / `TODO`. An app's devices go back
  to a guess.

The board's edits live in `rooms.csv`, `types.csv` and `apps.csv` (all
git-ignored). Until `types.csv` or `apps.csv` exists, the built-in list is
used; the first edit writes the whole list there. A new app goes first in
match order, so a brand beats the parent company an older app matches on
(Ring before Amazon); the board shows apps by name. `netinv home check`
validates against `types.csv` too.

## What each app gets, and how

| App | Room | Name | How it is set |
|---|---|---|---|
| Home Assistant | Area (with floor) | Device name | Written from the registry through the HA API (the hub for everything else) |
| SmartThings | Room | Device label | Written through the SmartThings API |
| Google Home | Room | Name | Devices exposed through HA: sent by HA's Google Assistant integration, with the HA area as the room. Native Google/Nest devices: by hand, from the checklist |
| Alexa | Group | Name | Name comes through HA's Alexa skill. Groups are always set by hand, from the checklist |
| Apple Home | Room | Name | Name comes through HA's HomeKit Bridge. The room is chosen when pairing, from the checklist |
| Smart Life (Tuya) | Room | Name | Name: `netinv home push --to tuya`. Room: the Smart Life app, from the checklist (the room API is read-only here) |
| Kasa | — | Device name | `netinv home push --to kasa`, over the LAN (no account). Kasa has no rooms |

Rule: **expose a device to Google, Alexa and Apple through Home Assistant
where it can be, not through the vendor's own skill as well.** Linking both
makes duplicate devices with different names. A vendor's own skill is used only
for a device HA cannot control.

## The process

1. `netinv update --scan --cloud`: find devices and name them in `devices.csv`.
2. `netinv home rooms --from tuya` (optional): add the Smart Life app's rooms to
   `rooms.csv` (new rows only, Floor `TODO`) and record which room each Tuya
   device is in (`app_rooms.csv`, git-ignored). When renaming an imported room,
   keep the app's name in `Aliases` so its devices still map. Alexa and Google
   have no API for their rooms; add those by hand.
3. `netinv home draft`: add every named but unclassified device to `home.csv`
   with a guessed room and type (`TODO` where it cannot guess). A room in the
   device's name wins; otherwise its Tuya room is used. (Smart Life files
   unsorted devices under its first room, so treat Tuya rooms as a hint.)
4. Edit `rooms.csv` and `home.csv` in a spreadsheet: fix rooms, write names.
   For rooms, `netinv serve --allow-write` and open `/rooms`: every named
   device (cameras, hubs and computers included) is a card; drag it onto a
   room, or right-click > Move to. Unplaced devices sit in Unassigned.
   Right-click > Rename… sets one name in `devices.csv`, `home.csv` (Device and
   Name) and `app_rooms.csv` at once, and lists any rule above it breaks.
   Rooms, types and apps themselves are edited from their column headers; see
   [Editing the lists](#editing-the-lists).
5. `netinv home check`: validate against the rules above. Fix until it passes.
6. Push to each app (Home Assistant first), then re-check drift after any
   change made inside an app. `netinv home push --to tuya|kasa --dry-run`
   lists every device whose app name differs from its home.csv `Name`; drop
   `--dry-run` to rename them, or add `--device "<name>"` for one. Only a
   `Name` you set is pushed (a board rename sets it); a device with no `Name`
   keeps its app name, so a generic inventory name never overwrites a good one.
   Tuya devices are matched by the id `home rooms` records (re-run it if
   `app_rooms.csv` predates ids); Kasa devices by MAC, found on the LAN.
