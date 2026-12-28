# Phase 4 — hardware results

## Step 4.2, replacing a device of the same family (2026-12-27 and 2026-12-28)

Test devices: `192.168.33.41` and `.11` (Gen1 2.5, fw 1.14), `.31` (Gen2 Plus 2PM, fw 1.7.6) and `.143`
(Gen3 2PM, fw 1.4.99), through a temporary copy of the app and its database.

| Item | Result |
|---|---|
| Address change keeps the Wi-Fi password (§9.9.1) | **Yes on both generations.** `.143` to `.250` and `.41` to `.251`, and back. |
| Time to answer at the new address (§9.9.2) | Gen1 0.8 s and 1.7 s; Gen3 4.3 s to a fixed address and 8.1 s back to DHCP. The write itself is answered at the old address. No restart. |
| Gen1 → Gen1, own address | **Pass.** `.41` → `.11`: 23 changes written and verified in 3.0 s, rolled back in 2.5 s. Both devices identical to their backups. Location left out on purpose, to keep the detection on `.11`. |
| #63 occupied address | **Pass.** Taking over `.31` while it answered was refused at the preview, and nothing was written. |
| #60 `.31` → `.143`, address taken over | **Pass.** `.31` unplugged. 25 changes verified in 22 s; `.143` answered at `.31`, and the unchanged URL stored on `.21` switched its relay. Rolled back in 13 s. |
| #60 `.31` → `.143`, own address | **Pass.** 24 changes on `.143` and the two actions of `.21` that called `.31`, verified in 16 s with the restart of `.143` allowed. Only the host changed in both URLs, and the disabled one stayed disabled. The new URL switched the relay. Rolled back in 14 s. |
| #60 state afterwards | `.143` and `.21` identical to their backups after each rollback. |

## Step 4.3, replacing a Gen1 by a Gen2/3 (2026-12-28)

| Item | Result |
|---|---|
| #65 `.41` → `.143`, own address | **Pass.** 19 changes, two of them actions, verified in 12 s with the restart of `.143` allowed. `.41` was only read, and identical afterwards. Not copied and listed: the appliance type of both relays. |
| #65 rollback | **Pass.** 11 s. `.143` identical to its backup. |
| Preview of the 13 other Gen1 devices on the LAN | Read only, nothing written. Every action was either translated or listed with a reason. |

## Step 4.4, repairing links (2026-12-28)

| Item | Result |
|---|---|
| Repair on both generations | **Pass.** One action on `.41` and one, disabled, on `.143` called an address nobody has. The app offered the right URL for both and wrote them in 0.5 s; only the host changed and the disabled one stayed disabled. Both devices identical to their backups afterwards. |
| The LAN as it is | No broken, suspicious or unknown link among its 30. |

The address history was entered by hand in a copy of the database, instead of moving a device to another address.

## Step 4.5, backup and restore (2026-12-28)

| Item | Result |
|---|---|
| Restore one device, both generations | **Pass.** On `.41` the device name and a relay name were changed, on `.143` a relay name and its auto-off time. Restoring the latest saved configuration brought back exactly those four values, in 1.5 s and 1.0 s, and a second preview found nothing to change. Both devices identical to their backups. |
| Moving to another app | **Pass.** An export with passwords of a copy of the real database (19 devices, 159 saved configurations, 771 KB) was imported into an empty app in 0.1 s; all tables and the derived edges are the same in both. |
| Restore after a factory reset (#69) | **Not done.** It needs somebody to put the device back on the Wi-Fi. |

## What the devices taught us
- **A Gen2/3 cover restarts by itself** about 2 s after `invert_directions` changes, refuses writes until then (error
  −109) and is back after 8–9 s. This would also have broken a cover copied in step 4.2; both wait for it now.
- **`match_input` needs `in_mode: follow`**; every other input mode refuses it.
- **Gen2/3 answers Gen1 URLs** under `/relay`, `/roller` (cover profile) and `/light`, `timer` included, but not `/white`,
  `/color` or `/status`.
- **A webhook can call its own device** by its address. With `localhost` nothing happened.
- **Gen1 names of fields.** A few settings are written under another name than they are reported under:
  a roller's `button_type` is written as `btn_type`, `coiot.enabled` as `coiot_enable`, the time server is switched
  off with an empty `sntp_server`, and `coiot_peer` is cleared with `mcast`.
- **Gen1 ignores an empty name** and answers 200 (#79).
- **Gen1 safety settings** of a roller are accepted only while `input_mode` is `onebutton`.
- **Gen1 mode change** needs no restart and keeps the actions. Relay settings can be written in roller mode and the
  other way round.
- **Gen2/3 checks an output against its input**: `momentary` needs an input of type `button`, and an `initial_state` other
  than `match_input`. The input is written first, and the two output fields go in one request.
- **Gen2/3 refuses a whole request** for one bad field. The app then sends it again field by field, so that one refused
  setting does not hide the others.
- **Gen2/3 profile change** restarts the device (8–9 s), deletes its webhooks and schedules and sets its inputs back to
  `switch`.
- **Double and triple push** are called `input.button_doublepush` and `input.button_triplepush` (#78).

- **A new Gen2/3 device has its own Wi-Fi network on, without a password.** It is not copied, and the first run did
  not say so although `.31` had it switched off. The report now asks to switch it off.

## Not covered
- **Step 4.3, a real button press.** The two actions were read back from `.143`, but the firmware has no way to simulate a
  press (`Input.Trigger` does not exist, and inverting the input fires no event). That a webhook reaches its own device was shown with `switch.on`.
- **Step 4.3 with the address taken over**, a roller and a weekly rule: only against the simulated devices. `.41` was
  not unplugged. The schedule formats and the cover profile were tried on `.143` one by one.
- The wall button of `.21` was not pressed: its stored URLs were read back and called from the dev host.
- Gen1 lights, plugs and energy meters, and Gen2/3 covers and lights: there is none among the test devices. The names come
  from the documentation, and the read-back reports a field that does not stick.
- A device with a password, and a real MQTT broker.
