"""Mode ``bus``: munta una instal.lacio simulada i l'empeny fins que peta.

1. **Instal.lacio**: transit com el d'una central real (baud, format, pauses)
   amb tots els moduls. Aqui no s'admet cap error.
2. **Pujades**: es colla una sola cosa cada cop (pausa, mida, baud) fins que
   el bus falla, i s'apunta l'ultim valor net, el primer amb errors i el punt
   on peta.
3. **Cops**: difusio al 100% i xocs (tots contesten alhora).
4. **Sostingut**: tot al limit alhora durant una estona. Es el resultat bo:
   una pujada curta pot passar per sort, una carrega llarga no.
"""

from __future__ import annotations

import json
import os
from contextlib import nullcontext
from dataclasses import dataclass
from typing import Any, Callable

from .battery import lat_stats
from .bus import OVERHEAD, BusMaster, NodeTally, Traffic
from .bus_view import STAGES
from .notify import human_duration

NET, ERRORS, BROKEN, CEILING = "net", "errors", "peta", "sostre"


# ------------------------------------------------------------------ instal.lacions
@dataclass(frozen=True)
class Install:
    title: str
    baud: int
    parity: str
    stopbits: float
    gap_ms: float                 # pausa de la central entre interrogacions
    turn_ms: float                # el que triga un modul a contestar
    retries: int | None           # reintents abans que la central doni fallada
    note: str


INSTALLS: dict[str, Install] = {
    "spc": Install(
        "SPC (X-BUS)", 307200, "N", 1, 2, 0, 25,
        "Baud (307 kb/s) i 25 reintents per defecte: manual Vanderbilt "
        "I-200572-b. Format 8N1 i pausa de 2 ms: suposats. Ull: en llac o "
        "branca l'X-BUS real es una cadena de trams aillats (1 emissor, 1 "
        "receptor); un bus en paral.lel equival a la seva configuracio "
        "multi-drop, que el manual limita a 8 moduls per port i 200 m."),
    "galaxy": Install(
        "Honeywell Galaxy", 9600, "N", 2, 10, 10, None,
        "9600 8N2 i uns 10 ms de pausa i de torn: enginyeria inversa publicada "
        "a revk.uk (2017), no document oficial. El final de missatge es marca "
        "per silenci."),
    "osdp": Install(
        "Control d'accessos OSDP", 9600, "N", 1, 5, 2, None,
        "9600 8N1 es el baud habitual de partida d'OSDP. Pausa i torn: suposats."),
    "generic": Install(
        "RS-485 generic", 115200, "N", 1, 5, 1, None,
        "Valors tipics, no son de cap fabricant concret."),
}


def install_traffic(k: int) -> tuple[int, int]:
    """Barreja de transit d'una central: (bytes de peticio, bytes de resposta).

    La majoria son interrogacions curtes; de tant en tant, un text cap a un
    teclat o un modul que te un esdeveniment per explicar.
    """
    if k % 17 == 16:
        return 40, 4                                # text al display
    if k % 11 == 10:
        return 4, 40                                # esdeveniment
    return 4, 8


BAUD_LADDER = (19200, 38400, 57600, 115200, 230400, 307200, 460800, 614400,
               921600, 1_000_000, 1_500_000, 2_000_000, 3_000_000, 4_000_000,
               6_000_000, 8_000_000, 12_000_000)
GAP_LADDER = (10, 5, 2, 1, 0.5, 0)
SIZE_LADDER = (16, 64, 128, 250, 500, 1000)


@dataclass
class Options:
    nominal_s: float = 30.0
    step_s: float = 8.0
    soak_s: float = 120.0
    max_baud: int = 3_000_000
    max_fer: float = 0.0
    break_fer: float = 0.05
    flood_size: int = 64
    clash_rounds: int = 20


# ------------------------------------------------------------------ campanya
class BusStress:
    def __init__(self, master: BusMaster, names: dict[int, str], install: Install,
                 opts: Options, say: Callable[[str], None] = print,
                 emit: Callable[..., None] | None = None,
                 verify: Any = None) -> None:
        self.m = master
        self.names = names
        self.inst = install
        self.o = opts
        self.say = say
        self.verify = verify            # Saleae: comprova cada esglao al cable
        self.emit = emit or (lambda k, **msg: None)     # cap a la vista animada
        if emit is not None:
            master.on_progress = lambda p: self.emit("prog", **p)
        self.steps: list[dict[str, Any]] = []
        self.aborted = False
        self.lost: list[int] = []
        self._stats: dict[int, dict[str, int] | None] = {}

    # ---- un esglao
    def _snapshot(self) -> dict[int, dict[str, int] | None]:
        return {a: self.m.stats(a) for a in self.m.nodes}

    def _delta(self, after: dict[int, dict[str, int] | None], addr: int,
               key: str) -> int | None:
        b, a = self._stats.get(addr), after.get(addr)
        if b is None or a is None or a[key] < b[key]:
            return None
        return a[key] - b[key]

    def step(self, stage: str, value: float, unit: str, traffic: Traffic,
             gap_ms: float, turn_us: int, duration_s: float,
             baud: int | None = None,
             on_tick: Callable[[dict[int, NodeTally], float], None] | None = None
             ) -> dict[str, Any]:
        """Corre un esglao, torna al baud de partida i decideix l'estat."""
        baud = baud or self.m.home
        rec: dict[str, Any] = dict(stage=stage, value=value, unit=unit, baud=baud)
        if not self.m.can_do(baud):
            rec.update(state=CEILING, nodes={})
            self.steps.append(rec)
            self.say(f"  {self._label(rec)}  SOSTRE: el nostre adaptador no hi arriba")
            self.emit("done", stage=stage, value=value, unit=unit, state=CEILING,
                      tx=0, fer=0.0)
            return rec
        self.emit("step", stage=stage, value=value, unit=unit, baud=baud,
                  gap_ms=gap_ms, duration_s=duration_s)
        self._stats = self._snapshot()
        rec["gap_ms"] = gap_ms
        with self.verify.around(rec) if self.verify else nullcontext():
            self.m.go(baud)
            raw = self.m.run_traffic(traffic, gap_ms, turn_us, duration_s, on_tick=on_tick)
        tally: dict[int, NodeTally] = raw.pop("tally")
        rec.update(raw)
        after: dict[int, dict[str, int] | None] = {}
        if rec["interrupted"]:
            self.aborted = True                     # Ctrl-C tambe atura els moduls
        else:
            self.lost, rec["recovery_s"] = self.m.go_home()
            after = self._snapshot()

        rec["nodes"] = {a: self._node_record(a, tally[a], after) for a in self.m.nodes}
        tx = sum(t.tx for t in tally.values())
        ok = sum(t.ok for t in tally.values())
        rec.update(tx=tx, ok=ok, fer=(tx - ok) / tx if tx else 1.0,
                   lat=lat_stats([v for t in tally.values() for v in t.lat]))
        # un modul que no s'ha arribat a interrogar no compta com a fallat
        worst = max((t.fer for t in tally.values() if t.tx), default=1.0)
        if not tx or rec["cut"] or worst > self.o.break_fer:
            rec["state"] = BROKEN
        else:
            rec["state"] = ERRORS if worst > self.o.max_fer else NET
        if self.verify and not rec["interrupted"]:
            rec["wire"] = self.verify.check(rec)
        self.steps.append(rec)
        self.say(self._line(rec))
        self.emit("done", stage=stage, value=value, unit=unit, state=rec["state"],
                  tx=tx, fer=rec["fer"])
        wire = rec.get("wire")
        if wire:
            self.emit("info", text=("✔ cable: " if wire["ok"] else "✖ cable: ")
                      + (wire["cable"] if wire["ok"] else "; ".join(wire["notes"])))
        return rec

    def _node_record(self, addr: int, t: NodeTally,
                     after: dict[int, dict[str, int] | None]) -> dict[str, Any]:
        heard = self._delta(after, addr, "poll_rx")
        # peticions que el modul no ha sentit, i respostes seves que no han tornat
        return dict(port=self.names[addr], tx=t.tx, ok=t.ok, timeout=t.timeout,
                    mismatch=t.mismatch, wrong=t.wrong, fer=t.fer,
                    max_streak=t.max_streak,
                    lost_req=None if heard is None else max(0, t.tx - heard),
                    lost_resp=None if heard is None else max(0, heard - t.ok),
                    baud_fail=self._delta(after, addr, "baud_fail"),
                    lat=lat_stats(t.lat))

    # ---- text
    @staticmethod
    def _label(rec: dict[str, Any]) -> str:
        value = f"{rec['value']:.0f}" if rec["unit"] == "bps" else f"{rec['value']:g}"
        return f"{rec['stage']:<12} {value:>8} {rec['unit']:<3}"

    def _line(self, rec: dict[str, Any]) -> str:
        p99 = rec["lat"].get("p99")
        s = (f"  {self._label(rec)}  {rec['state'].upper():<6} "
             f"tx={rec['tx']:<6} FER {100 * rec['fer']:7.3f}%  "
             f"bus {100 * rec['occupancy']:3.0f}%"
             + (f"  p99 {p99:.1f} ms" if p99 is not None else ""))
        extra = [f"{k} {rec[k]}" for k in ("junk", "late") if rec[k]]
        if extra:
            s += "  (" + ", ".join(extra) + ")"
        for a, n in rec["nodes"].items():
            if n["ok"] < n["tx"]:
                s += f"\n      └ {describe_node(a, n)}"
        wire = rec.get("wire")
        if wire:
            s += f"\n      {'✔' if wire['ok'] else '✖'} al cable: {wire['cable']}"
            s += "".join(f"\n        ! {n}" for n in wire["notes"])
        return s

    # ---- pujades
    def ramp(self, stage: str, values: list[float],
             run: Callable[[float], dict[str, Any]]) -> dict[str, Any]:
        """De facil a dificil. Para quan peta, quan hi ha sostre o si es perd un modul."""
        out: dict[str, Any] = dict(stage=stage, clean=None, first_error=None,
                                   broken=None, ceiling=None)
        self.emit("ladder", values=values, unit={"pausa": "ms", "mida": "B"}.get(stage, "bps"))
        for v in values:
            state = run(v)["state"]
            if state == CEILING:
                out["ceiling"] = v
                break
            if self.aborted:
                break
            if out["first_error"] is None:
                out["clean" if state == NET else "first_error"] = v
            if state == BROKEN:
                out["broken"] = v
                break
            if self.lost:
                break
        return out

    def _stage(self, n: int, detail: str = "") -> None:
        s = STAGES[n]
        self.say(f"\n[{n}] {s.title}{detail}\n    {s.what}\n    Per què: {s.why}.")
        self.emit("stage", n=n)

    def _stop(self) -> bool:
        return self.aborted or bool(self.lost)

    def run(self) -> dict[str, Any]:
        doc: dict[str, Any] = dict(presence={}, nominal=None, ramps={}, flood=[],
                                   clash=None, sustained=None, steps=self.steps)
        try:
            self._run(doc)
        except KeyboardInterrupt:
            self.aborted = True
        doc.update(aborted=self.aborted, lost=self.lost)
        return doc

    def _run(self, doc: dict[str, Any]) -> None:
        o, inst, home = self.o, self.inst, self.m.home
        turn_us = int(inst.turn_ms * 1000)

        self._stage(1)
        mute, _ = self.m.wait_all(3.0)
        for a, name in self.names.items():
            doc["presence"][a] = a not in mute
            self.say(f"  modul {a:>2}  {name:<24} {'MUT' if a in mute else 'present'}")
        if self.m.line["local_echo"]:
            self.say("  (l'adaptador de la central es sent a si mateix: normal en "
                     "alguns de 2 fils; es descarta)")
        if mute:
            self.lost = mute
            return

        self._stage(2, f": {inst.title}, {len(self.names)} moduls a {home} bps")
        nominal = self.step("instal.lacio", home, "bps", install_traffic, inst.gap_ms,
                            turn_us, o.nominal_s)
        doc["nominal"] = nominal
        if self._stop() or nominal["state"] == BROKEN:
            return

        self._stage(3)
        gaps = [inst.gap_ms] + [float(g) for g in GAP_LADDER if g < inst.gap_ms]
        gap_ramp = self.ramp("pausa", gaps, lambda g: self.step(
            "pausa", g, "ms", install_traffic, g, min(turn_us, int(g * 1000)), o.step_s))
        doc["ramps"]["pausa"] = gap_ramp
        if self._stop():
            return
        gap = gap_ramp["clean"] if gap_ramp["clean"] is not None else inst.gap_ms
        turn = min(turn_us, int(gap * 1000))

        self._stage(4, f" (pausa {gap:g} ms)")
        size_ramp = self.ramp("mida", list(SIZE_LADDER), lambda s: self.step(
            "mida", s, "B", lambda k: (int(s), int(s)), gap, turn, o.step_s))
        doc["ramps"]["mida"] = size_ramp
        if self._stop():
            return
        big = int(min(250, size_ramp["clean"] or SIZE_LADDER[0]))

        self._stage(5)
        doc["flood"].append(self._flood(home))
        if self._stop():
            return
        if len(self.names) > 1:
            self._stage(6)
            doc["clash"] = self._clash()
            if self._stop():
                return

        def mix(k: int) -> tuple[int, int]:
            return install_traffic(k) if k % 2 else (big, big)

        def at_baud(b: float) -> dict[str, Any]:
            return self.step("velocitat", b, "bps", mix, gap, turn, o.step_s, baud=int(b))

        self._stage(7, f", per sobre dels {home} bps")
        bauds = [float(home)] + [float(b) for b in BAUD_LADDER if home < b <= o.max_baud]
        baud_ramp = self.ramp("velocitat", bauds, at_baud)
        doc["ramps"]["velocitat"] = baud_ramp
        if not self._stop():
            self._refine(baud_ramp, at_baud)
        if self._stop():
            return

        self._sustain(doc, mix, gap, turn)
        if self._stop():
            return
        self._stage(9)
        self.lost, took = self.m.wait_all(5.0)
        self.say("  " + (f"NO contesten: {self.lost}" if self.lost
                         else f"si, tots contesten ({took:.1f} s)"))

    def _refine(self, r: dict[str, Any], run: Callable[[float], dict[str, Any]]) -> None:
        """Afina el limit net de velocitat entre l'ultim bo i el primer dolent."""
        if r["clean"] is None or r["first_error"] is None:
            return
        self.say("  afinant...")
        for _ in range(4):
            mid = float(round((r["clean"] + r["first_error"]) / 2, -2))
            if not r["clean"] < mid < r["first_error"]:
                return
            state = run(mid)["state"]
            if self._stop() or state == CEILING:
                return
            if state == NET:
                r["clean"] = mid
            else:
                r["first_error"] = mid
                if state == BROKEN:
                    r["broken"] = mid

    def _sustain(self, doc: dict[str, Any], mix: Traffic, gap: float, turn: int) -> None:
        clean = doc["ramps"]["velocitat"]["clean"]
        if clean is None:
            return
        # nomes velocitats que ja han sortit netes a la pujada
        candidates = sorted({s["value"] for s in self.steps
                             if s["stage"] == "velocitat" and s["state"] == NET
                             and s["value"] <= clean}, reverse=True)
        self._stage(8, f", {human_duration(self.o.soak_s)} (si falla, baixem un esglao)")

        def tick(tally: dict[int, NodeTally], elapsed: float) -> None:
            tx = sum(t.tx for t in tally.values())
            bad = tx - sum(t.ok for t in tally.values())
            self.say(f"      ... {human_duration(elapsed)}  tx={tx}  errors={bad}")

        for b in candidates[:4]:
            rec = self.step("sostingut", b, "bps", mix, gap, turn, self.o.soak_s,
                            baud=int(b), on_tick=tick)
            doc["sustained"] = rec
            if self._stop():
                return
            if rec["state"] == NET:
                if b != self.m.home:
                    doc["flood"].append(self._flood(int(b)))
                return

    # ---- cops
    def _flood(self, baud: int) -> dict[str, Any]:
        """Anada sola: sense resposta no hi ha torn, nomes capacitat del cami."""
        self.emit("step", stage="difusio", value=baud, unit="bps", baud=baud, gap_ms=0,
                  duration_s=self.o.step_s, anim="flood")
        self._stats = self._snapshot()
        self.m.go(baud)
        sent = self.m.flood(self.o.flood_size, self.o.step_s)
        # el que quedi als buffers dels adaptadors ha de sortir abans de canviar de baud
        self.m.wait_all(8.0)
        self.lost, _ = self.m.go_home()
        after = self._snapshot()
        loss: dict[int, float | None] = {}
        for a in self.m.nodes:
            got = self._delta(after, a, "sink_rx")
            loss[a] = None if got is None or not sent else max(0.0, 1 - got / sent)
        self.say(f"  difusio {baud} bps: {sent} trames; perdudes: {_loss_text(loss)}")
        self.emit("prog", elapsed=self.o.step_s, rate=sent / self.o.step_s,
                  loss={str(a): v for a, v in loss.items() if v is not None})
        self.emit("info", text=f"difusio {baud} bps, perdudes: {_loss_text(loss)}")
        return dict(baud=baud, sent=sent, loss=loss)

    def _clash(self) -> dict[str, Any]:
        self.m.clash(self.o.clash_rounds, 16)
        self.lost, took = self.m.wait_all(5.0)
        text = (f"{self.o.clash_rounds} xocs: "
                + (f"NO es recuperen els moduls {self.lost}" if self.lost
                   else f"tots recuperats en {took:.2f} s"))
        self.say("  " + text)
        self.emit("info", text=text)
        return dict(rounds=self.o.clash_rounds, recovery_s=took, mute=self.lost)


# ------------------------------------------------------------------ informe
def _loss_text(loss: dict[int, float | None]) -> str:
    return ", ".join(f"modul {a}: {'?' if v is None else f'{100 * v:.2f}%'}"
                     for a, v in loss.items())


def describe_node(addr: int, n: dict[str, Any]) -> str:
    """Una linia per modul: quant perd i en quin sentit."""
    parts = []
    if n["lost_req"]:
        parts.append(f"{n['lost_req']} peticions no li arriben")
    if n["lost_resp"]:
        parts.append(f"{n['lost_resp']} respostes no tornen be")
    if n["wrong"]:
        parts.append(f"{n['wrong']} cops contesta un altre modul")
    if n["baud_fail"]:
        parts.append("el SEU adaptador no accepta aquest baud")
    if n["max_streak"] > 1:
        parts.append(f"ratxa de {n['max_streak']} seguides")
    s = f"modul {addr} ({n['port']}): FER {100 * n['fer']:.2f}%"
    return s + (" — " + "; ".join(parts) if parts else "")


def exit_code(doc: dict[str, Any]) -> int:
    """0 si la instal.lacio nominal va neta i tot es recupera.

    Trobar el limit no es cap error: es el que es buscava.
    """
    nominal = doc["nominal"]
    bad = doc["aborted"] or doc["lost"] or nominal is None or nominal["state"] != NET
    # amb el Saleae: si ni la instal.lacio normal quadra amb el cable, res no val
    wire = (nominal or {}).get("wire")
    return 1 if bad or (wire is not None and not wire["ok"]) else 0


def _value(x: float, unit: str) -> str:
    return f"{x:.0f} bps" if unit == "bps" else f"{x:g} {unit}"


def _ramp_text(r: dict[str, Any], unit: str) -> str:
    if r["clean"] is None and r["first_error"] is None:
        return "sense dades"
    s = (f"net fins a **{_value(r['clean'], unit)}**" if r["clean"] is not None
         else "mai net")
    if r["first_error"] is not None:
        s += f", primers errors a {_value(r['first_error'], unit)}"
    if r["broken"] is not None:
        s += f", peta a **{_value(r['broken'], unit)}**"
    elif r["ceiling"] is not None:
        s += (f" (no es pot provar mes: l'adaptador de la central no arriba a "
              f"{_value(r['ceiling'], unit)})")
    elif r["first_error"] is None:
        s += " (no ha fallat en tot el rang provat)"
    return s


def weakest_node(doc: dict[str, Any]) -> str | None:
    """El modul que falla mes al primer esglao dolent, si destaca dels altres."""
    for s in doc["steps"]:
        if s["state"] in (ERRORS, BROKEN) and s["nodes"]:
            order = sorted(s["nodes"].items(), key=lambda kv: -kv[1]["fer"])
            if len(order) > 1 and order[0][1]["fer"] < 2 * order[1][1]["fer"]:
                return None                          # fallen tots per igual
            return describe_node(*order[0])
    return None


def summary_lines(doc: dict[str, Any], install: Install) -> list[str]:
    mute = [a for a, ok in doc["presence"].items() if not ok]
    if mute:
        return [f"No contesten els moduls {mute}: el bus no s'ha arribat a provar."]
    out = []
    nom = doc["nominal"]
    if nom is not None:
        out.append(f"Instal.lacio {install.title} a {nom['baud']} bps: "
                   f"**{'CORRECTE' if nom['state'] == NET else 'FALLA'}** "
                   f"({nom['tx']} interrogacions, FER {100 * nom['fer']:.3f}%)")
    for key, title, unit in (("pausa", "Pausa entre interrogacions", "ms"),
                             ("mida", "Mida de trama", "B"),
                             ("velocitat", "Velocitat", "bps")):
        if key in doc["ramps"]:
            out.append(f"{title}: {_ramp_text(doc['ramps'][key], unit)}")
    sus = doc["sustained"]
    if sus is not None:
        if sus["interrupted"]:
            what = f"interromput a {sus['baud']} bps, FER {100 * sus['fer']:.3f}%"
        elif sus["state"] == NET:
            what = (f"**aguanta a {sus['baud']} bps** "
                    f"({sus['baud'] / nom['baud']:.1f}x la de la instal.lacio)")
        else:
            what = (f"no aguanta net (ultim intent: {sus['baud']} bps, "
                    f"FER {100 * sus['fer']:.3f}%)")
        out.append(f"Sostingut {human_duration(sus['elapsed_s'])}: {what}")
    weak = weakest_node(doc)
    if weak:
        out.append(f"Punt feble: {weak}")
    if install.retries:
        alarms = sorted({a for s in doc["steps"] for a, n in s["nodes"].items()
                         if n["max_streak"] >= install.retries})
        if alarms:
            out.append(f"Moduls que en algun esglao superen {install.retries} errors "
                       f"seguits (una {install.title} donaria fallada de bus): {alarms}")
    checked = [s for s in doc["steps"] if s.get("wire")]
    if checked:
        bad = [s for s in checked if not s["wire"]["ok"]]
        out.append(f"Verificat amb el Saleae: {len(checked) - len(bad)} de {len(checked)} "
                   f"esglaons diuen el que hi ha al cable"
                   + ("" if not bad else ". **No coincideixen:** " + "; ".join(
                       f"{s['stage']} {_value(s['value'], s['unit'])} ("
                       + "; ".join(s["wire"]["notes"]) + ")" for s in bad[:6])))
    if doc["lost"]:
        out.append(f"**Moduls perduts que no es recuperen: {doc['lost']}**")
    if doc["aborted"]:
        out.append("**Corrida interrompuda: resultats parcials**")
    return out


def write_bus_report(doc: dict[str, Any], meta: dict[str, Any], install: Install,
                     outdir: str) -> str:
    """Desa .json i .md. Retorna la ruta sense extensio."""
    os.makedirs(outdir, exist_ok=True)
    base = os.path.join(outdir, f"rs485bus_{meta['label']}_{meta['timestamp_utc']}")
    with open(base + ".json", "w", encoding="utf-8") as f:
        json.dump(dict(meta=meta, **doc), f, indent=2)

    md = [f"# Estres de bus: {meta['label']}", "",
          f"- **Instal.lacio simulada:** {install.title} — {meta['baud']} bps "
          f"{meta['format']}, {len(meta['nodes'])} moduls",
          f"- **Data (UTC):** {meta['timestamp_utc']} · **seed** {meta['seed']}"]
    if meta["operator_notes"]:
        md.append(f"- **Notes:** {meta['operator_notes']}")
    md += ["", "## Resultat", ""] + [f"- {ln}" for ln in summary_lines(doc, install)]
    md += ["", "## Esglaons", "",
           "| Prova | Valor | Estat | Interrogacions | FER | Bus ocupat | p99 (ms) | Junk |",
           "|---|---|---|---|---|---|---|---|"]
    for s in doc["steps"]:
        head = f"| {s['stage']} | {_value(s['value'], s['unit'])} | {s['state']} "
        if s["state"] == CEILING:
            md.append(head + "| - | - | - | - | - |")
            continue
        md.append(head + f"| {s['tx']} | {100 * s['fer']:.3f}% "
                  f"| {100 * s['occupancy']:.0f}% | {s['lat'].get('p99', '-')} "
                  f"| {s['junk']} |")
    checked = [s for s in doc["steps"] if s.get("wire")]
    if checked:
        md += ["", "## El que diu el test i el que hi ha al cable (Saleae)", "",
               "| Prova | Valor | Diem | Al cable | Coincideix |", "|---|---|---|---|---|"]
        for s in checked:
            w = s["wire"]
            said = f"{s['baud']} bps, pausa {s['gap_ms']:g} ms, {s['state']}"
            md.append(f"| {s['stage']} | {_value(s['value'], s['unit'])} | {said} "
                      f"| {w['cable']} | {'sí' if w['ok'] else '**no**: ' + '; '.join(w['notes'])} |")
        md += ["", "Les captures dels esglaons que no coincideixen queden a "
                   f"`{os.path.dirname(checked[0]['wire']['folder'])}` i es poden mirar "
                   "amb `rs485-labtest sonda --replay` o amb el Logic 2."]
    bad = [s for s in doc["steps"] if s["state"] in (ERRORS, BROKEN)]
    if bad:
        md += ["", "## On falla", ""]
        for s in bad:
            md.append(f"- **{s['stage']} {_value(s['value'], s['unit'])}**")
            md += [f"  - {describe_node(a, n)}" for a, n in s["nodes"].items()
                   if n["ok"] < n["tx"]]
    if doc["flood"]:
        md += ["", "## Difusio al 100% (nomes anada)", ""]
        md += [f"- {fl['baud']} bps, {fl['sent']} trames. Perdudes: {_loss_text(fl['loss'])}"
               for fl in doc["flood"]]
    if doc["clash"]:
        c = doc["clash"]
        md += ["", "## Xocs", "",
               f"- {c['rounds']} xocs de tots els moduls alhora: "
               + (f"no es recuperen {c['mute']}" if c["mute"]
                  else f"recuperat en {c['recovery_s']:.2f} s")]
    md += ["", "## Com llegir-ho", "",
           f"- **Que se simula:** {install.note} Es reprodueix la *forma* del transit, "
           f"no el protocol del fabricant: cada trama porta {OVERHEAD} B de capcalera i "
           f"CRC propis, i no s'hi pot connectar cap equip real.",
           f"- **net**: cap error. **errors**: se'n perd alguna. **peta**: algun modul "
           f"en perd mes del {100 * meta['break_fer']:g}% o el bus queda mut.",
           "- **Peticions que no arriben** = cami central → modul. **Respostes que no "
           "tornen** = cami modul → central, o torn de paraula massa just.",
           "- La pausa minima real la posa l'USB: 0 ms vol dir \"tan seguit com pot "
           "el PC\". Si el bus va poc ocupat, el coll d'ampolla es el PC, no el bus.",
           "- El limit es de la cadena sencera: PC + adaptadors + convertidors. Per "
           "saber que hi posa la fibra, repeteix-ho amb els mateixos moduls en coure "
           "i passa els dos JSON a `rs485-labtest compare`.", ""]
    with open(base + ".md", "w", encoding="utf-8") as f:
        f.write("\n".join(md))
    return base
