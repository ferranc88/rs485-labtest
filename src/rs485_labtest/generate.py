"""Mode ``genera``: comunicacio sostinguda a cada velocitat, per mirar-la en directe.

No busca cap limit ni s'atura quan falla: parla amb un modul i amb l'altre, per
torns, tanta estona com es demani a cada velocitat. Es el mode per tenir al
davant el panell del Saleae (o un oscil.loscopi) mentre el bus treballa.

A cada velocitat els moduls s'arrenquen ja a aquella velocitat. El mode ``bus``
els ho demana pel mateix bus, i si a la nova no senten res tornen a la de
partida: per provar limits va be, per mirar un senyal que falla, no.
"""

from __future__ import annotations

import time
from contextlib import AbstractContextManager
from typing import Any, Callable

from .bus import BusMaster, NodeTally
from .bus_stress import Install
from .probe import probe_traffic
from .transport import BaudNotSupported, PortUnavailable
from .wire import cable_speeds

DEFAULT_BAUDS = (57600, 115200, 230400, 307200, 460800)
TIMEOUT_S = 0.06                   # curt: si falla, que segueixi havent-hi senyal al cable
TICK_S = 5.0


def _share(t: NodeTally) -> str:
    return "-" if not t.tx else f"{100 * t.ok / t.tx:.0f}% de {t.tx}"


def generate(session: Callable[[int], AbstractContextManager[BusMaster]], bauds: list[int],
             dwell_s: float, inst: Install, verifier: Any = None, loop: bool = False,
             say: Callable[[str], None] = print) -> list[dict[str, Any]]:
    """Recorre les velocitats, ``dwell_s`` segons cadascuna. Ctrl-C ho atura."""
    rows: list[dict[str, Any]] = []
    lap = 0
    try:
        while True:
            lap += 1
            for k, baud in enumerate(bauds):
                say(f"\n== {baud} bps · {dwell_s:g} s"
                    + (f" · volta {lap}" if loop else "")
                    + f" · {k + 1} de {len(bauds)}")
                row = _one_speed(session, baud, k, bauds, dwell_s, inst, verifier, say)
                row["lap"] = lap
                rows.append(row)
                if row.get("interrupted"):
                    return rows
            if not loop:
                return rows
    except KeyboardInterrupt:
        return rows


def _one_speed(session: Callable[[int], AbstractContextManager[BusMaster]], baud: int, k: int,
               bauds: list[int], dwell_s: float, inst: Install, verifier: Any,
               say: Callable[[str], None]) -> dict[str, Any]:
    row: dict[str, Any] = dict(baud=baud, nodes={}, wire=None, error=None)
    try:
        with session(baud) as master:
            master.timeout = TIMEOUT_S
            rec = dict(stage="genera", value=baud, unit="bps", baud=baud, gap_ms=inst.gap_ms,
                       sequence=bauds, position=k, ends=time.time() + dwell_s)

            def tick(tally: dict[int, NodeTally], elapsed: float) -> None:
                say(f"   {elapsed:4.0f}/{dwell_s:g} s   contesten: "
                    + "   ".join(f"mòdul {a} {_share(t)}" for a, t in tally.items()))

            def talk() -> dict[str, Any]:
                return master.run_traffic(probe_traffic, inst.gap_ms,
                                          int(inst.turn_ms * 1000), dwell_s, on_tick=tick,
                                          tick_s=TICK_S, insist=True)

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
    say("   " + "   ".join(f"mòdul {a}: {_share(t)}" for a, t in res["tally"].items()))
    if row["wire"]:
        say(f"   al cable: {cable_speeds(row['wire'], baud)}")
    return row


def table(rows: list[dict[str, Any]], names: dict[int, str]) -> list[str]:
    """Taula final (markdown): que s'ha demanat, que hi ha al cable i qui contesta."""
    addrs = list(names)
    out = ["| Velocitat demanada | " + " | ".join(f"Mòdul {a} contesta" for a in addrs)
           + " | Al cable |", "|---|" + "---|" * (len(addrs) + 1)]
    for r in rows:
        if r["error"]:
            out.append(f"| {r['baud']} bps |" + " - |" * len(addrs) + f" {r['error']} |")
            continue
        cells = []
        for a in addrs:
            n = r["nodes"].get(a, dict(tx=0, ok=0))
            cells.append(f"{100 * n['ok'] / n['tx']:.1f}% de {n['tx']}" if n["tx"] else "-")
        out.append(f"| {r['baud']} bps | " + " | ".join(cells) + " | "
                   + (cable_speeds(r["wire"], r["baud"]) if r["wire"] else "sense Saleae")
                   + " |")
    return out
