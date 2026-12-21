"""Bus multipunt: una central (master) i N moduls (slaves) amb adreca.

El mode ``duo`` es punt a punt: el slave fa eco de tot. En un bus amb diversos
moduls aixo seria una colisio permanent, aixi que aqui cada modul te una
**adreca** i nomes contesta quan la central l'interroga, com fan les centrals
d'intrusio amb els seus expansors i teclats.

Detalls que importen per mesurar be:

- Peticio i resposta son de **tipus diferent**. Si un adaptador retorna al
  master el que ell mateix transmet, no es pot confondre amb una resposta.
- El modul porta **comptadors** propis. Comparant-los amb els del master se
  sap si es perd la peticio (anada) o la resposta (tornada).
- El canvi de baud es per difusio i amb **retorn automatic**: si un modul es
  queda sense sentir trames valides, torna sol al baud de partida. Aixi es pot
  empenyer el bus fins que peta i recuperar-lo sense tocar res.
"""

from __future__ import annotations

import logging
import random
import struct
import time
from typing import Any, Callable

from .engine import min_exchange_timeout
from .protocol import HDR_LEN, T_BUS_REQ, T_BUS_RSP, FrameReader, build_frame
from .transport import BaudNotSupported, Transport, WriteTimeout, open_port

log = logging.getLogger(__name__)

BROADCAST = 0xFF
OP_POLL, OP_STATS, OP_SINK, OP_CLASH, OP_BAUD = range(5)

ADDR = struct.Struct("<BB")             # adreca, operacio
POLL = struct.Struct("<HI")             # bytes de resposta, torn de resposta (us)
BAUD = struct.Struct("<III")            # baud nou, espera (ms), retorn (ms)
STATS = struct.Struct("<6I")
STAT_KEYS = ("poll_rx", "sink_rx", "crc_err", "junk", "baud_fail", "reverts")

OVERHEAD = HDR_LEN + ADDR.size + 2      # bytes de trama a part del cos
IDLE_FLUSH_S = 0.05                     # silenci que dona per morta una trama a mitges
PROGRESS_S = 0.2                        # cada quan s'informa la vista animada
LAT_SAMPLES = 5000                      # mostra de latencies per modul (corrides llargues)


def filler(addr: int, seq: int, size: int) -> bytes:
    """Cos pseudoaleatori que els dos extrems saben calcular."""
    return random.Random((seq << 8) | addr).randbytes(size)


# ------------------------------------------------------------------ modul
class BusSlave:
    """Un modul del bus. ``step()`` fa una volta del bucle (testejable)."""

    def __init__(self, ser: Transport, addr: int, home_baud: int) -> None:
        self.ser = ser
        self.addr = addr
        self.home = home_baud
        self.reader = FrameReader(max_type=T_BUS_RSP)
        self.stats = dict.fromkeys(STAT_KEYS, 0)
        self._switch: tuple[float, int] | None = None
        self._revert_s = 2.0
        self._last_valid = self._last_rx = time.monotonic()

    def _set_baud(self, baud: int) -> None:
        try:
            self.ser.baudrate = baud
        except BaudNotSupported:
            self.stats["baud_fail"] += 1
            self.ser.baudrate = self.home
        self.ser.reset_input_buffer()
        self.reader.buf.clear()
        self._last_valid = time.monotonic()

    def _reply(self, seq: int, op: int, body: bytes) -> None:
        self.ser.write(build_frame(T_BUS_RSP, seq, ADDR.pack(self.addr, op) + body))
        self.ser.flush()

    def step(self) -> None:
        now = time.monotonic()
        if self._switch is not None:
            if now < self._switch[0]:
                self.ser.read(self.ser.in_waiting or 1)      # copies de l'ordre: fora
                return
            baud, self._switch = self._switch[1], None
            self._set_baud(baud)
        elif (self.ser.baudrate != self.home
              and now - self._last_valid > self._revert_s):
            self.stats["reverts"] += 1
            self._set_baud(self.home)

        data = self.ser.read(self.ser.in_waiting or 1)
        now = time.monotonic()
        if not data:
            if self.reader.buf and now - self._last_rx > IDLE_FLUSH_S:
                # trama a mitges: si no es llenca, les peticions seguents
                # s'hi acumularien i es contestarien tard, sobre un altre modul
                self.reader.junk += len(self.reader.buf)
                self.reader.buf.clear()
            return
        self._last_rx = now

        answer: tuple[int, int, bytes] | None = None
        for ftype, seq, payload in self.reader.feed(data):
            self._last_valid = now
            if ftype != T_BUS_REQ or len(payload) < ADDR.size:
                continue                                     # resposta d'un altre
            addr, op = ADDR.unpack_from(payload)
            if addr not in (self.addr, BROADCAST):
                continue
            body = payload[ADDR.size:]
            if op == OP_SINK:
                self.stats["sink_rx"] += 1
            elif op == OP_BAUD:
                baud, wait_ms, revert_ms = BAUD.unpack_from(body)
                self._revert_s = revert_ms / 1000.0
                self._switch = (now + wait_ms / 1000.0, baud)
                return
            else:
                if op == OP_POLL:
                    self.stats["poll_rx"] += 1
                answer = (seq, op, body)                     # nomes l'ultima es vigent
        if answer is None:
            return
        seq, op, body = answer
        if op == OP_STATS:
            self.stats["crc_err"] = self.reader.crc_errors
            self.stats["junk"] = self.reader.junk
            self._reply(seq, op, STATS.pack(*(self.stats[k] & 0xFFFFFFFF
                                              for k in STAT_KEYS)))
        elif op in (OP_POLL, OP_CLASH):
            size, turn_us = POLL.unpack_from(body)
            if turn_us:
                time.sleep(turn_us / 1e6)
            self._reply(seq, op, filler(self.addr, seq, size))


def run_bus_slave(port: str, baud: int, addr: int, parity: str = "N",
                  stopbits: float = 1) -> None:
    """Bucle d'un modul del bus. S'atura amb Ctrl-C."""
    ser = open_port(port, baud, parity, stopbits)
    node = BusSlave(ser, addr, baud)
    log.info("[modul %s] %s @ %s bps - escoltant (Ctrl-C surt)", addr, port, baud)
    try:
        while True:
            node.step()
    except KeyboardInterrupt:
        log.info("[modul %s] fi. %s", addr, node.stats)
    finally:
        ser.close()


# ------------------------------------------------------------------ central
class NodeTally:
    """Recompte d'un modul durant un esglao."""

    def __init__(self) -> None:
        self.tx = self.ok = self.timeout = self.mismatch = self.wrong = 0
        self.streak = self.max_streak = 0
        self.lat: list[float] = []

    def add(self, status: str, rtt_ms: float, rng: random.Random) -> None:
        self.tx += 1
        if status == "ok":
            self.ok += 1
            self.streak = 0
            if len(self.lat) < LAT_SAMPLES:
                self.lat.append(rtt_ms)
            else:                                # mostreig de reservori
                i = rng.randrange(self.ok)
                if i < LAT_SAMPLES:
                    self.lat[i] = rtt_ms
            return
        setattr(self, status, getattr(self, status) + 1)
        self.streak += 1
        self.max_streak = max(self.max_streak, self.streak)

    @property
    def fer(self) -> float:
        return (self.tx - self.ok) / self.tx if self.tx else 1.0


# torn -> (bytes de peticio, bytes de resposta)
Traffic = Callable[[int], "tuple[int, int]"]


class BusMaster:
    """La central: interroga moduls, canvia el baud del bus i compta."""

    def __init__(self, ser: Transport, nodes: list[int], seed: int = 0,
                 char_bits: float = 10.0, timeout: float = 0.15,
                 revert_s: float = 2.0) -> None:
        self.ser = ser
        self.nodes = nodes
        self.home = ser.baudrate
        self.rng = random.Random(seed)
        self.char_bits = char_bits
        self.timeout = timeout
        self.revert_s = revert_s
        self.seq = 0
        self.line = dict(junk=0, crc_err=0, late=0, local_echo=0)
        self.on_progress: Callable[[dict[str, Any]], None] | None = None
        # si es una llista, hi queda cada interrogacio (per comparar amb el Saleae)
        self.trace: list[dict[str, Any]] | None = None
        self._last_frame = b""

    # ---- primitives
    def _send(self, addr: int, op: int, body: bytes) -> int:
        self.seq = (self.seq + 1) & 0xFFFFFFFF
        frame = build_frame(T_BUS_REQ, self.seq, ADDR.pack(addr, op) + body)
        self._last_frame = frame
        self.ser.write(frame)
        return len(frame)

    def _drain(self) -> None:
        """El que arriba fora de torn tambe es informacio: es compta."""
        n = self.ser.in_waiting
        if not n:
            return
        reader = FrameReader(max_type=T_BUS_RSP)
        for ftype, _seq, _p in reader.feed(self.ser.read(n)):
            self.line["late" if ftype == T_BUS_RSP else "local_echo"] += 1
        self.line["junk"] += reader.junk + len(reader.buf)
        self.line["crc_err"] += reader.crc_errors

    def _exchange(self, addr: int, op: int, body: bytes, timeout: float
                  ) -> tuple[str, float, bytes]:
        """Pregunta a un modul. Estat: ok | timeout | wrong (contesta un altre)."""
        self._drain()
        reader = FrameReader(max_type=T_BUS_RSP)
        t0 = time.perf_counter()
        status, rtt, answer = "timeout", 0.0, b""
        try:
            self._send(addr, op, body)
            self.ser.flush()
        except WriteTimeout:
            self.ser.reset_output_buffer()
            return status, rtt, answer
        while status == "timeout" and time.perf_counter() - t0 < timeout:
            data = self.ser.read(self.ser.in_waiting or 1)
            if not data:
                continue
            for ftype, seq, payload in reader.feed(data):
                if ftype != T_BUS_RSP:
                    self.line["local_echo"] += 1
                elif seq != self.seq or len(payload) < ADDR.size:
                    self.line["late"] += 1
                else:
                    raddr, rop = ADDR.unpack_from(payload)
                    status = "ok" if (raddr, rop) == (addr, op) else "wrong"
                    rtt = (time.perf_counter() - t0) * 1000.0
                    answer = payload[ADDR.size:]
        self.line["junk"] += reader.junk
        self.line["crc_err"] += reader.crc_errors
        return status, rtt, answer

    def poll(self, addr: int, req: int, resp: int, turn_us: int) -> tuple[str, float]:
        timeout = min_exchange_timeout(self.ser.baudrate, max(req, resp),
                                       self.timeout) + turn_us / 1e6
        seq = (self.seq + 1) & 0xFFFFFFFF
        started = time.perf_counter()        # monotonic nomes avanca cada 15 ms a Windows
        status, rtt, answer = self._exchange(
            addr, OP_POLL, POLL.pack(resp, turn_us) + self.rng.randbytes(req), timeout)
        if status == "ok" and answer != filler(addr, seq, resp):
            status = "mismatch"
        trace = self.trace                   # un altre fil el pot treure en qualsevol moment
        if trace is not None:
            trace.append(dict(seq=seq, addr=addr, req=self._last_frame.hex(),
                                   resp=resp, status=status, rtt_ms=rtt,
                                   t=started, dur=time.perf_counter() - started))
        return status, rtt

    def stats(self, addr: int, tries: int = 3) -> dict[str, int] | None:
        """Comptadors del modul; None si no contesta."""
        timeout = min_exchange_timeout(self.ser.baudrate, STATS.size, self.timeout)
        for _ in range(tries):
            status, _rtt, answer = self._exchange(addr, OP_STATS, b"", timeout)
            if status == "ok" and len(answer) == STATS.size:
                return dict(zip(STAT_KEYS, STATS.unpack(answer)))
        return None

    def wait_all(self, max_s: float = 6.0) -> tuple[list[int], float]:
        """Espera que contestin tots. Retorna (moduls muts, segons que ha trigat)."""
        t0 = time.monotonic()
        mute = list(self.nodes)
        while True:
            mute = [a for a in mute if self.stats(a, tries=1) is None]
            took = time.monotonic() - t0
            if not mute or took >= max_s:
                return mute, took

    # ---- baud
    def _broadcast_baud(self, baud: int) -> None:
        # tres copies per si se'n perd una; l'espera les cobreix totes
        wire_s = 3 * (OVERHEAD + BAUD.size) * self.char_bits / self.ser.baudrate
        wait_ms = int(100 + wire_s * 1000)
        body = BAUD.pack(baud, wait_ms, int(self.revert_s * 1000))
        for _ in range(3):
            self._send(BROADCAST, OP_BAUD, body)
        self.ser.flush()
        time.sleep(wait_ms / 1000.0 + wire_s + 0.05)

    def can_do(self, baud: int) -> bool:
        """El NOSTRE adaptador accepta aquest baud?"""
        current = self.ser.baudrate
        try:
            self.ser.baudrate = baud
            return True
        except BaudNotSupported:
            return False
        finally:
            self.ser.baudrate = current

    def go(self, baud: int) -> None:
        """Porta tot el bus a ``baud``."""
        if baud == self.ser.baudrate:
            return
        self._broadcast_baud(baud)
        self.ser.baudrate = baud
        self.ser.reset_input_buffer()

    def go_home(self) -> tuple[list[int], float]:
        """Torna al baud de partida encara que el bus estigui trencat."""
        self.go(self.home)
        return self.wait_all(self.revert_s + 4.0)

    # ---- carregues
    def run_traffic(self, traffic: Traffic, gap_ms: float, turn_us: int,
                    duration_s: float,
                    on_tick: Callable[[dict[int, NodeTally], float], None] | None = None,
                    tick_s: float = 60.0, insist: bool = False,
                    until: Callable[[], bool] | None = None) -> dict[str, Any]:
        """Interroga els moduls en rotacio, com una central, durant un temps.

        Si no contesta ningu para abans d'hora, excepte amb ``insist``. Amb
        ``until`` tambe para quan aquesta funcio digui que si.
        """
        tally = {a: NodeTally() for a in self.nodes}
        line0 = dict(self.line)
        wire = n = fails_in_a_row = 0
        interrupted = cut = False
        t0 = last_tick = last_progress = time.monotonic()
        try:
            while True:
                now = time.monotonic()
                if now - t0 >= duration_s or (until is not None and until()):
                    break
                if on_tick is not None and now - last_tick >= tick_s:
                    last_tick = now
                    on_tick(tally, now - t0)
                if self.on_progress is not None and now - last_progress >= PROGRESS_S:
                    last_progress = now
                    self.on_progress(dict(
                        elapsed=now - t0, rate=n / (now - t0),
                        nodes={str(a): (v.tx, v.ok) for a, v in tally.items()}))
                turn, i = divmod(n, len(self.nodes))
                addr = self.nodes[i]
                # volta + posicio: aixi tots els moduls passen per totes les
                # mides (amb n sol, 2 moduls i 2 mides anirien aparellats)
                req, resp = traffic(turn + i)
                status, rtt = self.poll(addr, req, resp, turn_us)
                tally[addr].add(status, rtt, self.rng)
                wire += OVERHEAD + POLL.size + req
                if status == "ok":
                    wire += OVERHEAD + resp
                    fails_in_a_row = 0
                else:
                    fails_in_a_row += 1
                n += 1
                if not insist and fails_in_a_row >= 10 * len(self.nodes) and now - t0 > 1.5:
                    cut = True                   # bus mort: no cal insistir
                    break
                if gap_ms:
                    time.sleep(gap_ms / 1000.0)
        except KeyboardInterrupt:
            interrupted = True
        elapsed = max(time.monotonic() - t0, 1e-6)
        return dict(
            baud=self.ser.baudrate, gap_ms=gap_ms, turn_us=turn_us,
            elapsed_s=elapsed, tally=tally, cut=cut, interrupted=interrupted,
            occupancy=min(1.0, wire * self.char_bits / self.ser.baudrate / elapsed),
            **{k: self.line[k] - line0[k] for k in self.line})

    def flood(self, size: int, duration_s: float) -> int:
        """Difusio seguida, sense respirar: el bus al 100%. Retorna trames enviades."""
        sent = 0
        t0 = last_progress = now = time.monotonic()
        body = self.rng.randbytes(size)
        while now - t0 < duration_s:
            try:
                self._send(BROADCAST, OP_SINK, body)
                sent += 1
            except WriteTimeout:
                self.ser.reset_output_buffer()
            now = time.monotonic()
            if self.on_progress is not None and now - last_progress >= PROGRESS_S:
                last_progress = now
                self.on_progress(dict(elapsed=now - t0, rate=sent / (now - t0)))
        self.ser.flush()
        return sent

    def clash(self, rounds: int, size: int) -> None:
        """Fa contestar TOTS els moduls alhora: xoc al bus."""
        for _ in range(rounds):
            self._send(BROADCAST, OP_CLASH, POLL.pack(size, 0))
            self.ser.flush()
            t_end = time.monotonic() + 0.03 + \
                2 * (OVERHEAD + size) * self.char_bits / self.ser.baudrate
            while time.monotonic() < t_end:
                self.ser.read(self.ser.in_waiting or 1)
