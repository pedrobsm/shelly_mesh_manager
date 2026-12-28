"""Gen2/Gen3 adapter — JSON-RPC over /rpc (SPEC §3.4.4)."""

from __future__ import annotations

import itertools
import json
import logging
from typing import Any

import httpx

from .base import (
    DeviceError,
    DeviceInventory,
    InventoryChannel,
    InventorySlot,
    ProbeResult,
    RpcError,
)

log = logging.getLogger(__name__)

_rpc_ids = itertools.count(1)

# Gen2/3 webhook event -> (source_kind, normalized event) table.
GEN2_EVENTS: dict[str, tuple[str, str]] = {
    "switch.on": ("relay", "out_on"),
    "switch.off": ("relay", "out_off"),
    "input.toggle_on": ("input", "btn_on"),
    "input.toggle_off": ("input", "btn_off"),
    "input.button_push": ("input", "shortpush"),
    "input.button_longpush": ("input", "longpush"),
    "input.button_doublepush": ("input", "double_shortpush"),
    "input.button_triplepush": ("input", "triple_shortpush"),
    "cover.open": ("cover", "roller_open"),
    "cover.opened": ("cover", "roller_open"),
    "cover.opening": ("cover", "roller_opening"),
    "cover.closed": ("cover", "roller_close"),
    "cover.closing": ("cover", "roller_closing"),
    "cover.stopped": ("cover", "roller_stop"),
    "light.on": ("light", "out_on"),
    "light.off": ("light", "out_off"),
    "rgbw.on": ("rgbw", "out_on"),
    "rgbw.off": ("rgbw", "out_off"),
    "rgb.on": ("rgb", "out_on"),
    "rgb.off": ("rgb", "out_off"),
    "temperature.measurement": ("sensor", "report"),
    "humidity.measurement": ("sensor", "report"),
}

# Understood when a device uses it, never offered: the documented name is `cover.open`.
ALIASES = {"cover.opened"}

# Config component key -> channel kind.
COMPONENT_KINDS = {
    "switch": "relay",
    "cover": "cover",
    "light": "light",
    "rgbw": "rgbw",
    "rgb": "rgb",
    "white": "white",
}


# A slot the device has no webhook for yet. Its id must not be mistaken for a
# real hook id, so it carries its own marker (issue #33).
SYNTHETIC_MARKER = ":newhook:"


def synthetic_slot_id(device_id: str, event: str, cid: int) -> str:
    return f"{device_id}{SYNTHETIC_MARKER}{event}:{cid}"


def hook_id_of(slot_id: str) -> int | None:
    """The device's hook id for this slot, or None when no hook exists yet."""
    _, marker, suffix = slot_id.partition(":hook:")
    return int(suffix) if marker and suffix.isdigit() else None


def component_ids(config: dict[str, Any]) -> dict[str, list[int]]:
    """`{"switch": [0, 1], "input": [0, 1], "cover": [0]}` from Shelly.GetConfig."""
    components: dict[str, list[int]] = {}
    for key in config or {}:
        name, _, idx = key.partition(":")
        if idx.isdigit():
            components.setdefault(name.lower(), []).append(int(idx))
    return {name: sorted(ids) for name, ids in components.items()}


def synthetic_slots(
    device_id: str,
    config: dict[str, Any],
    supported: dict[str, Any],
    hooks: list[dict[str, Any]],
) -> list[InventorySlot]:
    """Empty slots for events this device supports but has no webhook for.

    A Gen1 device reports every action slot it has, so the editor can fill an
    empty one; a Gen2/3 device reports only the webhooks that exist. Without
    these, the first action on a Plus or Gen3 device could never be added
    (issue #33). They carry no URL, so they stay hidden until "Show inactive
    actions", exactly like an empty Gen1 slot.
    """
    taken = {
        (str(hook.get("event") or "").lower(), hook.get("cid", 0))
        for hook in hooks or []
        if isinstance(hook, dict)
    }
    components = component_ids(config)
    slots: list[InventorySlot] = []
    for event in sorted(supported_events(supported)):
        key = event.lower()
        if key not in GEN2_EVENTS:
            # Only events we can name in the UI; an unmapped one would show up
            # as a row nobody can read.
            continue
        for cid in components.get(key.split(".", 1)[0], []):
            if (key, cid) in taken:
                continue
            source_kind, source_idx, normalized = event_for(event, cid)
            slots.append(
                InventorySlot(
                    id=synthetic_slot_id(device_id, event, cid),
                    source_kind=source_kind,
                    source_idx=source_idx,
                    event=normalized,
                    native_key=event,
                    enabled=False,
                    urls=[],
                )
            )
    return slots


def event_for(event: str, cid: int) -> tuple[str, int, str]:
    """Return (source_kind, source_idx, normalized event) for a webhook event."""
    key = (event or "").strip().lower()
    if key in GEN2_EVENTS:
        source_kind, normalized = GEN2_EVENTS[key]
        return source_kind, cid, normalized
    component = key.split(".", 1)[0] if "." in key else key
    source_kind = COMPONENT_KINDS.get(component, "input" if component == "input" else "sensor")
    return source_kind, cid, key.replace(".", "_") or "event"


async def rpc(
    client: httpx.AsyncClient,
    ip: str,
    method: str,
    params: dict[str, Any] | None = None,
    auth: httpx.Auth | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"id": next(_rpc_ids), "method": method}
    if params:
        payload["params"] = params
    # Plain UTF-8, not httpx's `json=`: that escapes non-ASCII as \uXXXX, which
    # the firmware does not decode — "Sótão" was stored as "S?t?o" (#76).
    response = await client.post(
        f"http://{ip}/rpc",
        content=json.dumps(payload, ensure_ascii=False).encode(),
        headers={"Content-Type": "application/json"},
        auth=auth,
    )
    response.raise_for_status()
    body = response.json()
    if isinstance(body, dict) and body.get("error"):
        raise RpcError(method, body["error"])
    result = body.get("result") if isinstance(body, dict) else None
    return result if isinstance(result, dict) else {}


def channels_from_config(config: dict[str, Any]) -> list[InventoryChannel]:
    """Channels come from the `switch:N` / `cover:N` / `light:N` config keys."""
    channels: list[InventoryChannel] = []
    for key, value in sorted((config or {}).items()):
        if ":" not in key:
            continue
        component, _, raw_idx = key.partition(":")
        kind = COMPONENT_KINDS.get(component.lower())
        if kind is None or not raw_idx.isdigit():
            continue
        name = (value or {}).get("name") if isinstance(value, dict) else None
        channels.append(InventoryChannel(kind, int(raw_idx), name))
    return channels


def slots_from_hooks(device_id: str, hooks: list[dict[str, Any]]) -> list[InventorySlot]:
    """Each webhook is one action slot."""
    slots: list[InventorySlot] = []
    for hook in hooks or []:
        if not isinstance(hook, dict):
            continue
        cid = hook.get("cid", 0)
        cid = cid if isinstance(cid, int) else 0
        source_kind, source_idx, event = event_for(str(hook.get("event") or ""), cid)
        hook_id = hook.get("id")
        urls = [str(u) for u in (hook.get("urls") or []) if str(u).strip()]
        slots.append(
            InventorySlot(
                id=f"{device_id}:hook:{hook_id}",
                source_kind=source_kind,
                source_idx=source_idx,
                event=event,
                native_key=str(hook.get("event") or ""),
                enabled=bool(hook.get("enable", False)),
                urls=urls,
                name=hook.get("name"),
            )
        )
    return slots


# --- what only a snapshot needs (SPEC §9.2) ------------------------------------

NO_HANDLER = 404  # the RPC error of a method this device does not have
MAX_PAGES = 200


async def read_script(
    client: httpx.AsyncClient, ip: str, script_id: int, auth: httpx.Auth | None = None
) -> str:
    """The whole code of one script.

    A long script arrives in chunks cut at a byte count. A character cut in two
    comes back as U+FFFD, so it is dropped and read again as the next chunk's
    first; `offset` counts bytes.
    """
    code = ""
    for _ in range(MAX_PAGES):
        params = {"id": script_id, "offset": len(code.encode())}
        answer = await rpc(client, ip, "Script.GetCode", params, auth)
        chunk = str(answer.get("data") or "")
        if not answer.get("left"):
            return code + chunk
        whole = chunk.rstrip("\ufffd") or chunk
        if not whole:
            break
        code += whole
    raise DeviceError(f"Script.GetCode: script {script_id} did not come to an end")


async def read_scripts(
    client: httpx.AsyncClient, ip: str, auth: httpx.Auth | None = None
) -> list[dict[str, Any]]:
    scripts = (await rpc(client, ip, "Script.List", auth=auth)).get("scripts") or []
    return [
        {**script, "code": await read_script(client, ip, script["id"], auth)} for script in scripts
    ]


async def read_schedules(
    client: httpx.AsyncClient, ip: str, auth: httpx.Auth | None = None
) -> list[dict[str, Any]]:
    return (await rpc(client, ip, "Schedule.List", auth=auth)).get("jobs") or []


async def read_kvs(
    client: httpx.AsyncClient, ip: str, auth: httpx.Auth | None = None
) -> dict[str, Any]:
    """Stored values as `{key: value}`, whichever way this firmware lists them."""
    values: dict[str, Any] = {}
    offset = 0
    for _ in range(MAX_PAGES):
        params = {"offset": offset} if offset else None
        answer = await rpc(client, ip, "KVS.GetMany", params, auth)
        items = answer.get("items") or []
        if isinstance(items, dict):  # older firmware: everything at once, by key
            return {key: item.get("value") for key, item in items.items()}
        values.update({item["key"]: item.get("value") for item in items})
        offset += len(items)
        if not items or offset >= int(answer.get("total") or 0):
            return values
    raise DeviceError("KVS.GetMany did not come to an end")


SNAPSHOT_PARTS = {"schedules": read_schedules, "scripts": read_scripts, "kvs": read_kvs}


async def snapshot_parts(
    client: httpx.AsyncClient, ip: str, auth: httpx.Auth | None = None
) -> tuple[dict[str, Any], list[str]]:
    """(what was read, names of the parts that could not be).

    A part the device has no method for is in neither. A failure here never
    costs the device its inventory: the graph does not need these.
    """
    parts: dict[str, Any] = {}
    unread: list[str] = []
    for name, read in SNAPSHOT_PARTS.items():
        try:
            parts[name] = await read(client, ip, auth)
        except Exception as exc:
            if isinstance(exc, RpcError) and exc.code == NO_HANDLER:
                continue
            log.warning("%s: %s not read: %s", ip, name, str(exc) or type(exc).__name__)
            unread.append(name)
    return parts, unread


async def inventory(
    client: httpx.AsyncClient, probe_result: ProbeResult, auth: httpx.Auth | None = None
) -> DeviceInventory:
    """Read a Gen2/3 device: device info, config, supported events, webhooks."""
    ip = probe_result.ip
    info = await rpc(client, ip, "Shelly.GetDeviceInfo", auth=auth)
    config = await rpc(client, ip, "Shelly.GetConfig", auth=auth)
    supported = await read_supported(client, ip, auth)
    hook_list = await rpc(client, ip, "Webhook.List", auth=auth)
    parts, unread = await snapshot_parts(client, ip, auth)

    merged_info = {**(probe_result.info or {}), **info}
    device_id = str(merged_info.get("id") or merged_info.get("mac") or ip)
    profile = merged_info.get("profile") or (
        ((config.get("sys") or {}).get("device") or {}).get("profile")
    )

    return DeviceInventory(
        id=device_id,
        ip=ip,
        gen=int(merged_info.get("gen") or probe_result.gen or 2),
        model=str(merged_info.get("model") or "unknown"),
        name=merged_info.get("name") or ((config.get("sys") or {}).get("device") or {}).get("name"),
        fw_version=str(merged_info.get("ver") or merged_info.get("fw_id") or "") or None,
        profile=profile,
        auth_required=bool(merged_info.get("auth_en", False)),
        raw_info=merged_info,
        channels=channels_from_config(config),
        slots=(
            slots_from_hooks(device_id, hook_list.get("hooks") or [])
            + synthetic_slots(
                device_id, config, supported or usual_events(config), hook_list.get("hooks") or []
            )
        ),
        config={"config": config, "webhooks": hook_list, "supported": supported, **parts},
        unread=unread,
    )


async def read_supported(
    client: httpx.AsyncClient, ip: str, auth: httpx.Auth | None = None
) -> dict[str, Any]:
    """`Webhook.ListSupported`, or {} from a device that cannot give the list.

    Firmware 2.1.1 answers error -113, "Response bigger than 2000", when its own
    list is too long, and has no way to ask for a part of it (#82). An unknown
    list refuses nothing: the device checks the event itself.
    """
    try:
        return await rpc(client, ip, "Webhook.ListSupported", auth=auth)
    except RpcError as exc:
        log.warning("%s: list of events not read, using the usual ones: %s", ip, exc)
        return {}


def usual_events(config: dict[str, Any]) -> dict[str, Any]:
    """The events every device has for the components it reports, as `ListSupported` gives them."""
    components = component_ids(config)
    return {"types": {
        event: {} for event in GEN2_EVENTS
        if event not in ALIASES and event.split(".", 1)[0] in components
    }}


def supported_events(supported: dict[str, Any]) -> set[str]:
    """Event names `Webhook.ListSupported` reports for this device."""
    types = (supported or {}).get("types")
    return set(types) if isinstance(types, dict) else set()


async def write_hook(
    client: httpx.AsyncClient,
    ip: str,
    hook_id: int,
    enabled: bool,
    urls: list[str],
    auth: httpx.Auth | None = None,
) -> None:
    """`Webhook.Update {id, enable, urls[]}` for a hook the device already has."""
    await rpc(
        client, ip, "Webhook.Update", {"id": hook_id, "enable": enabled, "urls": urls}, auth
    )


async def create_hook(
    client: httpx.AsyncClient,
    ip: str,
    cid: int,
    event: str,
    enabled: bool,
    urls: list[str],
    name: str | None = None,
    auth: httpx.Auth | None = None,
) -> int:
    """`Webhook.Create` for a slot with no hook yet; returns the new hook id.

    The event is validated against `Webhook.ListSupported` first, because a
    device rejects an unknown event with an error that says nothing useful.
    """
    supported = supported_events(await read_supported(client, ip, auth))
    if supported and event not in supported:
        raise DeviceError(f"this device does not support the event {event!r}")
    params: dict[str, Any] = {"cid": cid, "event": event, "enable": enabled, "urls": urls}
    if name:
        params["name"] = name
    result = await rpc(client, ip, "Webhook.Create", params, auth)
    hook_id = result.get("id")
    if not isinstance(hook_id, int):
        raise DeviceError("Webhook.Create returned no hook id")
    return hook_id


async def delete_hook(
    client: httpx.AsyncClient, ip: str, hook_id: int, auth: httpx.Auth | None = None
) -> None:
    """`Webhook.Delete {id}` — used when the last URL of a slot is removed."""
    await rpc(client, ip, "Webhook.Delete", {"id": hook_id}, auth)


async def read_hook(
    client: httpx.AsyncClient, ip: str, hook_id: int, auth: httpx.Auth | None = None
) -> tuple[bool, list[str]] | None:
    """Re-read one hook for the verify-after-write; None once it is gone."""
    hooks = (await rpc(client, ip, "Webhook.List", auth=auth)).get("hooks") or []
    for hook in hooks:
        if isinstance(hook, dict) and hook.get("id") == hook_id:
            urls = [str(url) for url in (hook.get("urls") or []) if str(url).strip()]
            return bool(hook.get("enable", False)), urls
    return None


_COMPONENT_NAMES = {"ble": "BLE", "knx": "KNX", "rgb": "RGB", "rgbw": "RGBW"}


async def write_config(
    client: httpx.AsyncClient,
    ip: str,
    component: str,
    fields: dict[str, Any],
    auth: httpx.Auth | None = None,
) -> bool:
    """`<Component>.SetConfig` for native fields named by their GetConfig path.

    Returns whether the device says it needs a restart (SPEC §8.1).
    """
    name, _, idx = component.partition(":")
    config: dict[str, Any] = {}
    for path, value in fields.items():
        *parents, last = path.split(".")[1:]
        node = config
        for parent in parents:
            node = node.setdefault(parent, {})
        node[last] = value
    if name == "mqtt" and "pass" in config and "user" not in config:
        # The device only accepts a password together with its user.
        current = await rpc(client, ip, "Mqtt.GetConfig", auth=auth)
        config["user"] = current.get("user")
    elif name == "mqtt" and "user" in config and not config["user"]:
        # Nor does it let go of the user while it still holds a password.
        config.setdefault("pass", None)
    params: dict[str, Any] = {"config": config}
    if idx:
        params["id"] = int(idx)
    result = await rpc(client, ip, f"{_COMPONENT_NAMES.get(name, name.title())}.SetConfig", params, auth)
    return bool(result.get("restart_required"))


CODE_CHUNK = 1000  # characters; the firmware refuses a long request


async def write_script(
    client: httpx.AsyncClient,
    ip: str,
    script_id: int | None,
    name: str,
    code: str,
    enable: bool,
    run: bool,
    auth: httpx.Auth | None = None,
) -> int:
    """Create or overwrite one script; returns its id."""
    if script_id is None:
        script_id = (await rpc(client, ip, "Script.Create", {"name": name}, auth))["id"]
    else:
        await rpc(client, ip, "Script.Stop", {"id": script_id}, auth)  # no writes while it runs
    for start in range(0, max(len(code), 1), CODE_CHUNK):
        params = {"id": script_id, "code": code[start : start + CODE_CHUNK], "append": start > 0}
        await rpc(client, ip, "Script.PutCode", params, auth)
    config = {"name": name, "enable": enable}
    await rpc(client, ip, "Script.SetConfig", {"id": script_id, "config": config}, auth)
    if run:
        await rpc(client, ip, "Script.Start", {"id": script_id}, auth)
    return script_id
