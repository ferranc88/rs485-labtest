"""Saleae en directe: captures curtes i seguides, analitzades fora i a la vista.

L'API de Saleae no dona dades mentre captura, nomes en aturar. Per veure-ho en
directe es fan captures de pocs segons, una rere l'altra, mentre corre el test:

- un **fil** de la central encadena les captures (son crides al servidor de
  Saleae, no gasten CPU);
- un **proces a part** les analitza (aixo si que en gasta), per no destorbar
  els temps del test;
- aquest proces escriu ``live.json``, que llegeix el **panell**
  (``rs485-labtest saleae-panell``) en una altra finestra.

Entre una captura i la seguent hi ha un forat d'unes desenes de ms: el panell
diu quina part del temps s'ha mirat de veritat.
"""

from __future__ import annotations

import json
import multiprocessing
import os
import shutil
import threading
import time
from collections.abc import Iterator
from concurrent.futures import Future, ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from contextlib import contextmanager
from typing import Any

from .bus import BusMaster
from .wire import analyze, cable_text, load_capture, verdict

LIVE_FILE = "live.json"
HISTORY = 120                       # captures que recorda el panell
MIN_CAPTURE_S = 0.15
BACKLOG = 3                         # si n'hi ha mes per analitzar, el PC no dona l'abast


# ------------------------------------------------------------------ proces d'analisi
_W: dict[str, Any] = {}


def _worker_init(folder: str, parity: str, stopbits: float, de_active_low: bool,
                 keep: bool) -> None:
    nice = getattr(os, "nice", None)    # no existeix a Windows
    if nice is not None:
        try:
            nice(10)                # que la central i els moduls tinguin preferencia
        except OSError:
            pass
    _W.update(folder=folder, parity=parity, stopbits=stopbits, de_low=de_active_low,
              keep=keep, route=None, history=[], chunks=0, covered=0.0, wall=0.0)


def _write_live(data: dict[str, Any]) -> None:
    path = os.path.join(_W["folder"], LIVE_FILE)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, path)           # el panell mai llegeix un fitxer a mitges


def analyze_chunk(sub: str, trace: list[dict[str, Any]], step: dict[str, Any],
                  window_s: float, wall_s: float) -> dict[str, Any]:
    """S'executa al proces d'analisi. Retorna el resum d'aquesta captura."""
    _W["chunks"] += 1
    _W["covered"] += window_s
    _W["wall"] += wall_s
    baud = int(step["baud"])
    out: dict[str, Any] = dict(sub=sub, polls=len(trace), ok=True, notes=[], cable="res")
    if trace:
        res, learnt = analyze(load_capture(sub), trace, baud,
                              _W["parity"], _W["stopbits"], _W["de_low"], _W["route"])
        if _W["route"] is None and learnt.req:
            _W["route"] = learnt    # el cami, de la primera captura on es veu
        ok, notes = verdict(res, baud, step.get("gap_ms", 0.0),
                            pause_matters=step["stage"] == "pausa")
        with open(os.path.join(sub, "analisi.json"), "w", encoding="utf-8") as f:
            json.dump(res, f, indent=2)
        out.update(ok=ok, notes=notes, cable=cable_text(res), generated=res["generated"],
                   waves=res["waves"],
                   enables={n: dict(hold_us=e["hold_us"], free_us=e["free_us"],
                                    overlaps=e["overlaps"])
                            for n, e in res["enables"].items()},
                   points={n: dict(req=p["req"]["seen"], rsp=p["rsp"]["seen"],
                                   baud_req=(p["req"]["bits"] or {}).get("baud"),
                                   baud_rsp=(p["rsp"]["bits"] or {}).get("baud"),
                                   skew=(p["req"]["bits"] or p["rsp"]["bits"] or {})
                                   .get("skew_pct"),
                                   activity=p["activity"])
                           for n, p in res["points"].items()})
    if out["ok"] and not _W["keep"]:
        shutil.rmtree(sub, ignore_errors=True)            # les bones no diuen res mes
    gen = out.get("generated") or {}
    _W["history"].append(dict(
        t=time.time(), ok=out["ok"], stage=step["stage"], value=step["value"],
        claimed=baud, baud=(gen.get("req") or {}).get("baud"), polls=len(trace)))
    del _W["history"][:-HISTORY]
    _write_live(dict(updated=time.time(), step=step, chunk=_W["chunks"],
                     coverage=_W["covered"] / _W["wall"] if _W["wall"] else None,
                     history=_W["history"], **out))
    return out


# ------------------------------------------------------------------ verificador
class StepVerifier:
    """Captura cada esglao del mode bus a trossos i comprova el que diu el test.

    ``around`` embolica el transit d'un esglao; ``check`` recull el veredicte un
    cop el bus ja ha tornat al baud de partida.
    """

    def __init__(self, probe: Any, master: BusMaster, folder: str, parity: str = "N",
                 stopbits: float = 1, de_active_low: bool = False, chunk_s: float = 2.0,
                 keep: bool = False) -> None:
        self.probe, self.master, self.folder = probe, master, folder
        self.chunk_s = chunk_s
        os.makedirs(folder, exist_ok=True)
        self._init = (folder, parity, stopbits, de_active_low, keep)
        self.pool = self._new_pool()
        self.n = 0
        self._step: list[Future[dict[str, Any]]] = []
        self._skipped = 0
        self.error: BaseException | None = None

    def _new_pool(self) -> ProcessPoolExecutor:
        return ProcessPoolExecutor(
            max_workers=1, mp_context=multiprocessing.get_context("spawn"),
            initializer=_worker_init, initargs=self._init)

    def _submit(self, sub: str, trace: list[dict[str, Any]], step: dict[str, Any],
                window: float, wall: float) -> None:
        pending = [f for f in self._step if not f.done()]
        if len(pending) > BACKLOG:          # el PC no dona l'abast: aquesta no s'analitza
            self._skipped += 1
            return
        try:
            fut = self.pool.submit(analyze_chunk, sub, trace, step, window, wall)
        except BrokenProcessPool:           # el proces d'analisi ha mort: un de nou
            self.pool.shutdown(wait=False, cancel_futures=True)
            self.pool = self._new_pool()
            fut = self.pool.submit(analyze_chunk, sub, trace, step, window, wall)
        self._step.append(fut)

    @staticmethod
    def _inside(trace: list[dict[str, Any]], t0: float, t1: float) -> list[dict[str, Any]]:
        """Interrogacions que han passat senceres mentre el Saleae mirava."""
        return [p for p in trace if p["t"] >= t0 + 0.01 and p["t"] + p["dur"] + 0.02 <= t1]

    @contextmanager
    def around(self, rec: dict[str, Any]) -> Iterator[None]:
        step = dict(stage=rec["stage"], value=rec["value"], unit=rec["unit"],
                    baud=rec["baud"], gap_ms=rec.get("gap_ms", 0.0))
        trace: list[dict[str, Any]] = []
        self.master.trace = trace
        self._step, self._skipped = [], 0
        stop = threading.Event()

        def record() -> None:
            last = time.perf_counter()
            try:
                while not stop.is_set():
                    self.n += 1
                    sub = os.path.join(self.folder, f"{self.n:05d}_{rec['stage']}")
                    with self.probe.capture(sub) as halt:
                        t0 = time.perf_counter()
                        stop.wait(self.chunk_s)
                        # si l'esglao acaba just ara, una captura buida no es pot exportar
                        time.sleep(max(0.0, MIN_CAPTURE_S - (time.perf_counter() - t0)))
                        halt()
                        t1 = time.perf_counter()
                    now = time.perf_counter()
                    snapshot = list(trace)             # la central hi va afegint
                    self._submit(sub, self._inside(snapshot, t0, t1), step, t1 - t0,
                                 now - last)
                    last = now
            except BaseException as exc:               # que no mati el test
                self.error = exc

        thread = threading.Thread(target=record, name="saleae", daemon=True)
        thread.start()
        try:
            yield
        finally:
            stop.set()
            thread.join(timeout=30)
            self.master.trace = None

    def check(self, rec: dict[str, Any]) -> dict[str, Any] | None:
        if not self._step and self.error is None:
            return None
        results = []
        for f in self._step:
            try:
                results.append(f.result(timeout=300))
            except Exception as exc:                   # una captura dolenta no tomba res
                results.append(dict(ok=False, notes=[f"no s'ha pogut analitzar: {exc}"],
                                    cable="res", polls=0))
        if self.error is not None:
            results.append(dict(ok=False, notes=[f"el Saleae ha fallat: {self.error}"],
                                cable="res", polls=0))
            self.error = None
        bad = [r for r in results if not r["ok"]]
        notes: list[str] = []
        for r in bad:
            notes += [n for n in r["notes"] if n not in notes]
        if bad:
            notes.insert(0, f"{len(bad)} de {len(results)} captures no coincideixen")
        if self._skipped:
            notes.append(f"{self._skipped} captures sense analitzar: el PC no dona l'abast")
        best = max(results, key=lambda r: r.get("polls", 0))
        return dict(ok=not bad and not self._skipped, notes=notes[:6], cable=best["cable"],
                    chunks=len(results), folder=self.folder,
                    generated=best.get("generated"), enables=best.get("enables"))

    def close(self) -> None:
        self.pool.shutdown(wait=True, cancel_futures=True)
        live = os.path.join(self.folder, LIVE_FILE)
        try:
            with open(live, encoding="utf-8") as f:
                data = json.load(f)
            data["finished"] = True
            with open(live, "w", encoding="utf-8") as f:
                json.dump(data, f)
        except (OSError, ValueError):
            pass


# ------------------------------------------------------------------ panell
def find_live(root: str) -> str | None:
    """La carpeta de captures en directe mes recent dins de ``root``."""
    best, when = None, 0.0
    for dirpath, _dirs, files in os.walk(root):
        if LIVE_FILE in files:
            t = os.path.getmtime(os.path.join(dirpath, LIVE_FILE))
            if t > when:
                best, when = dirpath, t
    return best


def _spark(values: list[float | None], width: int = 60) -> str:
    bars = "▁▂▃▄▅▆▇█"
    vals = [v for v in values if v is not None][-width:]
    if not vals:
        return ""
    lo, hi = min(vals), max(vals)
    if hi - lo < 1e-9:
        return bars[3] * len(vals)
    return "".join(bars[int((v - lo) / (hi - lo) * (len(bars) - 1))] for v in vals)


def _span(us: float) -> str:
    return f"{us / 1000:.2f} ms" if us >= 1000 else f"{us:.1f} µs"


def wave_lines(waves: list[dict[str, Any]], room: int) -> list[Any]:
    """Les ones que hi caben en ``room`` files, amb la primera sempre."""
    from rich.text import Text

    colours = {"DI": "bright_cyan", "DE": "bright_yellow", "RO": "bright_green"}
    out: list[Any] = []
    for i, w in enumerate(waves):
        need = 2 + 2 * len(w["rows"])
        if i and need > room:
            break
        room -= need
        width = max((len(n) for n in w["rows"]), default=0)
        cols = max((len(r[0]) for r in w["rows"].values()), default=0)
        out.append(Text(f"{w['title']} · {_span(w['us'])} d'ample, "
                        f"{_span(w['us'] / 10)} per divisió", style="dim"))
        for name, (top, bottom) in w["rows"].items():
            style = colours.get(name.rpartition(".")[2], "white")
            out.append(Text(" " * (width + 1) + top, style=style, no_wrap=True))
            out.append(Text(f"{name:<{width}} " + bottom, style=style, no_wrap=True))
        ruler = "".join("┴" if round(c * 10 / cols) != round((c - 1) * 10 / cols) else "─"
                        for c in range(cols)) if cols else ""
        out.append(Text(" " * (width + 1) + ruler, style="dim", no_wrap=True))
    return out


def panel(data: dict[str, Any] | None, now: float | None = None,
          height: int = 200) -> Any:
    """Que es veu al panell, a partir del ``live.json``."""
    from rich import box
    from rich.console import Group
    from rich.panel import Panel
    from rich.table import Table

    if not data:
        return Panel("Esperant la primera captura del Saleae…", title="SALEAE EN DIRECTE",
                     border_style="grey50")
    now = now if now is not None else time.time()
    step, gen = data["step"], data.get("generated") or {}
    age = now - data["updated"]
    claimed = int(step["baud"])
    req = gen.get("req") or {}
    real = req.get("baud")
    unit = step["unit"]
    value = f"{step['value']:.0f} bps" if unit == "bps" else f"{step['value']:g} {unit}"
    state = ("[bold]ACABAT[/]" if data.get("finished") else
             f"[red]sense dades fa {age:.0f} s[/]" if age > 15 else f"fa {age:.1f} s")
    head = (f"[bold]SALEAE EN DIRECTE[/]   {step['stage']} {value}   "
            f"captura {data['chunk']} · {state}"
            + (f" · temps mirat {100 * data['coverage']:.0f}%" if data.get("coverage") else ""))

    if real:
        dev = 100 * (real / claimed - 1)
        colour = "bright_green" if abs(dev) <= 1 else "bold red"
        speed = (f"[bold]VELOCITAT[/]  diem [bold]{claimed}[/] bps  →  al cable "
                 f"[{colour}]{real:.0f} bps ({dev:+.2f}%)[/]")
    else:
        speed = (f"[bold]VELOCITAT[/]  diem [bold]{claimed}[/] bps  →  al cable "
                 f"[yellow]no s'hi veu cap pregunta del test[/]")
    hist = data.get("history", [])
    spark = _spark([h["baud"] / h["claimed"] if h.get("baud") else None for h in hist])
    oks = "".join("[green]●[/]" if h["ok"] else "[red]●[/]" for h in hist[-60:])

    t = Table(box=box.SIMPLE_HEAD, expand=True, header_style="bold")
    for col in ("punta", "preguntes", "respostes", "velocitat real", "zeros", "canvis"):
        t.add_column(col, justify="left" if col == "punta" else "right")
    for name, p in (data.get("points") or {}).items():
        b = p["baud_req"] or p["baud_rsp"]
        t.add_row(name, str(p["req"]), str(p["rsp"]),
                  f"{b:.0f}" if b else "-",
                  f"{p['skew']:+.1f}%" if p["skew"] is not None else "-",
                  str(p["activity"]) if p["activity"] else "[red]0[/]")
    for name, e in (data.get("enables") or {}).items():
        hold = e["hold_us"]
        t.add_row(name, "", "", "", "",
                  f"deixa anar en {hold['p50']:.1f} µs" if hold else "-")

    times = []
    if gen.get("pause_us"):
        times.append(f"pausa real [bold]{gen['pause_us']['p50'] / 1000:.2f} ms[/] "
                     f"(diem {step['gap_ms']:g})")
    if gen.get("reply_us"):
        times.append(f"el mòdul contesta en [bold]{gen['reply_us']['p50']:.0f} µs[/]")
    for name, e in (data.get("enables") or {}).items():
        if e.get("free_us"):
            times.append(f"{name}: lliure {e['free_us']['min']:.0f} µs abans que parli l'altre")

    verdict_line = ("[bold bright_green]✔ el que diu el test és el que hi ha al cable[/]"
                    if data["ok"] else "[bold red]✖ NO COINCIDEIX[/]")
    body: list[Any] = [speed,
                       f"[dim]real/dita [/][cyan]{spark}[/]",
                       f"[dim]captures  [/]{oks}", "", t, "   ".join(times), "", verdict_line,
            *(f"  [red]• {n}[/]" for n in data.get("notes", []))]
    parts: list[Any] = [
        Panel(head, box=box.HEAVY, border_style="bright_blue"),
        Panel(Group(*body), border_style="bright_green" if data["ok"] else "red")]
    used = 14 + len(data.get("points") or {}) + len(data.get("enables") or {}) \
        + len(data.get("notes") or [])
    waves = wave_lines(data.get("waves") or [], height - used - 2)
    if waves:
        parts.insert(1, Panel(Group(*waves), title="senyal al driver", title_align="left",
                              border_style="grey50"))
    return Group(*parts)


def run_panel(folder: str | None, root: str = "results") -> None:  # pragma: no cover - UI
    from rich.console import Console
    from rich.live import Live

    console = Console()
    with Live(console=console, screen=True, auto_refresh=False) as live:
        try:
            while True:
                where = folder or find_live(root)
                data = None
                if where:
                    try:
                        with open(os.path.join(where, LIVE_FILE), encoding="utf-8") as f:
                            data = json.load(f)
                    except (OSError, ValueError):
                        pass
                live.update(panel(data, height=console.height), refresh=True)
                time.sleep(0.5)
        except KeyboardInterrupt:
            return


def open_panel_window(folder: str) -> bool:
    """Obre el panell en una finestra nova a l'escriptori d'aquest PC, si n'hi ha."""
    import shutil
    import subprocess
    import sys

    env = dict(os.environ)
    if not (env.get("DISPLAY") or env.get("WAYLAND_DISPLAY")):
        try:                        # per SSH: l'escriptori de l'usuari, si te sessio oberta
            out = subprocess.run(["systemctl", "--user", "show-environment"],
                                 capture_output=True, text=True, timeout=5).stdout
        except (OSError, subprocess.SubprocessError):
            return False
        for line in out.splitlines():
            key, _, value = line.partition("=")
            if key in ("DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "DBUS_SESSION_BUS_ADDRESS",
                       "XDG_RUNTIME_DIR"):
                env[key] = value
    term = shutil.which("gnome-terminal")
    if not term or not (env.get("DISPLAY") or env.get("WAYLAND_DISPLAY")):
        return False
    cmd = [term, "--title=Saleae en directe", "--", sys.executable, "-m", "rs485_labtest",
           "saleae-panell", "--dir", os.path.abspath(folder)]
    try:
        return subprocess.run(cmd, env=env, capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False
