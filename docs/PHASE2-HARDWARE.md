# Phase 2 — hardware pass (2026-12-18)

Run against the live network from branch `claude/phase-1-spec-implementation-289yws` @ `82eefa0`
(it carries the #39 fix and the #24 test; neither is on `main` yet). Built and started with
`update-deploy.sh` (`docker compose`, host networking), `SCAN_SUBNET=192.168.33.0/24`,
`SCAN_INTERVAL_MIN=0`, `DEMO_MODE=false`; a full scan found 19 devices. Prompt: the comment on #21.

This pass **writes to real devices**. It wrote only to the two test devices the user named, only to
slots nobody uses, and restored both afterwards.

## Test devices

| Role | Device | What was written |
|---|---|---|
| Gen1 | `192.168.33.41` SHSW-25 "Dining wall switch" (`shsw-25-A4CF12BA725D`), relay mode | Only `roller_open_url:0` and `roller_stop_url:0`. In relay mode a roller event cannot fire, so nothing written here can trigger. Its two live slots (`longpush 0` → own relay, `shortpush 1` → `.39`) were never touched. |
| Gen2 | `192.168.33.31` Plus2PM "Entrance switch" (`shellyplus2pm-b8d61a89f210`) | One webhook, created and deleted (event `switch.off`, relay 1), pointed at the app's own `/api/health`. The live hook 1 ("Turn off all lights" → Home Assistant) was never touched. |
| Target | `192.168.33.11` SHSW-25 "Office entrance switch" | Never written. It only appears as the target of built URLs, and in one read-only `GET /status` for the Test button. All 15 of its slots are production webhooks, so Gen1 writes went to `.41`. |

**Safety.** Before the first write, `GET /settings/actions` (`.41`, `.11`) and `Webhook.List`
(`.31`) were saved. After the pass `.41`'s 15 slots and `.31`'s webhook list were compared with the
backups: **identical**. The harness also removes any webhook that was not in the backup if a step
fails.

## Definition-of-done results

| Issue | Check | Result |
|---|---|---|
| #21 Gen1 | Add a built URL to an empty slot through the editor; it is on the device | **PASS** (UI and API). Wizard preview `http://192.168.33.11/relay/0?turn=toggle`; the device's `/settings/actions` shows the slot enabled with exactly that URL. |
| #21 Gen2 | Create a webhook for an event that has none; the slot id becomes `…:hook:{id}` | **PASS** (UI and API). Device hook id 2: `switch.off`, cid 1, enabled, the URL. Slot id `shellyplus2pm-b8d61a89f210:hook:2`. |
| #21 Gen2 | Edit that webhook | **PASS** (API). New URL and disabled landed on the device. |
| #21 Gen2 | Remove the last URL; confirm; the webhook is gone from the device | **PASS on the device** (UI and API). The unconfirmed attempt is refused with 409 and the browser confirm dialog appears. **Defect #42**: the confirmed delete answers 404 and the event has no slot until the next scan. |
| #38 Gen1 | Add, change, remove, disable, enable | **PASS** (API, 6 saves, 142–204 ms each). Before the fix only enable/disable worked. |
| #39 | Change only `enabled` on a slot holding a legacy `/relay/0?turn=on` aimed at a Gen2 device | **PASS.** The URL stayed `http://192.168.33.31/relay/0?turn=on` byte for byte on `false→true` and `true→false`. Control: a row that was really changed was re-emitted as `/rpc/Switch.Set?id=0&on=false`. |
| #24 | Test shows the real HTTP status, not "simulated" | **PASS.** `200` (11 ms) for `/api/health`, `200` (61 ms) for a read-only `GET /status` on a real device, `404` (12 ms) for a dead path; `simulated=false` throughout. **Defect #41**: an unreachable host shows `HTTP null · 3014 ms`. |
| #23 evidence | A verify mismatch is a visible error, never a fake success | **PASS, by accident.** Saving `enabled: true` on an empty Gen1 slot: the firmware keeps `enabled=false`. The editor showed "the device did not store what was sent" with the sent and stored states; audited as `failed:verify_mismatch`. |
| #25 evidence | One audit row per write attempt | **PASS.** 21 rows for the pass: 17 `slot_update` verified, 3 `webhook_delete` verified, 1 `failed:verify_mismatch`. (A write refused before it reached the device, such as the 409, is not an attempt and has no row.) |

## What was exercised, and how

- **Through the real editor** (headless Chromium: node → drawer slot row → wizard → "Save to device"):
  Gen1 add and remove; Gen2 create and delete, including the browser confirm dialog. The Gen1 add
  sent one `POST /api/url/build` and one `PUT /api/slots/…`; no browser errors beyond the 409/404
  responses that the delete flow itself produces.
- **Through the same `PUT /api/slots` endpoints** the editor calls (Python harness, 17 checks):
  the Gen1 change, disable and enable steps, the #39 checks, the Gen2 edit, and the Test button.
- Every result was confirmed against the device itself, not the app: `GET /settings/actions`
  (what the Gen1 web UI renders) and `Webhook.List` (what the Gen2 UI renders).

## Gen1 detail (`.41`)

| Step | Device afterwards |
|---|---|
| Add built `on` to `.11` relay 0 | enabled, `[http://192.168.33.11/relay/0?turn=on]` |
| Change to `toggle` | enabled, `[…/relay/0?turn=toggle]` (one URL, not two) |
| Remove | disabled, `[]` |
| Re-add `off`, disable (URL kept), enable again | `[…/relay/0?turn=off]` kept through both toggles |

Graph effect: the edge appears right after the save without a re-scan (`on`, `ok`) and is gone
after the remove.

## Gen2 detail (`.31`)

| Step | API | Device |
|---|---|---|
| Create (raw external URL) | 200, 695 ms | hook 2 `switch.off` cid 1, enabled |
| Edit (built URL to `.11`, disabled) | 200, 506 ms | enable false, `[http://192.168.33.11/relay/0?turn=off]` |
| Remove last URL, no confirm | 409 `confirm_delete` | hook still there |
| Remove last URL, confirmed | **404**, 433 ms | hook gone (`Webhook.List` equals the backup) |

## New bugs

| Issue | What | Status |
|---|---|---|
| #41 | `POST /api/url/test` to an unreachable host returns `error: ""` (`str()` of an httpx timeout is empty), so the editor prints `HTTP null · 3014 ms`. | fixed, re-verified (see below) |
| #42 | Deleting a Gen2/3 webhook: the PUT answers 404 although the device did delete it, and the event's empty slot is missing until the next scan, so nothing can be added to that event again before a re-scan. | fixed, re-verified (see below) |

## Follow-up: #41 and #42 fixed and re-verified (2026-12-18)

Both defects were fixed on the same branch and checked again on the same two devices.

**#42.** `slots._replace_hook_slot()` deletes the webhook's slot and, in the same transaction, puts
the event's empty `…:newhook:{event}:{cid}` slot back (the one inventory synthesizes). It returns a
sibling webhook's id instead if the device has more than one for that event and component, and puts
nothing back for an event the UI cannot name, since inventory would not either. `apply_slot_update()`
now returns that id, so the confirmed delete answers `200` with the empty slot.

| Check on `.31` | Before | After |
|---|---|---|
| Confirmed delete, by API | `404` | `200`, `id = …:newhook:switch.off:1`, no URLs, disabled |
| Delete, in the editor | `409` → confirm → `404`, panel closes | `409` → confirm → `200`, panel stays open on the empty slot |
| The event right after the delete, no re-scan | no slot | `…:newhook:switch.off:1` present, deleted hook slot absent |
| Add a URL to that event again, no re-scan | impossible | `200`, new webhook, slot id `…:hook:2` |

**#41.** `test_url()` now builds its error from `_failure_reason()`: `no answer within 3 s` for an
httpx timeout (the limit is `HTTP_TIMEOUT_S`), otherwise the message, otherwise the exception
class name. The editor also takes its failure branch whenever there is no status code, so an empty
message can no longer fall through to the HTTP branch.

| Check | Before | After |
|---|---|---|
| Test on `http://192.168.33.250:9/x` (nothing listening), in the editor, nothing saved | `HTTP null · 3014 ms` | `failed: no answer within 3 s` |

**Tests.** Backend `322 passed, 16 skipped` (was 313): the demo and device-level delete tests now
assert `200` and the empty slot, plus a regression for adding the event again, four tests of the
slot-replacement helper (last webhook, sibling, other component, unnamed event) and four of the
failure reason. Against the previous `slots.py` the six tests that cover the two bugs fail. The
frontend typechecks. Both devices were restored again: `.41`'s 15 slots and `.31`'s webhooks equal
the pre-test backups.

## 2026-12-22: the checks this pass had not covered

Driven in a browser against the Gen3 `192.168.33.143` (`S3SW-002P16EU`), which had no webhooks before
and has none after. Each write was confirmed by reading `Webhook.List` from the device.

| Check | Result |
|---|---|
| Create a webhook from the drawer | `200`, on the device |
| Open the editor by clicking the **port on the canvas** | opens that slot |
| **Edit** an external URL into a Shelly command | form pre-filled; device holds `/rpc/Switch.Set?id=1&on=false` |
| Edit it again, `off` → `toggle` | form pre-filled; device holds `/rpc/Switch.Toggle?id=1` |
| Edit a Gen1-style URL (`/relay/1?turn=off&timer=30`) and change nothing | `toggle after` shows 30; URL kept byte for byte |
| Then change 30 to 40 | device holds `/rpc/Switch.Set?id=1&on=false&toggle_after=40` |
| Remove the last URL, twice | `409` → confirm → `200`, webhook gone |

The editor had no way to edit an existing URL, contrary to SPEC §4. Filed as #43 and fixed before
this run. One limit: colour values in a URL (`red`, `green`, `blue`, `rgb`) are not in the §3.5
table, so changing such a URL in the form drops them. The preview shows the URL that will be written.

## Issue handling

Comments with these results were added to #21, #38, #39 and #24, which are closed as passing.

## 2026-12-23 — removing the last URL of a Gen1 slot (#46)
The mismatch noted above as "PASS, by accident" was a defect: the firmware switches an empty slot off,
and the app reported that successful write as failed. The user hit it on `.22`. Checked on `.41`
(`longpush_url`, index 1) through the browser, same clicks on both versions:

| | Before the fix | After |
|---|---|---|
| Device after the first save | `enabled: false`, no URLs | same |
| Answer | 502 `verify_mismatch` | 200 |
| Editor | error, "Slot enabled" still ticked | no error, unticked |
| Edge in the graph | still drawn | gone |

The editor's handling of a real mismatch was checked with a simulated 502 answer; the backend part is
covered by tests. `.41` ended identical to its state before the check.
