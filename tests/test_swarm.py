"""The UDP tracker check (app/swarm.py), against a tracker running in the test."""

from __future__ import annotations

import asyncio
import struct

import pytest

from app import swarm
from app.health import Swarm

A, B, C = "a" * 40, "b" * 40, "c" * 40


class _Tracker(asyncio.DatagramProtocol):
    """Answers a connect, then a scrape with `counts` (hash -> seeders, leechers); 0/0/0 for any other."""

    def __init__(self, counts, mute=False):
        self.counts, self.mute, self.asked = counts, mute, []

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        if self.mute:
            return
        head, action, tx = struct.unpack(">QII", data[:16])
        if action == 0:
            self.transport.sendto(struct.pack(">IIQ", 0, tx, 77), addr)
            return
        assert head == 77
        hashes = [data[i:i + 20].hex() for i in range(16, len(data), 20)]
        self.asked = hashes
        rows = b"".join(struct.pack(">III", *(self.counts.get(h, (0, 0))[0], 0, self.counts.get(h, (0, 0))[1]))
                        for h in hashes)
        self.transport.sendto(struct.pack(">II", 2, tx) + rows, addr)


def ask(monkeypatch, hashes, *trackers, timeout=0.5):
    async def go():
        loop = asyncio.get_running_loop()
        made = [await loop.create_datagram_endpoint(lambda t=t: t, local_addr=("127.0.0.1", 0)) for t in trackers]

        async def local(host, port):
            return host, port
        monkeypatch.setattr(swarm, "_public_address", local)
        monkeypatch.setattr(swarm, "TIMEOUT", timeout)
        try:
            return await swarm.check(hashes, [tr.get_extra_info("sockname")[:2] for tr, _ in made])
        finally:
            for tr, _ in made:
                tr.close()
    return asyncio.run(go())


def test_the_highest_count_wins_and_an_unknown_torrent_has_no_answer(monkeypatch):
    got = ask(monkeypatch, [A.upper(), B, C, "not a hash"], _Tracker({A: (5, 1), B: (0, 2)}), _Tracker({A: (9, 0)}),
              _Tracker({}, mute=True))
    assert got == {A: Swarm(9, 0), B: Swarm(0, 2)}


def test_no_answer_is_no_entry(monkeypatch):
    assert ask(monkeypatch, [A], _Tracker({}, mute=True), timeout=0.2) == {}
    assert asyncio.run(swarm.check([A], [])) == {} and asyncio.run(swarm.check([], [("t.invalid", 1)])) == {}


@pytest.mark.parametrize("host", ["127.0.0.1", "192.168.1.1", "10.0.0.1", "169.254.169.254", "0.0.0.0"])
def test_an_address_inside_the_home_is_never_asked(host):
    assert asyncio.run(swarm._public_address(host, 80)) is None


def test_trackers_come_from_magnets_without_their_path_and_not_from_private_torrents():
    def magnet(*urls):
        return "magnet:?xt=urn:btih:" + A + "".join(f"&tr={u}" for u in urls)
    udp, key = "udp%3A%2F%2Fone.invalid%3A1337%2Fannounce", "udp%3A%2F%2Ftwo.invalid%3A80%2FSECRET"
    got = swarm.trackers_from([{"magnetUrl": magnet(udp, "http%3A%2F%2Fweb.invalid%2Fa")}, {"guid": magnet(udp, key)}],
                              [{"magnet_uri": magnet("udp%3A%2F%2Fprivate.invalid%3A1"), "private": True}])
    assert got == [("one.invalid", 1337), ("two.invalid", 80)]
