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

| Issue | What |
|---|---|
| #41 | `POST /api/url/test` to an unreachable host returns `error: ""` (`str()` of an httpx timeout is empty), so the editor prints `HTTP null · 3014 ms`. |
| #42 | Deleting a Gen2/3 webhook: the PUT answers 404 although the device did delete it, and the event's empty slot is missing until the next scan, so nothing can be added to that event again before a re-scan. |

## Not covered

- Opening the editor from a **port on the canvas**. The drawer path was used; the port is a small target in a dense graph.
- A Gen3 write. No Gen3 device was named (`192.168.33.175` is a Gen3 relay on the LAN).
- A UI-driven *change* of an existing URL, and the UI Test button. They were exercised through the API only.
- The credentials follow-up (#4) is a separate item and was not part of this pass.

## Issue handling

Comments with these results were added to #21, #38, #39 and #24, which are closed as passing.
