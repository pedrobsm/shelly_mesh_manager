# Phase 3 — hardware results (2026-12-24)

Devices: `192.168.33.41` (Gen1 2.5, fw 1.14.0), `192.168.33.31` (Gen2 Plus 2PM, fw 1.7.6) and
`192.168.33.143` (Gen3 2PM, fw 1.4.99), through a temporary copy of the app. No other device was written.

| Item | Result |
|---|---|
| #50 one job on three generations | **Pass.** Time zone → `Europe/Athens` and auto-off 3600 s on relay 1 of each, 1.8 s in all. Only those fields changed. The time zone was visible in all three devices' own web pages; the relay timer was seen in the page of `.143` (4321 s, set through the browser) and read through the API of the other two. |
| #50 revert | **Pass.** `Shelly.GetConfig` of `.31` and `.143` identical to before, `cfg_rev` aside, and `/settings` of `.41` too once its clock had followed (under 1 s). |
| #51 device lost mid-job | **Pass.** `.31` was cut off from the app's network while its state was "running": it failed after its time-outs, the other two completed, and it held no new value. This was a dropped network path, not a pulled plug. |
| #52 changed after the preview | **Pass.** `.143` was changed by hand between preview and apply: refused, and the hand-made value kept. |
| #54 restarts | **Pass.** MQTT settings without the option: no restart (uptime ran on) and "restart needed" in the report. With it: `.41` and `.143` restarted and were back in under 10 s, relays as before. |
| #53 password | **Pass.** Not found in the app's log or its database after the MQTT jobs. |
| #49 preview | **Pass.** 18 devices in 0.6 s. Roller, cover, input and RGBW devices listed as skipped with a reason. That a preview writes nothing was checked by comparing the three test devices before and after one, and by a test. |

#48 and #55 need no hardware: `test_catalogue.py`, `test_bulk.py`, and the demo flow in a browser.

## What the devices taught us
- **Gen1 location detection.** Writing any location value switches `tzautodetect` off. Switching it on
  blanks the time zone and location (`null`, 500°) until a lookup answers. That took about 2 s the first
  two times, then no answer at all, also after a restart, after about ten lookups in a few minutes;
  probably a limit of the lookup service. Hence the fallback in SPEC §8.1.
- **Gen1 accepts any text as a time zone** and answers 200. It refuses an unknown power-on state with 400.
- **Gen1 switches its cloud connection off** the moment MQTT is enabled, before any restart, and leaves it
  off when MQTT is disabled again. A revert now switches it back on.
- **Gen2/3 `Mqtt.SetConfig`** answers "Invalid argument 'user': should not be empty!" to a password without
  a user, and to clearing the user while a password is stored. Clearing needs `user` and `pass` both null.

## Left behind
`.41` had location detection on before the tests. Its lookup no longer answers, so its previous time zone
and location were set by hand and detection is off. Everything else is as it was.

## Not covered
- A Gen1 plug, 1L, EM or 4Pro: their power-on states come from the documentation or are checked by the
  read-back only.
- A device with a password, in a bulk job. It uses the same sign-in as the slot editor.
- A real MQTT broker: the server address used had nothing listening.
- The fallback for a failed lookup, end to end on hardware. It is covered by a test; the same write was
  done by hand on `.41`.
