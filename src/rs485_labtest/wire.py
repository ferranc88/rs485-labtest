"""Que passa de veritat al cable: analisi dels flancs capturats amb el Saleae.

Parteix dels instants en que cada pin canvia (exportacio de Saleae) i de la traca de
la central (que s'ha enviat i que n'ha tornat). Les trames es casen pel numero
de sequencia, aixi que els rellotges del PC i del Saleae no cal que coincideixin.

Cada punt de mesura es diu ``<convertidor>.<pin>``, p.ex. ``conv1.RO``:

- ``DI``: el que entra al driver (el que el convertidor posara al bus)
- ``RO``: el que el receptor ha entes del bus
- ``DE``: habilitacio del driver; es mesura contra el ``DI`` del mateix nom

Per quins punts passa cada trama i en quin ordre no es configura: s'apren de la
captura (el primer que la veu va primer).
"""

from __future__ import annotations

import bisect
import csv
import json
import os
import statistics
import struct
import sys
from array import array
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from .bus import ADDR, OP_POLL, filler
from .protocol import HDR, HDR_LEN, MAX_PAYLOAD, SOF, T_BUS_REQ, T_BUS_RSP, build_frame, crc16

MAX_MEASURED = 1500                # trames per punt i sentit on es mesuren els bits
GLITCH_S = 0.2e-6                  # al DE, res de mes curt es un canvi de veritat
SLOW_PAUSE_MS = 7.0                # per sobre del que es demana, la pausa ja no es la que diem
CARRIES = 0.1                      # un punt "porta" un sentit si en veu almenys el 10%


# ------------------------------------------------------------------ senyal
class Signal:
    """Un pin digital: nivell inicial i instants de cada canvi."""

    def __init__(self, initial: int, edges: list[float], end: float = 0.0) -> None:
        self.initial = initial
        self.edges = edges
        self.end = max(end, edges[-1] if edges else 0.0)

    def before(self, k: int) -> int:
        """Nivell just abans del canvi ``k``."""
        return self.initial ^ (k & 1)

    def inverted(self) -> Signal:
        return Signal(1 - self.initial, self.edges, self.end)

    def idle_level(self) -> int:
        """Nivell de repos: el de l'estona mes llarga sense cap canvi."""
        if not self.edges:
            return self.initial
        bounds = [0.0, *self.edges, self.end]
        k = max(range(len(bounds) - 1), key=lambda i: bounds[i + 1] - bounds[i])
        return self.before(k)

    def without_glitches(self, shortest: float) -> tuple[Signal, int]:
        """Treu els polsos mes curts que ``shortest``. Retorna (senyal, quants)."""
        kept: list[float] = []
        removed = 0
        for t in self.edges:
            if kept and t - kept[-1] < shortest:
                kept.pop()
                removed += 1
            else:
                kept.append(t)
        return Signal(self.initial, kept, self.end), removed

    def high_spans(self) -> list[tuple[float, float]]:
        out = []
        start = 0.0 if self.initial else None
        for t in self.edges:
            if start is None:
                start = t
            else:
                out.append((start, t))
                start = None
        if start is not None:
            out.append((start, self.end))
        return out


def load_csv(path: str) -> dict[str, Signal]:
    """Llegeix el ``digital.csv`` de Saleae (``Time [s],canal,canal...``)."""
    with open(path, newline="", encoding="utf-8-sig") as f:
        rows = csv.reader(f)
        names = [n.strip() for n in next(rows)[1:]]
        initial: list[int] = []
        last: list[int] = []
        edges: list[list[float]] = [[] for _ in names]
        t = 0.0
        for row in rows:
            t = float(row[0])
            levels = [int(v) for v in row[1:]]
            if not initial:
                initial, last = levels, levels
                continue
            for i, v in enumerate(levels):
                if v != last[i]:
                    edges[i].append(t)
            last = levels
    if not initial:
        raise ValueError(f"{path}: captura buida")
    return {n: Signal(initial[i], edges[i], t) for i, n in enumerate(names)}


BIN_HEADER = struct.Struct("<8siiIddQ")     # format binari de Logic 2 (digital)
CHANNELS_FILE = "canals.json"


def load_bin(path: str) -> Signal:
    """Un ``digital_N.bin`` de Saleae: nivell inicial i instants dels canvis."""
    with open(path, "rb") as f:
        raw = f.read()
    ident, _ver, kind, initial, _t0, t1, n = BIN_HEADER.unpack_from(raw, 0)
    if ident != b"<SALEAE>" or kind != 0:
        raise ValueError(f"{path}: no es una exportacio digital de Saleae")
    edges = array("d")
    edges.frombytes(raw[BIN_HEADER.size:BIN_HEADER.size + 8 * n])
    if sys.byteorder != "little":
        edges.byteswap()
    return Signal(int(initial), edges.tolist(), t1)


def load_capture(folder: str) -> dict[str, Signal]:
    """Una captura desada: en binari (amb ``canals.json``) o en ``digital.csv``."""
    names = os.path.join(folder, CHANNELS_FILE)
    if os.path.exists(names):
        with open(names, encoding="utf-8") as f:
            channels = json.load(f)
        return {name: load_bin(os.path.join(folder, f"digital_{ch}.bin"))
                for ch, name in channels.items()}
    return load_csv(os.path.join(folder, "digital.csv"))


def estimate_baud(sig: Signal) -> float | None:
    """Baud real a partir dels flancs, sense descodificar res.

    De flanc de baixada a flanc de baixada el minim son 2 bits; mesurat aixi,
    que els bits baixos surtin mes amples que els alts no hi influeix.
    """
    first = 0 if sig.before(0) == 1 else 1
    falls = sig.edges[first::2]
    gaps = sorted(b - a for a, b in zip(falls, falls[1:]))
    if len(gaps) < 20:
        return None
    ref = gaps[len(gaps) // 50]                   # que un parasit no mani
    cluster = [g for g in gaps if abs(g - ref) < 0.25 * ref]
    return 2.0 / statistics.median(cluster)


# ------------------------------------------------------------------ UART
@dataclass
class Char:
    t0: float                      # inici del bit de start
    t1: float                      # final de l'ultim bit de stop
    value: int
    ok: bool                       # bit de stop (i paritat) correctes
    edge: int                      # index del flanc de start


def decode_uart(sig: Signal, baud: float, parity: str = "N",
                stopbits: float = 1) -> tuple[list[Char], int]:
    """Descodifica 8 bits. Retorna (caracters, falsos starts)."""
    bit = 1.0 / baud
    edges, n_edges = sig.edges, len(sig.edges)
    extra = 1 if parity in ("E", "O") else 0
    out: list[Char] = []
    glitches = 0
    k = 0
    ready = 0.0
    while k < n_edges:
        if edges[k] < ready or sig.before(k) == 0:
            k += 1
            continue
        t0, j = edges[k], k
        samples = []
        for i in range(10 + extra):
            at = t0 + (i + 0.5) * bit
            while j + 1 < n_edges and edges[j + 1] <= at:
                j += 1
            samples.append(1 - sig.before(j))
        if samples[0] != 0:                        # pols massa curt: no es un start
            glitches += 1
            k += 1
            continue
        value = sum(b << i for i, b in enumerate(samples[1:9]))
        ok = samples[-1] == 1
        if extra:
            odd = (sum(samples[1:9]) + samples[9]) & 1
            ok = ok and odd == (1 if parity == "O" else 0)
        out.append(Char(t0, t0 + (9 + extra + stopbits) * bit, value, ok, k))
        ready = t0 + (9.5 + extra) * bit
        k = max(k + 1, j)
    return out, glitches


@dataclass
class WireFrame:
    ftype: int
    seq: int
    raw: bytes
    t0: float
    t1: float
    chars: list[Char]


def find_frames(chars: list[Char]) -> tuple[list[WireFrame], int]:
    """Trames amb CRC bo. Retorna (trames, bytes que no son de cap trama)."""
    data = bytes(c.value for c in chars)
    out: list[WireFrame] = []
    i = junk = 0
    while i < len(data):
        if data[i] == SOF and len(data) - i >= HDR_LEN + 2:
            _, ftype, seq, length = HDR.unpack_from(data, i)
            end = i + HDR_LEN + length + 2
            if ftype in (T_BUS_REQ, T_BUS_RSP) and length <= MAX_PAYLOAD and end <= len(data):
                raw = data[i:end]
                if crc16(raw[:-2]) == int.from_bytes(raw[-2:], "little"):
                    out.append(WireFrame(ftype, seq, raw, chars[i].t0, chars[end - 1].t1,
                                         chars[i:end]))
                    i = end
                    continue
        i += 1
        junk += 1
    return out, junk


def measure_bits(sig: Signal, frames: list[WireFrame], baud: float) -> dict[str, float] | None:
    """Baud real i deformacio dels bits, dins dels caracters de trames bones."""
    bit = 1.0 / baud
    total_t = total_n = 0.0
    lows: list[tuple[float, int]] = []
    for fr in frames[:MAX_MEASURED]:
        for c in fr.chars:
            k, last_fall = c.edge, c.t0
            limit = c.t0 + 9.2 * bit
            while k + 1 < len(sig.edges) and sig.edges[k + 1] <= limit:
                width = sig.edges[k + 1] - sig.edges[k]
                if sig.before(k) == 1:                       # baixada -> pujada: bits a 0
                    lows.append((width, max(1, round(width / bit))))
                else:
                    last_fall = sig.edges[k + 1]
                k += 1
            n = round((last_fall - c.t0) / bit)
            if n:
                total_t += last_fall - c.t0
                total_n += n
    if not total_n or not lows:
        return None
    real = total_t / total_n
    errors = sorted((w - n * real) / real * 100.0 for w, n in lows)
    return dict(baud=1.0 / real,
                skew_pct=statistics.fmean(errors),           # + : els zeros s'allarguen
                worst_pct=max(abs(errors[len(errors) // 100]),
                              abs(errors[-1 - len(errors) // 100])))


# ------------------------------------------------------------------ analisi
@dataclass
class Point:
    """Tot el que s'ha vist en un pin de dades."""

    name: str
    sig: Signal
    inverted: bool = False
    decoded_at: float = 0.0
    baud_seen: float | None = None
    chars: int = 0
    framing: int = 0
    glitches: int = 0
    req: dict[int, WireFrame] = field(default_factory=dict)
    rsp: dict[int, WireFrame] = field(default_factory=dict)


@dataclass
class Route:
    """Per quins punts passa cada sentit, en ordre."""

    req: list[str]
    rsp: dict[int, list[str]]      # per adreca del modul


def _expected(p: dict[str, Any]) -> tuple[bytes, bytes]:
    addr, seq = p["addr"], p["seq"]
    return bytes.fromhex(p["req"]), build_frame(
        T_BUS_RSP, seq, ADDR.pack(addr, OP_POLL) + filler(addr, seq, p["resp"]))


def _decode_point(name: str, sig: Signal, baud: float, parity: str, stopbits: float,
                  want_req: dict[int, bytes], want_rsp: dict[int, bytes]) -> Point:
    pt = Point(name, sig)
    if sig.idle_level() == 0 and sig.edges:
        pt.inverted, pt.sig = True, sig.inverted()
    pt.baud_seen = estimate_baud(pt.sig)
    rates = [baud]
    if pt.baud_seen and abs(pt.baud_seen / baud - 1) > 0.02:
        rates.append(pt.baud_seen)                  # potser parla a una altra velocitat
    for rate in rates:
        chars, glitches = decode_uart(pt.sig, rate, parity, stopbits)
        frames, _ = find_frames(chars)
        ours = [f for f in frames if (want_req if f.ftype == T_BUS_REQ else want_rsp)
                .get(f.seq) == f.raw]
        pt.decoded_at = rate
        if ours:
            break
    # nomes compta el que passa mentre hi ha transit del test
    start = min((f.t0 for f in ours), default=0.0) - 1e-3
    stop = max((f.t1 for f in ours), default=pt.sig.end) + 1e-3
    inside = [c for c in chars if start <= c.t0 <= stop]
    pt.chars, pt.framing = len(inside), sum(not c.ok for c in inside)
    pt.glitches = glitches
    for f in ours:
        (pt.req if f.ftype == T_BUS_REQ else pt.rsp).setdefault(f.seq, f)
    return pt


def _order(points: list[Point], seqs: list[int], attr: str) -> list[str]:
    """Els punts que porten aquestes trames, del primer que les veu a l'ultim."""
    if not seqs:
        return []
    carry = [p for p in points
             if sum(s in getattr(p, attr) for s in seqs) >= max(1, CARRIES * len(seqs))]
    if not carry:
        return []

    def lag(p: Point) -> float:
        mine = getattr(p, attr)
        return statistics.median(
            mine[s].t0 - min(getattr(q, attr)[s].t0 for q in carry if s in getattr(q, attr))
            for s in seqs if s in mine)

    return [p.name for p in sorted(carry, key=lag)]


def learn_route(points: list[Point], trace: list[dict[str, Any]]) -> Route:
    addrs = sorted({p["addr"] for p in trace})
    return Route(
        req=_order(points, [p["seq"] for p in trace], "req"),
        rsp={a: _order(points, [p["seq"] for p in trace if p["addr"] == a], "rsp")
             for a in addrs})


def _where_lost(poll: dict[str, Any], by_name: dict[str, Point], route: Route) -> str:
    """En quin tram ha desaparegut una interrogacio fallada."""
    seq, addr = poll["seq"], poll["addr"]
    prev = "el PC central"
    for name in route.req:
        if name not in by_name or seq not in by_name[name].req:
            return f"pregunta: entre {prev} i {name}"
        prev = name
    path = route.rsp.get(addr, [])
    prev = f"el mòdul {addr}" if not route.req else f"{prev} / mòdul {addr}"
    for name in path:
        if name not in by_name or seq not in by_name[name].rsp:
            return f"resposta: entre {prev} i {name}"
        prev = name
    return f"després de {prev}, cap al PC central" if path or route.req \
        else "cap punt de mesura ho pot dir"


def _spread(v: list[float]) -> dict[str, float]:
    s = sorted(v)
    return dict(min=s[0], p50=s[len(s) // 2], max=s[-1], n=len(s))


def _enable(name: str, de: Signal, di: Point | None, ro: Point | None,
            active_low: bool) -> dict[str, Any]:
    """Temps del driver: quan s'habilita i, sobretot, quan deixa anar el bus."""
    clean, glitches = de.without_glitches(GLITCH_S)
    spans = (clean.inverted() if active_low else clean).high_spans()
    out: dict[str, Any] = dict(activations=len(spans), lead_us=None, hold_us=None,
                               free_us=None, uncovered=0, cut=0, overlaps=0,
                               glitches=glitches, timer_us=None)
    if di is None:
        return out
    starts = [a for a, _ in spans]
    frames = sorted([*di.req.values(), *di.rsp.values()], key=lambda f: f.t0)
    answers = sorted(f.t0 for f in ([*ro.req.values(), *ro.rsp.values()] if ro else []))
    lead, hold, free, timer = [], [], [], []
    for f in frames:
        i = bisect.bisect_right(starts, (f.t0 + f.t1) / 2) - 1
        if i < 0 or spans[i][1] < (f.t0 + f.t1) / 2:
            out["uncovered"] += 1                   # parla amb el driver apagat
            continue
        on, off = spans[i]
        lead.append((f.t0 - on) * 1e6)
        hold.append((off - f.t1) * 1e6)
        last = bisect.bisect_right(di.sig.edges, off) - 1
        if last >= 0 and off < clean.end:
            timer.append((off - di.sig.edges[last]) * 1e6)
        bit = (f.t1 - f.t0) / len(f.chars) / 10
        out["cut"] += off < f.t1 - bit              # talla abans del bit de stop
        j = bisect.bisect_left(answers, f.t1)
        if j < len(answers):
            free.append((answers[j] - off) * 1e6)
            out["overlaps"] += answers[j] < off
    if lead:
        out.update(lead_us=_spread(lead), hold_us=_spread(hold))
    if len(timer) >= 3 and max(timer) - min(timer) < 0.05 * statistics.median(timer):
        out["timer_us"] = _spread(timer)        # sempre el mateix: es un temporitzador
    if free:
        out["free_us"] = _spread(free)
    return out


def analyze(signals: dict[str, Signal], trace: list[dict[str, Any]], baud: int,
            parity: str = "N", stopbits: float = 1, de_active_low: bool = False,
            route: Route | None = None) -> tuple[dict[str, Any], Route]:
    """Compara el que s'ha generat amb el que es veu a cada punt.

    ``route`` es el cami apres en una captura sana: a una velocitat on no passa
    res, la captura sola no pot dir per on hauria d'haver passat.
    """
    want = {p["seq"]: _expected(p) for p in trace}
    want_req = {s: w[0] for s, w in want.items()}
    want_rsp = {s: w[1] for s, w in want.items()}
    data = {n: s for n, s in signals.items() if not n.upper().endswith(".DE")}
    points = [_decode_point(n, s, baud, parity, stopbits, want_req, want_rsp)
              for n, s in data.items()]
    by_name = {p.name: p for p in points}
    if route is None:
        route = learn_route(points, trace)

    n_by_addr = Counter(p["addr"] for p in trace)
    answered = {p["seq"] for p in trace if p["status"] == "ok"}
    out_points: dict[str, Any] = {}
    for p in points:
        expect_rsp = sum(n_by_addr[a] for a, path in route.rsp.items() if p.name in path)
        out_points[p.name] = dict(
            inverted=p.inverted, activity=len(p.sig.edges), baud_seen=p.baud_seen,
            decoded_at=p.decoded_at, chars=p.chars, framing=p.framing, glitches=p.glitches,
            req=dict(seen=len(p.req), expected=len(trace) if p.name in route.req else 0,
                     bits=measure_bits(p.sig, list(p.req.values()), p.decoded_at)),
            rsp=dict(seen=len(p.rsp), expected=expect_rsp,
                     bits=measure_bits(p.sig, list(p.rsp.values()), p.decoded_at)))

    hops = []
    for kind, path in [("pregunta", route.req),
                       *((f"resposta mòdul {a}", r) for a, r in route.rsp.items())]:
        attr = "req" if kind == "pregunta" else "rsp"
        for a, b in zip(path, path[1:]):
            fa, fb = getattr(by_name[a], attr), getattr(by_name[b], attr)
            d = [(fb[s].t0 - fa[s].t0) * 1e6 for s in fa.keys() & fb.keys()]
            hops.append({"kind": kind, "from": a, "to": b,
                         "delay_us": _spread(d) if d else None})

    enables = {}
    for n, s in signals.items():
        if n.upper().endswith(".DE"):
            prefix = n[:-3]
            enables[n] = _enable(n, s, by_name.get(prefix + ".DI"),
                                 by_name.get(prefix + ".RO"), de_active_low)

    lost = Counter(_where_lost(p, by_name, route) for p in trace if p["status"] != "ok")
    return dict(
        baud=baud, polls=len(trace), answered=len(answered),
        route=dict(req=route.req, rsp={str(a): r for a, r in route.rsp.items()}),
        points=out_points, hops=hops, enables=enables,
        lost=dict(lost.most_common()),
        generated=generation(by_name, route, trace, out_points),
        waves=waveforms(signals, points, trace, baud)), route


def generation(by_name: dict[str, Point], route: Route, trace: list[dict[str, Any]],
               points: dict[str, Any]) -> dict[str, Any]:
    """El que s'ha generat de veritat, mirat al punt mes proper a qui ho genera.

    Les preguntes les genera la central: el primer punt on es veuen. Les
    respostes, cada modul: el primer punt del seu cami de tornada.
    """
    out: dict[str, Any] = dict(req=None, rsp={}, pause_us=None, reply_us=None,
                               hidden_answers=0, ok_not_seen=0)
    if route.req:
        name = route.req[0]
        bits = points[name]["req"]["bits"]
        out["req"] = dict(point=name, seen=points[name]["req"]["seen"], expected=len(trace),
                          baud=bits["baud"] if bits else None)
    for addr, path in route.rsp.items():
        if path:
            pt = by_name[path[0]]
            bits = measure_bits(pt.sig, [pt.rsp[p["seq"]] for p in trace
                                         if p["addr"] == addr and p["seq"] in pt.rsp],
                                pt.decoded_at)
            out["rsp"][str(addr)] = dict(
                point=path[0], seen=sum(p["seq"] in pt.rsp for p in trace
                                        if p["addr"] == addr),
                expected=sum(p["addr"] == addr for p in trace),
                baud=bits["baud"] if bits else None)
    pause, reply = [], []
    first_req = by_name[route.req[0]].req if route.req else {}
    last_req = by_name[route.req[-1]].req if route.req else {}
    for prev, cur in zip(trace, trace[1:]):
        back = route.rsp.get(prev["addr"]) or []
        if back and prev["seq"] in by_name[back[-1]].rsp and cur["seq"] in first_req:
            # silenci que la central deixa entre una resposta i la pregunta seguent
            pause.append((first_req[cur["seq"]].t0 - by_name[back[-1]].rsp[prev["seq"]].t1) * 1e6)
    for p in trace:
        out_path = route.rsp.get(p["addr"]) or []
        if out_path and p["seq"] in last_req and p["seq"] in by_name[out_path[0]].rsp:
            reply.append((by_name[out_path[0]].rsp[p["seq"]].t0 - last_req[p["seq"]].t1) * 1e6)
        if p["status"] == "ok" and route.req and p["seq"] not in first_req:
            out["ok_not_seen"] += 1
        # la central la dona per perduda, pero al cable hi ha arribat sencera
        if (p["status"] != "ok" and out_path
                and p["seq"] in by_name[out_path[-1]].rsp):
            out["hidden_answers"] += 1
    out["pause_us"] = _spread(pause) if pause else None
    out["reply_us"] = _spread(reply) if reply else None
    return out


# ------------------------------------------------------------------ dibuix de la senyal
WAVE_COLS = 96


def strip(sig: Signal, t0: float, t1: float, cols: int = WAVE_COLS) -> tuple[str, str]:
    """La senyal entre ``t0`` i ``t1`` en dues files de text, com un analitzador logic.

    Una columna on canvia mes d'un cop es pinta plena: a aquesta escala els bits
    no es distingeixen, pero es veu que hi ha dades.
    """
    top, bottom = [], []
    k = bisect.bisect_right(sig.edges, t0)
    step = (t1 - t0) / cols
    for c in range(cols):
        end = t0 + (c + 1) * step
        first = k
        while k < len(sig.edges) and sig.edges[k] <= end:
            k += 1
        was = sig.before(first)
        if k == first:
            up, down = ("─", " ") if was else (" ", "─")
        elif k - first == 1:
            up, down = ("┐", "└") if was else ("┌", "┘")
        else:
            up, down = "█", "█"
        top.append(up)
        bottom.append(down)
    return "".join(top), "".join(bottom)


def wave_rows(wave: dict[str, Any], cols: int = WAVE_COLS) -> dict[str, tuple[str, str]]:
    """Les dues files de text de cada senyal d'un tros de ``waveforms``."""
    return {n: strip(Signal(level, edges, wave["us"]), 0.0, wave["us"], cols)
            for n, (level, edges) in wave["signals"].items()}


def waveforms(signals: dict[str, Signal], points: list[Point],
              trace: list[dict[str, Any]], baud: float) -> list[dict[str, Any]]:
    """Trossos de senyal per ensenyar: un intercanvi, el primer byte i el DE."""
    bit = 1.0 / baud

    def draw(title: str, t0: float, t1: float) -> dict[str, Any]:
        # es guarden els flancs i no el dibuix: aixi s'adapta a l'amplada de la pantalla
        cut = {}
        for n, s in signals.items():
            a, b = bisect.bisect_right(s.edges, t0), bisect.bisect_right(s.edges, t1)
            cut[n] = [s.before(a), [round((t - t0) * 1e6, 3) for t in s.edges[a:b]]]
        return dict(title=title, us=(t1 - t0) * 1e6, signals=cut)

    # si n'hi ha cap de fallada, val mes ensenyar aquella
    order = sorted(trace[-200:], key=lambda p: p["status"] == "ok")
    for poll in order:
        seq = poll["seq"]
        asks = sorted((p.req[seq] for p in points if seq in p.req), key=lambda f: f.t0)
        if not asks:
            continue
        answers = [p.rsp[seq] for p in points if seq in p.rsp]
        t0, t1 = asks[0].t0, max(f.t1 for f in [*asks, *answers])
        margin = 0.04 * (t1 - t0)
        state = "" if poll["status"] == "ok" else " (FALLADA)"
        out = [draw(f"intercanvi sencer amb el mòdul {poll['addr']}{state}",
                    t0 - margin, t1 + margin),
               draw(f"primer byte de la pregunta, 0x{asks[0].raw[0]:02X}",
                    t0 - bit, t0 + 11 * bit)]
        for name, s in signals.items():
            if not name.upper().endswith(".DE"):
                continue
            own = [p for p in points if p.name == name[:-3] + ".DI"]
            frame = next((f for p in own for f in (p.req.get(seq), p.rsp.get(seq)) if f), None)
            if frame is None:
                continue
            j = bisect.bisect_right(s.edges, frame.t1 - 2 * bit)
            if j < len(s.edges) and s.edges[j] - frame.t1 < 50 * bit:
                off = s.edges[j]
                out.append(draw(f"{name} deixant anar el bus",
                                frame.t1 - 6 * bit, max(off, frame.t1) + 6 * bit))
                break
        return out
    # cap trama reconeguda: igualment s'ensenya el que hi ha
    starts = [s.edges[0] for s in signals.values() if s.edges]
    return [draw("senyal en brut (cap trama del test reconeguda)", min(starts) - 5 * bit,
                 min(starts) + 60 * bit)] if starts else []


def verdict(r: dict[str, Any], baud: int, gap_ms: float, tolerance_pct: float = 1.0,
            pause_matters: bool = False) -> tuple[bool, list[str]]:
    """Diu el test el que hi ha al cable? Retorna (coincideix, diferencies)."""
    g = r["generated"]
    notes: list[str] = []
    req = g["req"]
    if req is None:
        return False, ["cap punta veu les preguntes: no es pot verificar res"]
    if req["baud"] is None:
        notes.append(f"a {req['point']} no s'hi veu cap pregunta del test")
    else:
        dev = 100 * (req["baud"] / baud - 1)
        if abs(dev) > tolerance_pct:
            notes.append(f"la central diu {baud} bps i al cable van a {req['baud']:.0f} "
                         f"({dev:+.2f}%)")
    if g["ok_not_seen"]:
        notes.append(f"{g['ok_not_seen']} interrogacions que el test dona per bones no "
                     f"surten a {req['point']}: punta mal posada o un altre camí")
    for addr, rsp in g["rsp"].items():
        if rsp["baud"] is not None and abs(rsp["baud"] / baud - 1) * 100 > tolerance_pct:
            notes.append(f"el mòdul {addr} contesta a {rsp['baud']:.0f} bps "
                         f"({100 * (rsp['baud'] / baud - 1):+.2f}%)")
    pause = g["pause_us"]
    if pause and pause["min"] < 0.9 * gap_ms * 1000 - 50:
        notes.append(f"la pausa havia de ser d'almenys {gap_ms:g} ms i al cable n'hi ha de "
                     f"{pause['min'] / 1000:.2f} ms")
    if pause_matters and pause and pause["p50"] / 1000 > gap_ms + SLOW_PAUSE_MS:
        notes.append(f"es demana una pausa de {gap_ms:g} ms i la real és de "
                     f"{pause['p50'] / 1000:.1f} ms: el PC o l'adaptador no pregunten més "
                     f"seguit (en un FTDI, latency_timer)")
    if g["hidden_answers"]:
        notes.append(f"{g['hidden_answers']} respostes que el test dona per perdudes sí que "
                     f"arriben senceres al cable: es perden a l'adaptador o al PC")
    for name, e in r["enables"].items():
        if e["overlaps"] or e["cut"] or e["uncovered"]:
            notes.append(f"{name}: " + ", ".join(
                f"{e[k]} {t}" for k, t in (("overlaps", "cops ocupa el bus quan l'altre ja "
                                                        "parla"),
                                           ("cut", "trames tallades"),
                                           ("uncovered", "trames amb el driver apagat"))
                if e[k]))
    return not notes, notes


def cable_speeds(wire: dict[str, Any], baud: int) -> str:
    """Qui parla i a quina velocitat, vist al cable."""
    g = wire.get("generated")
    if not g:
        return "; ".join(wire.get("notes", [])) or "res"

    def speed(x: dict[str, Any] | None) -> str:
        if not x or not x["baud"]:
            return "no se la veu"
        return f"{x['baud']:.0f} bps ({100 * (x['baud'] / baud - 1):+.1f}%)"

    return " · ".join([f"central {speed(g['req'])}",
                       *(f"mòdul {a} {speed(x)}" for a, x in g["rsp"].items())])


def cable_text(r: dict[str, Any]) -> str:
    """Una linia: el que s'ha mesurat al cable en aquest esglao."""
    g = r["generated"]
    parts = []
    if g["req"] and g["req"]["baud"]:
        parts.append(f"{g['req']['baud']:.0f} bps")
    if g["req"]:
        parts.append(f"{g['req']['seen']}/{g['req']['expected']} preguntes a {g['req']['point']}")
    if g["pause_us"]:
        parts.append(f"pausa {g['pause_us']['p50'] / 1000:.2f} ms")
    if g["reply_us"]:
        parts.append(f"el mòdul contesta en {g['reply_us']['p50']:.0f} µs")
    for name, e in r["enables"].items():
        if e["hold_us"]:
            parts.append(f"{name} deixa anar en {e['hold_us']['p50']:.1f} µs")
    return " · ".join(parts) or "res"


# ------------------------------------------------------------------ text
def _us(d: dict[str, float] | None) -> str:
    return "-" if d is None else f"{d['p50']:.2f} µs (min {d['min']:.2f}, max {d['max']:.2f})"


def report_lines(r: dict[str, Any]) -> list[str]:
    """Resum en text d'una velocitat (val per al terminal i per al .md)."""
    failed = r["polls"] - r["answered"]
    out = [f"### {r['baud']} bps", "",
           f"- Interrogacions: {r['polls']}, sense resposta bona: **{failed}**"]
    for where, n in r["lost"].items():
        out.append(f"  - {n} × {where}")
    for name, p in r["points"].items():
        if not p["activity"]:
            out.append(f"- **{name}**: cap canvi de nivell. Punta mal posada o pin sense senyal?")
            continue
        seen = [f"{title} {d['seen']}" + (f"/{d['expected']}" if d["expected"] else "")
                for title, d in (("preguntes", p["req"]), ("respostes", p["rsp"]))
                if d["seen"] or d["expected"]]
        out.append(f"- **{name}**: " + (", ".join(seen) or "cap trama del test")
                   + (" · senyal invertit" if p["inverted"] else "")
                   + (f" · {p['framing']} bytes amb el bit de stop malament" if p["framing"]
                      else ""))
        for title, d in (("preguntes", p["req"]), ("respostes", p["rsp"])):
            if d["bits"]:
                b = d["bits"]
                out.append(f"  - {title}: velocitat real {b['baud']:.0f} bps "
                           f"({100 * (b['baud'] / r['baud'] - 1):+.2f}%), zeros "
                           f"{b['skew_pct']:+.1f}% d'un bit, pitjor flanc {b['worst_pct']:.1f}%")
        if not p["req"]["bits"] and not p["rsp"]["bits"] and p["baud_seen"]:
            out.append(f"  - els flancs van a uns {p['baud_seen']:.0f} bps "
                       f"({100 * (p['baud_seen'] / r['baud'] - 1):+.1f}%)")
    for h in r["hops"]:
        out.append(f"- {h['kind']}, de {h['from']} a {h['to']}: {_us(h['delay_us'])}")
    for name, e in r["enables"].items():
        if e["hold_us"] is None:
            out.append(f"- **{name}**: {e['activations']} activacions; no s'ha pogut mesurar "
                       f"(cal veure trames bones al DI del mateix convertidor)")
            continue
        out.append(f"- **{name}** deixa anar el bus {_us(e['hold_us'])} després de l'últim bit; "
                   f"s'habilita {_us(e['lead_us'])} abans del primer")
        if e["timer_us"]:
            out.append(f"  - és un temporitzador fix: cau sempre {e['timer_us']['p50']:.0f} µs "
                       f"després de l'últim canvi del DI (control de direcció automàtic)")
        if e["glitches"]:
            out.append(f"  - {e['glitches']} paràsits de menys de {GLITCH_S * 1e6:g} µs "
                       f"descartats: revisa la massa d'aquesta punta")
        if e["free_us"]:
            out.append(f"  - des que deixa anar fins que l'altre parla: {_us(e['free_us'])}")
        for key, text in (("overlaps", "cops l'altre ja parlava i encara no l'havia deixat anar"),
                          ("cut", "trames tallades: es deshabilita abans d'acabar"),
                          ("uncovered", "trames al DI amb el driver deshabilitat")):
            if e[key]:
                out.append(f"  - **{e[key]}** {text}")
    out.append("")
    return out
