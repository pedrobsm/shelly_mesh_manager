Read docs/SPEC.md before implementing. Follow §3 pinned versions exactly. Every Phase must pass its Definition of Done checklist before merging.
Use GitHub Issues with one milestone per phase. Turn each Definition-of-Done checkbox into an issue, and file bugs you find during real-LAN testing as issues too. Keep it up-to-date and use it also to hand over manual work for me.
Keep this file updated.

## Project state

**Phase 1 (read-only) is merged to `main`** (PR #16, PR #18). The 2026-10-27 real-LAN pass
(PR #31, docs) filed #27–#30; all four were fixed in PR #32 and are closed.
**Phase 2 is merged to `main`** (PR #34, PR #40), hardware pass included (`docs/PHASE2-HARDWARE.md`).
PR #45, merged 2026-12-23, closed what was left of both phases: the fast scan (#6),
known addresses in every full scan (#44), Gen2/3 RGB and RGBW commands (#26), *Edit* on an existing
URL (#43), and the credentials and Gen3 write checks. The physical unplug (#5) passed too,
so no Phase 1 or 2 check is left open.
**Phase 3 (bulk base configuration, SPEC §8) is merged to `main`**: approved by the user
on 2026-12-24, all eight Definition-of-Done items pass (#48–#55), hardware results in
`docs/PHASE3-HARDWARE.md`. **Phase 4 (SPEC §9) was approved by the user on
2026-12-27** and is built in seven steps, one pull request each. Step 4.1 (remove a device, complete
snapshots; #57, #58, #76) is merged. Step 4.2 (replace a device by one of the same family; #59–#63) is merged (PR #80).
Step 4.3 (Gen1 → Gen2/3; #64, #65, and #78) is merged (PR #81), and so is the fix for firmware 2.x (#82, PR #83).
Step 4.4 (repair links; #66, #67; PR #84) and step 4.5 (backup, import, restore; #68) are built and passed on
hardware, each in its own pull request. Open in 4.5: a restore after a real factory reset (#69). Next: 4.6, firmware.

### Layout
```
backend/app/   main.py config.py db.py models.py resolver.py generator.py graph.py api.py
               demo_fixtures.py slots.py (Phase 2 writes) catalogue.py bulk.py (Phase 3)
               transfer.py translate.py replace.py demo_lan.py (Phase 4 replacement)
               links.py (§9.4) backup.py (§9.5)
               discovery/ (__init__.py = scan orchestration, mdns.py, range_scan.py)
               adapters/  (base.py, gen1.py, gen2.py)
backend/tests/ test_resolver.py (§3.5 table), test_demo_graph.py (§3.8 fixtures),
               test_roundtrip.py (§5.2 backbone), test_discovery.py, test_snapshots.py, test_auth.py, test_api.py,
               test_catalogue.py (§8.1 table), test_bulk.py (§8.2 against a fake LAN),
               test_remove_device.py (§9.1), test_snapshot_parts.py (§9.2),
               test_transfer.py (§9.3 table), test_translate.py (§9.3 Gen1 → Gen2/3),
               test_replace.py (§9.3 against a simulated LAN), test_links.py (§9.4), test_backup.py (§9.5)
frontend/src/  api.ts, graph/ (GraphView.tsx nodeRenderer.ts styles.ts),
               components/ (DeviceDrawer.tsx EdgePopover.tsx Toolbar.tsx SlotEditor.tsx BulkConfig.tsx
               ReplaceWizard.tsx RepairLinks.tsx RestoreDevice.tsx
               BackupPanel.tsx changes.tsx)
Dockerfile · docker-compose.yml · Makefile · README.md
```

### Conventions worth keeping
- The resolver (`resolver.py`) is the single place that knows the §3.5 pattern table, and
  `generator.py` is its exact inverse. `tests/test_roundtrip.py` builds its cases from
  `supported_commands()`, so a command added to one side without a row on the other fails
  immediately. Anything the generator cannot emit is refused with `UnsupportedCommand`, and
  §4's form is built from `supported_commands()` so it can only offer what works.
- Param names are per generation, not translated behind the user's back: Gen1 `timer` is Gen2
  `toggle_after`, a Gen1 dimmer `step` (%) is a Gen2 `fade_rate`. The builder accepts the
  canonical name and reports the native one it emitted.
- Node cards are drawn as SVG inside `nodeRenderer.ts`; edges anchor to port rows through
  Cytoscape `source-endpoint`/`target-endpoint` offsets. Cytoscape ignores custom endpoints on
  self-loops, hence the dedicated `edge.loop` style.
- Two edge routings (issue #14), both drawing one line per connection: `direct` bows curves
  apart per source port, `orthogonal` runs each edge through its own vertical channel.
  Cytoscape's own `taxi` router ignores per-port endpoints, so orthogonal waypoints are
  computed in `applyOrthogonalGeometry()` and fed to `round-segments` — which needs
  `edge-distances: 'endpoints'`, otherwise the offsets are measured from node intersections
  and every path comes out skewed. The waypoints are model coordinates, so they are recomputed
  on every node `position` event and after each layout.
- View toggles (routing, labels, save-positions, the two visibility switches) live in
  `localStorage` under `shelly-mesh-manager.view-options`; only node positions go to the server.
  Cytoscape handlers are registered once, so they read the live values through `optionsRef`.
- `slots.py` owns every write: it resolves `UrlSpec`s (refusing a raw URL aimed at an
  inventoried device), takes the per-device lock, writes through the adapter, re-reads the
  device and compares field by field, then mirrors the result locally and rebuilds the edges.
  A write is never reported as a success on the strength of a 200 alone.
- Gen1 firmware never keeps an empty slot enabled, so `apply_slot_update()` writes and expects
  `enabled=false` when a Gen1 slot has no URLs (#46). On a real `verify_mismatch` the state read back
  is stored and the edges rebuilt before the error is raised; the error carries `slot_id`, and the
  editor reloads that slot while keeping the error on screen.
- An untouched row keeps its exact bytes (#39): `slots._stored_by_meaning()` rebuilds each stored
  Shelly URL through the generator, and a `built` spec that rebuilds to the same URL is sent as
  the stored one. Only an edited row is re-emitted in the target's native syntax.
- Deleting a Gen2/3 webhook leaves the event's empty `:newhook:` slot behind
  (`slots._replace_hook_slot()`, #42), and the PUT returns it with `200`. Inventory only
  synthesizes those slots, so without this the event had no port until the next scan. A sibling
  webhook for the same event and component is returned instead if there is one; an event the UI
  cannot name gets no empty slot, as in inventory.
- `UrlTestResult.error` is never empty when there is no status (`slots._failure_reason()`, #41):
  `str()` of an httpx timeout is `''`. The editor takes its failure branch on a missing status
  code, not on the truthiness of `error`.
- `SlotDetail.revision` is a hash of the stored slot; the editor sends it back as
  `expect_revision` so a re-scan in the meantime is caught rather than overwritten.
- A `raw_external` URL aimed at an inventoried device is refused — unless it is already stored
  on that slot, which lets the editor keep an unparsed URL it cannot rebuild without letting
  the client compose a new Shelly URL.
- Gen2/3 inventory synthesizes an empty slot per supported event × component with no hook
  (`gen2.synthetic_slots`, id `…:newhook:{event}:{cid}`), which is how the first action on a
  Plus/Gen3 device gets added (#33). Writing one calls `Webhook.Create` and the slot is re-keyed
  to `…:hook:{id}` with the id the device chose, so use `gen2.hook_id_of()` rather than parsing
  the slot id by hand.
- `Webhook.ListSupported` may fail on firmware 2.x ("Response bigger than 2000", #82). `gen2.read_supported()` then gives
  `{}`, which means *unknown* and refuses nothing; inventory offers `usual_events()`. Never let it cost the inventory.
- Gen1 action writes hand-build their query string (`gen1.action_query()`): the `urls[]` brackets
  must reach the firmware literally. A normal query builder percent-encodes the parameter *name*
  to `urls%5B%5D`, which the firmware answers 200 to while applying only `enabled` — so a slot
  could be switched on and off but never edited or cleared (#38).
- A full scan's candidates come from `discovery.discover()`: the mDNS browse and
  `range_scan.sweep()` side by side. The sweep is a bare TCP connect, 256 at a time, over
  `SCAN_SUBNET` *and* every known address (#44: a browse now and then misses a live device). Keep
  its timeout at `HTTP_TIMEOUT_S`: Wi-Fi devices may need a retransmitted ARP or SYN.
- Gen2/3 `rgb` and `rgbw` are different channel kinds because they are different components
  (`RGB.*`, `RGBW.*`). There is no `White` component: a white profile reports `light:N` (#26).
- *Edit* in the slot editor asks `/api/url/build` for the target's own parameter names, so a
  Gen1-style `timer` on a Gen2/3 target fills the `toggle_after` field (#43).
- `POST /api/scan?scope=known` re-reads only the inventoried IPs (`discovery.known_addresses()`)
  and never marks anything offline when the inventory is empty; it refuses with a message instead
  (#35). Both scopes go through `ScanManager`, so the 409 still holds.
- `Database.transaction()` is the only way to run several statements as one unit; `db.execute()`
  takes the connection lock per statement, which let two concurrent `rebuild_edges()` calls (a
  scan finishing while a slot is saved) collide on `edges.id`.
- A save that leaves a slot disabled reports it in the editor with a "show inactive actions"
  shortcut: the edges *are* created, the default view just hides them, which otherwise reads as a
  write that did nothing (#37).
- Ports are painted into the node's image, so Cytoscape cannot hit-test them. `slotAt()` in
  `GraphView.tsx` maps a click back to a port row using the geometry the renderer used; that is
  one way to open the slot editor — a synthetic `tap` carries no position, which means the node
  itself. The other way is the slot rows in the device drawer, which are buttons (#36); the port
  is a small target and a dense graph can make it unhittable.
- `edges` is a derived cache: `rebuild_edges()` runs at the end of every scan, never incrementally.
- Snapshot comparison ignores volatile fields (`adapters/base.py`): `VOLATILE_KEYS` everywhere,
  plus `VOLATILE_IN_CONTAINER` for generic names that are live readings only inside `meters[]`,
  `emeters[]`, `rollers[]`, `relays[]`, `lights[]` — so a setting that merely shares a name such
  as `power` is still compared (#12). What is stored stays the verbatim dump. When a snapshot
  *is* kept, the changed key paths are logged at INFO: that is how an unlisted volatile field
  gets found on real hardware.
- Every scan goes through `ScanManager`, the boot scan included (#11); it is the only thing that
  makes `POST /api/scan` answer 409 while one runs.
- Target classification uses `match_shelly_path()` (path shape alone), command extraction uses
  `match_command()` (path + query), so one host can never split into an external node and a
  ghost (#13).
- `POST /api/devices/{id}/rescan` (#17) re-reads one device through `rescan_device()` and
  rebuilds the edges; it is refused with 409 while a full scan runs. It is one endpoint beyond
  the original Phase 1 surface, added to SPEC §3.6 on 2026-12-22.
- Device ids are MAC-derived and stable; IPs are not. Upserts key on the id. `gen1_device_id()`
  in `adapters/base.py` is the only place a Gen1 id is formed — the full-inventory path and the
  partial path used for a device that refuses inventory must agree, or the same device is stored
  twice (#27). The hostname is a fallback only: changing it in the device's UI must not orphan
  everything keyed on it (#28).
- `migrate_device_ids()` runs at startup (outside demo mode, whose fixtures are hand-named) and
  re-keys any record whose stored `raw_info` says it should be called something else. Channels,
  slots and URLs are dropped and rebuilt by the next scan; credentials, config snapshots and the
  node's position move across, because they cannot be re-read from the device.
- A scan that finds another record on the same IP absorbs it when the MAC matches, and parks it
  at `unassigned:` only when it is genuinely a different device.
- `scan_runs` rows left open by a restart are closed at startup (#29); `ScanManager` also writes
  an end on cancellation, which covers the orderly shutdown.
- `catalogue.py` is the single place that knows the §8.1 settings. A setting is encoded into *native
  fields* named by the path the device reports them under (`relays.0.auto_off`, `switch:0.auto_off`);
  writing, verifying, the changed-since-preview check and reverting all work on those paths. A revert
  replays the old native fields, not the old value: a Gen2 `auto_off: false` keeps its own delay.
- `bulk.py` keeps plans and jobs in memory only, because a plan can hold the MQTT password. Anything
  that turns a plan, a request or a device's answer into text must not show it: `Change` hides values
  from `repr`, `DevicePlan.redact()` cleans device errors, the 422 handler omits pydantic's `input`,
  and `gen1.write_settings()` posts a form because httpx logs every URL.
- Two Gen1 side effects are catalogue rows with `offered=False` (`location_auto`, `cloud`), so that the
  preview shows them and a revert undoes them. Switching `tzautodetect` on blanks the location until a
  lookup answers, and it often does not: `_await_location()` falls back to the old values.
- Gen2/3 request bodies are plain UTF-8 (`gen2.rpc()`), never httpx's `json=`: the firmware does not decode
  `\uXXXX` and stored "Sótão" damaged (#76).
- A Gen2/3 snapshot also holds `schedules`, `scripts` (with code) and `kvs` (`gen2.snapshot_parts()`), read
  on every scan because `cfg_rev` does not move when they change. A part that fails to read keeps its last
  known value; it must never look deleted, and it never costs the device its inventory. A change in `kvs`
  alone refreshes the latest snapshot. Pinned snapshots are neither changed nor pruned.
- `discovery.remove_device()` forgets an offline device and never talks to it. Tables with a foreign key to
  `devices` cascade; `node_layout` has none and is deleted by hand. `audit_log` stays.
- New columns go into both `SCHEMA` and `ADDED_COLUMNS` in `db.py`: existing databases only get the second.
- The demo's offline device (`OFFLINE_ID`) comes back on a restart, not on a scan, once it was removed.
- `transfer.py` is pure logic and the only place that knows what a replacement copies: `ROWS` (allow-list),
  `NEVER` (left behind on purpose), and everything else is reported as not copied. `build_steps(wanted, live)`
  is both the preview and the check: after writing it is run again, and whatever still differs did not arrive.
- `replace.py` runs on the `bulk.py` plan and job machinery through `Batch.runner`. The address is the last write to
  the new device; no other device is written before the new one is verified. A password cannot be read back, so
  only an accepted write counts. A second attempt at the same pair continues the first record and its snapshot.
- Between devices of one family only the *host* of a URL changes (`transfer.swap_host()`), never through the generator.
- Anything shown, logged or stored in `replacements` passes URLs through `redact_url()`; the `httpx` logger is at
  WARNING because it logs every URL.
- `translate.py` is pure logic and the only place that knows Gen1 → Gen2/3. It returns a `Wanted`, so preview, writing and
  verification are those of `replace.py`. What has no counterpart goes to `not_copied` under a `gen1:…` key: a `set:…`
  key would drop the change of that name. `rebuild_url()` returns a reason instead of guessing.
- A changed `invert_directions` restarts a Gen2/3 cover by itself, so it is written alone (`cover:0#turn`), last, and
  `_sit_out_restart()` waits. `SimulatedLan.leaving` imitates it.
- `device_addresses` is written only in `upsert_device()` and `seed_addresses()`. `links.py` derives everything else from it on
  every request; nothing about a broken link is stored, except `link_confirmations` (a hash, as a URL may hold a password).
- `links.py` writes through `ReplaceManager._rewrite()`, so a repair has the same checks as the callers of a replacement.
- A table added to `db.py` must be considered in `backup.TABLES`, in an order that satisfies the foreign keys. A column added later
  makes older backup files incomplete: `check()` wants exact columns, so raise `VERSION` and fill the gap for older files.
- A restore is a `Replacement` with one unit and `kind="restore"`: no record in `replacements`, no address step.
- Previews and results are drawn by `PlannedDevice` and `AppliedDevice` in `changes.tsx`; bulk settings has its own.
- A rollback sends the callers' old URLs byte for byte from the record; only one stored without its password is rebuilt.
- `demo_lan.py` (`SimulatedLan`) answers like real devices, from the database. It is the demo's network and the double
  in `test_replace.py`. Like `FakeLan`, extend it when hardware shows something new. The demo's snapshots must hold
  the actions too (`_describe_actions()`), as real ones do.
- `devices.status = 'replaced'` devices are not scanned, not resolved to and hidden from the graph. One that answers
  again becomes active in `upsert_device()`, and the scan says so in `notices`.
- Only a complete inventory may clear a stored name (`upsert_device(complete=True)`).
- Gen1: relay and roller fields are written under the page's names, not the reported ones (`gen1.field_target()`),
  and an empty name is ignored (#79). Gen2/3: `in_mode` and `initial_state` go in one request, after the input type.
- `FakeLan` in `test_bulk.py` imitates what the real firmware was seen to do. Extend it when hardware
  shows something new, rather than only fixing the code.
- `DATA_DIR` (dev-only, default `/data`) is the one env var not in the §3.2 table.

### Commands
`make dev` · `make build` · `make demo` · `make up` · `make test` (pytest + tsc).

## Issue tracking

Phase 1 Definition-of-Done checkboxes are issues #1–#8 (label `definition-of-done`), plus #9,
#10 and the enhancement #17; all carry `phase-1`. `docs/PHASE1-ISSUES.md` indexes them. Real-LAN testing filed
bugs #11/#12/#13 and added result comments to #2/#3/#5/#6/#7/#10; #1/#8/#9 are closed as
verified. Full write-up in `docs/PHASE1-REALLAN.md`.

Phase 2 Definition-of-Done checkboxes are #19–#25 (`definition-of-done`, `phase-2`, milestone
*Phase 2 — guided action editing*), plus the spec gaps #26 and #33. #19/#20/#22/#23/#25 are
closed with the covering test named in each; #24 is covered by tests and needs one press of
Test on hardware; #21 is the hardware pass. (All four were verified on hardware and closed on
2026-12-18; #41 and #42 are the follow-up defects.) The 2026-10-28 round filed #35–#38 and #39; #35–#37
are closed, #38 and #39 are fixed and wait on hardware. The prompt for that pass is a comment
on #21.

Phase 3 Definition-of-Done checkboxes are #48–#55 (`definition-of-done`, `phase-3`, milestone
*Phase 3 — bulk base configuration*); the pull request for the branch closes them.

Phase 4 Definition-of-Done checkboxes are #57–#75 (`definition-of-done`, `phase-4`, milestone 4), in the
order of SPEC §9.10: #57–#58 step 4.1, #59–#63 4.2, #64–#65 4.3, #66–#67 4.4, #68–#69 4.5, #70–#71 4.6,
#72–#73 4.7, #74–#75 every step.

## Manual work handed over

- [x] **Create the milestone *Phase 1 — discovery, inventory, graph* and attach #1–#10.** Done.
- [x] **Verify `make demo` on a machine with Docker registry access** (#9). Verified 2026-08-30:
      two-stage image builds, `/api/health` 200, `/api/graph` 8 nodes / 7 edges, SPA + assets
      load, `/api/*` 404s, SPA deep-link fallback, headless-Chromium render of the fixture
      network with **zero console/page errors**. Details in `docs/PHASE1-REALLAN.md` / #9.
- [x] **Real-LAN testing (#2–#7)** — done 2026-08-30 against a live 15-device LAN
      (`192.168.33.0/24`, Gen1 + Gen2). **mDNS #2, offline #5, layout-persist #6, console #8
      PASS.** **#7 FAILS** (Gen1 snapshot churn — #12). **#3 caveats** (#13). Bugs #11/#12/#13
      filed, comments on #2/#3/#5/#6/#7/#10, #1/#8/#9 closed. See `docs/PHASE1-REALLAN.md`.
- [x] **Fix bugs #11 (startup-scan race), #12 (Gen1 snapshot churn), #13 (resolver split node).**
      Fixed with regression tests; #11 and #13 reproduce in the suite and are verifiable here.
- [x] **Validate #12 on the real LAN.** Done 2026-10-26: live readings in `meters[]`/`rollers[]`/
      `relays[]` were the cause; after the fix three untouched scans wrote 0 rows across 11 Gen1
      devices and a rename wrote exactly one. DoD #7 passes. Details in `docs/PHASE1-REALLAN.md`.
- [x] **One more 3-scan run after the container-scoping follow-up.** Done 2026-10-27 on `main`
      @ 83c1a5b: 0 new rows on every device, no `config changed` log lines.
- [x] **Settle the §3.5 dimmer gap.** Done: dimmer rows, plus the two more the generator
      needed (Gen1 `go=to_pos`, Gen2 `Light.Toggle`). SPEC §1.3/§2/§3.5/§4 amended.
- [x] **Gen2/3 RGBW commands (#26)** — done 2026-12-22 from Shelly's documentation; not verified on
      hardware, as no such device is on the LAN.
- [x] **`POST /api/devices/{id}/rescan` (#17)** is in SPEC §3.6 since 2026-12-22.
- [x] **DoD #4** — validated 2026-10-27 on Gen1 and Gen3: lock, credential entry, and removing
      the password then re-scanning all work. The one defect found (rejected credentials hid the
      form) is fixed.
- [x] **Gen3 discovery (#2)** — Gen3 relays found by mDNS and by range scan. The test Gen3 is
      `192.168.33.143` (`S3SW-002P16EU`); `.175` (`S3SW-001P16EU`) is back since 2026-12-28, with firmware 2.1.1 (#82). Gen3 RGBW and cover: no device.
- [x] **40-device scan timing (#6)** — 11.9 s with 40 simulated devices; the real /24 went from 56 s to 11 s.
- [x] **Credentials follow-up (#4)** — passed 2026-12-22 on `.41` (Gen1) and `.143` (Gen3).
- [x] **File-or-fix from the 2026-10-27 pass:** #27–#30 fixed in PR #32, closed 2026-12-18.
- [x] **Fix the dead action on device `192.168.33.32`** ("Kitchen entrance switch"): now
      `/white/3` on the RGBW2 and resolves `ok`. Verified 2026-10-27.
- [x] **Phase 2 hardware pass (#21, with #38, #39, #24)** — done 2026-12-18 on one Gen1
      (`192.168.33.41`) and one Gen2 (`192.168.33.31`) device; both restored byte for byte.
      Results, evidence and what was not covered in `docs/PHASE2-HARDWARE.md`. #21, #38, #39
      and #24 are closed as passing.
- [x] **Fix #42 and #41** — done 2026-12-18 on the working branch, re-verified on `.31` and `.41`
      (details in `docs/PHASE2-HARDWARE.md`, "Follow-up"). Both issues stay open until PR #40
      merges, which closes them.
- [x] **Left over from the hardware pass** (canvas port, changing a URL, a Gen3 write) — passed
      2026-12-22 on `.143`.
- [x] **Physical unplug (#5)** — passed 2026-12-22 on `.31`: offline while unplugged, online again after,
      its 3 edges unchanged throughout. Details in `docs/PHASE1-REALLAN.md`.
- [x] **Approve or change the Phase 3 plan** (SPEC §8) — approved as drafted, 2026-12-24.
- [ ] **Switch location detection back on for `192.168.33.41`** (Internet & Security → time zone, or
      `/settings?tzautodetect=true`). It was on before the Phase 3 tests; its lookup stopped answering, so
      the time zone and location are set by hand for now.
- [x] **Approve or change the Phase 4 plan** (SPEC §9) — approved as drafted, 2026-12-27.
- [x] **Let the dev host sign in to the new Docker host `192.168.33.9`** — done. The container runs on
      `192.168.33.9:8099` since 2026-12-27, and the old one is deleted.
- [x] **For step 4.2:** unplug `.31` — done 2026-12-28; both address choices pass (`docs/PHASE4-HARDWARE.md`).
- [ ] **For step 4.5 (#69):** factory-reset one test device, put it back on the Wi-Fi with Shelly's app, run a full scan, then
      *Restore…* in its panel.
- [ ] **Optional, for step 4.3:** with an action on a button of `.143`, press the button once; the app cannot simulate it.
- [x] **Fix #46** (user report, 2026-12-23) — reproduced and verified in the browser on `.41`.
- [x] **Decide on #39** — done 2026-12-18: option 2, an untouched row is re-sent byte for byte.
      SPEC §5.1 amended.
