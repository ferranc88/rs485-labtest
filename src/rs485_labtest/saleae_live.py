"""Verifica el test amb el Saleae mentre corre: captura, analisi i Logic 2.

- Un **fil** de la central fa les captures (son crides al servidor de Saleae, no
  gasten CPU).
- Un **proces a part** les analitza (aixo si que en gasta), per no destorbar els
  temps del test.

Sense el Logic 2 a la vista, captura a trossos tota l'estona. Amb el Logic 2, a cada
esglao fa una captura curta per mesurar, hi posa els analitzadors i deixa que el
programa gravi en directe la resta de l'estona.
"""

from __future__ import annotations

import json
import math
import multiprocessing
import os
import shutil
import threading
import time
from collections.abc import Iterator
from concurrent.futures import Future, ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from contextlib import contextmanager
from typing import Any, Callable

from .bus import BusMaster
from .logic2 import is_bloated, reopen_window, view_for
from .wire import analyze, cable_text, load_capture, pc_signal, verdict

LIVE_S = 60.0                       # al Logic 2, cada quan es torna a comencar la gravacio
WATCH_S = 600.0                     # en directe com a molt; despres descansa fins que es demana
MEASURE_S = 3.0                     # amb el Logic 2: captura de mesura de cada esglao
MIN_CAPTURE_S = 0.15
BACKLOG = 3                         # si n'hi ha mes per analitzar, el PC no dona l'abast


# ------------------------------------------------------------------ proces d'analisi
_W: dict[str, Any] = {}


def _worker_init(parity: str, stopbits: float, de_active_low: bool,
                 keep: bool) -> None:
    nice = getattr(os, "nice", None)    # no existeix a Windows
    if nice is not None:
        try:
            nice(10)                # que la central i els moduls tinguin preferencia
        except OSError:
            pass
    _W.update(parity=parity, stopbits=stopbits, de_low=de_active_low, keep=keep, route=None)


def analyze_chunk(sub: str, trace: list[dict[str, Any]], step: dict[str, Any]
                  ) -> dict[str, Any]:
    """S'executa al proces d'analisi. Retorna el resum d'aquesta captura."""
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
                   enables={n: dict(hold_us=e["hold_us"], free_us=e["free_us"],
                                    overlaps=e["overlaps"])
                            for n, e in res["enables"].items()})
    if out["ok"] and not _W["keep"]:
        shutil.rmtree(sub, ignore_errors=True)            # les bones no diuen res mes
    return out


# ------------------------------------------------------------------ verificador
class StepVerifier:
    """Captura cada esglao del mode bus a trossos i comprova el que diu el test.

    ``around`` embolica el transit d'un esglao; ``check`` recull el veredicte un
    cop el bus ja ha tornat al baud de partida.
    """

    def __init__(self, probe: Any, master: BusMaster | None, folder: str, parity: str = "N",
                 stopbits: float = 1, de_active_low: bool = False, chunk_s: float = 2.0,
                 keep: bool = False, window: Any = None) -> None:
        self.probe, self.master, self.folder = probe, master, folder
        self.window = window                    # el Logic 2 a la vista, o None
        self.chunk_s = MEASURE_S if window is not None else chunk_s
        os.makedirs(folder, exist_ok=True)
        self._init = (parity, stopbits, de_active_low, keep)
        self.pool = self._new_pool()
        self.n = 0
        self._step: list[Future[dict[str, Any]]] = []
        self._skipped = 0
        self.error: BaseException | None = None
        self._freeze = threading.Event()       # l'operador vol congelar o descongelar
        self.say: Callable[[str], None] = print
        self._watch: tuple[int, float] = (0, 0.0)   # (velocitat, fins quan es mira en directe)

    def _new_pool(self) -> ProcessPoolExecutor:
        return ProcessPoolExecutor(
            max_workers=1, mp_context=multiprocessing.get_context("spawn"),
            initializer=_worker_init, initargs=self._init)

    def _submit(self, sub: str, trace: list[dict[str, Any]], step: dict[str, Any]) -> None:
        pending = [f for f in self._step if not f.done()]
        if len(pending) > BACKLOG:          # el PC no dona l'abast: aquesta no s'analitza
            self._skipped += 1
            return
        try:
            fut = self.pool.submit(analyze_chunk, sub, trace, step)
        except BrokenProcessPool:           # el proces d'analisi ha mort: un de nou
            self.pool.shutdown(wait=False, cancel_futures=True)
            self.pool = self._new_pool()
            fut = self.pool.submit(analyze_chunk, sub, trace, step)
        self._step.append(fut)

    @staticmethod
    def _inside(trace: list[dict[str, Any]], t0: float, t1: float) -> list[dict[str, Any]]:
        """Interrogacions que han passat senceres mentre el Saleae mirava."""
        return [p for p in trace if p["t"] >= t0 + 0.01 and p["t"] + p["dur"] + 0.02 <= t1]

    @contextmanager
    def around(self, rec: dict[str, Any]) -> Iterator[None]:
        step = dict(stage=rec["stage"], baud=rec["baud"], gap_ms=rec.get("gap_ms", 0.0))
        trace: list[dict[str, Any]] = []
        assert self.master is not None
        master = self.master
        master.trace = trace
        self._step, self._skipped = [], 0
        stop = threading.Event()

        # els analitzadors del Logic 2 han d'anar a la velocitat d'aquest esglao
        self.probe.bitrate = int(rec["baud"])

        def record() -> None:
            try:
                if self.window is not None:
                    self.window.stop()         # si encara gravava, l'API no podria capturar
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
                    snapshot = list(trace)             # la central hi va afegint
                    self._submit(sub, self._inside(snapshot, t0, t1), step)
                    # si l'estona ja s'ha acabat, no val la pena engegar res
                    if self._start_live(int(rec["baud"]), stop):
                        baud = int(rec["baud"])
                        master.trace = None            # ja esta mesurat: que no creixi
                        self._live(stop, baud)
                        return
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

    def freeze(self) -> None:
        """Congela el Logic 2 per mirar una trama amb calma, o torna al directe."""
        if self.window is None:
            self.say("   no hi ha el Logic 2 obert")
        else:
            self._freeze.set()

    def _start_live(self, baud: int, stop: threading.Event) -> bool:
        if self.window is None or stop.is_set():
            return False
        self.window.view_ms = view_for(baud)
        self.window.only_frames([n for n in getattr(self.probe, "channels", {}).values()
                                 if not n.endswith(".DE")])
        return not stop.is_set() and bool(self.window.record())

    def show_live(self, baud: int, stop: threading.Event) -> None:
        """Posa el Logic 2 en directe fins a ``stop``, sense fer cap mesura.

        Gravar sempre ompliria la memoria: passats ``WATCH_S`` sense que ningu ho
        demani, descansa. ``freeze`` (la tecla v) el desperta.
        """
        if self.window is None:
            return
        try:
            if self._watch[0] != baud:                 # velocitat nova: algu mira
                self._watch = (baud, time.monotonic() + WATCH_S)
            while not stop.is_set():
                if time.monotonic() < self._watch[1]:
                    if not self._start_live(baud, stop):
                        return
                    self._live(stop, baud, self._watch[1])
                    if stop.is_set() or time.monotonic() < self._watch[1]:
                        return
                    self.say("   el Logic 2 descansa per no omplir la RAM (el test continua). "
                             "v = tornar-lo a veure en directe")
                if is_bloated():
                    self._reopen(baud)
                self._freeze.clear()
                while not stop.wait(0.1):
                    if self._freeze.is_set():
                        self._freeze.clear()
                        self._watch = (baud, time.monotonic() + WATCH_S)
                        self._prepare(baud)
                        self.say("   Logic 2 en directe")
                        break
        except Exception as exc:                       # que no mati el test
            self.say(f"   el Logic 2 no segueix en directe: {exc}")

    def still(self, baud: int) -> bytes | None:
        """Foto de l'ultima captura al Logic 2, apropada fins que es veuen els missatges."""
        if self.window is None:
            return None
        try:
            self.window.view_ms = view_for(baud)
            self.window.only_frames([n for n in getattr(self.probe, "channels", {}).values()
                                     if not n.endswith(".DE")])
            self.window.zoom()
            time.sleep(1.0)                            # que acabi de dibuixar
            return bytes(self.window.photo() or b"") or None
        except Exception:                              # el report surt igualment, sense foto
            return None

    def _prepare(self, baud: int) -> None:
        """Una captura de no res, perque hi quedin posats els analitzadors."""
        self.probe.bitrate = baud
        sub = os.path.join(self.folder, "preparat")
        with self.probe.capture(sub):
            time.sleep(0.3)
        shutil.rmtree(sub, ignore_errors=True)

    def _reopen(self, baud: int) -> None:
        """El Logic 2 s'ha menjat la memoria: n'obre un de net."""
        self.say("   torno a obrir el Logic 2, que omplia la memòria (el test continua)")
        window, why = reopen_window(self.probe.port)
        if window is None:
            raise RuntimeError(why)
        self.window = window
        self.probe.reconnect()
        self._prepare(baud)

    def _live(self, stop: threading.Event, baud: int, until: float = math.inf) -> None:
        """El Logic 2 grava fins que s'acaba l'estona, sense omplir la memoria."""
        self._freeze.clear()
        frozen = False
        since = time.monotonic()
        while not stop.wait(0.1):
            if self._freeze.is_set():
                self._freeze.clear()
                frozen = not frozen
                if frozen:
                    self.window.stop()
                    self.say("   Logic 2 CONGELAT (el test continua). v = tornar al directe")
                else:
                    self.window.record()
                    since = time.monotonic()
                    self.say("   Logic 2 en directe")
            elif not frozen and time.monotonic() >= until:
                break
            elif not frozen and time.monotonic() - since > LIVE_S:
                self.window.stop()
                if is_bloated():
                    self._reopen(baud)
                    self._start_live(baud, stop)
                else:
                    self.window.record()
                since = time.monotonic()
        self.window.stop()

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
                    pc=pc_signal([(r.get("generated") or {}).get("req") for r in results],
                                 int(rec["baud"])),
                    generated=best.get("generated"), enables=best.get("enables"))

    def close(self) -> None:
        self.pool.shutdown(wait=True, cancel_futures=True)
