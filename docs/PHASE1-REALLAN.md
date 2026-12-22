# Phase 1 — real-LAN test results (2026-08-30)

Run against a live network: **15 Shelly devices** on `192.168.33.0/24`, from the
Docker image (`docker compose up`, host networking), `SCAN_INTERVAL_MIN=0`.

Hardware present:

| Gen | Models | Count |
|---|---|---|
| Gen1 | SHSW-25 (×8), SHSW-44 / 4 Pro (×2), SHIX3-1, SHRGBW2 (white mode), SHEM | 13 |
| Gen2 | SNSW-102P16EU / Plus2PM — 2× switch profile, 1× cover profile | 2 |

No Gen3 and no auth-enabled device were available, so DoD #4 and the Gen3 half
of #2 are still open.

Issues filed 2026-08-30: bugs **#11** (was "A"), **#12** ("B"), **#13** ("C"),
all on the Phase 1 milestone. Real-LAN comments added to #2/#3/#5/#6/#7/#10.
#1/#8/#9 closed as verified.

---

## Definition-of-done results

| DoD | Result |
|---|---|
| #2 mDNS + range-scan fallback | **mDNS PASS** — `method=mdns`, all 15 devices, ~11–12 s. **range PASS** — `SCAN_SUBNET=192.168.33.0/24`, all 15, but **~56 s** for a /24 (see bug note below). Gen3 untested (none present). |
| #3 device→device edges + one HA node | **PASS with caveats** — `/relay/{i}?turn=…`, `/rpc/Switch.Toggle`, HA `/api/webhook/…` all resolve correctly; every HA URL collapses onto one `Home Assistant` node. Caveats: (a) resolver bug with `?dim=`/`?brightness=` URLs — new bug #C; (b) `?dim=`/`?brightness=`-only action URLs aren't in the §3.5 table at all, so a real dimmer-step action to an inventoried device would land as `unparsed`. |
| #4 auth device shows lock, completes from creds | **UNTESTED** — no auth-enabled device on the LAN. |
| #5 unplugged device dims, keeps edges; unknown IP dangles | **PASS** — simulated by dropping `192.168.33.11` at the host firewall + re-scan: node went `online=false`, its 1 inbound and 15 outbound edges all still rendered. 3 real `dangling` edges also present (below). |
| #6 layout persists across container restart; 40-dev scan < 30 s | **layout PASS** — a `PUT /api/layout` position survived `docker compose restart` (the `./data` volume). **Timing: not proven** — mDNS scan of 15 devices ~12 s (fine); a /24 range scan ~56 s (state of the world, not 40 devices, but worth fixing — bug note). No 40-device LAN available. |
| #7 snapshot per device; changed setting → new snapshot | **FAIL** — new bug #B: every Gen1 device writes a fresh `config_snapshot` on **every** scan with no config change (Gen2 is stable). Volatile fields in Gen1 `/settings` — exactly the risk called out in the issue. |
| #8 zero console errors; `/api/health` 200 | **PASS** — headless-Chromium render of the real 15-device graph: zero console/page errors; `/api/health` 200. |

Concurrency: `POST /api/scan` correctly returns **409** while a manual scan runs —
**except** during the first few seconds after boot (new bug #A).

---

## New bugs (filed — #11 / #12 / #13)

### Bug #A → #11 — Startup scan bypasses ScanManager (concurrent scans, no 409 on boot)

**Labels:** `bug`, `phase-1` · **Milestone:** Phase 1

`backend/app/main.py:63` launches the boot scan as
`asyncio.create_task(run_scan(db, settings))` — calling `run_scan()` directly and
bypassing `ScanManager`. `ScanManager.running` stays `False` for the whole boot
scan, so `POST /api/scan` (`api.py:133`) starts a **second** concurrent scan.

Reproduced 100%: POST at t+3 s after container start → `202`; `scan_runs` shows
two overlapping rows both completing:

```
('78bfde8d','mdns',15,'2026-08-30T15:28:00Z','2026-08-30T15:28:12Z')  startup
('b90bf204','mdns',15,'2026-08-30T15:28:01Z','2026-08-30T15:28:12Z')  POST, got 202
```

After ~t+4 s further POSTs return `409` as expected.

Impact: violates SPEC §3.6; double mDNS browse + double inventory + two
`rebuild_edges()` racing on `edges`; doubles first-boot snapshots (feeds bug #B —
after one boot + one manual scan every device had 2 snapshots).

Fix: `app.state.startup_scan = asyncio.create_task(scans.start())` (and expose the
inner task for shutdown). Regression test: `POST /api/scan` → 409 while the
startup task runs.

### Bug #B → #12 — Gen1 config snapshot churns on every scan (volatile `/settings` fields)

**Labels:** `bug`, `phase-1`, `needs-hardware` · **Milestone:** Phase 1 · relates to #7

Three consecutive scans of an unchanged network:

```
snapshots/device:  scan1 -> scan2 -> scan3
  every SHSW-25 / SHSW-44 / SHIX3 / SHRGBW2 / SHEM:  1 -> 2 -> 3
  every Plus2PM (Gen2):                              1 -> 1 -> 1
```

Gen1 `/settings` (and/or `/settings/actions`) carries fields that change between
reads — candidates: `time`, `unixtime`, `wifi_sta.rssi`, `ram_free`, `uptime`,
`ratio`/meter readings. The Gen1 adapter snapshots `{settings, actions}` verbatim
and compares JSON equality, so every scan looks like a config change and the
10-snapshot ring fills with noise in ~10 scans.

Fix: strip a denylist of volatile keys (recursively) before the equality check in
the Gen1 snapshot path. Add a test: two `store_snapshot` calls with only volatile
fields differing produce **one** row. Check the Gen2 path for the same (it looked
clean here but `Shelly.GetStatus`-style fields would bite).

### Bug #C → #13 — Resolver: un-inventoried Shelly path with a non-`turn` query is classified `external`, not `unknown_shelly`

**Labels:** `bug`, `phase-1`, `spec` · **Milestone:** Phase 1 · relates to #10

Device `192.168.33.22` (SHIX3) has three action URLs to `192.168.33.25`, which is
**not** an inventoried device:

| URL | resolved as |
|---|---|
| `http://192.168.33.25/light/0?turn=toggle` | `unknown_shelly` → `dangling` ✅ |
| `http://192.168.33.25/light/0?dim=up&step=25` | `external` / `ok` ❌ |
| `http://192.168.33.25/light/0?dim=down&step=25` | `external` / `ok` ❌ |

`match_command` (`resolver.py`) only recognises `/light/{i}` when `turn=` is
present, so the `dim=` variants fall through to the generic `external` branch.
Result: **the same host renders as two nodes** — an `external` node *and* an
`unknown_shelly` ghost — which contradicts SPEC §1.1. §3.5 rule 3 says to "match
by path shape only"; the `?turn=` in the table rows is being treated as
mandatory.

Decide: either (a) match `/light|white|color/{i}`, `/relay/{i}`, `/roller/{i}`,
`/rpc/{KnownMethod}` on path shape alone for the *target-classification* step
(keep the query check only for extracting command/params), or (b) document that
non-`turn` Shelly URLs are `external`. (a) matches the spec's stated intent and
removes the split node.

---

## Comments added to existing issues

**#2** — mDNS PASS (`method=mdns`, 15/15 devices, ~12 s). Range-scan fallback PASS
(`SCAN_SUBNET`, 15/15) but ~56 s for a /24 — every dead IP burns the full
`HTTP_TIMEOUT_S` at concurrency 16 (~254/16 × 3 s). Consider a shorter connect
timeout for the sweep, or higher concurrency, or TCP-connect probe before the
HTTP GET. Gen3 still untested (none on this LAN).

**#3** — device→device labels verified on real URLs: `/relay/0?turn=toggle` →
`toggle`, `/rpc/Switch.Toggle?id=0` → `toggle` (incl. a `disabled` slot), HA
webhooks collapse to one node. Two gaps found — see new bugs #C (split node) and
the note that `?dim=`/`?brightness=` URLs have no §3.5 row. No false `unparsed` in
this network (`0 unparsed`).

**#5** — verified by firewall-dropping `192.168.33.11` + re-scan: `online=false`,
1 inbound + 15 outbound edges retained. Plus 3 genuine `dangling` edges in the
live graph (see below). Physical unplug still worth doing once but the code path
is exercised.

**#6** — layout persistence across `docker compose restart` PASS. Timing still
open: no 40-device LAN; /24 range scan ~56 s (see #2). mDNS path ~12 s.

**#7** — FAILS on real Gen1 hardware — see new bug #B.

**#10** — real-world weight for this decision: `192.168.33.11` alone fans **15**
webhook URLs (`btn_on`, `out_off`, `roller_stop`, …) to one external target, all
currently drawn as identical unlabeled `other` edges. The Gen1 action key
(`btn_on_url` etc.) is right there and would disambiguate every one of them.

---

## Live-graph dangling edges (real config issues in the tested network, not tool bugs)

1–2. `192.168.33.32` ("Kitchen entrance switch") `out_on_url` / `out_off_url` →
   `http://192.168.33.35/white/30?turn=on|off`. The RGBW2 at `.35` has white
   channels **0–3**; channel **30** does not exist → correctly `dangling`. The
   action is dead — likely meant `/white/3` or `/white/0`.
3. `192.168.33.22` (SHIX3) → `http://192.168.33.25/light/0?turn=toggle` — nothing
   at `.25` → correctly `dangling` (ghost node).

---

## Follow-up: the three bugs, fixed and re-validated (2026-10-23 / 2026-10-26)

**#11 — boot scan bypassed `ScanManager`.** Fixed: the boot scan goes through
the manager and is awaited during startup, so `running` is true before the first
request is served. Two regression tests (a non-demo app with a stubbed scan)
reproduce the old `202` and the doubled `scan_runs` row.

**#13 — one host split into an external node *and* a ghost.** Fixed by option
(a): classification matches path shape alone (`match_shelly_path()`), the query
only decides the command. The three URLs to `192.168.33.25` now land on one
ghost node. Still open, as a spec question: §3.5 has no row for `?dim=` /
`?brightness=`, so such a URL aimed at an inventoried dimmer resolves
`unparsed` — now pinned by a test so the behaviour is explicit.

**#12 — Gen1 snapshot churn.** Fixed in two passes.

1. A denylist inferred from the Gen1 documentation (clock, uptime, free memory,
   rssi, connection flags). Not enough on real hardware.
2. Validated on the live LAN (2026-10-26): three untouched scans 60 s apart
   still wrote a row on `.11` (rollers), `.34` and `.39` (meters). The
   `config changed on <id>: …` log named the paths. The live readings inside
   `meters[]`, `rollers[]` and `relays[]` were added, after which **three
   untouched scans produced 0 new rows on all 11 online Gen1 devices**, and
   renaming one device (`192.168.33.13`) produced **exactly one** row on that
   device alone. Gen2 was stable throughout.

   Afterwards the generic names (`power`, `total`, `timestamp`, `counters`,
   `ison`, `has_timer`) were scoped to the containers they belong to, so a
   setting that merely shares one of those names — `power` next to `max_power`,
   or anything in a Gen2 config — is still compared and still records a
   snapshot when it changes. `rollers[].state`, `current_pos` and `is_valid`,
   flagged during the hardware run but not observed moving, are included.

   **Worth one more 3-scan run on the LAN** to confirm the scoping did not let
   a churning field back through; the `config changed` log names it if so.

Snapshots written before the fix remain (up to 10 per device, mostly noise);
they age out as real changes arrive.

---

## 2026-10-27 — validation pass on `main` @ 83c1a5b

Read-only pass against the live 15-device LAN (now 16 records: a Gen3 relay appeared, and a stale record from a protected device; see below). Container built from `main` @ `83c1a5b` with `SCAN_INTERVAL_MIN=0` and `SCAN_SUBNET=192.168.33.0/24`. Nothing in this pass writes to a device.

### 1. Snapshot stability (#12 follow-up)
Three scans of an untouched network, 60 s apart, counting snapshot rows written during the run.

- **Result: 0 new rows on every device** (all 11 online Gen1, the Gen2 Plus2PMs, and the Gen3 relay). No `config changed on …` log lines.
- No new volatile field needed adding to `VOLATILE_IN_CONTAINER`.
- Note on the measurement: the ring holds 10 rows per device, so the total stays flat once full. The count has to be of rows written during the run, not of the total.

### 2. §3.5 table: dangling / unparsed, and dimmer URLs
- Toolbar: 17 devices (16 real + 1 stale record, see #27), **3 dangling, 0 unparsed**. The 3 dangling edges all go to `192.168.33.25`, which is not inventoried.
- The `?dim=` URLs that were `unparsed` in August now resolve: `dim down · 25%` and `dim up · 25%` (dangling, because `.25` is not a device).
- Read-only parse checks against the RGBW2 (`.35`), all as expected: `set · b=80`, `dim up · 25%`, `dim down · 25%`, `dim stop`, `on · b=80`.
- **Each device's own action URLs** (read live from `/settings/actions` or `Webhook.List`): 28 URLs, all 28 in the graph, **0 missing, 0 unrecognised**. No raw URL was found that the resolver doesn't recognise.
- The earlier dead action on `192.168.33.32` now points at `/white/3` and resolves `ok`.

### 3. External edge labels (#10)
- The two HA webhook edges read `webhook`. ✅
- The 15 edges from `192.168.33.11` to `http://192.168.33.180:11505/webhook?data=…` read **`/webhook`**. This is what SPEC §1.3 literally specifies for non-HA externals, but the 15 are indistinguishable because the event is only in the query. Filed as **#30**, a decision on the label vocabulary.

### 4. Credentials (#4 follow-up) — NOT RUN
Setting, changing and removing a device's password is a write to the device. It needs a chosen test device and an explicit go-ahead. Not done in this pass.

What the pass did find on the way: a device that was protected earlier left a second record behind. See the next section and **#27**.

### 5. Single-device re-scan (#17)
- One click on a node → **one** `POST /api/devices/shellyswitch25-BA8DE4/rescan`, HTTP 200, no console errors (headless Chromium).
- Rescan: **0.14–0.17 s**. Full scan of the /24: **56 s**.
- Rescan while a full scan runs: **HTTP 409** `scan_running`.
- Unreachable device (host firewall drop, removed afterwards): **HTTP 200** `{"ok":false,"online":false,"error":"device unreachable"}` in 3.0 s. The node goes offline; it is not an error.

### 6. Generator against the real inventory (throwaway script, never contacts a device)
For every channel of every online device, build → parse → compare channel, command and params, for each command in the channel's map, with no params and with a sample value for every param name.

- **202 pass, 10 refused.** The 10 refusals are all the bare `set` variant (no value). The builder refuses by design with a 422 naming the required param (`pos`, or `brightness`/`gain`). Every valued `set` passes.
- Covered shapes: SHSW-25 relay and roller, SHSW-44 (4 Pro) relays, SHRGBW2 white channels, SHIX3 (no channels, so nothing to build), SHEM, Gen2 Plus2PM switch and cover, Gen3 relay (S3SW-001P16EU). **Not covered:** a Gen3 RGBW or cover device; none is on the LAN (see §3.5 gap in CLAUDE.md).

### New issues from this pass
| Issue | What |
|---|---|
| #27 | A password-protected Gen1 device gets a second record; the real one is moved to `unassigned:` and the stale record is never removed. Two code paths build the id differently. |
| #28 | Gen1 device id comes from the hostname, not the MAC (SPEC §2 says MAC-derived). A hostname change would orphan the device's history. |
| #29 | `scan_runs` rows stay unfinished (`ended_at` NULL) when the container restarts mid-scan. Two rows from 2026-10-23. |
| #30 | External edges to one non-HA webhook all read `/webhook`. Label-vocabulary decision. |

### Comments posted
- #2: Gen3 relay discovered; range scan 16/16 in 56 s.
- #3: coverage 28/28, dimmer URLs resolve, generator round trip 202/212 (10 are bare `set`, refused by design).
- #5: offline via the single-device rescan path verified; physical unplug still open.
- #6: timing figures recorded; the 40-device test is still open.

### Container
Running `main` @ `83c1a5b`. The stale record for the protected device (#27) is still in the DB; it has not been removed. Nothing was deleted.

## 2026-12-22 — closing the open Phase 1 items

Branch `claude/phase1-closeout`. 18 devices online: 14 Gen1, 3 Gen2, and one new Gen3, a
`S3SW-002P16EU` (2PM) at `192.168.33.143`. The earlier Gen3 at `.175` no longer exists; its record
stays in the inventory as offline.

### Scan time (#6)
A full scan took 56 s because every unused address held one of the 16 inventory slots for the whole
timeout, after a 10 s mDNS browse. Unused addresses are now filtered by a TCP connect to port 80,
256 at a time with the same timeout, alongside the browse.

| Network | Before | After |
|---|---|---|
| Real LAN, /24, 18 devices | 56 s | **11.3 s, 11.1 s** (18/18 both times) |
| 40 simulated devices in a /24 with unused addresses | 53.4 s | **11.9 s** (all found) |

The simulation is an isolated Docker network; each fake device answers every request after 100 ms.
There is no 40-device LAN to measure.

### mDNS only (#2, #44)
Three runs with `SCAN_SUBNET` empty found 17 of 18 devices each, in 11 s, missing `.52`, `.39` and
`.52`. All 18 announce themselves; a single browse just does not always hear every one. As a full
scan marks missing devices offline, it now also checks every address already in the inventory.
Gen1, Gen2 and Gen3 were all found by both methods. Not covered, for want of a device: Gen3 RGBW and cover.

### Action URLs (#3)
Read live from each device and compared with the graph: 33 URLs, 33 stored identically, 0 unparsed.
The 3 dangling edges are real: `.22` still calls `192.168.33.25`, which does not exist.

### Credentials follow-up (#4)
Run on `.41` (Gen1, Basic) and `.143` (Gen3, digest) through a throwaway instance, so no test
password reached the real database. Every step passed on both:

| Step | Result |
|---|---|
| Password set on the device, re-scan | online, locked, "authentication required"; still one record, slots kept |
| Wrong password entered | `502` "stored credentials rejected" |
| Right password entered | `200`, full inventory |
| Password changed on the device, re-scan | "stored credentials rejected", form offered again |
| New password entered | `200` |
| Password removed, re-scan | readable, lock gone |

On `.143` the lock icon, the form and its error message were also checked in the browser. Both
devices ended without a password and with their settings unchanged.

### Physical unplug (#5) — passed
`.31` ("Entrance switch", Plus 2PM) was unplugged by hand while a script watched it, ran a full scan
when it disappeared and another when it returned. It has 2 inbound edges and 1 outbound edge.

| Time (UTC) | Event | `.31` | Its 3 edges |
|---|---|---|---|
| 17:32:35 | baseline | online | - |
| 18:13:16 | stopped answering | | |
| 18:13:32 | scan 17 finished | offline | unchanged |
| 19:21:26 | answering again | | |
| 19:21:42 | scan 18 finished | online | unchanged |

While it was unplugged, the browser showed the card greyed out with a grey dot and all three edges
still drawn; `192.168.33.25`, an address no device has, stayed a red dangling node. The word
"offline" was cut off on the card by the model name, so an offline card now shows it in the model's place.
