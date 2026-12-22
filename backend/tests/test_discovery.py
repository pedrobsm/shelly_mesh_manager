"""Candidate discovery: the TCP sweep of SCAN_SUBNET beside the mDNS browse (#6)."""

from __future__ import annotations

import asyncio
import dataclasses

from app import discovery
from app.config import load_settings
from app.discovery import mdns, range_scan


async def _listen(ip: str, port: int = 0) -> tuple[asyncio.Server, int]:
    server = await asyncio.start_server(lambda r, w: w.close(), ip, port)
    return server, server.sockets[0].getsockname()[1]


async def test_sweep_keeps_only_the_addresses_that_accept_a_connection():
    first, port = await _listen("127.0.0.2")
    second, _ = await _listen("127.0.0.4", port)
    try:
        ips = ["127.0.0.4", "127.0.0.3", "127.0.0.2"]
        assert await range_scan.sweep(ips, 1.0, port=port) == ["127.0.0.4", "127.0.0.2"]
    finally:
        first.close()
        second.close()


async def test_silent_addresses_wait_together_not_in_inventory_sized_groups(monkeypatch):
    async def never_answers(*_args):
        await asyncio.sleep(3600)

    monkeypatch.setattr(asyncio, "open_connection", never_answers)
    loop = asyncio.get_running_loop()
    started = loop.time()
    assert await range_scan.sweep(range_scan.expand("192.0.2.0/24"), 0.2) == []
    # 254 addresses in groups of 16 would take 16 timeouts, i.e. 3.2 s.
    assert loop.time() - started < 1.0


def _settings(subnet: str):
    return dataclasses.replace(load_settings(), scan_subnet=subnet, http_timeout_s=0.2)


async def test_discover_keeps_an_announced_address_the_sweep_missed(monkeypatch):
    async def browse():
        return ["192.0.2.9", "192.0.2.1"]

    async def sweep(ips, timeout_s):
        assert len(ips) == 254 and timeout_s == 0.2
        return ["192.0.2.1", "192.0.2.5"]

    monkeypatch.setattr(mdns, "browse", browse)
    monkeypatch.setattr(range_scan, "sweep", sweep)
    found = await discovery.discover(_settings("192.0.2.0/24"))
    assert found == ["192.0.2.9", "192.0.2.1", "192.0.2.5"]


async def test_discover_without_a_subnet_is_mdns_alone(monkeypatch):
    async def browse():
        return ["192.0.2.9"]

    monkeypatch.setattr(mdns, "browse", browse)
    assert await discovery.discover(_settings("")) == ["192.0.2.9"]


async def test_browse_and_sweep_run_side_by_side(monkeypatch):
    sweeping = asyncio.Event()

    async def browse():
        await asyncio.wait_for(sweeping.wait(), 1.0)
        return []

    async def sweep(_ips, _timeout_s):
        sweeping.set()
        return []

    monkeypatch.setattr(mdns, "browse", browse)
    monkeypatch.setattr(range_scan, "sweep", sweep)
    assert await discovery.discover(_settings("192.0.2.0/24")) == []


async def test_a_known_device_the_browse_missed_is_still_a_candidate(monkeypatch):
    async def browse():
        return ["192.0.2.9"]

    async def sweep(ips, _timeout_s):
        assert list(ips) == ["192.0.2.7", "192.0.2.8"]
        return ["192.0.2.7"]  # .8 really is gone

    monkeypatch.setattr(mdns, "browse", browse)
    monkeypatch.setattr(range_scan, "sweep", sweep)
    found = await discovery.discover(_settings(""), ["192.0.2.7", "192.0.2.8"])
    assert found == ["192.0.2.9", "192.0.2.7"]
