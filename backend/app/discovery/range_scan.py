"""Range-scan fallback (SPEC §3.4.1): every host address in SCAN_SUBNET."""

from __future__ import annotations

import asyncio
import ipaddress
import logging
from pathlib import Path
from typing import Iterable

log = logging.getLogger(__name__)

MAX_HOSTS = 4096

HTTP_PORT = 80
#: Bare TCP connects in flight. Far wider than the inventory's 16 because an
#: unused address costs nothing but waiting, and below the kernel's default
#: neighbour-table limit (1024), which a larger subnet would otherwise overflow.
SWEEP_CONCURRENCY = 256


def expand(subnet: str) -> list[str]:
    """Expand a CIDR into host addresses; empty list for an unusable value."""
    subnet = (subnet or "").strip()
    if not subnet:
        return []
    try:
        network = ipaddress.ip_network(subnet, strict=False)
    except ValueError as exc:
        log.warning("invalid SCAN_SUBNET %r: %s", subnet, exc)
        return []
    if network.num_addresses > MAX_HOSTS:
        log.warning("SCAN_SUBNET %s too large (%d addresses)", subnet, network.num_addresses)
        return []
    hosts = network.hosts() if network.num_addresses > 2 else network
    return [str(ip) for ip in hosts]


async def _accepts(ip: str, port: int, timeout_s: float) -> bool:
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(ip, port), timeout_s)
    except (OSError, asyncio.TimeoutError):
        return False
    writer.close()
    try:
        await writer.wait_closed()
    except OSError:
        pass
    return True


async def sweep(ips: Iterable[str], timeout_s: float, port: int = HTTP_PORT) -> list[str]:
    """The addresses that accept a TCP connection, in the order given.

    Most of a range is unused addresses, each of which takes the whole timeout to
    say nothing. Waiting for them here, many at once, keeps them out of the
    inventory's 16 slots (#6). The timeout is deliberately not shortened: a Wi-Fi
    device may need a retransmitted ARP or SYN, a second apart, to answer.
    """
    semaphore = asyncio.Semaphore(SWEEP_CONCURRENCY)

    async def check(ip: str) -> bool:
        async with semaphore:
            return await _accepts(ip, port, timeout_s)

    addresses = list(ips)
    answers = await asyncio.gather(*(check(ip) for ip in addresses))
    return [ip for ip, open_ in zip(addresses, answers) if open_]


OCCUPIED_WAIT_S = 12.0


def _in_arp_table(ip: str) -> bool:
    """Whether the kernel holds a hardware address for `ip` (host network only)."""
    try:
        lines = Path("/proc/net/arp").read_text().splitlines()[1:]
    except OSError:
        return False
    for line in lines:
        fields = line.split()
        if len(fields) > 3 and fields[0] == ip:
            return bool(int(fields[2], 16) & 0x2) and fields[3] != "00:00:00:00:00:00"
    return False


async def occupied(ip: str, timeout_s: float) -> bool:
    """Whether anything at all lives at `ip`, not only something with a web page.

    A refused connection is an answer. A host that drops the packet still answers
    ARP, so its entry in the table counts too; the entry of a device that was just
    unplugged goes away after a few seconds of asking.
    """
    deadline = asyncio.get_running_loop().time() + OCCUPIED_WAIT_S
    while True:
        try:
            _, writer = await asyncio.wait_for(asyncio.open_connection(ip, 80), timeout_s)
            writer.close()
            return True
        except ConnectionError:
            return True
        except (OSError, TimeoutError):
            pass
        if not _in_arp_table(ip):
            return False
        if asyncio.get_running_loop().time() >= deadline:
            return True
        await asyncio.sleep(1)
