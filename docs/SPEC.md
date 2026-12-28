# Shelly Mesh Manager — Build Spec v2

Self-hosted web app (Docker) that discovers Shelly devices on the LAN, visualizes the automation mesh created by their HTTP action URLs as an interactive graph, and (in later phases) edits actions and applies bulk configuration. Designed for later repackaging as a Home Assistant add-on (Ingress-safe: all paths relative, config via env vars, state in `/data`).

**Environment:** 15–40 devices, static IPs / DHCP reservations. Generations: Gen1 (2.5, 1PM, …), Gen2 Plus, Gen3. Device-to-device automation is HTTP action URLs only. Auth: Basic (Gen1), digest (Gen2/3).

---

## 1. Graph semantics (normative)

### 1.1 Node types
- **Shelly node** — one per discovered device. Header: name, model, IP, generation badge, online/offline dot.
- **External node** — one per distinct URL host that is *not* an inventoried Shelly. Groups all URLs to that host. Classification by path:
  - `/api/webhook/{id}` → labeled **"Home Assistant — webhook {id}"** (one port per webhook id).
  - anything else → **"External — {host}"** (one port per distinct path).
- **Unknown-Shelly node** — a URL host that *looks like* a Shelly (path matches Shelly command patterns) but isn't in the inventory → rendered as a ghost Shelly node and every edge into it flagged `dangling`.

### 1.2 Ports
- **Input ports (left side): the device's controllable channels.** One port per relay / roller / light / white channel (e.g., Shelly 2.5 in relay mode → 2 input ports; in roller mode → 1). **Always visible**, even with no inbound edges. Note: these are the *relay/cover channels* other devices call — not the physical SW terminals. Physical inputs surface as the *event source* of actions (below).
- **Output ports (right side): action slots.** One port per action slot, labeled with its event source, e.g. `SW1 · button on`, `Relay 0 · output off`, `Roller · stopped`. **Visible by default only when the slot is enabled AND has ≥1 URL.** A view toggle ("Show inactive actions") reveals disabled or empty slots, rendered dimmed. Rationale: a disabled action is a common root cause when an automation stops working; it must be findable, just not cluttering the default view.

### 1.3 Edges
- One edge per action URL: from the source device's action port to the target's input port (or external port).
- **Every edge is labeled with the normalized command**: `on`, `off`, `toggle`, `open`, `close`, `stop`, `set`, `dim up`, `dim down`, `dim stop`, or `other` — with suffixes when parameters exist, e.g. `on · 30s` (timer), `open · 50%` (duration/position), `set · b=80` (brightness), `dim up · 25%` (step).
- Edges to an **external** target carry no Shelly command, so they are labeled by what they call instead: `webhook` for an HA webhook, otherwise the URL path (truncated). Without this a device that fans a dozen webhooks at one host draws a dozen identical `other` edges.
  - A path alone is often not enough — fifteen actions can post to the same `/webhook` and differ only in the query. So when the URL has a query, the label appends its **first value**, cut at the first `?`, `&`, `/`, `,` or `;` and truncated: `/webhook?data=btn_on_url?0?192.168.1.11` → `/webhook · btn_on_url`. One token, taken generically, is enough to tell such edges apart; the raw URL stays in the edge popover.
- Edge status → styling:
  - `ok` — solid line.
  - `disabled` — dashed, dimmed (only rendered when "Show inactive" is on).
  - `dangling` — red: host not found in inventory and not reachable, or parsed channel doesn't exist on the target.
  - `unparsed` — amber dotted: URL host resolved to a device but the path/command was not recognized; label `?`, raw URL in tooltip.
- Self-loops and cross-device cycles get a cycle badge on the participating nodes.

### 1.4 Interaction (Phase 1 = read-only)
- Auto-layout left→right (dagre), manual node repositioning persisted server-side.
- Click node → detail drawer (all channels, all action slots with raw URLs, firmware, links to device web UI).
- Click edge → raw URL, source event, parse result.
- Select node → highlight full upstream/downstream chain.
- Search/filter by name, IP, model, generation; toggle for external nodes; toggle for inactive actions.

---

## 2. Data model

SQLite in `/data/mesh.db`. IDs: device primary key is the stable Shelly device id (MAC-derived), never the IP.

```sql
CREATE TABLE devices (
  id            TEXT PRIMARY KEY,          -- e.g. 'shelly25-A4CF12F45B10' / Gen2 device id
  ip            TEXT NOT NULL UNIQUE,
  gen           INTEGER NOT NULL,          -- 1, 2, 3
  model         TEXT NOT NULL,             -- 'SHSW-25', 'SNSW-001P16EU', ...
  name          TEXT,
  fw_version    TEXT,
  profile       TEXT,                      -- 'relay' | 'roller' | 'cover' | 'light' | NULL
  auth_required INTEGER NOT NULL DEFAULT 0,
  online        INTEGER NOT NULL DEFAULT 1,
  first_seen    TEXT NOT NULL,             -- ISO 8601
  last_seen     TEXT NOT NULL,
  raw_info      TEXT                       -- JSON dump of /shelly | Shelly.GetDeviceInfo
);

CREATE TABLE channels (                    -- input ports of the graph
  id         TEXT PRIMARY KEY,             -- '{device_id}:relay:0'
  device_id  TEXT NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
  kind       TEXT NOT NULL,                -- 'relay'|'roller'|'cover'|'light'|'white'|'rgbw'|'rgb'
  idx        INTEGER NOT NULL,
  name       TEXT,
  UNIQUE(device_id, kind, idx)
);

CREATE TABLE action_slots (                -- output ports of the graph
  id           TEXT PRIMARY KEY,           -- '{device_id}:act:{gen1_key}:{idx}' or '{device_id}:hook:{hook_id}'
  device_id    TEXT NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
  source_kind  TEXT NOT NULL,              -- 'input'|'relay'|'roller'|'cover'|'light'|'sensor'
  source_idx   INTEGER NOT NULL,
  event        TEXT NOT NULL,              -- normalized: 'btn_on','btn_off','longpush','shortpush',
                                           -- 'out_on','out_off','roller_open','roller_close','roller_stop', ...
  native_key   TEXT NOT NULL,              -- Gen1 action key ('btn_on_url') or Gen2 event ('input.toggle_on') + hook id
  enabled      INTEGER NOT NULL DEFAULT 0,
  name         TEXT                        -- Gen2 webhook name, if any
);

CREATE TABLE action_urls (
  id         TEXT PRIMARY KEY,             -- '{slot_id}#0'
  slot_id    TEXT NOT NULL REFERENCES action_slots(id) ON DELETE CASCADE,
  position   INTEGER NOT NULL,
  raw_url    TEXT NOT NULL
);

CREATE TABLE edges (                       -- derived cache; rebuilt after every scan
  id                TEXT PRIMARY KEY,      -- = action_urls.id
  action_url_id     TEXT NOT NULL REFERENCES action_urls(id) ON DELETE CASCADE,
  src_slot_id       TEXT NOT NULL,
  target_type       TEXT NOT NULL,         -- 'device'|'external'|'unknown_shelly'
  target_device_id  TEXT,                  -- when target_type='device'
  target_channel_id TEXT,
  external_host     TEXT,                  -- when external/unknown
  external_path     TEXT,
  command           TEXT NOT NULL,         -- 'on'|'off'|'toggle'|'open'|'close'|'stop'|'set'
                                         -- |'dim_up'|'dim_down'|'dim_stop'|'other'
  params            TEXT,                  -- JSON: {"timer":30} / {"brightness":80} / {"duration":5}
  status            TEXT NOT NULL          -- 'ok'|'disabled'|'dangling'|'unparsed'
);

CREATE TABLE credentials (
  device_id TEXT PRIMARY KEY REFERENCES devices(id) ON DELETE CASCADE,
  username  TEXT NOT NULL,
  password  TEXT NOT NULL                  -- /data is the trust boundary; document this
);

CREATE TABLE config_snapshots (            -- captured on every successful scan; feeds device replacement
  id         TEXT PRIMARY KEY,
  device_id  TEXT NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
  taken_at   TEXT NOT NULL,
  config     TEXT NOT NULL                 -- JSON: full /settings + /settings/actions (Gen1)
                                           --       or GetConfig + Webhook.List (Gen2/3)
);

CREATE TABLE scan_runs (
  id         TEXT PRIMARY KEY,
  started_at TEXT NOT NULL,
  ended_at   TEXT,
  method     TEXT NOT NULL,                -- 'mdns'|'range'|'demo'
  found      INTEGER DEFAULT 0,
  errors     TEXT                          -- JSON array
);

CREATE TABLE audit_log (                   -- every write to a physical device (Phase 2+)
  id        TEXT PRIMARY KEY,
  ts        TEXT NOT NULL,
  device_id TEXT NOT NULL,
  action    TEXT NOT NULL,                 -- 'slot_update'|'webhook_create'|...
  payload   TEXT NOT NULL,                 -- JSON of what was sent
  result    TEXT NOT NULL                  -- 'verified'|'failed:{reason}'
);

CREATE TABLE node_layout (
  node_id TEXT PRIMARY KEY,               -- device id or 'ext:{host}'
  x REAL NOT NULL, y REAL NOT NULL
);
```

### Graph API payload (frontend contract)

```typescript
type Graph = { nodes: Node[]; edges: Edge[] };

type Node = {
  id: string;
  type: 'shelly' | 'external' | 'unknown_shelly';
  label: string;                     // name or 'HA — webhook xyz'
  model?: string; ip?: string; gen?: 1 | 2 | 3;
  online?: boolean;
  inputs: Port[];                    // channels — always present
  outputs: Port[];                   // action slots — includes inactive; UI filters
  position?: { x: number; y: number };
};

type Port = {
  id: string;
  label: string;                     // 'Relay 0' | 'SW1 · button on'
  kind: string;
  active?: boolean;                  // outputs only: enabled && urls>0
};

type Edge = {
  id: string;
  source: string; sourcePort: string;
  target: string; targetPort: string;
  command: string;                   // rendered as the edge label
  params?: Record<string, number | string>;
  status: 'ok' | 'disabled' | 'dangling' | 'unparsed';
  rawUrl: string;
};
```

---

## 3. Phase 1 — detailed build plan (read-only: discovery + inventory + graph)

**Goal:** `docker compose up` → open browser → see the mesh. Must work first try; a built-in demo mode guarantees a verifiable UI even with zero devices reachable.

### 3.1 Stack (pinned — do not substitute)
- **Backend:** Python 3.12, FastAPI 0.115.x, uvicorn 0.30.x, httpx 0.27.x (with `httpx`'s `DigestAuth` for Gen2/3), zeroconf 0.132.x, aiosqlite 0.20.x.
- **Frontend:** React 18 + TypeScript + Vite 5, Cytoscape.js 3.30.x + `cytoscape-dagre`. Build output served **statically by FastAPI** (single origin — no CORS, no proxy config, one container).
- **Container:** multi-stage Dockerfile (node:20-alpine build → python:3.12-slim runtime). `docker-compose.yml` with `network_mode: host` (required for mDNS) and `./data:/data`. README must state the fallback for environments without host networking: set `SCAN_SUBNET` and use range scan.

### 3.2 Configuration (env vars only)
| Var | Default | Purpose |
|---|---|---|
| `PORT` | `8099` | HTTP port |
| `SCAN_SUBNET` | *(empty)* | CIDR for range scan fallback, e.g. `192.168.1.0/24` |
| `SCAN_INTERVAL_MIN` | `15` | periodic re-scan; `0` disables |
| `DEMO_MODE` | `false` | serve fixture network, no network I/O |
| `HTTP_TIMEOUT_S` | `3` | per-device request timeout |

### 3.3 Repository layout
```
backend/app/ main.py, config.py, db.py, models.py,
             discovery/ (mdns.py, range_scan.py),
             adapters/ (base.py, gen1.py, gen2.py),
             resolver.py, graph.py, api.py, demo_fixtures.py
frontend/src/ api.ts, graph/ (GraphView.tsx, nodeRenderer.ts, styles.ts),
              components/ (DeviceDrawer.tsx, EdgePopover.tsx, Toolbar.tsx)
Dockerfile · docker-compose.yml · Makefile · README.md
```

### 3.4 Discovery algorithm (exact)
1. mDNS browse `_http._tcp.local.` and `_shelly._tcp.local.` for 10 s; candidate = any host whose service name contains `shelly` (case-insensitive) **plus** every IP in `SCAN_SUBNET` (if set), and every address already in the inventory, that accepts a TCP connection on port 80 within `HTTP_TIMEOUT_S`. The sweep runs alongside the browse with its own semaphore (256), so unused addresses never occupy an inventory slot.
2. For each candidate, concurrently (semaphore = 16): `GET http://{ip}/shelly` (unauthenticated on all generations).
   - Response with `"gen": 2|3` → Gen2/3 path. Response with `"type"`/`"mac"` and no `gen` → Gen1 path. Non-JSON / timeout → not a Shelly, drop.
3. **Gen1 inventory:** `GET /settings` (device name, mode, relays/rollers, channel names) and `GET /settings/actions` (`{"actions": {"btn_on_url": [{"index":0, "urls":[...], "enabled":true}], ...}}`). Map every `*_url` key × index to an `action_slot`; map key→normalized event via a static table in `gen1.py` (e.g. `btn_on_url→btn_on`, `out_off_url→out_off`, `roller_open_url→roller_open`, `longpush_url→longpush`).
4. **Gen2/3 inventory:** `POST /rpc` `Shelly.GetDeviceInfo`, `Shelly.GetConfig` (channels from `switch:N` / `cover:N` / `light:N` keys, profile), `Webhook.ListSupported`, `Webhook.List` (`hooks[]: {id, cid, enable, event, name, urls[]}`). Each hook = one `action_slot`; `event` like `switch.on`, `input.toggle_on`, `cover.stopped` → normalized event table in `gen2.py`. A Gen2/3 device reports only the hooks that exist, where a Gen1 device reports every slot it has, so also create an **empty slot per supported event × component** that has no hook yet (`Webhook.ListSupported` × the `switch:N`/`input:N`/`cover:N`/`light:N` keys of `GetConfig`). They carry no URL, so §1.2 hides them until "Show inactive actions" — without them the first action on a Gen2/3 device could never be added. When a device answers `Webhook.ListSupported` with an error (firmware 2.1.1 does when the list exceeds 2000 bytes, #82), the usual events of its components are offered, and the device itself checks an event when it is written. Writing one creates the webhook (§5.3) and the slot takes the id the device assigns.
5. `401` responses: store device with `auth_required=1, online=1` and partial info; if credentials exist in DB, retry with Basic (Gen1) / digest (Gen2/3). UI shows a lock icon; `POST /api/devices/{id}/credentials` stores creds and triggers a single-device re-scan.
6. Upsert by device id (IP may change); mark devices missing from a full scan as `online=0` (never auto-delete). For every fully inventoried device, store a `config_snapshot` if its config changed since the last snapshot (keep the last 10 per device). **Snapshot capture starts in Phase 1** so that a device that dies before Phase 4 ships can still be replaced from its history. Rebuild the `edges` table (3.5) at the end of every scan.

### 3.5 URL resolver (exact rules)
For each `action_urls.raw_url`:
1. Parse with a URL parser (never regex over the whole URL). Extract host (strip port), path, query.
2. **Target:** host equals an inventoried device IP → `device`. Else if path matches a Shelly command pattern (below) → `unknown_shelly` (status `dangling`). Else → `external`; if path starts with `/api/webhook/` → HA webhook classification.
3. **Command patterns** (apply to any target generation — Gen2/3 accept Gen1-style URLs, so match by path shape only):

| Path pattern | Channel | Command | Params |
|---|---|---|---|
| `/relay/{i}?turn=on\|off\|toggle` | relay i | on/off/toggle | `timer` |
| `/roller/{i}?go=open\|close\|stop` | roller i | open/close/stop | `duration` |
| `/roller/{i}?go=to_pos&roller_pos={p}` | roller i | set | `pos` |
| `/light/{i}?turn=…` · `/white/{i}?turn=…` · `/color/{i}?turn=…` | light/white i | on/off/toggle | `brightness`, `timer`, `gain` |
| `/light/{i}?brightness={b}` · `/white/{i}?…` · `/color/{i}?gain={g}` (no `turn`) | light/white i | set | `brightness`, `gain`, `timer` |
| `/light/{i}?dim=up\|down&step={s}` · same on `/white/{i}` | light/white i | dim_up/dim_down | `step` |
| `/light/{i}?dim=stop` · same on `/white/{i}` | light/white i | dim_stop | |
| `/rpc/Switch.Set?id={i}&on=true\|false` | relay i | on/off | `toggle_after` |
| `/rpc/Switch.Toggle?id={i}` | relay i | toggle | |
| `/rpc/Cover.Open\|Close\|Stop?id={i}` | cover i | open/close/stop | `duration` |
| `/rpc/Cover.GoToPosition?id={i}&pos={p}` | cover i | set | `pos` |
| `/rpc/Light.Set?id={i}&…` | light i | on/off/set | `brightness`, `transition_duration` |
| `/rpc/Light.DimUp\|DimDown?id={i}` | light i | dim_up/dim_down | `fade_rate` |
| `/rpc/Light.DimStop?id={i}` | light i | dim_stop | |
| `/rpc/Light.Toggle?id={i}` | light i | toggle | |
| `/rpc/RGBW.{Set\|Toggle\|DimUp\|DimDown\|DimStop}?id={i}` · same for `/rpc/RGB.…` | rgbw i · rgb i | as `Light.…` | as `Light.…` |

4. Device target + matched pattern + channel exists → `ok` (or `disabled` if the slot is disabled). Channel doesn't exist → `dangling`. Device target, pattern not matched → `unparsed` (keep the edge, label `?`). Case-insensitive matching; tolerate trailing slashes and extra query params.

### 3.6 Backend API (complete Phase 1 surface)
```
GET  /api/health                      → {status, version, demo}
POST /api/scan?scope=full|known       → {scan_id}   (409 if a scan is running)
     scope=full (default) discovers, then reads everything it finds;
     scope=known skips discovery and re-reads only the inventoried devices.
GET  /api/scan/{id}                   → {status: running|done|error, found, errors[]}
GET  /api/devices                     → Device[] (with channels + slots + urls nested)
GET  /api/devices/{id}                → full detail incl. raw_info
POST /api/devices/{id}/credentials    → {ok} ; body {username, password}; triggers re-probe
POST /api/devices/{id}/rescan         → {ok, online, error} ; re-reads one device, read-only (409 during a scan)
GET  /api/graph                       → Graph (contract in §2)
PUT  /api/layout                      → {ok} ; body {node_id, x, y}[]
```
Errors: JSON `{error, detail}` with correct status codes. Log per-device failures into `scan_runs.errors`; a scan never aborts because one device misbehaves.

### 3.7 Frontend behavior (Phase 1)
Toolbar: two scan buttons with progress — *Full Scan* (`scope=full`) and *Scan* (`scope=known`, re-reads the inventory only; disabled while nothing is known) — search box, toggles (external nodes / inactive actions), re-layout button. Graph per §1. Drawer and popover per §1.4. Dangling/unparsed counts shown as badges in the toolbar. No editing UI anywhere in Phase 1.

### 3.8 Demo mode (the "runs at first try" guarantee)
`DEMO_MODE=true` seeds the DB from `demo_fixtures.py` and disables all network I/O. Fixture network (build exactly this):
- `shelly25-livingroom` (Gen1, relay mode): SW1 `btn_on` → relay 0 of `shellyplus1-hall` (`on`); `out_off` → HA webhook `lights_all_off`.
- `shelly25-blinds` (Gen1, roller mode): `roller_stop` → `/roller/0?go=stop` of `shelly25-blinds2` (Gen1).
- `shellyplus1-hall` (Gen2): hook `switch.off` → `/rpc/Switch.Set?id=0&on=false&toggle_after=30` on `shelly1pm-porch` → edge label `off · 30s`.
- `shelly1pm-porch` (Gen1): action enabled → URL to `192.168.1.99/relay/0?turn=on` (no such device) → **dangling** red edge to an unknown-Shelly ghost node.
- `shellyplus2pm-garage` (Gen3, cover profile): hook `input.toggle_on`, **disabled**, URL to `Cover.Open` of itself → hidden by default, dashed self-loop when "Show inactive" is on; plus one `unparsed` URL (`/status`) to `shellyplus1-hall`.
- External node "Home Assistant" with the webhook port.

§9.8 adds devices for the Phase 4 flows: `shelly25-entrance` (Gen1, offline), which two of the devices above also call, and `shellyplus2pm-new` (Gen2, no name, no actions), something to replace with.

This fixture exercises every node type, every edge status, both port-visibility rules, self-loop rendering, and all label formats.

### 3.9 Build & run (must be exactly this)
```
make dev      # backend on :8099 with DEMO_MODE=true, vite dev server proxied
make build    # docker build
make demo     # docker compose --profile demo up   (DEMO_MODE=true)
make up       # docker compose up                  (real scan)
```

### 3.10 Definition of done — Phase 1
- [ ] `make demo` → graph renders the full fixture network correctly on first load, matching every rule in §1 (verify each fixture bullet visually).
- [ ] `make up` on a real LAN discovers mixed Gen1/Gen2/Gen3 devices via mDNS; with mDNS unavailable, `SCAN_SUBNET` range scan finds them.
- [ ] Every action URL between real devices appears as an edge with the correct command label; URLs to HA appear under one external node.
- [ ] Password-protected device shows lock icon; submitting credentials completes its inventory without a full re-scan.
- [ ] Unplugging a device + re-scan: node dims (offline), inbound edges keep rendering, its own outbound edges unchanged; a URL to a never-seen IP renders as a red dangling edge.
- [ ] Node positions survive container restart. Scan of 40 devices completes < 30 s.
- [ ] After a scan, every online device has a config snapshot in the DB; changing a setting on a device via its own web UI and re-scanning produces a new snapshot.
- [ ] Zero browser console errors; `GET /api/health` returns 200.

---

## 4. Guided action builder (Phase 2 — normative)

When creating or editing an action that targets another Shelly, **the app builds the URL; the user never types it.** Selecting an output port on the graph opens the action form:

1. **Target type** (select): `Shelly device` · `Home Assistant webhook` · `Other external URL`.
2. **Shelly device path** (the mandatory guided path):
   - **Device** — searchable select over the inventory, showing name, model, IP, generation, online state. Offline devices selectable but flagged.
   - **Channel** — select populated only with channels that actually exist on the chosen device (from `channels`).
   - **Command** — select constrained by channel kind: relay → on / off / toggle; roller/cover → open / close / stop / go-to-position; light/white → on / off / toggle / set-brightness / dim up / dim down / dim stop.
   - **Parameters** — optional numeric fields shown only when applicable: timer (s), position (%), brightness (%), duration (s), dim step (%) or fade rate.
   - The app generates the URL in the **target's native syntax** (Gen1 path style for Gen1 targets; `/rpc/...` for Gen2/3) and shows it **read-only** for confirmation. There is no free-text URL field for Shelly targets.
3. **Home Assistant webhook path:** `HA_BASE_URL` is configured once in app settings; the form asks only for the webhook id (with autocomplete from webhook ids already seen in the mesh).
4. **Other external:** plain URL field with syntax validation — the only place raw URLs can be typed.

Editing an existing URL: if the resolver (§3.5) parses it, the selects are pre-populated from the parse result; if `unparsed`, the raw URL is shown with a one-way "rebuild with the wizard" action. Before save: target reachability check, channel existence check, and an optional **Test** button that fires the URL once and reports the HTTP result. Save writes to the source device (Gen1 `/settings/actions`; Gen2/3 `Webhook.Create/Update/Delete`), re-reads to verify, and refreshes the graph.

## 5. Phase 2 — detailed build plan (guided action editing)

**Goal:** everything from Phase 1 stays read-only-safe; add exactly one write capability — editing action slots through the guided builder (§4). No bulk config, no replacement, no firmware.

### 5.1 New/changed backend API
```
GET  /api/slots/{slot_id}          → slot detail: enabled, urls[] each with resolver parse result
PUT  /api/slots/{slot_id}          → body {enabled, urls: UrlSpec[]} ; writes to device, verifies, returns final state
POST /api/url/build                → {target_device_id, channel_id, command, params} → {url}
POST /api/url/parse                → {raw_url} → resolver result (pre-populates the form for existing URLs)
POST /api/url/test                 → {url} → {status_code, elapsed_ms, body_snippet}  (fired server-side)
GET/PUT /api/settings              → {ha_base_url}

UrlSpec = {kind:'built', target_device_id, channel_id, command, params}   // server generates the URL
        | {kind:'ha_webhook', webhook_id}                                  // server builds from HA_BASE_URL
        | {kind:'raw_external', url}                                       // only allowed for non-Shelly hosts —
                                                                           // server REJECTS raw URLs whose host is an inventoried device
```
The server, not the client, generates every Shelly-target URL — the strict-builder rule (§4) is enforced at the API layer, not just in the UI.
A `built` spec that means the same as a URL already stored on that slot (both rebuild to the same URL) keeps the stored URL byte for byte; only a row that was actually changed is re-emitted in the native syntax. Otherwise an unrelated save — toggling `enabled` — would rewrite a legacy `/relay/0?turn=on` aimed at a Gen2 device into `/rpc/Switch.Set?id=0&on=true`, visibly, in the device's own UI.

### 5.2 URL generator
Exact inverse of the resolver table (§3.5), emitting the **target's native syntax** (Gen1 path style for Gen1 targets, `/rpc/...` for Gen2/3), percent-encoded. **Required test: generator→resolver roundtrip.** For every command × channel-kind × generation combination, generating a URL and re-parsing it must return the identical (channel, command, params). This single test suite is the correctness backbone of Phase 2 — build it first.

### 5.3 Write adapters (exact)
- **Gen1:** `GET /settings/actions?index={i}&name={native_key}&enabled=true|false&urls[]={url}&urls[]={url2}` (Gen1 accepts writes via GET query params; multiple `urls[]` entries; empty `urls[]=` clears). The firmware never keeps an empty slot enabled, so a slot saved without URLs is written and expected back as `enabled=false`.
- **Gen2/3:** `Webhook.Update {id, enable, urls[]}` for existing hooks; `Webhook.Create {cid, event, enable, urls[], name}` when the slot has no hook yet (event from the normalized-event table, validated against `Webhook.ListSupported`); `Webhook.Delete {id}` when the last URL is removed and the user confirms.
- **Verify-after-write (mandatory):** re-read the slot from the device, compare field-by-field with what was sent; mismatch → the API returns an error with both states — never a silent success — and the state read back replaces the local one, so the editor and the graph show what the device holds. Every write attempt is recorded in `audit_log`.
- One in-flight write per device (per-device async lock); writes rejected with a clear error when the device is offline.

### 5.4 Frontend
- Clicking an output port — or an action row in the device drawer — opens the slot editor drawer: enable/disable toggle, URL list where each row shows the parsed summary ("→ Hall · Relay 0 · on · 30s") or the raw URL if external/unparsed.
- "Add URL" launches the wizard steps from §4 (target type → device → channel → command → params). **Test** button per row fires `POST /api/url/test` and shows the HTTP result inline. **Edit** reopens the same form pre-filled from the parsed URL and replaces the row in place (§4). Unparsed rows show "Rebuild with wizard".
- Optimistic-lock guard: the drawer stores the slot state it loaded; if a re-scan changed the device config meanwhile, save is blocked with "device changed — reload".
- On successful save the graph updates from the API response alone (no full re-scan). A save that
  leaves the slot disabled says so, because the new edges are then hidden unless "show inactive
  actions" is on — otherwise a successful write looks like nothing happened.

### 5.5 Demo mode in Phase 2
`DEMO_MODE=true` supports the full editing flow: writes mutate the fixture DB only and are marked `simulated` in `audit_log`; `POST /api/url/test` returns a fake 200 after 150 ms. Every Phase 2 UI flow must be exercisable in demo mode.

### 5.6 Definition of done — Phase 2
- [ ] Generator→resolver roundtrip tests pass for every row of the §3.5 table, both generations.
- [ ] In demo mode: add a built URL to an empty slot → slot becomes active, new edge appears with correct label, without a rescan.
- [ ] On real hardware: create an action on a Gen1 device via the wizard → visible in the device's own web UI; same for a Gen2/3 webhook (create, update, delete).
- [ ] `PUT /api/slots/...` with a raw URL pointing at an inventoried Shelly is rejected (strict-builder enforcement).
- [ ] Disabling a slot dashes/hides its edges per §1.2–1.3 rules; verify-after-write mismatch produces a visible error, not a fake success.
- [ ] Test button reports the real HTTP status from a target device.
- [ ] Editing blocked with a clear message when the source device is offline; audit_log has one row per write attempt.



## 6. Device replacement wizard (Phase 4 — normative)

The detailed plan is §9.3; where the two differ, §9 applies.

Purpose: a damaged device is swapped for a new unit and the mesh is restored without manual reconfiguration. Runs as a step-by-step wizard:

1. **Select the device to replace** — typically shown offline; source of truth is its **latest config snapshot** (§2), so the wizard works even though the old device is dead.
2. **Select the replacement** — pick from freshly discovered, unconfigured devices (highlighted as "new"), or enter an IP manually; the app verifies reachability and reads its identity.
3. **Compatibility check:**
   - *Same model* → full 1:1 config copy (names, channel settings, default states, timers, schedules, actions).
   - *Same generation, different model* → copy the intersecting settings; list every skipped item explicitly.
   - *Cross-generation (e.g. dead Gen1 2.5 → Plus 2PM)* → the adapter layer translates: channel config and names map to `Switch.SetConfig`/`Cover.SetConfig`, Gen1 action URLs become Gen2 webhooks with equivalent events. Untranslatable items are listed, never silently dropped. (Same-model replacement is P0; cross-generation translation is P1 but the adapter interfaces must support it from the start.)
4. **Network identity** — choose one:
   - *Take over the old IP*: write static-IP config to the new device (mesh URLs keep working unchanged), or
   - *Keep the new IP*: the app rewrites **every action URL on every other device** that pointed to the old device, using the guided-builder generator so rewritten URLs are always syntactically correct.
5. **Dry-run diff → apply → verify:** full preview of every write (to the new device and to every device whose URLs get rewritten); a pre-write snapshot of the new device is taken for rollback; after applying, everything is re-read and compared, ending in a per-device success report.
6. The old device is marked `replaced` (history retained, hidden from the graph by default); edges are rebuilt.

## 7. Later phases (updated scope)
- **Phase 2:** action editing = the guided builder (§4), built per the detailed plan in §5.
- **Phase 3:** bulk base configuration with per-generation adapters, dry-run diff, apply report; detailed plan in §8.
- **Phase 4:** removing devices, device replacement wizard (§6), link repair, full-network backup export/import, firmware management, Home Assistant packaging (Ingress); detailed plan in §9.

## 8. Phase 3 — detailed build plan (bulk base configuration)

Approved by the user on 2026-12-24.

**Goal:** set the same base settings on many devices at once, with a preview before any write and a per-device result after. No Wi-Fi, static IP, device password, profile/mode or firmware change: a mistake in any of those can make a device unreachable.

### 8.1 Settings catalogue (exact)
The catalogue is one table in the backend; the API and the form are both built from it, as §4's form is from `supported_commands()`.

| Setting | Scope | Gen1 | Gen2/3 |
|---|---|---|---|
| Name | device (per device, never one value for all) | `/settings?name=` | `Sys.SetConfig` `device.name` |
| Channel name | relay (per channel) | `/settings/relay/{i}?name=` | `Switch.SetConfig` `name` |
| Power-on state | relay | `default_state` = `off\|on\|last\|switch` | `initial_state` = `off\|on\|restore_last\|match_input` |
| Auto-on, auto-off | relay | `auto_on`, `auto_off` in seconds, `0` = off | `auto_on` + `auto_on_delay`, `auto_off` + `auto_off_delay` |
| Timezone and location | device | `timezone`, `lat`, `lng`; any of them also turns `tzautodetect` off | `Sys.SetConfig` `location.tz`, `.lat`, `.lon` |
| MQTT | device | `mqtt_enable`, `mqtt_server`, `mqtt_user`, `mqtt_pass` | `Mqtt.SetConfig` `enable`, `server`, `user`, `pass` |

- **Consequences are changes too.** On Gen1, writing a location value turns off its automatic detection, and enabling MQTT turns off the Shelly cloud connection. Both appear in the preview as their own row, and a revert undoes them. They cannot be chosen by themselves.
- **Detection on Gen1:** switching it back on blanks the time zone and location until the device's lookup answers, which can fail. A revert therefore does not write the old location; it waits up to 20 s for one, and if none comes it writes the old values by hand and reports the detection as failed. A device is never left without a time zone.
- **Time zones** are checked against the IANA list, because Gen1 stores any text it is given.
- Gen1 settings are written as a form body, never as a query string: the app logs URLs, and one of these fields is a password.
- **MQTT user and password** go together on Gen2/3: a password without a user is refused by the device, and so is clearing the user while a password is stored. The app skips the first and clears both in the second case.
- The UI uses one vocabulary (`off / on / restore last / follow input`); each adapter translates it. A setting a device lacks is listed as **skipped** with the reason, never dropped silently.
- **MQTT:** needs a restart to take effect on both generations, and on Gen1 enabling it disables the Shelly cloud connection; the preview says both. The password cannot be read back: it is reported as *sent, cannot be verified*, and is never stored, logged, or returned by the API.

### 8.2 API
```
GET  /api/config/settings   → the catalogue: key, scope, type, allowed values, generations
POST /api/config/plan       → {targets: [{device_id, channel_id?, values}]} → {plan_id, devices: [{device_id, changes: [{key, from, to}], skipped: [{key, reason}], warnings[], error, needs_restart}]}
POST /api/config/apply      → {plan_id, restart: bool} → {job_id}   (409 while a scan or another job runs)
GET  /api/config/jobs/{id}  → {status, devices: [{device_id, state: pending|ok|partial|failed|skipped, changes[], error, restart_required, restarted}]}
POST /api/config/jobs/{id}/revert → a new plan that restores the `from` values (previewed and applied like any other)
```
- **Plan** reads each device live, not from the last scan, and performs no write. A value already in place is not a change. A relay setting without `channel_id` means every relay of the device. A device that cannot be read gets an `error` and no changes; so does an address where another device (another MAC) now answers.
- Plans and jobs are held **in memory only** (a plan for 30 minutes, the last 20 jobs), because a plan can hold a password. A plan is applied once. Restarting the app loses them, and with them the option to revert.
- A change ends as `verified`, `sent` (the password), `failed`, `not_written`, or `unknown` (written, but the device stopped answering before it could be checked). A revert covers everything but `not_written`.
- **Apply** refuses a device whose current values differ from the plan's `from` ("changed since the preview"), takes the §5.3 per-device lock, writes, re-reads and compares field by field. At most 4 devices at a time; one failing device never stops the others. Each write is one `audit_log` row (`config_update`), and the device gets a fresh snapshot.
- **Restarts** happen only with `restart: true`, only on devices that report needing one, and after their writes are verified. Otherwise the report says "restart needed".

### 8.3 Frontend
Select devices (list with filters by generation, model and online state) → choose settings (only those at least one selected device supports) → preview table, one row per change with *from → to*, skipped items listed → Apply → live per-device result, with **Retry failed** and **Revert**. Demo mode runs the whole flow against the fixtures (`simulated`).

### 8.4 Definition of done — Phase 3
- [x] For every catalogue row and generation, encoding a value and reading it back returns the same value (table-driven test, as §5.2).
- [x] The preview performs no device write, and lists every skipped setting with a reason.
- [x] On real hardware: one relay setting and the timezone applied to one Gen1, one Gen2 and one Gen3 device in one job, visible in each device's own web UI, then reverted to the original values.
- [x] A device unplugged mid-job is reported as failed while the others complete.
- [x] A device changed after the preview is refused, not overwritten.
- [x] The MQTT password appears in no log, snapshot, `audit_log` row or API response.
- [x] No device restarts unless the restart option was chosen.
- [x] The full flow works in demo mode.

## 9. Phase 4 — detailed build plan

Approved by the user on 2026-12-27.

**Goal:** keep the mesh working when the hardware changes: remove a device that is gone, replace one that broke, repair links that point nowhere, back everything up, update firmware, and run inside Home Assistant.

Each step below is its own pull request with its own Definition of Done, built in this order. Every step uses the plan → apply → verify machinery of §8.2 (live read, no write in the plan, refusal when the device changed since, read-back, one `audit_log` row per write, per-device lock, one job at a time and never during a scan).

| Step | What | Why here |
|---|---|---|
| 4.1 | Remove a device; complete snapshots | Small, and snapshots must be complete *before* a device dies |
| 4.2 | Replace a device: same model or same generation family | The main purpose of the phase |
| 4.3 | Replace a device: Gen1 → Gen2/3 | Needs the translation tables |
| 4.4 | Repair broken links | Reuses the URL rewriting of 4.2 |
| 4.5 | Backup and import | Moves the data to another host, which 4.7 needs |
| 4.6 | Firmware updates | Independent of the others |
| 4.7 | Home Assistant app | Last: it packages the finished product |

### 9.1 Remove a device (4.1)
Removing makes the app forget a device. It never writes to the device.

- Offered in the device drawer for a device that is **offline** or marked `replaced`. An online device is refused (`409 device_online`): the next scan would add it again.
- The confirmation names what goes: its actions, config snapshots, stored credentials and position. It lists every action on other devices that still calls it, and says that without its snapshots the device can no longer be replaced (4.2).
- Removal deletes the `devices` row (channels, slots, URLs, edges, credentials and snapshots go by cascade) and its `node_layout` row, in one transaction, then rebuilds the edges. `audit_log` rows stay, plus one new `device_remove` row.
- URLs on other devices are not touched. They now point at an address without a device and show as red dangling edges, which 4.4 can repair.
- There is no block list: a removed device that comes back on the network is found and added as new.
- Its address leaves the list every scan checks (`known_addresses()`, #44).

### 9.2 Complete snapshots (4.1)
A dead device can only be restored from its last snapshot. Today a Gen2/3 snapshot holds `Shelly.GetConfig`, the webhooks and the supported events, but **not** schedules, scripts or stored values.

- The Gen2/3 snapshot gains `schedules` (`Schedule.List`), `scripts` (`Script.List` plus `Script.GetCode`, read in chunks until nothing is `left`) and `kvs` (`KVS.GetMany`). A device without one of these components has none; that is not an error. Gen1 needs nothing: its schedules are in `/settings`.
- Script code and stored values are read on every scan: `cfg_rev` does not move when either changes (checked on `.143`, fw 1.4.99). A 40-device scan still has to stay under 30 s (§3.10).
- `Script.GetCode` is asked without `len`. A chunk that ends inside a multi-byte character comes back with that character replaced, so the reader drops it and starts the next chunk there.
- `KVS.GetMany` answers `items` as an object on older firmware and as a list with `offset` and `total` on newer; both are stored as `{key: value}`.
- A part that could not be read, other than one the device does not have, keeps its value from the previous snapshot. A failed read must never look like a deleted script.
- Running state, memory use and revision counters are volatile (`adapters/base.py`): an untouched device still adds no snapshot. A `kvs` value may be written by a script at any time, so a change in `kvs` *alone* updates the latest snapshot instead of adding one; otherwise it would push the useful ones out of the ring.
- Script code and stored values can contain passwords the user put there. They stay in `/data`, like the credentials (README, "Data & security"), and are never logged.
- New column `config_snapshots.pinned`: a pinned snapshot is not counted in the last 10 and is not pruned. The rollback snapshots of 4.2 are pinned.

### 9.3 Replace a device (4.2, 4.3)
Amends §6 where stated. The app cannot join a new device to the Wi-Fi: the user does that first, with Shelly's own app or page. The wizard starts from two devices that are both in the inventory.

**1. The old device.** Any device with a snapshot. The latest one is preselected; an older one can be chosen, by date and with what differs. The old device may still work (an upgrade), but then its address cannot be taken over.

**2. The new device.** Any other online device. One that has no name and no enabled action is listed first, as *new*. Choosing any other shows what will be overwritten and needs a second confirmation. The generation, model, mode and MAC are read live.

**3. What is copied.** An allow-list in one table (`transfer.py`), like §8.1: each row names a setting and its native field per generation. Whatever a snapshot holds that is in neither the table nor the *never copied* list is reported as "not copied", so that a new firmware field cannot be lost without a word.

| Copied | Gen1 | Gen2/3 |
|---|---|---|
| Mode | `mode` | `Shelly.SetProfile` |
| Everything in §8.1 except the MQTT password | yes | yes |
| Inputs | `btn_type`, `btn_reverse`, `longpush_time` | `input:N` `name`, `type`, `invert`, `enable`; `in_mode` |
| Relays | `appliance_type`, `schedule`, `schedule_rules` | power, current and voltage limits |
| Roller / cover | travel times, input mode, swaps, obstacle and safety settings | the `cover:N` settings of the same names |
| Lights | the per-light settings of `/settings/light/N` and its colour and white variants | `light:N`, `rgb:N`, `rgbw:N` |
| Device | LED, eco mode, time server, CoIoT, discoverable | `sys` equivalents, Bluetooth, cloud |
| Actions | every slot, enabled or not | every webhook |
| Schedules, scripts, stored values | in the relay and roller rules | `Schedule.Create`, `Script.Create` + `PutCode` + `SetConfig`, `KVS.Set` |

*Never copied:* MAC, serial and hardware data, firmware, live readings, the device password, PIN code, Wi-Fi network and password, the device's own access point, an MQTT client id or topic prefix that is the old device's own id, and roller calibration, which has to be run again on the new motor connection. The report lists the ones the user has to act on: *set a password*, *enter the MQTT password* (an optional field in the wizard, handled as in §8.1), *calibrate the roller* and *switch off the access point*, when the new device has it on and the old one had it off.

**4. Which devices fit** (replaces §6 step 3):
- *Same model:* everything above, channel by channel.
- *Same family, other model* (Gen1 → Gen1, or Gen2/3 → Gen2/3): the settings both have. A channel of the old device that the new one lacks is listed with every action that uses it.
- *Gen1 → Gen2/3* (step 4.3): settings are translated through the §8.1 vocabulary; actions through the table below. *Gen2/3 → Gen1* is refused.

| Gen1 action | Gen2/3 event | Needs |
|---|---|---|
| `btn_on_url` / `btn_off_url` | `input.toggle_on` / `input.toggle_off` | input type `switch` |
| `shortpush_url`, `longpush_url`, `double_shortpush_url`, `triple_shortpush_url` | `input.button_push`, `_longpush`, `_doublepush`, `_triplepush` | input type `button` |
| `out_on_url` / `out_off_url` | `switch.on` / `switch.off` | relay mode |
| `roller_open_url`, `roller_close_url`, `roller_stop_url` | `cover.open`, `cover.closed`, `cover.stopped` | cover profile |
| `shortpush_longpush_url`, `longpush_shortpush_url`, and any other | — | listed as not translatable |

One Gen2/3 input is either a switch or a button. When a Gen1 input has active actions of both kinds, `btn_type` decides and the others are listed. Every event is checked against `Webhook.ListSupported` of the new device. `btn_type` maps `momentary` → `momentary`, `toggle` → `follow`, `edge` → `flip`, `detached` → `detached`; anything else is listed. Gen1 weekly rules become `Schedule.Create` jobs.

Settled while building 4.3 (`translate.py`):
- A `detached` input gets the type its actions need: the kind with more active actions, `button` on a tie. Without any action the type is left alone.
- *Power-on state: like its switch* (`match_input`) is accepted by Gen2/3 only with `in_mode: follow`. With another input mode the output is set to `off` and the row is listed.
- A power limit is copied only when it is not above the new device's own.
- Gen1 rules count the days from Monday (0), cron from Sunday; the jobs use day names. `asr`/`bsr`/`ass`/`bss` become `@sunrise`/`@sunset` with an offset.
- A device holds 20 webhooks and 20 schedules, and a webhook URL 300 characters. What does not fit is listed, disabled actions first.
- Changing `invert_directions` makes a Gen2/3 cover restart by itself. It is written last among the cover settings, and the app waits for the device to come back.

**5. The address** — one of two, chosen by the user:

- **Take over the old address** (preselected when the old device is offline and had a static address). The new device gets the old address, mask, gateway and DNS server. Refused unless: nothing answers at that address, checked again right before the write; it is in the same subnet as the new device's current address; and the gateway is in that subnet. It is the **last** write to the new device. Success means that the new device's MAC answers at the old address within 60 s. If it does not, the app looks for it with a full scan, reports where it is, and explains how to reach it. The preview reminds the user of a DHCP reservation in the router, which the app cannot see.
- **Keep the new address.** Every action URL that calls the old device is rewritten, on every other device *and* among the copied actions that call the device itself.

**6. How URLs are rewritten** (amends §6 step 4, which asked for the generator in every case):
- Between devices of the same family **only the host changes**; path and query keep their exact bytes, as in #39. This also carries over URLs the resolver cannot parse.
- From Gen1 to Gen2/3 the URL is rebuilt by the generator (§5.2). One that cannot be parsed, or has no equivalent, is listed for the user to rebuild. So is one with a user and password in it, another port, or a parameter Gen2/3 does not have (`offset`, `red`). The one exception is `/relay/N?turn=toggle&timer=S`: no RPC does it, but Gen2/3 still answers the old path, so only its host changes. An action by which the device calls itself (its old address, or `localhost`) is rebuilt with the real address in both address choices.
- When a Gen2/3 device takes over the address of a Gen1, nothing is written to the callers: Gen2/3 still answers `/relay`, `/roller` and `/light`. The preview names every action whose URL it does not answer.
- An offline device cannot be rewritten: it is listed, and 4.4 offers the same change once it is back.
- Schedules, scripts and stored values on other devices that contain the old address are **listed, never edited**. So is the reminder that Home Assistant and other systems keep their own references, which the app cannot see.

**7. Order of writes.** Pinned snapshot of the new device → mode (this deletes its webhooks and schedules, and restarts it) → settings → stored values and scripts → actions → schedules → address → the other devices' URLs → a restart only if the user allowed it → read everything back. A failure on the new device stops the job before the address and before any other device is touched.

**8. Finishing.** The old device is marked `replaced` only when the new one is fully verified, or when the user accepts the listed gaps. It keeps its history, disappears from the graph unless *Show replaced devices* is on, is no longer scanned, and can be removed (9.1). Its position on the canvas moves to the new device. If it ever answers a scan again, it becomes a normal device and the app says so.

**9. When something goes wrong.** Running the wizard again continues where it stopped, because what is already in place is not a change. **Roll back** plans the new device's pinned snapshot back onto it and the old URLs onto the others, previewed like any plan. It remains available after an app restart. The address is rolled back only while the device answers.

### 9.4 Repair broken links (4.4)
"Auto-repair" means that the app finds the fix. It never writes without the user's confirmation.

- New table `device_addresses (device_id, ip, first_seen, last_seen)`, filled by every scan and seeded with the current addresses. It records which device lived where.
- **Broken:** a dangling URL whose address the history gives to exactly one device that now has another address, or that was replaced. Proposed: the same URL with that device's (or its replacement's) current address.
- **Suspicious:** a URL whose address used to belong to another device than the one that has it now, when that change is newer than the URL. It works, but may switch the wrong thing. It is listed with both candidates and nothing is preselected.
- **Unknown:** any other dangling URL, including a channel the target does not have. No proposal; the row opens the slot editor (§5.4), where the action can be rebuilt or removed.
- **Settled while building** (`links.py`): a replaced device counts as the one that replaced it, so a caller that was offline during a replacement is offered its change later. A URL is older than a change of owner when the caller's saved configuration of that moment holds it; without one that old, the oldest one counts, because a needless question is better than a silent mistake. A suspicious URL can be confirmed as right; it is asked again only when the address changes hands once more. An action on an offline device is listed and cannot be selected.
- The list opens from the *dangling* badge in the toolbar, or from the *suspicious* one that appears when there are any. Selected repairs go through one preview and one job, rewritten by the rules of 9.3 item 6.

### 9.5 Backup and import (4.5)
- **Export** downloads one JSON file: a format version, devices, channels, actions, **all** snapshots, positions, address history and app settings. Device credentials are left out unless the user ticks them; the form then says that the file holds passwords in plain text. The form always says that snapshots may contain scripts with keys in them.
- **Import** loads such a file into *this app*. It writes nothing to any device. The file is fully checked first (version, structure, references; at most 50 MB); a file from a newer version is refused. It either replaces everything, after an automatic export to `/data/backups/`, or adds only what is missing. A scan follows.
- **Restore one device** writes a snapshot back to the device it came from, for example after a factory reset. It is the replacement job of 9.3 with the same device on both sides and without the address step.
- An automatic export is written to `/data/backups/` before each import and once a day when something changed; the last 7 are kept, without credentials.
- **Settled while building** (`backup.py`): the file holds the tables themselves; the derived edges and the scan and audit logs stay out. It is first loaded into an empty database in memory, so a bad file is refused before anything changes. *Replace* with a file that has no passwords keeps the stored ones of devices that are in the file. *Add what is missing* changes nothing on a device the app already has, except adding saved configurations; a device whose address is taken is added without one. An import is refused during a scan or a job. A restore only runs on a device that is online, and leaves its address alone; what only the user can redo (PIN, passwords, calibration, add-on, access point, fixed address) is listed.

### 9.6 Firmware updates (4.6)
- A page lists each device's version, the available **stable** version, and whether the device updates itself (a `Schedule.List` job that calls `Shelly.Update`). Beta versions, custom files and downgrades are not offered.
- *Check now* asks the devices: Gen1 `/ota/check`, then `/ota`; Gen2/3 `Shelly.CheckForUpdate`. The devices need internet access; one that has none is listed as "could not check". Scans never check by themselves.
- Selected devices are updated **one at a time**: fresh snapshot → `/ota?update=true` or `Shelly.Update {stage: "stable"}` → wait, up to 5 minutes, until the device answers with the new version → inventory → compare its settings with the snapshot and list what the update changed.
- The job **stops at the first device that fails** or does not come back; the rest are reported as not started. There is no rollback and the preview says so. It also says that every update restarts the device and that its relays go to their power-on state.

### 9.7 Home Assistant app (4.7)
Home Assistant now calls add-ons *apps*. The repository is public, so it can be added to Home Assistant by its address.

- `repository.yaml` at the root and a folder `shelly-mesh-manager/` with `config.yaml`, `DOCS.md`, `CHANGELOG.md` and the icons. Architectures: `amd64` and `aarch64`, the two still supported.
- **Image:** a GitHub Actions workflow runs the tests and publishes the image for both architectures when a version tag is pushed. `config.yaml` names it, so that Home Assistant does not have to build the frontend on the user's machine.
- **Network:** `host_network: true`, which mDNS needs (§3.2), with `ingress: true` and `ingress_port: 0`; the Supervisor picks the port and the app reads it at start.
- **Access:** in this mode the app answers only `172.30.32.2`, the ingress proxy, and `localhost` for the health check. It has no sign-in of its own, and on the host network the port would otherwise be open to the whole LAN. The entry in the side panel is for administrators only.
- **Options:** `scan_subnet`, `scan_interval_min` and `http_timeout_s`, mapped to the variables of §3.2. Data stays in `/data`; `backup: cold`, so that Home Assistant's backups never copy a database in use.
- **Moving over:** export (9.5) from the Docker version, import in Home Assistant. Both can run side by side, but should not write to the same devices at the same time; `DOCS.md` says so.
- The Docker image and Compose file keep working unchanged.

### 9.8 Data model and API
```sql
ALTER TABLE devices ADD COLUMN status TEXT NOT NULL DEFAULT 'active';   -- 'active' | 'replaced'
ALTER TABLE devices ADD COLUMN replaced_by TEXT;                        -- device id, no foreign key: either may be removed
ALTER TABLE config_snapshots ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0;
CREATE TABLE device_addresses (
  device_id TEXT NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
  ip TEXT NOT NULL, first_seen TEXT NOT NULL, last_seen TEXT NOT NULL,
  PRIMARY KEY (device_id, ip)
);
CREATE TABLE link_confirmations (        -- "this suspicious URL is right"
  slot_id TEXT NOT NULL, url_hash TEXT NOT NULL,                        -- SHA-256: a URL may hold a password
  holder_id TEXT NOT NULL REFERENCES devices(id) ON DELETE CASCADE,     -- who had the address then
  confirmed_at TEXT NOT NULL, PRIMARY KEY (slot_id, url_hash)
);
CREATE TABLE replacements (              -- what a rollback needs after a restart; never a password
  id TEXT PRIMARY KEY, old_id TEXT NOT NULL, new_id TEXT NOT NULL, started_at TEXT NOT NULL,
  state TEXT NOT NULL,                   -- 'running' | 'done' | 'partial' | 'failed' | 'rolled_back'
  snapshot_id TEXT NOT NULL,             -- the new device's pinned snapshot
  address TEXT NOT NULL,                 -- 'takeover' | 'keep'
  old_ip TEXT, new_ip TEXT,              -- the addresses the URLs were changed between
  rewrites TEXT NOT NULL                 -- JSON: device id, slot id, old URLs, new URLs; a password in a URL is hidden
);
ALTER TABLE scan_runs ADD COLUMN notices TEXT;                          -- JSON: "X was replaced, but it answered: it is back"
```
Existing databases are changed at startup, once per column, checked with `PRAGMA table_info`.

```
DELETE /api/devices/{id}                → 409 device_online | scan_running | job_running
GET    /api/devices/{id}/snapshots      → [{id, taken_at, pinned, summary}]          (never the raw config)
GET    /api/devices/{id}/references     → every action elsewhere that calls this device
POST   /api/replace/plan                → {old_id, snapshot_id, new_id, address: takeover|keep, mqtt_pass?, accept?[]} → a §8.2 plan with its not-copied list;
                                          `accept` names changes to leave out after a device refused them
GET    /api/replacements                → earlier replacements and whether each can be rolled back
GET    /api/graph?replaced=1            → the graph with replaced devices
POST   /api/replacements/{id}/rollback  → a plan
POST   /api/restore/plan                → {device_id, snapshot_id} → a plan
GET    /api/links/repairs               → {broken[], suspicious[], unknown[]}
POST   /api/links/plan                  → {repairs: [{url_id, target_device_id}]} → a plan
POST   /api/links/keep                  → {url_id}: a suspicious URL is right as it is; nothing is sent to a device
GET    /api/backup?credentials=0|1      → the file
POST   /api/backup/import?mode=replace|merge
GET    /api/firmware                    → the last known state;  POST /api/firmware/check
POST   /api/firmware/plan               → {device_ids}  → a plan
```
Every plan is applied by `POST /api/config/apply` and followed by `GET /api/config/jobs/{id}`, as in §8.2.

**Demo mode** gains two fixtures (extends §3.8): an offline Gen1 2.5 with a full snapshot that two other devices call, and a new, unnamed Plus 2PM. Its address history makes the porch's dangling URL one that the hall used to have, and the kitchen blinds' address one that the garage had before. Remove, replace (both address choices), repair, export and import, and a simulated firmware update all work there without any network.

### 9.9 To check on hardware before building
The documentation leaves these open. Each is answered on a test device first, and the answer is written here.
1. Gen1 `/settings/sta` and Gen2/3 `Wifi.SetConfig`: does a change of only the address keep the stored Wi-Fi password? If not, taking over an address is dropped for that generation, because the app never handles the Wi-Fi password. **Answered 2026-12-27: yes, on both** (`.41`, fw 1.14; `.143`, fw 1.4.99), so both generations can take over an address.
2. How long each generation takes to answer at its new address, and what the write itself returns when the connection drops. **Answered 2026-12-27:** the write is answered normally, at the old address, in under 0.4 s. The new address answers after 1–2 s on Gen1 and 4–8 s on Gen3, without a restart, and the old one goes silent.
3. Gen1: which `/settings` fields can be written back one to one (rollers and lights above all). **Answered 2026-12-27** for relays, rollers and device settings on a 2.5: all rows of the table, with the exceptions listed in `docs/PHASE4-HARDWARE.md`. No Gen1 light, plug or energy meter was tested; their names come from the documentation, and a field that does not stick is reported by the read-back.
4. Whether a Gen2/3 update that fails is visible in `Sys.GetStatus`.
5. JSON sent to a Gen2/3 device must be plain UTF-8. The firmware does not decode `\uXXXX`: a name arrives damaged (#76), and a longer `Script.PutCode` is refused. **Answered 2026-12-27** on `.143`.
6. How the Home Assistant app reads its ingress port and options from the start script of an image without Home Assistant's own base.

### 9.10 Definition of done — Phase 4
**4.1 Remove, snapshots**
- [x] An offline device is removed with everything the app stored about it; `audit_log` is kept, the actions that called it turn red, and an online device is refused.
- [x] A snapshot of a Gen2/3 device holds its schedules, script code and stored values; three scans of an untouched network add no snapshot; a 40-device scan stays under 30 s.

**4.2 Replace, same family**
- [x] Table-driven test: each row of the transfer table, written to a device and read back, gives the value in the snapshot; a field the table does not know is reported.
- [x] On real hardware, with the old device unplugged: `.31` (Gen2 2PM) is replaced by `.143` (Gen3 2PM), once with the address taken over and once with URLs rewritten. The devices that called it work without a change by hand; then everything is rolled back.
- [x] A replacement that fails on the new device has not touched any other device; running it again completes it.
- [x] A rollback works after the app was restarted.
- [x] An address that something answers at is never taken over.

**4.3 Replace, Gen1 → Gen2/3**
- [x] Every row of the event table is covered by a test, and whatever is not translated is listed.
- [x] On real hardware: `.41` (Gen1 2.5) is replaced by `.143`, then rolled back.

**4.4 Repair**
- [x] A device that changed its address gets the right proposal for every action that calls it; nothing is written before the user confirms.
- [x] An address that now belongs to another device is reported as suspicious, with nothing preselected.

**4.5 Backup**
- [x] Export, import into an empty app, export again: both files hold the same data. Without the option, no credential is in the file. A damaged file changes nothing.
- [ ] A factory-reset test device gets its settings, actions and schedules back from a snapshot.

**4.6 Firmware**
- [ ] On real hardware: `.143` is updated to the current stable version and keeps its settings, or the report names what changed.
- [ ] A device that does not come back stops the job; the ones after it are not touched.

**4.7 Home Assistant**
- [ ] Installed from the repository's address, the app opens in the side panel, finds devices by mDNS and keeps its data across an update.
- [ ] A request to its port from another machine on the LAN is refused.

**All steps**
- [ ] Every flow works in demo mode.
- [ ] No password (device, MQTT, Wi-Fi) appears in a log, `audit_log`, `replacements` or an API response; an export holds device credentials only when asked.

## Non-goals (v1)
MQTT edges · drag-to-draw edge creation · Pro/Wave/BLU devices · multi-user auth for the UI · joining devices to the Wi-Fi · beta or custom firmware.
