"""Bus multipunt en memoria: una central i N moduls REALS (``BusSlave``).

El cable es simulat; el codi dels moduls es el de veritat. Els defectes
s'activen per modul per comprovar que l'eina els troba i els atribueix be.
"""

from __future__ import annotations

import random
import time

from rs485_labtest.bus import BusSlave
from rs485_labtest.transport import BaudNotSupported


class NodePort:
    """Extrem del cable a la banda d'un modul."""

    def __init__(self, bus: FakeBus, addr: int, baud: int) -> None:
        self.bus, self.addr, self.baudrate = bus, addr, baud
        self.rx = bytearray()

    @property
    def in_waiting(self) -> int:
        return len(self.rx)

    def read(self, size: int = 1) -> bytes:
        data = bytes(self.rx[:size])
        del self.rx[:size]
        return data

    def write(self, data: bytes) -> int:
        self.bus.airing.append((self, bytes(data)))
        return len(data)

    def flush(self) -> None: ...

    def reset_input_buffer(self) -> None:
        self.rx.clear()

    def reset_output_buffer(self) -> None: ...

    def close(self) -> None: ...


class FakeBus:
    """Transport de la central + cable + moduls."""

    def __init__(self, n: int, baud: int = 115200) -> None:
        self._baud = baud
        self.rx = bytearray()
        self.airing: list[tuple[NodePort, bytes]] = []
        self.rng = random.Random(5)
        self.ports = {a: NodePort(self, a, baud) for a in range(1, n + 1)}
        self.slaves = {a: BusSlave(p, a, baud) for a, p in self.ports.items()}
        # defectes
        self.max_baud: int | None = None             # sostre de l'adaptador central
        self.node_limit: dict[int, int] = {}         # per sobre, aquell modul rep brossa
        self.drop_resp: dict[int, int] = {}          # perd 1 de cada k respostes
        self.dead: set[int] = set()
        self.latch_on_clash: set[int] = set()
        self.local_echo = False
        self._count: dict[int, int] = {}

    # ---- cable
    def _garbage(self, n: int) -> bytes:
        return self.rng.randbytes(max(1, n // 2))

    def _run_nodes(self) -> None:
        for a, s in self.slaves.items():
            if a not in self.dead:
                s.step()
        sent, self.airing = self.airing, []
        if len(sent) > 1:                            # dos parlant alhora: xoc
            self.rx += self._garbage(sum(len(d) for _, d in sent))
            self.dead |= self.latch_on_clash
            return
        for port, data in sent:
            k = self.drop_resp.get(port.addr)
            self._count[port.addr] = self._count.get(port.addr, 0) + 1
            if k and self._count[port.addr] % k == 0:
                continue
            self.rx += data if port.baudrate == self._baud else self._garbage(len(data))

    # ---- transport de la central
    @property
    def baudrate(self) -> int:
        return self._baud

    @baudrate.setter
    def baudrate(self, value: int) -> None:
        if self.max_baud is not None and value > self.max_baud:
            raise BaudNotSupported(f"{value} > {self.max_baud}")
        self._baud = value

    @property
    def in_waiting(self) -> int:
        return len(self.rx)

    def read(self, size: int = 1) -> bytes:
        self._run_nodes()
        if not self.rx:
            time.sleep(0.0005)
        data = bytes(self.rx[:size])
        del self.rx[:size]
        return data

    def write(self, data: bytes) -> int:
        self._run_nodes()
        if self.local_echo:
            self.rx += data
        for a, p in self.ports.items():
            limit = self.node_limit.get(a)
            good = p.baudrate == self._baud and (limit is None or self._baud <= limit)
            p.rx += data if good else self._garbage(len(data))
        return len(data)

    def flush(self) -> None: ...

    def reset_input_buffer(self) -> None:
        self.rx.clear()

    def reset_output_buffer(self) -> None: ...

    def close(self) -> None: ...
