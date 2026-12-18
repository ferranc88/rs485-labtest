"""Mode ``bus`` a voltes: repeteix la campanya sencera i n'informa cada cert temps.

Cada volta torna a buscar els limits del bus. Aixi, a mes d'estressar-lo durant
hores o dies, es veu si el limit es mou (temperatura, alimentacio, un equip que
es degrada). S'atura amb Ctrl-C o en arribar al nombre de voltes demanat.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any, Callable

from .bus_stress import NET, exit_code
from .notify import human_duration

MAX_FAILED_REPORTS = 20            # informes complets de voltes fallades que es desen
FAILED_PAUSE_S = 10.0              # amb el bus caigut, no donar voltes en buit


def lap_summary(doc: dict[str, Any], n: int, started_utc: str,
                elapsed_s: float) -> dict[str, Any]:
    """El que es guarda de cada volta (una linia del fitxer de voltes)."""
    nominal, sus = doc["nominal"], doc["sustained"]
    nodes: dict[str, dict[str, int]] = {}
    # nomes on NO hi hauria d'haver errors: a les pujades es busca que n'hi hagi
    for rec in (nominal, sus):
        for a, node in (rec["nodes"] if rec else {}).items():
            cur = nodes.setdefault(str(a), dict(tx=0, lost=0))
            cur["tx"] += node["tx"]
            cur["lost"] += node["tx"] - node["ok"]
    ramps = doc["ramps"]
    sus_ok = bool(sus) and sus["state"] == NET and not sus["interrupted"]
    return dict(
        lap=n, started_utc=started_utc, elapsed_s=round(elapsed_s, 1),
        ok=exit_code(doc) == 0, aborted=doc["aborted"],
        mute=[a for a, here in doc["presence"].items() if not here],
        lost=list(doc["lost"]),
        nominal=nominal["state"] if nominal else None,
        clean_gap_ms=ramps.get("pausa", {}).get("clean"),
        clean_size=ramps.get("mida", {}).get("clean"),
        clean_baud=ramps.get("velocitat", {}).get("clean"),
        sustained_baud=sus["baud"] if sus_ok else None,
        nodes=nodes)


def why_failed(s: dict[str, Any]) -> str:
    if s["mute"]:
        return f"no contesten els mòduls {s['mute']}"
    if s["lost"]:
        return f"mòduls que no es recuperen: {s['lost']}"
    return "errors a la instal·lació normal"


class _Range:
    """Minim, maxim i ultim valor d'una mesura al llarg de les voltes."""

    def __init__(self) -> None:
        self.lo: float | None = None
        self.hi: float | None = None
        self.last: float | None = None
        self.n = 0

    def add(self, v: float | None) -> None:
        if v is None:
            return
        self.lo = v if self.lo is None else min(self.lo, v)
        self.hi = v if self.hi is None else max(self.hi, v)
        self.last = v
        self.n += 1

    def text(self, laps: int) -> str:
        if self.lo is None or self.hi is None or self.last is None:
            return "cap volta"
        times = "" if self.n == laps else f" ({self.n} de {laps} voltes)"
        if self.lo == self.hi:
            return f"{self.lo:.0f} bps sempre{times}"
        return (f"entre {self.lo:.0f} i {self.hi:.0f} bps, "
                f"l'última {self.last:.0f}{times}")


def _num(v: int) -> str:
    return f"{v:,}".replace(",", ".")


class LoopStats:
    """Acumulat de totes les voltes; d'aqui surten els informes."""

    def __init__(self, label: str, install_title: str, names: dict[int, str]) -> None:
        self.label, self.title = label, install_title
        self.names = {str(a): p for a, p in names.items()}
        self.t0 = time.monotonic()
        self.laps = self.failed = self.nominal_bad = 0
        self.nodes = {a: dict(tx=0, lost=0) for a in self.names}
        self.clean_baud, self.sustained = _Range(), _Range()
        self.last_fail: dict[str, Any] | None = None
        self._reported = (0, 0)

    def add(self, s: dict[str, Any]) -> None:
        self.laps += 1
        self.nominal_bad += s["nominal"] != NET
        if not s["ok"]:
            self.failed += 1
            self.last_fail = s
        for a, node in s["nodes"].items():
            cur = self.nodes.setdefault(a, dict(tx=0, lost=0))
            cur["tx"] += node["tx"]
            cur["lost"] += node["lost"]
        self.clean_baud.add(s["clean_baud"])
        self.sustained.add(s["sustained_baud"])

    def mark_reported(self) -> None:
        self._reported = (self.laps, self.failed)

    def report(self, final: bool = False) -> str:
        up = human_duration(time.monotonic() - self.t0)
        new_laps = self.laps - self._reported[0]
        new_failed = self.failed - self._reported[1]
        tx = sum(n["tx"] for n in self.nodes.values())
        lost = sum(n["lost"] for n in self.nodes.values())
        icon = "⏹" if final else ("❌" if new_failed else "🚌")
        what = "aturat, resum final" if final else "informe"
        out = [f"{icon} rs485-labtest — {self.label}: {what} ({up} en marxa)",
               f"Voltes: {self.laps}"
               + ("" if final else f" ({new_laps} des de l'últim informe)")
               + f" · amb fallada: {self.failed}"
               + (f" ({new_failed} noves)" if new_failed and not final else ""),
               f"Instal·lació {self.title}: neta a {self.laps - self.nominal_bad} "
               f"de {self.laps} voltes",
               f"Interrogacions (normal + sostingut): {_num(tx)} · perdudes: {_num(lost)}"]
        out += [f"  mòdul {a} ({self.names.get(a, '?')}): {_num(n['lost'])} perdudes "
                f"de {_num(n['tx'])}" for a, n in self.nodes.items() if n["lost"]]
        out.append(f"Velocitat màxima neta: {self.clean_baud.text(self.laps)}")
        out.append(f"Sostingut net: {self.sustained.text(self.laps)}")
        if self.last_fail:
            out.append(f"Última fallada: volta {self.last_fail['lap']} "
                       f"({self.last_fail['started_utc']} UTC), "
                       f"{why_failed(self.last_fail)}")
        return "\n".join(out)


def run_loop(run_lap: Callable[[int], dict[str, Any]], stats: LoopStats, *,
             report_s: float, send: Callable[[str], None],
             say: Callable[[str], None],
             save_lap: Callable[[dict[str, Any], dict[str, Any]], None],
             max_laps: int | None = None,
             sleep: Callable[[float], None] = time.sleep) -> None:
    """Dona voltes fins a ``max_laps`` (None = sense final) o fins a un Ctrl-C.

    Avisa de seguida quan una volta falla i quan el bus es recupera; l'informe
    periodic s'envia en acabar la volta en curs, mai a mitja mesura.
    """
    last_report = time.monotonic()
    was_ok = True
    n = 0
    try:
        while max_laps is None or n < max_laps:
            n += 1
            started = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
            t0 = time.monotonic()
            doc = run_lap(n)
            if doc["aborted"]:                      # volta a mitges: no compta
                return
            s = lap_summary(doc, n, started, time.monotonic() - t0)
            stats.add(s)
            save_lap(s, doc)
            limit = f"{s['clean_baud']:.0f} bps" if s["clean_baud"] else "-"
            say(f"  volta {n}: " + ("correcta" if s["ok"] else f"FALLADA, {why_failed(s)}")
                + f" · {human_duration(s['elapsed_s'])} · velocitat neta {limit}")
            if s["ok"] != was_ok:
                was_ok = s["ok"]
                send(f"✅ rs485-labtest — {stats.label}: recuperat a la volta {n}"
                     if was_ok else
                     f"⚠️ rs485-labtest — {stats.label}: FALLADA a la volta {n}: "
                     f"{why_failed(s)}")
            if time.monotonic() - last_report >= report_s:
                last_report = time.monotonic()
                send(stats.report())
                stats.mark_reported()
            if not s["ok"]:
                sleep(FAILED_PAUSE_S)
    except KeyboardInterrupt:
        return
