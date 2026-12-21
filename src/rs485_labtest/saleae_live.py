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
import shlex
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from concurrent.futures import Future, ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from contextlib import contextmanager
from typing import Any

from .bus import BusMaster
from .wire import analyze, cable_text, load_capture, verdict, wave_rows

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

    def __init__(self, probe: Any, master: BusMaster | None, folder: str, parity: str = "N",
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
        step: dict[str, Any] = dict(
                    stage=rec["stage"], value=rec["value"], unit=rec["unit"],
                    baud=rec["baud"], gap_ms=rec.get("gap_ms", 0.0),
                    **{k: rec[k] for k in ("sequence", "position", "ends") if k in rec})
        trace: list[dict[str, Any]] = []
        assert self.master is not None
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


_COLOUR = {"DI": "bright_cyan", "DE": "bright_yellow", "RO": "bright_green"}
_WHAT = {"DI": "entra al driver", "RO": "surt del receptor",
         "DE": "DE/RE: a dalt parla, a baix escolta"}


def _colour(name: str) -> str:
    return _COLOUR.get(name.rpartition(".")[2], "white")


def signal_label(name: str, data: dict[str, Any]) -> Any:
    """Nom de la senyal, que es, i que s'hi ha mesurat."""
    from rich.text import Text

    facts = [_WHAT.get(name.rpartition(".")[2], "")]
    p = (data.get("points") or {}).get(name)
    e = (data.get("enables") or {}).get(name)
    if p:
        facts += [f"{p[k]} {title}" for k, title in (("req", "preguntes"), ("rsp", "respostes"))
                  if p[k]]
        baud = p["baud_req"] or p["baud_rsp"]
        if baud:
            facts.append(f"{baud:.0f} bps")
        if p["skew"] is not None:
            facts.append(f"zeros {p['skew']:+.1f}%")
        if not p["activity"]:
            facts.append("SENSE ACTIVITAT")
    if e and e["hold_us"]:
        facts.append(f"deixa anar en {e['hold_us']['p50']:.1f} µs")
    out = Text(no_wrap=True, overflow="ellipsis")
    out.append(f" {name} ", style=f"bold black on {_colour(name)}")
    out.append("  " + " · ".join(f for f in facts if f), style=_colour(name))
    return out


def wave_lines(data: dict[str, Any], room: int, cols: int) -> list[Any]:
    """Les ones que hi caben en ``room`` files. A la primera, cada senyal amb el nom."""
    from rich.text import Text

    out: list[Any] = []
    for i, w in enumerate(data.get("waves") or []):
        names = list(w["signals"])
        need = 2 + (3 if i == 0 else 2) * len(names)
        if i and need > room:
            break
        room -= need
        pad = max(len(n) for n in names) + 1 if i else 0
        width = max(20, cols - pad)
        out.append(Text(f"{w['title']} · {_span(w['us'])} d'ample", style="bold", no_wrap=True,
                        overflow="ellipsis"))
        for name, (top, bottom) in wave_rows(w, width).items():
            if i == 0:
                out.append(signal_label(name, data))
            out.append(Text(" " * pad + top, style=_colour(name), no_wrap=True))
            out.append(Text((f"{name:<{pad}}" if i else "") + bottom, style=_colour(name),
                            no_wrap=True))
        ruler = "".join("┴" if round(c * 10 / width) != round((c - 1) * 10 / width) else "─"
                        for c in range(width))
        out.append(Text(" " * pad + ruler + "", style="dim", no_wrap=True))
    return out


def panel(data: dict[str, Any] | None, now: float | None = None, height: int = 200,
          width: int = 110) -> Any:
    """Que es veu al panell, a partir del ``live.json``."""
    from rich import box
    from rich.console import Group
    from rich.panel import Panel

    if not data:
        return Panel("Esperant la primera captura del Saleae…", title="SALEAE EN DIRECTE",
                     border_style="grey50")
    now = now if now is not None else time.time()
    step, gen = data["step"], data.get("generated") or {}
    age = now - data["updated"]
    claimed = int(step["baud"])
    real = (gen.get("req") or {}).get("baud")
    unit = step["unit"]
    value = f"{step['value']:.0f} bps" if unit == "bps" else f"{step['value']:g} {unit}"
    state = ("[bold]ACABAT[/]" if data.get("finished") else
             f"[red]sense dades fa {age:.0f} s[/]" if age > 15 else f"fa {age:.1f} s")

    body: list[Any] = [f"{step['stage']} {value} · captura {data['chunk']} · {state}"
                       + (f" · temps mirat {100 * data['coverage']:.0f}%"
                          if data.get("coverage") else "")]
    todo = step.get("sequence")
    if todo:                                    # mode genera: on som i quant queda
        left = step["ends"] - now
        body.append("  ".join(f"[bold black on bright_cyan] {b} [/]" if i == step["position"]
                              else f"[dim]{b}[/]" for i, b in enumerate(todo))
                    + (f"   queden [bold]{left:.0f} s[/]"
                       if left > 0 and not data.get("finished") else ""))
    if real:
        dev = 100 * (real / claimed - 1)
        colour = "bright_green" if abs(dev) <= 1 else "bold red"
        body.append(f"[bold]VELOCITAT[/]  diem [bold]{claimed}[/] bps  →  al cable "
                    f"[{colour}]{real:.0f} bps ({dev:+.2f}%)[/]")
    else:
        body.append(f"[bold]VELOCITAT[/]  diem [bold]{claimed}[/] bps  →  al cable "
                    f"[yellow]no s'hi veu cap pregunta del test[/]")
    room = max(10, width - 18)
    hist = data.get("history", [])[-room:]
    spark = _spark([h["baud"] / h["claimed"] if h.get("baud") else None for h in hist], room)
    body.append(f"[dim]real/dita [/][cyan]{spark}[/]")
    body.append("[dim]captures  [/]" + "".join("[green]●[/]" if h["ok"] else "[red]●[/]"
                                               for h in hist))
    times = []
    if gen.get("pause_us"):
        times.append(f"pausa real [bold]{gen['pause_us']['p50'] / 1000:.2f} ms[/] "
                     f"(diem {step['gap_ms']:g})")
    if gen.get("reply_us"):
        times.append(f"el mòdul contesta en [bold]{_span(gen['reply_us']['p50'])}[/]")
    if times:
        body.append("   ".join(times))
    body.append("[bold bright_green]✔ el que diu el test és el que hi ha al cable[/]"
                if data["ok"] else "[bold red]✖ NO COINCIDEIX[/]")
    notes = data.get("notes", [])[:3]
    body += [f"  [red]• {n}[/]" for n in notes]

    # files que ocupa la part de dalt, comptant les notes que es parteixen en dues
    used = len(body) + 2 + sum(len(n) // max(20, width - 8) for n in notes)
    lines = wave_lines(data, height - used - 3, width - 4)
    if not lines:                               # sense dibuix, almenys els noms i les dades
        lines = [signal_label(n, data) for n in
                 [*(data.get("points") or {}), *(data.get("enables") or {})]]
    parts: list[Any] = [Panel(Group(*body), title="[bold]SALEAE EN DIRECTE[/]",
                              title_align="left", box=box.HEAVY,
                              border_style="bright_green" if data["ok"] else "red")]
    if lines:
        parts.append(Panel(Group(*lines), title="senyals al driver", title_align="left",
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
                live.update(panel(data, height=console.height, width=console.width), refresh=True)
                time.sleep(0.5)
        except KeyboardInterrupt:
            return


def _panel_cmd(folder: str) -> list[str]:
    return [sys.executable, "-m", "rs485_labtest", "saleae-panell", "--dir",
            os.path.abspath(folder)]


def open_panel(folder: str) -> str:
    """Ensenya el panell on es pugui. Retorna on ha quedat ('' = enlloc).

    Dins de tmux parteix el terminal: el test a l'esquerra i el Saleae a la dreta.
    Si no, prova d'obrir una finestra a l'escriptori.
    """
    if os.environ.get("TMUX") and _split_tmux(folder):
        return "a la dreta d'aquest terminal"
    return "obert en una finestra a part" if _open_window(folder) else ""


def _split_tmux(folder: str) -> bool:
    here = os.environ.get("TMUX_PANE", "")

    def tmux(*args: str) -> str:
        return subprocess.run(["tmux", *args], capture_output=True, text=True, timeout=5,
                              check=True).stdout.strip()

    try:
        # el panell d'una corrida anterior se substitueix, no s'acumula
        for line in tmux("list-panes", "-t", here, "-F", "#{pane_id} #{@saleae}").splitlines():
            pane, _, mark = line.partition(" ")
            if mark == "1" and pane != here:
                tmux("kill-pane", "-t", pane)
        pane = tmux("split-window", "-h", "-d", "-l", "50%", "-t", here, "-P", "-F",
                    "#{pane_id}", shlex.join(_panel_cmd(folder)))
        tmux("set-option", "-p", "-t", pane, "@saleae", "1")
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def _open_window(folder: str) -> bool:
    """Una finestra nova a l'escriptori d'aquest PC, si n'hi ha."""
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
    try:
        return subprocess.run([term, "--title=Saleae en directe", "--", *_panel_cmd(folder)],
                              env=env, capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False
