"""How many seeders a torrent really has, asked of the trackers themselves.

A search site's seeder number is often old or invented, and the watch loop would replace a dead download
with another dead one because of it. `check` sends a UDP scrape (BEP 15) for the info hashes to each tracker
and returns the highest count any of them gives. It only reads: a scrape does not join the swarm, and nothing
but the info hash is sent.

Tracker addresses come from strangers (magnet links), so only UDP trackers are asked, only on public IPv4
addresses (never this computer or the home network), at most MAX_TRACKERS of them, for TIMEOUT seconds in
all. The path of an address, where a private tracker keeps the user's key, is never kept.

A tracker answers 0/0/0 for a torrent it has never seen, which says nothing. So the answer for a hash is one of:
a Swarm (a tracker knows it; its seeders can be 0), or no entry (nobody who answered knows it, or nobody
answered). Callers keep the site's number when there is no entry.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import secrets
import socket
import struct
from collections import Counter
from collections.abc import Iterable
from typing import Any
from urllib.parse import parse_qs, urlsplit

from .health import HASH_RE, Swarm

log = logging.getLogger("mediahub.swarm")

MAX_TRACKERS = 12
MAX_HASHES = 70          # one scrape packet holds 74
TIMEOUT = 6.0            # for all trackers together
RESEND = 2.0             # UDP loses packets: ask again after this long
_PROTOCOL = 0x41727101980

Tracker = tuple[str, int]


def magnet_trackers(magnet: Any) -> list[Tracker]:
    """The UDP trackers named in a magnet link, as (host, port)."""
    text = str(magnet or "")
    if not text.startswith("magnet:"):
        return []
    out: list[Tracker] = []
    for url in parse_qs(urlsplit(text).query).get("tr", []):
        try:
            parts = urlsplit(url)
            host, port = parts.hostname, parts.port
        except ValueError:
            continue
        if parts.scheme == "udp" and host and port and (host, port) not in out:
            out.append((host, port))
    return out


def trackers_from(releases: Iterable[dict[str, Any]], torrents: Iterable[dict[str, Any]]) -> list[Tracker]:
    """The trackers to ask, the most often named first: those in the releases' magnet links and in the
    torrents qBittorrent already has. A private torrent's trackers are left out."""
    seen: Counter[Tracker] = Counter()
    for rel in releases:
        for link in (rel.get("magnetUrl"), rel.get("downloadUrl"), rel.get("guid")):
            seen.update(magnet_trackers(link))
    for t in torrents:
        if not t.get("private"):
            seen.update(magnet_trackers(t.get("magnet_uri")))
    return [tracker for tracker, _ in seen.most_common(MAX_TRACKERS)]


async def _public_address(host: str, port: int) -> tuple[str, int] | None:
    """The tracker's IPv4 address, or None when it has none or it is not a public one."""
    found = await asyncio.get_running_loop().getaddrinfo(host, port, family=socket.AF_INET, type=socket.SOCK_DGRAM)
    for *_, addr in found:
        ip = ipaddress.ip_address(addr[0])
        if not ip.is_global or ip.is_multicast:
            return None      # one private answer is enough to distrust the name
    return (found[0][4][0], port) if found else None


class _Client(asyncio.DatagramProtocol):
    def __init__(self) -> None:
        self.answers: asyncio.Queue[bytes] = asyncio.Queue(maxsize=8)

    def datagram_received(self, data: bytes, addr: Any) -> None:
        if not self.answers.full():
            self.answers.put_nowait(data)

    def error_received(self, exc: Exception) -> None:
        pass                 # "port unreachable": the timeout ends it


async def _ask(transport: asyncio.DatagramTransport, client: _Client, head: bytes, action: int, body: bytes) -> bytes:
    """Send one request until its answer comes. The caller's timeout ends it."""
    tid = secrets.token_bytes(4)
    while True:
        transport.sendto(head + struct.pack(">I", action) + tid + body)
        try:
            async with asyncio.timeout(RESEND):
                while True:
                    data = await client.answers.get()
                    if len(data) >= 8 and data[4:8] == tid:
                        if struct.unpack(">I", data[:4])[0] != action:
                            raise ValueError("the tracker refused")
                        return data[8:]
        except TimeoutError:
            continue


async def _scrape(tracker: Tracker, hashes: list[str]) -> dict[str, Swarm]:
    address = await _public_address(*tracker)
    if address is None:
        return {}
    transport, client = await asyncio.get_running_loop().create_datagram_endpoint(_Client, remote_addr=address)
    try:
        connection = (await _ask(transport, client, struct.pack(">Q", _PROTOCOL), 0, b""))[:8]
        if len(connection) < 8:
            return {}
        body = await _ask(transport, client, connection, 2, b"".join(bytes.fromhex(h) for h in hashes))
    finally:
        transport.close()
    out = {}
    for h, (seeders, completed, leechers) in zip(hashes, struct.iter_unpack(">III", body[:len(body) // 12 * 12])):
        if seeders or completed or leechers:      # all zero: this tracker has never seen it
            out[h] = Swarm(seeders, leechers)
    return out


async def check(hashes: Iterable[str], trackers: list[Tracker]) -> dict[str, Swarm]:
    """What the trackers say about each hash: the answer with the most seeders. Never raises; a hash no
    tracker knows has no entry."""
    wanted = [h for h in dict.fromkeys(map(str.lower, hashes)) if HASH_RE.fullmatch(h)][:MAX_HASHES]
    if not wanted or not trackers:
        return {}
    tasks = [asyncio.create_task(_scrape(t, wanted)) for t in trackers[:MAX_TRACKERS]]
    done, late = await asyncio.wait(tasks, timeout=TIMEOUT)
    for task in late:
        task.cancel()
    await asyncio.gather(*late, return_exceptions=True)
    best: dict[str, Swarm] = {}
    answered = 0
    for task in done:
        if task.exception() is not None:
            continue
        answered += 1
        for h, found in task.result().items():
            if h not in best or found.seeders > best[h].seeders:
                best[h] = found
    log.info("asked %d trackers about %d releases: %d answered, %d known", len(tasks), len(wanted), answered, len(best))
    return best
