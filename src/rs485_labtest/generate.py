"""Mode ``genera``: comunicacio sostinguda a cada velocitat, per mirar-la en directe.

No busca cap limit ni s'atura quan falla: parla amb un modul i amb l'altre, per
torns, tanta estona com es demani a cada velocitat. Es el mode per tenir al
davant el Logic 2 (o un oscil.loscopi) mentre el bus treballa.

A cada velocitat els moduls s'arrenquen ja a aquella velocitat. El mode ``bus``
els ho demana pel mateix bus, i si a la nova no senten res tornen a la de
partida: per provar limits va be, per mirar un senyal que falla, no.
"""

from __future__ import annotations

import math
import queue
import sys
import threading
import time
from collections.abc import Iterable
from contextlib import AbstractContextManager
from typing import Any, Callable

from .bus import BusMaster, NodeTally
from .bus_stress import Install
from .probe import probe_traffic
from .transport import BaudNotSupported, PortUnavailable

DEFAULT_BAUDS = (57600, 115200, 230400, 307200, 460800)
TIMEOUT_S = 0.06                   # curt: si falla, que segueixi havent-hi senyal al cable
TICK_S = 5.0


def _share(t: NodeTally) -> str:
    return "-" if not t.tx else f"{100 * t.ok / t.tx:.0f}% de {t.tx}"


HELP = ("Enter = següent · a = anterior · un número = aquella velocitat · "
        "v = congelar el Logic 2 · q = acabar")


class Keys:
    """Ordres escrites al teclat mentre corre el test (mode manual)."""

    def __init__(self, stream: Iterable[str] | None = None,
                 say: Callable[[str], None] = print) -> None:
        self._stream = sys.stdin if stream is None else stream
        self._say = say
        self._lines: queue.Queue[str] = queue.Queue()
        self._next: str | None = None
        self.on_view: Callable[[], None] | None = None
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        for line in self._stream:
            self._lines.put(line.strip().lower())
        self._lines.put("q")                    # sense teclat no hi hauria manera d'acabar

    def ready(self) -> bool:
        """Hi ha una ordre bona esperant? Les que no s'entenen s'avisen i es descarten."""
        while self._next is None and not self._lines.empty():
            line = self._lines.get()
            if line in ("", "a", "q") or (line.isdigit() and int(line) >= 300):
                self._next = line
            elif line == "v" and self.on_view is not None:
                self.on_view()
            else:
                self._say(f"   no ho entenc: {line!r}.  {HELP}")
        return self._next is not None

    def take(self) -> str:
        while not self.ready():
            time.sleep(0.05)
        out, self._next = self._next or "", None
        return out

    def move(self, bauds: list[int], k: int) -> int | None:
        """Espera l'ordre i diu a quina velocitat es va; None, si s'ha acabat."""
        order = self.take()
        if order == "q":
            return None
        if order.isdigit():
            if int(order) not in bauds:
                bauds.insert(k + 1, int(order))
            return bauds.index(int(order))
        return (k + (-1 if order == "a" else 1)) % len(bauds)


def generate(session: Callable[[int], AbstractContextManager[BusMaster]], bauds: list[int],
             dwell_s: float, inst: Install, verifier: Any = None, loop: bool = False,
             say: Callable[[str], None] = print, keys: Keys | None = None
             ) -> list[dict[str, Any]]:
    """Recorre les velocitats, ``dwell_s`` segons cadascuna. Ctrl-C ho atura.

    Amb ``keys`` s'esta a cada velocitat fins que l'operador ho diu.
    """
    rows: list[dict[str, Any]] = []
    bauds = list(bauds)
    if keys is not None and verifier is not None:
        keys.on_view = verifier.freeze
    lap, k = 1, 0
    try:
        while True:
            say(f"\n== {bauds[k]} bps · "
                + ("fins que ho diguis" if keys else f"{dwell_s:g} s")
                + (f" · volta {lap}" if loop else "") + f" · {k + 1} de {len(bauds)}")
            if keys:
                say(f"   {HELP}")
            row = _one_speed(session, bauds[k], math.inf if keys else dwell_s, inst, verifier,
                             say, keys)
            row["lap"] = lap
            rows.append(row)
            if row.get("interrupted"):
                return rows
            if keys:
                step = keys.move(bauds, k)
                if step is None:
                    return rows
                k = step
                continue
            k += 1
            if k == len(bauds):
                if not loop:
                    return rows
                lap, k = lap + 1, 0
    except KeyboardInterrupt:
        return rows


def _one_speed(session: Callable[[int], AbstractContextManager[BusMaster]], baud: int,
               dwell_s: float, inst: Install, verifier: Any,
               say: Callable[[str], None], keys: Keys | None = None) -> dict[str, Any]:
    row: dict[str, Any] = dict(baud=baud, nodes={}, wire=None, error=None)
    try:
        with session(baud) as master:
            master.timeout = TIMEOUT_S
            rec = dict(stage="genera", value=baud, unit="bps", baud=baud, gap_ms=inst.gap_ms)

            def tick(tally: dict[int, NodeTally], elapsed: float) -> None:
                say(f"   {elapsed:4.0f}" + ("" if keys else f"/{dwell_s:g}")
                    + " s   contesten: "
                    + "   ".join(f"mòdul {a} {_share(t)}" for a, t in tally.items())
                    + f"   (va per la #{master.seq})")

            def talk() -> dict[str, Any]:
                return master.run_traffic(probe_traffic, inst.gap_ms,
                                          int(inst.turn_ms * 1000), dwell_s, on_tick=tick,
                                          tick_s=2 * TICK_S if keys else TICK_S, insist=True,
                                          until=keys.ready if keys else None)

            if verifier is None:
                res = talk()
            else:
                verifier.master = master
                with verifier.around(rec):
                    res = talk()
    except (BaudNotSupported, PortUnavailable, SystemExit) as exc:
        row["error"] = str(exc).splitlines()[0]
        say(f"   no es pot fer: {row['error']}")
        return row
    row["interrupted"] = res["interrupted"]
    row["nodes"] = {a: dict(tx=t.tx, ok=t.ok) for a, t in res["tally"].items()}
    if verifier is not None and not res["interrupted"]:
        row["wire"] = verifier.check(rec)
    for ln in answers(row):
        say("   " + ln)
    return row


def _mark(ok: bool) -> str:
    text = "SÍ ✔" if ok else "NO ✖"
    return f"\033[1;{32 if ok else 31}m{text}\033[0m" if sys.stdout.isatty() else text


def pc_text(pc: dict[str, Any], baud: int) -> str:
    """Per que es diu que el PC genera (o no) el que toca."""
    if not pc["ok"]:
        return "; ".join(pc["why"])
    return (f"demanat {baud}, mesurat {pc['baud']:.0f} bps ({pc['dev_pct']:+.1f}%) · "
            f"{pc['seen']} de {pc['expected']} missatges idèntics, byte a byte")


def answers(row: dict[str, Any]) -> list[str]:
    """Les dues respostes d'una velocitat, cadascuna per separat."""
    out = []
    pc = (row["wire"] or {}).get("pc")
    if pc:
        out += [f"El PC genera el que toca?  {_mark(pc['ok'])}", f"    {pc_text(pc, row['baud'])}"]
    nodes = {a: n for a, n in row["nodes"].items() if n["tx"]}
    if nodes:
        every = all(n["ok"] == n["tx"] for n in nodes.values())
        out += [f"Els mòduls contesten?      {_mark(every)}", "    " + " · ".join(
            f"mòdul {a} {100 * n['ok'] / n['tx']:.0f}% ({n['ok']} de {n['tx']})"
            for a, n in nodes.items())]
    return out


def table(rows: list[dict[str, Any]], names: dict[int, str]) -> list[str]:
    """Taula final (markdown): el PC per una banda i els moduls per l'altra."""
    addrs = list(names)
    out = ["| Velocitat | El PC genera el que toca? | " + " | ".join(
        f"Mòdul {a} contesta" for a in addrs) + " |", "|---|---|" + "---|" * len(addrs)]
    for r in rows:
        if r["error"]:
            out.append(f"| {r['baud']} | {r['error']} |" + " - |" * len(addrs))
            continue
        pc = (r["wire"] or {}).get("pc")
        cells = [f"{'SÍ' if pc['ok'] else '**NO**'}: {pc_text(pc, r['baud'])}" if pc
                 else "sense Saleae"]
        for a in addrs:
            n = r["nodes"].get(a, dict(tx=0, ok=0))
            cells.append(f"{100 * n['ok'] / n['tx']:.1f}% de {n['tx']}" if n["tx"] else "-")
        out.append(f"| {r['baud']} | " + " | ".join(cells) + " |")
    return out


def conclusion(rows: list[dict[str, Any]]) -> list[str]:
    """Que se'n pot dir, en una o dues frases, sense haver d'interpretar res."""
    checked = [r for r in rows if (r["wire"] or {}).get("pc")]
    if not checked:
        return []
    point = checked[0]["wire"]["pc"]["point"]
    good = [r for r in checked if r["wire"]["pc"]["ok"]]
    bad = sorted({r["baud"] for r in checked if not r["wire"]["pc"]["ok"]})
    out = []
    if good:
        total = sum(r["wire"]["pc"]["seen"] for r in good)
        where = ("totes les velocitats provades" if not bad else
                 ", ".join(str(b) for b in sorted({r["baud"] for r in good})) + " bps")
        out.append(f"El PC genera el que toca a {where}: {total} missatges comprovats pel "
                   f"Saleae a {point}, tots idèntics i a la velocitat demanada.")
        failing = sorted({r["baud"] for r in good
                          if any(n["ok"] < n["tx"] for n in r["nodes"].values())})
        if failing:
            out.append("Els mòduls fallen a " + ", ".join(map(str, failing)) + " bps. Com que "
                       f"a {point} el senyal és bo, el problema és de {point} cap enllà, no "
                       "del PC.")
    if bad:
        out.append("A " + ", ".join(map(str, bad)) + f" bps el senyal ja no és bo a {point}"
                   + (": pot ser el PC, el seu adaptador, el cable o el receptor d'aquell "
                      "convertidor" if (point or "").upper().endswith(".RO") else "")
                   + ". A aquestes velocitats el resultat dels mòduls no serveix.")
    return out
