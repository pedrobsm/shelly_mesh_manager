# Shelly Mesh Manager

Self-hosted web app that discovers Shelly devices on your LAN and visualizes the
automation mesh their HTTP action URLs create, as an interactive graph.

**Phase 1 (this release) is read-only:** discovery, inventory, graph. No writes
are ever sent to a device. Editing arrives in Phase 2 (see `docs/SPEC.md`).

![demo network](docs/demo.png)

## Quick start

```bash
make demo    # docker compose --profile demo up  → http://localhost:8099
```

Demo mode seeds a fixture network and performs **no network I/O at all**, so the
UI is verifiable even with zero devices reachable. To scan your real LAN:

```bash
make up      # docker compose up
```

Then open `http://<docker-host>:8099`.

| target | what it does |
|---|---|
| `make dev` | backend on `:8099` with `DEMO_MODE=true`, Vite dev server on `:5173` proxying `/api` |
| `make build` | `docker compose build` |
| `make demo` | `docker compose --profile demo up` (`DEMO_MODE=true`) |
| `make up` | `docker compose up` (real scan) |
| `make test` | backend pytest suite + frontend typecheck |

`make dev` needs Python 3.12 and Node 20+; it creates `backend/.venv` and installs
`frontend/node_modules` on first run.

## Configuration (environment variables only)

| Var | Default | Purpose |
|---|---|---|
| `PORT` | `8099` | HTTP port |
| `SCAN_SUBNET` | *(empty)* | CIDR for the range-scan fallback, e.g. `192.168.1.0/24` |
| `SCAN_INTERVAL_MIN` | `15` | periodic re-scan in minutes; `0` disables |
| `DEMO_MODE` | `false` | serve the fixture network, no network I/O |
| `HTTP_TIMEOUT_S` | `3` | per-device request timeout |

`DATA_DIR` (default `/data`) additionally exists as a development convenience so
`make dev` can keep its database in `./data`; in the container it stays `/data`.

## Networking: mDNS vs. range scan

`docker-compose.yml` runs the live service with `network_mode: host` because mDNS
(`_http._tcp.local.` / `_shelly._tcp.local.`) does not cross Docker's bridge
network.

**If host networking is unavailable** — Docker Desktop on macOS/Windows, rootless
Docker, some NAS platforms — mDNS discovery will find nothing. In that case use
the range-scan fallback:

1. Remove `network_mode: host` from the `app` service and publish the port
   instead (`ports: ["8099:8099"]`).
2. Set `SCAN_SUBNET` to the subnet your Shellys live on, e.g.:

```yaml
environment:
  SCAN_SUBNET: "192.168.1.0/24"
```

Every address in that CIDR is tried on port 80, 256 at a time, for up to
`HTTP_TIMEOUT_S`; the ones that answer are then read, 16 at a time. This runs
alongside the 10 s mDNS browse, so a /24 takes about 11 s in all.

## Data & security

State lives in `/data` (mounted from `./data`), a single SQLite file `mesh.db`:
inventory, action slots and URLs, derived edges, node positions, per-scan config
snapshots (last 10 per device), and device credentials. Snapshots of Gen2/3 devices
include the code of their scripts and their stored values, with any key or password
you put in there.

**Device credentials are stored in plain text in `/data`.** `/data` is the trust
boundary — protect it like a password file. The UI itself has no authentication;
do not expose the port to an untrusted network.

## Bulk settings

*Bulk settings* in the toolbar sets the same values on many devices at once: power-on state, auto-on and
auto-off timers, time zone and location, MQTT, and the names of devices and relays.

1. Choose the devices, then tick only what should change.
2. The preview reads every device and lists each change, plus everything it will skip and why. Nothing is
   written until you press *Apply*.
3. Each device is written, read back and compared. One that fails does not stop the others, and one that
   changed since the preview is left alone.
4. *Revert* previews and restores the old values. It works until the page is reloaded or the app restarts.

MQTT settings need a restart, which happens only if you tick the option. The MQTT password is sent to the
devices but never stored, logged or shown.

## Removing a device

An offline device has a *Remove…* button in its panel. The app then forgets it: actions, position, stored
password and saved configurations. The dialog first lists every action on other devices that still calls it;
those stay as they are and show as red edges. Nothing is sent to any device, and a removed device that comes
back is found again by a full scan.

## Replacing a device

*Replace device* moves the configuration of a device to the one that takes its place: Gen1 to Gen1, Gen2/3 to
Gen2/3, or Gen1 to Gen2/3. In the last case settings, actions, URLs and weekly schedules are translated, and the preview
lists everything that has no counterpart. The old device may be dead, because its last saved configuration is used.
Put the new one on the Wi-Fi with Shelly's own app first, then run a full scan.

1. **Devices** — the old one and the new one. A different saved configuration can be chosen by date.
2. **Address** — the new device either takes over the old one's fixed address, so that nothing else has to
   change, or keeps its own, and then every Shelly action that calls the old address is changed. An address that
   something still answers at is never taken.
3. **Preview** — every change on every device, what is *not* copied and why, and what is left for you to do.
   Nothing has been written yet.
4. **Result** — each value is read back from the device. If anything fails on the new device, no other device is
   touched; *Try again* continues where it stopped, *Try again without what failed* accepts the gap.

*Roll back…* puts the new device and the changed actions back as they were. It stays available after a restart of
the app, in the list of earlier replacements. The old device keeps its history and is hidden from the graph
unless *Show replaced devices* is on.

Never copied: passwords (device, Wi-Fi, PIN; the MQTT password can be typed in), firmware and roller calibration.
Home Assistant keeps its own references to the old address, which this app cannot see.

## Repairing links

The app remembers which device had which address. The *dangling* badge in the toolbar opens the actions that call
the wrong one:

- **Broken** — the device moved, or was replaced. The app proposes the same action with its new address.
- **Suspicious** — the address belongs to another device now. You choose which of the two is meant, or say that it is
  right as it is.
- **Unknown** — there is no proposal; *Open action* lets you build it again.

Nothing is written before you have seen the preview. The history starts with the first run of this version.

## Backup and restore

*Backup* in the toolbar downloads everything the app knows as one file: devices, actions, saved configurations,
positions and address history. Passwords of the devices are left out unless you tick them; the file then holds them
in plain text. Keys inside a script, a stored value or an action's URL are always in the file.

The same screen loads such a file, either adding what is missing or replacing everything. Nothing is sent to a
device, a damaged file changes nothing, and a copy of what was there is saved first. The app also saves a copy by
itself once a day when something changed. These copies are in `data/backups`: the last 7, without passwords.

*Restore…* in the panel of a device writes one of its own saved configurations back, for example after a factory
reset. Put the device on the Wi-Fi with Shelly's own app first, then run a full scan. The preview lists every change
and what is left for you to do; the address of the device is not touched.

## How the graph is built

- **Nodes** — one per discovered device; plus one external node per non-Shelly URL
  host (HA webhook hosts are labelled "Home Assistant"), plus a ghost
  "unknown Shelly" node for Shelly-looking URLs whose host is not inventoried.
- **Input ports** (left) are the device's controllable channels (relay / roller /
  cover / light / white). Always visible.
- **Output ports** (right) are action slots, labelled with their event source
  (`SW1 · button on`, `Relay 0 · output off`, `Roller · stopped`). Visible when the
  slot is enabled and has at least one URL; "Show inactive actions" reveals the
  rest, dimmed.
- **Edges** — one per action URL, labelled with the normalized command
  (`on`, `off · 30s`, `open · 50%`, `set · b=80`, `?` when unparsed) and styled by
  status: solid = ok, dashed = disabled, red = dangling, amber dotted = unparsed.
- **Edge routing** — the toolbar's *Edges* selector switches between **Direct**
  (one curve per connection, fanned apart where several leave the same port) and
  **Orthogonal** (a wiring-diagram look: every connection gets its own vertical
  channel). Both draw each connection separately; neither bundles edges into a
  shared trunk.
- **Labels** — *Always show labels* off draws a command label only while the
  pointer is on its edge (the selected edge keeps its label), which clears most
  of the clutter on a busy network.
- **Positions** — *Save positions* controls whether dragging a node writes to
  `node_layout`. On (the default) positions survive a restart; off lets you
  rearrange the canvas without committing anything.
- **Re-scan one device** — selecting a node opens its drawer, which has a
  *Re-scan device* button: it re-reads just that device and rebuilds the edges,
  instead of waiting for a scan of the whole network.
- **Two scan buttons** — *Full Scan* discovers devices (mDNS, or the range scan
  when `SCAN_SUBNET` is set) and then reads everything it finds; *Scan* skips
  discovery and re-reads only the devices already in the inventory, which is much
  faster on a large subnet. It is disabled until a full scan has found something.
- **Editing an action from the drawer** — the action rows in a device's drawer are
  clickable: each one opens the slot editor for that slot, so adding, changing or
  removing a URL does not depend on hitting the small port marker on the node.
  *Edit* on a URL reopens the form with its current values filled in.

The view toggles are remembered per browser in `localStorage`; the server keeps
only the node positions.

Full semantics: `docs/SPEC.md` §1–§3.

## API

Phase 1 (read-only):

```
GET  /api/health                      → {status, version, demo}
POST /api/scan?scope=full|known       → {scan_id}   (409 while a scan runs)
                                        full (default) discovers; known re-reads the inventory only
GET  /api/scan/{id}                   → {status, found, errors[]}
GET  /api/devices                     → Device[] (channels + slots + urls nested)
GET  /api/devices/{id}                → full detail incl. raw_info
POST /api/devices/{id}/credentials    → {ok}; body {username, password}; re-probes
POST /api/devices/{id}/rescan         → {ok, online, error}; re-reads one device (409 while a scan runs)
GET  /api/graph                       → Graph {nodes, edges}
PUT  /api/layout                      → {ok}; body [{node_id, x, y}]
```

Phase 2, in progress — the guided action builder (§5.1). The server generates
every Shelly-target URL; the client never composes one:

```
GET  /api/slots/{slot_id}             → slot detail, each URL with its parse result
PUT  /api/slots/{slot_id}             → writes the slot to its device, verifies, returns it
                                        body {enabled, urls: UrlSpec[], expect_revision?,
                                              confirm_delete?}
POST /api/url/build                   → {url, command, params, summary}
                                        body {target_device_id, channel_id, command, params}
POST /api/url/parse                   → the resolver's reading of one raw URL
POST /api/url/test                    → {status_code, elapsed_ms, body_snippet}; fires the URL
GET/PUT /api/settings                 → {ha_base_url}
```

A `UrlSpec` is `{kind: 'built', target_device_id, channel_id, command, params}`,
`{kind: 'ha_webhook', webhook_id}` or `{kind: 'raw_external', url}`. The last is
refused when its host is an inventoried device: Shelly-target URLs are built by
the server, and that rule is enforced at the API, not only in the form.

**Writes are verified.** Every slot write is followed by a re-read of the device
and a field-by-field comparison; a mismatch is an error carrying both states,
never a quiet success. One write at a time per device, offline devices are
refused, and every attempt — including the failures — lands in `audit_log`. In
demo mode writes change the fixture database only and are recorded as
`simulated`.

Each channel in `GET /api/devices` carries the commands the builder can emit for
it, with their parameters, so the form can only offer what the generator
supports.

Replacing a device (each plan is applied with `POST /api/config/apply`):

```
GET  /api/devices/{id}/snapshots      → saved configurations: date and what differs, never the content
POST /api/replace/plan                → a plan; body {old_id, new_id, snapshot_id?, address: takeover|keep, mqtt_pass?, accept?}
GET  /api/replacements                → earlier replacements
POST /api/replacements/{id}/rollback  → a plan that undoes one
GET  /api/graph?replaced=1            → the graph with replaced devices
```

Repairing links:

```
GET  /api/links/repairs               → {broken[], suspicious[], unknown[]}
POST /api/links/plan                  → a plan; body {repairs: [{url_id, target_device_id}]}
POST /api/links/keep                  → {url_id}: a suspicious action is right as it is
```

Backup and restore:

```
GET  /api/backup?credentials=0|1      → the file
POST /api/backup/import?mode=replace|merge → the file as an application/json body, at most 50 MB
POST /api/restore/plan                → a plan; body {device_id, snapshot_id, mqtt_pass?, accept?}
```

## Repository layout

```
backend/app/   main.py, config.py, db.py, models.py,
               discovery/ (mdns.py, range_scan.py), adapters/ (base.py, gen1.py, gen2.py),
               resolver.py, graph.py, api.py, demo_fixtures.py, demo_lan.py,
               slots.py, catalogue.py, bulk.py, transfer.py, translate.py, replace.py, links.py, backup.py
frontend/src/  api.ts, graph/ (GraphView.tsx, nodeRenderer.ts, styles.ts),
               components/ (DeviceDrawer.tsx, EdgePopover.tsx, Toolbar.tsx, SlotEditor.tsx,
               BulkConfig.tsx, ReplaceWizard.tsx, RepairLinks.tsx,
               RestoreDevice.tsx, BackupPanel.tsx, changes.tsx)
Dockerfile · docker-compose.yml · Makefile · README.md
```
