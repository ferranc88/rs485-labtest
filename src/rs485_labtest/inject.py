"""Mode ``injecta``: el que surt del PC, arriba igual al driver de l'altra banda?

La central envia missatges coneguts i no espera cap resposta: els moduls no hi
compten. Amb el Saleae es fan dues comprovacions, cadascuna per separat:

1. **PC -> driver del master** (``C.RO``): hi arriba el que s'ha generat?
2. **driver del master -> driver del modul** (``M1.DI``): n'ha sortit el mateix que hi
   ha entrat? Aixo es el mediaconverter sol.

Noms de les puntes: ``C`` es el convertidor de la central; qualsevol altre nom
(``M1``, ``M2``...), un de l'altra banda.
"""

from __future__ import annotations

import bisect
import json
import math
import os
import random
import statistics
import threading
import time
from collections.abc import Callable
from typing import Any

from .bus import ADDR, BROADCAST, OP_SINK
from .generate import HELP, Keys
from .inject_report import HourlyReport, draw
from .probe import ProbeError
from .protocol import T_BUS_REQ, build_frame
from .transport import BaudNotSupported, PortUnavailable, Transport
from .wire import (
    GLITCH_S,
    GOOD_BAUD_PCT,
    Point,
    Signal,
    _decode_point,
    _enable,
    load_capture,
    measure_bits,
)

SETTLE_S = 0.5                     # la captura ja mira abans del primer i despres de l'ultim
PAUSE_S = 0.003                    # silenci entre missatges
TICK_S = 10.0
CHECK_S = 300.0                    # en directe, cada quan es torna a comprovar
FIRST_BAD, FIRST_LOW = 50.0, 80.0  # % que queda del primer bit: per sota de mig, no es llegeix
SAME_PCT = 99.9                    # canvis que han de coincidir per dir que es el mateix senyal

# (nom, bytes, de que son)
PATTERNS: tuple[tuple[str, int, int | None], ...] = (
    ("curt", 8, None), ("aleatori", 64, None), ("llarg", 250, None),
    ("tot zeros", 64, 0x00), ("tot uns", 64, 0xFF), ("alterns", 64, 0x55),
)


def send_messages(ser: Transport, seconds: float, seed: int = 0,
                  sleep: Callable[[float], None] = time.sleep, first: int = 1,
                  until: Callable[[], bool] | None = None,
                  on_tick: Callable[[int], None] | None = None) -> list[dict[str, Any]]:
    """Envia els patrons per torns. Retorna el que ha enviat.

    Amb ``until`` (en directe) segueix fins que es compleix, i nomes apunta l'ultim.
    """
    rng = random.Random(seed)
    sent: list[dict[str, Any]] = []
    now = time.monotonic()
    t_end, t_tick, k = now + seconds, now + TICK_S, 0
    while not until() if until else (time.monotonic() < t_end or k < len(PATTERNS)):
        name, size, byte = PATTERNS[k % len(PATTERNS)]
        body = rng.randbytes(size) if byte is None else bytes([byte]) * size
        seq, k = first + k, k + 1
        frame = build_frame(T_BUS_REQ, seq, ADDR.pack(BROADCAST, OP_SINK) + body)
        ser.write(frame)
        ser.flush()
        if until is not None:
            sent.clear()
        sent.append(dict(seq=seq, kind=name, frame=frame.hex()))
        # flush no espera el buffer USB de l'adaptador: es deixa el temps que toca
        sleep(len(frame) * 11 / ser.baudrate + PAUSE_S)
        if on_tick is not None and time.monotonic() >= t_tick:
            t_tick += TICK_S
            on_tick(seq)
    return sent


# ------------------------------------------------------------------ analisi
def _is_out(name: str) -> bool:
    return name.upper().endswith(".DI") and not name.upper().startswith("C.")


def _is_in(name: str) -> bool:
    return name.upper() == "C.RO"


def _driver(de: Signal, di: Point, active_low: bool) -> tuple[int, int]:
    """Trames amb el driver apagat a mitges: (en total, amb algun zero sense driver).

    Amb el driver apagat les resistencies del bus ja el deixen a 1: els uns surten
    igual. Un zero, en canvi, es perd.
    """
    clean, _ = de.without_glitches(GLITCH_S)
    spans = (clean.inverted() if active_low else clean).high_spans()
    starts = [a for a, _ in spans]
    edges, drops, lost = di.sig.edges, 0, 0
    for f in di.req.values():
        bit = (f.t1 - f.t0) / len(f.chars) / 10
        i = max(0, bisect.bisect_right(starts, f.t0 + bit / 4) - 1)
        offs, at = [], f.t0                           # estones apagat dins de la trama
        while i < len(spans) and spans[i][0] < f.t1:
            if spans[i][1] > f.t0:
                offs.append((at, spans[i][0]))
                at = spans[i][1]
            i += 1
        offs.append((at, f.t1 - 2 * bit))
        # engegar-se una mica tard nomes escurca el primer bit: es mesura a part
        offs = [(a, b) for a, b in offs if b - a > (bit if a == f.t0 else bit / 4)]
        drops += bool(offs)
        zero = False
        for a, b in offs:
            k = max(0, bisect.bisect_right(edges, a) - 1)
            while k + 1 < len(edges) and edges[k] < b:
                low = di.sig.before(k) == 1
                zero |= low and min(b, edges[k + 1]) - max(a, edges[k]) > bit / 4
                k += 1
        lost += zero
    return drops, lost


def _bursts(edges: list[float]) -> list[float]:
    return [t for i, t in enumerate(edges) if not i or t - edges[i - 1] > PAUSE_S / 2]


def _first_bit(sig: Signal, baud: float, de: Signal | None = None) -> float | None:
    """Quant queda del primer bit de cada missatge, en % (mediana).

    Es el que ve despres del silenci, i el que mes pateix: cada etapa triga a
    despertar-se i li'n menja un tros. Els missatges comencen per 0xA5, o sigui que el
    primer zero fa exactament un bit. Amb ``de``, el que en surt al bus: nomes compta
    quan el driver ja es engegat.
    """
    ons = [a for a, _ in de.high_spans()] if de is not None else []
    left = []
    for t in _bursts(sig.edges):
        i = bisect.bisect_left(sig.edges, t)
        if i + 1 >= len(sig.edges) or sig.before(i) == 0:
            continue
        end, start = sig.edges[i + 1], t
        if de is not None:
            j = bisect.bisect_left(ons, t - 50e-6)
            if j < len(ons) and ons[j] < end:
                start = max(t, ons[j])
        left.append((end - start) * baud * 100)
    return statistics.median(left) if left else None


def same_signal(a: Signal, b: Signal, baud: float) -> dict[str, float] | None:
    """Son el mateix senyal, una mica mes tard? Canvi per canvi, sense descodificar."""
    heads = _bursts(b.edges)
    lags = []
    for t in _bursts(a.edges):
        i = bisect.bisect_left(heads, t - 1e-6)
        if i < len(heads) and heads[i] - t < 1e-3:
            lags.append(heads[i] - t)
    if not lags:
        return None
    lag, hit = statistics.median(lags), 0
    for k, t in enumerate(a.edges):
        i = bisect.bisect_left(b.edges, t + lag)
        near = [j for j in (i - 1, i) if 0 <= j < len(b.edges)]
        hit += any(abs(b.edges[j] - t - lag) < 0.3 / baud and b.before(j) == a.before(k)
                   for j in near)
    return dict(delay_us=lag * 1e6, pct=100 * hit / max(len(a.edges), len(b.edges)))


def examine(signals: dict[str, Signal], sent: list[dict[str, Any]], baud: int,
            parity: str = "N", stopbits: float = 1, de_active_low: bool = False
            ) -> dict[str, Any]:
    """Compara el que s'ha enviat amb el que es veu a cada punta."""
    want = {s["seq"]: bytes.fromhex(s["frame"]) for s in sent}
    kinds = {s["seq"]: s["kind"] for s in sent}
    points = {n: _decode_point(n, s, baud, parity, stopbits, want, {})
              for n, s in signals.items() if _is_out(n) or _is_in(n)}
    source = next((p for n, p in points.items() if _is_in(n)), None)
    out: dict[str, Any] = dict(baud=baud, sent=len(sent), points={}, enables={}, error=None)
    for n, p in points.items():
        base = list(source.req if _is_out(n) and source is not None else want)
        by_kind = {}
        for k, _, _ in PATTERNS:
            seqs = [s for s in base if kinds[s] == k]
            by_kind[k] = [sum(s in p.req for s in seqs), len(seqs)]
        d = dict(out=_is_out(n), seen=len(p.req), activity=len(p.sig.edges), kinds=by_kind,
                 expected=len(base), arrived=sum(s in p.req for s in base),
                 bits=measure_bits(p.sig, list(p.req.values()), p.decoded_at), same=None,
                 first_pct=_first_bit(p.sig, baud))
        if _is_out(n) and source is not None:
            d["same"] = same_signal(source.sig, p.sig, baud)
        if not p.req:                                # potser la punta es en un altre pin
            d["swapped"] = next((o for o, s in signals.items() if o not in points and s.edges
                                 and len(_decode_point(o, s, baud, parity, stopbits, want,
                                                       {}).req) > len(sent) / 2), None)
        out["points"][n] = d
    for n, sig in signals.items():
        di = points.get(n[:-3] + ".DI") if n.upper().endswith(".DE") else None
        if di is not None and di.req:
            drops, lost = _driver(sig, di, de_active_low)
            out["enables"][n] = dict(hold_us=_enable(n, sig, di, None, de_active_low)["hold_us"],
                                     drops=drops, lost=lost, first_pct=_first_bit(
                                         di.sig, baud, sig.inverted() if de_active_low else sig))
    out["pc_ok"], out["pc_why"] = _judge_pc(out)
    out["conv_ok"], out["conv_why"] = _judge_converter(out)
    return out


def _missing(n: str, p: dict[str, Any]) -> list[str]:
    if p.get("swapped"):
        return [f"els missatges es veuen a {p['swapped']}, no a {n}: revisa les puntes"]
    if not p["activity"]:
        return [f"a {n} no hi arriba cap senyal"]
    if not p["seen"]:
        return [f"a {n} hi ha senyal, però cap missatge sencer"]
    if p["arrived"] < p["expected"]:
        bad = [f"{k} {t - s} de {t}" for k, (s, t) in p["kinds"].items() if s < t]
        return [f"a {n} falten {p['expected'] - p['arrived']} de {p['expected']} missatges "
                f"({', '.join(bad)})"]
    return []


def _off_speed(n: str, p: dict[str, Any], baud: int) -> list[str]:
    if p["bits"] and abs(p["bits"]["baud"] / baud - 1) * 100 > GOOD_BAUD_PCT:
        return [f"a {n} va a {p['bits']['baud']:.0f} bps"]
    return []


def _judge_pc(r: dict[str, Any]) -> tuple[bool | None, list[str]]:
    """El que s'ha generat arriba al driver del master?"""
    entry = next(((n, p) for n, p in r["points"].items() if not p["out"]), None)
    if entry is None:
        return None, ["no hi ha cap punta a C.RO"]
    why = _missing(*entry) + _off_speed(*entry, r["baud"])
    return not why, why


def _judge_converter(r: dict[str, Any]) -> tuple[bool | None, list[str]]:
    """Surt al driver del modul el mateix que entra al del master?"""
    outs = {n: p for n, p in r["points"].items() if p["out"]}
    if not outs:
        return None, ["no hi ha cap punta al DI de l'altra banda (p. ex. 4=M1.DI)"]
    why = []
    for n, p in outs.items():
        if not p["expected"]:                        # no hi entra res de bo per comparar
            same = p["same"]
            if not p["activity"] and any(q["activity"] for q in r["points"].values()):
                why.append(f"a {n} no hi arriba cap senyal")
            elif same is None or same["pct"] < SAME_PCT:
                return None, ["al driver del màster no hi entra cap missatge bo: no hi ha res "
                              "per comparar"]
            continue
        why += _missing(n, p)
        if r["pc_ok"] is not False:                  # si ja hi entra malament, no es cosa seva
            why += _off_speed(n, p, r["baud"])
    for n, e in r["enables"].items():
        if e["lost"]:
            why.append(f"{n}: en {e['lost']} missatges el driver s'apaga amb zeros a mig enviar")
        if e["first_pct"] is not None and e["first_pct"] < FIRST_BAD:
            why.append(f"al bus dels mòduls només hi surt el {e['first_pct']:.0f}% del primer bit "
                       "de cada missatge (per sota del 50% no es pot llegir)")
    return not why, why


# ------------------------------------------------------------------ que es diu
def lines(r: dict[str, Any], mark: Callable[[bool], str]) -> list[str]:
    """Les dues respostes d'una velocitat, per al terminal."""
    def say(ok: bool | None) -> str:
        return "no es pot dir" if ok is None else mark(ok)

    out = [f"1. El que genera el PC arriba bé al driver del màster?  {say(r['pc_ok'])}"]
    out += [f"      - {w}" for w in r["pc_why"]]
    out += [_detail(n, p) for n, p in r["points"].items() if not p["out"]]
    out.append(f"2. Al driver del mòdul hi surt el mateix?               {say(r['conv_ok'])}")
    out += [f"      - {w}" for w in r["conv_why"]]
    out += [_detail(n, p) for n, p in r["points"].items() if p["out"]]
    stages = [(f"a {n}", p["first_pct"]) for n, p in r["points"].items()]
    stages += [("al bus dels mòduls", e["first_pct"]) for e in r["enables"].values()]
    shown = [(w, v) for w, v in stages if v is not None]
    if any(v < FIRST_LOW for _, v in shown):
        out.append("      ATENCIÓ, el primer bit de cada missatge s'escurça pel camí: "
                   + ", ".join(f"{v:.0f}% {w}" for w, v in shown))
    for n, e in r["enables"].items():
        if e["drops"] and not e["lost"]:
            out.append(f"      {n}: s'apaga a mitja trama en {e['drops']} missatges, però només "
                       "mentre hi ha uns: no es perd res")
    return out


def _detail(n: str, p: dict[str, Any]) -> str:
    text = f"      {n}: {p['arrived']} de {p['expected']} missatges idèntics"
    if p["bits"]:
        text += f" · {p['bits']['baud']:.0f} bps · bits deformats {p['bits']['worst_pct']:.0f}%"
    if p["same"]:
        text += f" · {p['same']['delay_us']:.1f} µs més tard"
    return text


def _cell(ok: bool | None) -> str:
    return "no es pot dir" if ok is None else "SÍ" if ok else "**NO**"


def table(results: list[dict[str, Any]]) -> list[str]:
    """Taula final (markdown), amb un patro per columna."""
    names = [k for k, _, _ in PATTERNS]
    out = ["| Velocitat | PC → driver màster | driver màster → driver mòdul | "
           + " | ".join(names) + " | primer bit (màster → mòdul → bus) |",
           "|---|---|---|" + "---|" * (len(names) + 1)]
    for r in results:
        if r["error"]:
            out.append(f"| {r['baud']} | {r['error']} | - |" + " - |" * (len(names) + 1))
            continue
        p = next((p for p in r["points"].values() if p["out"]), None)
        cells = [f"{s}/{t}" for s, t in p["kinds"].values()] if p else ["-"] * len(names)
        first = [x["first_pct"] for x in (*(q for q in r["points"].values() if not q["out"]),
                                          *(q for q in r["points"].values() if q["out"]),
                                          *r["enables"].values())]
        cells.append(" → ".join("?" if v is None else f"{v:.0f}%" for v in first))
        out.append(f"| {r['baud']} | {_cell(r['pc_ok'])} | {_cell(r['conv_ok'])} | "
                   + " | ".join(cells) + " |")
    return out


def conclusion(results: list[dict[str, Any]]) -> list[str]:
    def at(key: str, value: bool | None) -> str:
        return ", ".join(str(b) for b in sorted({r["baud"] for r in results
                                                 if not r["error"] and r[key] is value}))

    out = []
    if at("conv_ok", True):
        out.append(f"El mediaconverter passa bé el senyal a {at('conv_ok', True)} bps: al "
                   "driver del mòdul hi surt el mateix que entra al del màster.")
    if at("conv_ok", False):
        out.append(f"El mediaconverter NO passa bé el senyal a {at('conv_ok', False)} bps.")
    if at("pc_ok", False):
        out.append(f"A {at('pc_ok', False)} bps el senyal ja no arriba bé al driver del màster: "
                   "això és el PC, l'adaptador, el cable o el receptor d'aquell convertidor.")
    if at("conv_ok", None):
        out.append(f"A {at('conv_ok', None)} bps no es pot dir res del mediaconverter.")
    return out


# ------------------------------------------------------------------ el test
def run(open_master: Callable[[int], Transport], verifier: Any, bauds: list[int],
        seconds: float, folder: str, parity: str, stopbits: float, de_active_low: bool,
        say: Callable[[str], None], mark: Callable[[bool], str], seed: int = 0,
        keys: Keys | None = None, report: HourlyReport | None = None
        ) -> list[dict[str, Any]]:
    """Mesura cada velocitat i ho diu. Amb ``keys`` segueix enviant fins que toca saltar."""
    results: list[dict[str, Any]] = []
    bauds, k = list(bauds), 0
    if keys is not None:
        keys.on_view = verifier.freeze
    try:
        while k < len(bauds):
            baud = bauds[k]
            say(f"\n== {baud} bps · {k + 1} de {len(bauds)}")
            if keys:
                say(f"   {HELP}")
            try:
                ser = open_master(baud)
            except (BaudNotSupported, PortUnavailable, SystemExit) as exc:
                results.append(dict(baud=baud, error=str(exc).splitlines()[0]))
                say(f"   no es pot fer: {results[-1]['error']}")
            else:
                try:
                    sub = os.path.join(folder, f"{len(results) + 1:02d}_{baud}")

                    def measure(first: int, ser: Transport = ser, sub: str = sub
                                ) -> tuple[dict[str, Any], dict[str, Signal]]:
                        where = sub if first == 1 else sub + "_darrera"
                        return _measure(ser, verifier, seconds, where, parity, stopbits,
                                        de_active_low, seed + first - 1, first)

                    r, _ = measure(1)
                    results.append(r)
                    if report is not None:
                        report.add(r)
                        report.count(r["sent"])
                    for ln in lines(r, mark):
                        say("   " + ln)
                    if keys and not keys.ready():
                        results[-1] = _keep_going(ser, verifier, r, keys, say, mark, measure,
                                                  report)
                finally:
                    ser.close()
            if keys is None:
                k += 1
                continue
            step = keys.move(bauds, k)
            if step is None:
                break
            k = step
    except KeyboardInterrupt:
        pass
    return results


def _measure(ser: Transport, verifier: Any, seconds: float, sub: str, parity: str,
             stopbits: float, de_active_low: bool, seed: int, first: int
             ) -> tuple[dict[str, Any], dict[str, Signal]]:
    """Una captura que comenca abans d'enviar res i acaba despres."""
    if verifier.window is not None:
        verifier.window.stop()                       # gravant, l'API no pot capturar
    verifier.probe.bitrate = ser.baudrate
    with verifier.probe.capture(sub):
        time.sleep(SETTLE_S)
        sent = send_messages(ser, seconds, seed, first=first)
        time.sleep(SETTLE_S)
    with open(os.path.join(sub, "enviat.json"), "w", encoding="utf-8") as f:
        json.dump(sent, f)
    signals = load_capture(sub)
    return examine(signals, sent, ser.baudrate, parity, stopbits, de_active_low), signals


def _worst(a: bool | None, b: bool | None) -> bool | None:
    return False if a is False or b is False else None if a is None or b is None else True


def _add_up(total: dict[str, Any], r: dict[str, Any]) -> dict[str, Any]:
    """El resultat d'una velocitat amb una comprovacio mes: el pitjor, i els recomptes."""
    out = dict(r, sent=total["sent"] + r["sent"], checks=total.get("checks", 1) + 1)
    for side in ("pc", "conv"):
        out[f"{side}_ok"] = _worst(total[f"{side}_ok"], r[f"{side}_ok"])
        out[f"{side}_why"] = list(dict.fromkeys(total[f"{side}_why"] + r[f"{side}_why"]))[:6]
    out["points"] = {}
    for n, p in r["points"].items():
        q = total["points"][n]
        out["points"][n] = dict(
            p, seen=q["seen"] + p["seen"], expected=q["expected"] + p["expected"],
            arrived=q["arrived"] + p["arrived"],
            kinds={k: [x + y for x, y in zip(q["kinds"][k], v)] for k, v in p["kinds"].items()})
    return out


def _keep_going(ser: Transport, verifier: Any, total: dict[str, Any], keys: Keys,
                say: Callable[[str], None], mark: Callable[[bool], str],
                measure: Callable[[int], tuple[dict[str, Any], dict[str, Signal]]],
                report: HourlyReport | None) -> dict[str, Any]:
    """Segueix enviant, amb el Logic 2 en directe, fins que l'operador vol saltar.

    Cada ``CHECK_S`` (i quan toca report) ho torna a comprovar. Retorna el total.
    """
    say("   segueixo enviant" + (", mira el Logic 2" if verifier.window is not None else "")
        + f"; ho torno a comprovar cada {CHECK_S / 60:g} min")
    seq = total["sent"]
    while True:
        t_check = time.monotonic() + CHECK_S

        def enough(t_check: float = t_check) -> bool:
            return keys.ready() or time.monotonic() >= t_check or (
                report is not None and report.due())

        stop = threading.Event()
        live = threading.Thread(target=verifier.show_live, args=(ser.baudrate, stop),
                                daemon=True)
        live.start()
        try:
            last = send_messages(ser, math.inf, seq, first=seq + 1, until=enough,
                                 on_tick=lambda n: say(f"   enviant (va per la #{n})"))
        finally:
            stop.set()
            live.join(timeout=90)                    # potser estava tornant a obrir el Logic 2
        if last:
            if report is not None:
                report.count(last[-1]["seq"] - seq)
            seq = last[-1]["seq"]
        if keys.ready():
            return total
        photo = verifier.window.photo() if report is not None and report.due() \
            and verifier.window is not None else None
        try:
            r, signals = measure(seq + 1)
        except (OSError, ProbeError) as exc:         # sol durant dies: que no s'aturi per aixo
            say(f"   aquesta comprovació no s'ha pogut fer: {exc}")
            continue
        seq += r["sent"]
        total = _add_up(total, r)
        p = next((p for p in r["points"].values() if p["out"]), None)
        say(f"   {time.strftime('%H:%M')} comprovació: "
            + ("no es pot dir" if r["conv_ok"] is None else
               mark(r["conv_ok"] and r["pc_ok"] is not False))
            + (f" · {p['arrived']} de {p['expected']} idèntics" if p else ""))
        for w in (*r["pc_why"], *r["conv_why"]):
            say(f"      - {w}")
        if report is not None:
            report.add(r)
            report.count(r["sent"])
            if report.due():
                report.send([
                    ("El Logic 2 ara mateix", photo),
                    ("El començament d'un missatge, al driver del màster i al del mòdul",
                     draw(signals, ser.baudrate, f"{ser.baudrate} bps · "
                          f"{time.strftime('%d/%m/%Y %H:%M')}"))])
