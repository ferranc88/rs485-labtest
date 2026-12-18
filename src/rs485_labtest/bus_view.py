"""Vista animada del mode ``bus``: quin test corre, que fa i per que.

Corre en un **proces a part**. El que fa de central no pinta res: deixa anar
missatges curts per un pipe, i si la vista va lenta o es penja es descarten.
Pintar des del mateix proces li robaria temps (GIL) i el limit que es mesura
seria el de la pantalla.

L'animacio es una explicacio, no un osciloscopi: un bus a 300 kbps fa centenars
de preguntes per segon, aqui se'n dibuixa una cada mig segon. Els numeros si
que son els reals.
"""

from __future__ import annotations

import json
import math
import queue
import re
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from itertools import groupby
from typing import Any, Callable


@dataclass(frozen=True)
class Stage:
    short: str
    title: str
    what: str
    why: str
    anim: str                      # poll | flood | clash


STAGES: dict[int, Stage] = {
    1: Stage("Presència", "Hi són tots?",
             "La central crida cada adreça i espera que contesti.",
             "si en falta un, la resta de proves no voldria dir res", "poll"),
    2: Stage("Normal", "Instal·lació simulada",
             "Trànsit com el d'una central real: velocitat, pauses i missatges normals.",
             "és el mínim: aquí no s'admet cap error", "poll"),
    3: Stage("Pausa", "Traiem pauses",
             "La central pregunta cada cop més seguit, fins a no respirar.",
             "troba convertidors que triguen massa a deixar anar el bus", "poll"),
    4: Stage("Mida", "Trames més grans",
             "Preguntes i respostes cada cop més llargues.",
             "troba buffers petits i errors que només surten amb ràfegues", "poll"),
    5: Stage("100 %", "Bus al 100 %",
             "La central parla a tothom sense parar i ningú contesta.",
             "mesura només l'anada: quantes trames perd cada mòdul", "flood"),
    6: Stage("Xocs", "Tots parlen alhora",
             "Es fa contestar tots els mòduls al mateix moment, expressament.",
             "després d'un xoc el bus s'ha de recuperar sol", "clash"),
    7: Stage("Velocitat", "Sweep de velocitat",
             "La mateixa roda de preguntes, pujant el baud fins que peta.",
             "troba la velocitat màxima i quin mòdul cau primer", "poll"),
    8: Stage("Sostingut", "Tot al límit, sostingut",
             "Sense pausa, trames grans i a la màxima velocitat neta, una bona estona.",
             "una pujada curta pot sortir bé per sort; això no", "poll"),
    9: Stage("Final", "Encara hi són?",
             "Torna a cridar totes les adreces a la velocitat de partida.",
             "comprova que res s'ha quedat penjat després de l'esforç", "poll"),
}

MIN_STAGE_S = 3.0              # presencia i xocs duren decimes: cal poder-les veure

_OK, _BAD, _REQ, _DIM = "bright_green", "bold red", "bright_cyan", "grey54"
# etiquetes amb fons: colors explicits, que el "black" de cada tema enganya
_TAG_REQ, _TAG_OK = "bold #000000 on #00d7ff", "bold #000000 on #5fff5f"
_TAG_BAD, _TAG_IDLE = "bold #ffffff on #d70000", "#000000 on #d0d0d0"
_MARK = {"net": f"[{_OK}]✔[/]", "errors": "[yellow]▲[/]", "peta": f"[{_BAD}]✖[/]",
         "sostre": "[yellow]■[/]"}


def short_value(value: float, unit: str) -> str:
    if unit != "bps":
        return f"{value:g} {unit}"
    if value >= 1e6:
        return f"{value / 1e6:.3g}M"
    return f"{value / 1e3:.4g}k"


# ------------------------------------------------------------------ estat
class ViewState:
    """El que se sap de la corrida. ``apply`` es pur i testejable."""

    def __init__(self) -> None:
        self.head: dict[str, Any] = dict(title="", label="", fmt="", baud=0, nodes={})
        self.t_start = time.monotonic()
        self.stage = 0
        self.lap = 0
        self.done_stages: set[int] = set()
        self.ladder: list[tuple[float, str]] = []
        self.marks: dict[float, str] = {}
        self.step: dict[str, Any] = {}
        self.prog: dict[str, Any] = {}
        self.history: list[str] = []

    @property
    def anim(self) -> str:
        """Un esglao pot manar (p.ex. difusio dins de la fase sostinguda)."""
        own = self.step.get("anim")
        return str(own) if own else STAGES[self.stage].anim if self.stage in STAGES else ""

    def apply(self, msg: dict[str, Any]) -> None:
        kind = msg.get("k")
        if kind == "start":
            self.head = msg
        elif kind == "lap":
            self.lap = msg["n"]
        elif kind == "stage":
            if msg["n"] <= self.stage:
                self.done_stages = set()                    # comenca una altra volta
            elif self.stage:
                self.done_stages.add(self.stage)
            self.stage = msg["n"]
            self.ladder, self.marks, self.step, self.prog = [], {}, {}, {}
        elif kind == "ladder":
            self.ladder = [(v, msg["unit"]) for v in msg["values"]]
        elif kind == "step":
            self.step, self.prog = msg, {}
            known = [v for v, _ in self.ladder]
            if known and msg["value"] not in known:         # punt afegit en afinar
                self.ladder = sorted([*self.ladder, (msg["value"], msg["unit"])])
        elif kind == "prog":
            self.prog = msg
        elif kind == "done":
            self.marks[msg["value"]] = msg["state"]
            self.history.append(
                f"{_MARK.get(msg['state'], '·')} {msg['stage']} "
                f"{short_value(msg['value'], msg['unit'])}  "
                f"[{_DIM}]{msg['tx']} preguntes, {100 * msg['fer']:.3f}% perdudes[/]")
        elif kind == "info":
            self.history.append(f"[{_DIM}]·[/] {msg['text']}")
        del self.history[:-50]                              # corrides de dies


# ------------------------------------------------------------------ dibuix
def _pace(st: ViewState) -> tuple[float, float, int]:
    """(segons per viatge, segons de pausa, llargada del paquet) del dibuix."""
    home = st.head.get("baud") or 1
    step = st.step
    speed = 1 + 0.6 * max(0.0, math.log2(max(step.get("baud", home), 1) / home))
    gap = min(1.0, step.get("gap_ms", 5) / 10)
    size = step.get("value", 0) if step.get("unit") == "B" else \
        250 if st.stage in (7, 8) else 8
    length = 1 + min(7, int(math.log2(max(size, 8) / 8)))
    return 0.6 / speed, 0.05 + 0.5 * gap, length


def _losing(st: ViewState, addr: str) -> float:
    tx, ok = st.prog.get("nodes", {}).get(addr, (0, 0))
    return (tx - ok) / tx if tx else 0.0


class Canvas:
    """Graella de caracters amb estil: el bus es dibuixa a sobre."""

    def __init__(self, rows: int, width: int) -> None:
        self.width = width
        self.cells = [[(" ", "")] * width for _ in range(rows)]

    def put(self, row: int, x: int, text: str, style: str) -> None:
        for i, ch in enumerate(text):
            if 0 <= x + i < self.width:
                self.cells[row][x + i] = (ch, style)

    def center(self, row: int, x: int, text: str, style: str) -> None:
        self.put(row, x - len(text) // 2, text, style)

    def row_text(self, row: int) -> str:
        return "".join(ch for ch, _ in self.cells[row])

    def renderable(self) -> Any:
        from rich.text import Text

        out = Text(no_wrap=True)
        for k, row in enumerate(self.cells):
            if k:
                out.append("\n")
            # per trams d'un mateix estil: lletra a lletra cada una portaria el
            # seu codi de color i la pantalla pesaria molt per SSH
            for style, run in groupby(row, key=lambda cell: cell[1]):
                out.append("".join(ch for ch, _ in run), style)
        return out


@dataclass
class Frame:
    canvas: Canvas
    phrase: str = ""
    speaker: str = ""              # central | modul | tots | ""
    active: int = -1


_HEAD = " CENTRAL "
TRUNK, DROP, NAME, PORT, COUNT = range(5)


def short_port(port: str, room: int) -> str:
    """Nom curt del port: el tram final, que es el que distingeix els by-id."""
    name = re.sub(r"-if\d+(-port\d+)?$", "", port.replace("\\", "/").rsplit("/", 1)[-1])
    return name[-room:]


def taps(n: int, width: int) -> list[int]:
    """On penja cada modul. Si no hi caben tots, nomes els primers."""
    room = max(4, width - len(_HEAD) - 3)
    spacing = min(22, max(4, room // max(n, 1)))
    return [len(_HEAD) + spacing * i + spacing // 2 for i in range(min(n, room // spacing))]


def scene(st: ViewState, t: float, width: int) -> Frame:
    """Fotograma ``t``: un sol cable amb els moduls penjant.

    La pregunta recorre TOT el bus i la senten tots; nomes contesta el que en te
    l'adreca. La resposta tambe s'escampa cap als dos costats.
    """
    nodes = st.head["nodes"]
    addrs = list(nodes)
    fr = Frame(Canvas(5, width))
    cv = fr.canvas
    if not addrs:
        return fr
    xs = taps(len(addrs), width)
    x0, end = len(_HEAD), min(width - 1, xs[-1] + 2)

    def trunk(lo: float, hi: float, style: str) -> None:
        for x in range(max(x0, int(lo)), min(end, int(hi)) + 1):
            cv.put(TRUNK, x, "╤" if x in xs else "═", style)

    def drop(i: int, ch: str, style: str) -> None:
        cv.put(DROP, xs[i], ch, style)

    trunk(x0, end, _DIM)
    for i in range(len(xs)):
        drop(i, "│", _DIM)

    anim = st.anim
    if anim == "flood":
        shift = int(t * 22) % 4
        for x in range(x0, end + 1):
            cv.put(TRUNK, x, "▶" if (x - shift) % 4 == 0 else "═", _REQ)
        for i in range(len(xs)):
            drop(i, "▼" if int(t * 6) % 2 else "│", _REQ)
        fr.phrase, fr.speaker = "central → tothom, sense parar (ningú contesta)", "central"
    elif anim == "clash":
        phase = (t % 2.0) / 2.0
        if phase < 0.5:
            reach = phase / 0.5 * (end - x0) / 2
            for x in xs:
                trunk(x - reach, x + reach, _OK)
            for i, x in enumerate(xs):
                drop(i, "▲", _OK)
                if reach >= 1:
                    cv.put(TRUNK, max(x0, int(x - reach)), "◀", _OK)
                    cv.put(TRUNK, min(end, int(x + reach)), "▶", _OK)
            fr.phrase, fr.speaker = "tots els mòduls parlen alhora pel mateix cable", "tots"
        else:
            on = int(t * 8) % 2
            for x in range(x0, end + 1):
                cv.put(TRUNK, x, "✖" if (x + on) % 2 else "═", _BAD)
            fr.phrase = "xoc! no s'entén res"
    elif anim == "poll":
        _poll_scene(st, t, fr, addrs, xs, x0, end, trunk, drop)
    _labels(st, fr, nodes, xs, width)
    return fr


def _poll_scene(st: ViewState, t: float, fr: Frame, addrs: list[str], xs: list[int],
                x0: int, end: int, trunk: Callable[[float, float, str], None],
                drop: Callable[[int, str, str], None]) -> None:
    cv = fr.canvas
    trip, pause, length = _pace(st)
    cycle = 2 * trip + pause
    turn = int(t / cycle)
    i = turn % len(xs)
    now = t - turn * cycle
    addr, tap = addrs[i], xs[i]
    fer = _losing(st, addr)
    # amb errors, una part de les voltes es dibuixa perduda (com a minim 1 de 4)
    lost = fer > 0 and (turn * 7919 % 100) / 100 < max(fer, 0.25)
    fr.active = i

    if now < trip:                                        # pregunta: cap a tothom
        x = int(x0 + now / trip * (end - x0))
        trunk(x0, x, _REQ)
        packet = "▰" * length + "▶"
        cv.put(TRUNK, max(x0, x - length), packet[-(x - x0 + 1):], _REQ)
        for k, xk in enumerate(xs):
            if xk <= x:
                mine = k == i
                drop(k, "✖" if mine and lost else "▼",
                     _BAD if mine and lost else _REQ if mine else _DIM)
        fr.phrase, fr.speaker = f"central → tothom: «mòdul {addr}, hi ets?»", "central"
    elif now < 2 * trip and lost:
        drop(i, "✖", _BAD)
        fr.phrase = f"el mòdul {addr} no contesta, o la resposta no arriba bé"
    elif now < 2 * trip:                                  # resposta: cap als dos costats
        g = (now - trip) / trip
        drop(i, "▲", _OK)
        reach = g * (tap - x0)
        left, right = int(tap - reach), min(end, int(tap + reach))
        trunk(left, right, _OK)
        for k, xk in enumerate(xs):
            if k != i and left <= xk <= right:
                drop(k, "▼", _DIM)
        cv.put(TRUNK, left, ("◀" + "▰" * length)[:tap - left + 1], _OK)
        fr.phrase = f"mòdul {addr} → central: «sí, sóc el {addr}» (els altres callen)"
        fr.speaker = "modul"
    else:
        fr.phrase, fr.active = "pausa", -1


def _labels(st: ViewState, fr: Frame, nodes: dict[str, str], xs: list[int],
            width: int) -> None:
    cv = fr.canvas
    cv.put(TRUNK, 0, _HEAD, _TAG_REQ if fr.speaker == "central" else _TAG_IDLE)
    spacing = xs[1] - xs[0] if len(xs) > 1 else 22
    flood_loss = st.prog.get("loss", {})
    for i, (x, (addr, port)) in enumerate(zip(xs, nodes.items())):
        talking = fr.speaker == "tots" or (fr.speaker == "modul" and i == fr.active)
        fer = flood_loss.get(addr, _losing(st, addr))
        tag = _TAG_OK if talking else _TAG_BAD if fer else _TAG_IDLE
        cv.center(NAME, x, f" MÒDUL {addr} " if spacing >= 12 else f" {addr} ", tag)
        if spacing >= 9:
            cv.center(PORT, x, short_port(port, spacing - 2), _DIM)
            if fer:
                cv.center(COUNT, x, f"✖ {100 * fer:.3g}%", _BAD)
            elif addr in flood_loss:
                cv.center(COUNT, x, "✔ 0%", _OK)
            elif addr in st.prog.get("nodes", {}):
                cv.center(COUNT, x, f"✔ {st.prog['nodes'][addr][1]}", _OK)


def _bar(frac: float, width: int) -> str:
    full = round(max(0.0, min(1.0, frac)) * width)
    return f"[{_REQ}]{'█' * full}[/][grey30]{'░' * (width - full)}[/]"


def _losers(st: ViewState) -> list[str]:
    """Els moduls que perden, amb totes les xifres (al dibuix no hi caben)."""
    out = []
    for addr, (tx, ok) in st.prog.get("nodes", {}).items():
        if ok < tx:
            out.append(f"   [{_BAD}]✖ el mòdul {addr} en perd {tx - ok} de {tx} "
                       f"({100 * (tx - ok) / tx:.2f}%)[/]")
    return out[:4]


def render(st: ViewState, t: float, width: int = 100, height: int = 40) -> Any:
    """Pantalla sencera per al fotograma ``t`` (segons)."""
    from rich import box
    from rich.console import Group
    from rich.panel import Panel

    h = st.head
    elapsed = int(time.monotonic() - st.t_start)
    chips = []
    for k, each in STAGES.items():
        if k == st.stage:
            chips.append(f"[{_TAG_REQ}] {k} {each.short} [/]")
        elif k in st.done_stages:
            chips.append(f"[{_OK}]✔ {each.short}[/]")
        else:
            chips.append(f"[{_DIM}]{k} {each.short}[/]")
    parts: list[Any] = [Panel(
        f"[bold]ESTRÈS DE BUS[/]  {h['title']}  [{_DIM}]{h.get('label', '')}[/]   "
        + (f"[bold]volta {st.lap}[/]   " if st.lap else "") +
        f"[{_DIM}]temps[/] {elapsed // 3600}:{elapsed // 60 % 60:02d}:{elapsed % 60:02d}\n"
        + "  ".join(chips),
        box=box.HEAVY, border_style="bright_blue", padding=(0, 1))]

    s = STAGES.get(st.stage)
    if s is None:
        return Group(*parts, f"[{_DIM}]preparant…[/]")

    frame = scene(st, t, max(20, width - 6))
    body: list[Any] = [f"[italic]{s.what}[/]", f"[{_DIM}]per què: {s.why}[/]", "",
                       frame.canvas.renderable(), "",
                       f"   [bold]{frame.phrase or ' '}[/]"]
    hidden = len(h["nodes"]) - len(taps(len(h["nodes"]), max(20, width - 6)))
    if hidden > 0:
        body.append(f"   [{_DIM}]i {hidden} mòduls més que no caben a la pantalla[/]")
    body += _losers(st)
    rate = st.prog.get("rate")
    if rate:
        what = "trames" if st.anim == "flood" else "preguntes"
        body.append(f"   [{_DIM}]dibuix alentit: de debò van {rate:.0f} {what} per segon[/]")
    title = f"[bold {_REQ}]▶ {st.stage}. {s.title}[/]"
    if st.step:
        title += (f"  [bold]{short_value(st.step['value'], st.step['unit'])}[/]"
                  f"  [{_DIM}]a {st.step['baud']} bps[/]")
    parts.append(Panel(Group(*body), title=title, title_align="left", box=box.ROUNDED,
                       border_style=_REQ, padding=(0, 1)))

    if st.ladder:
        cells = []
        for v, unit in st.ladder:
            txt = short_value(v, unit)
            if v in st.marks:
                cells.append(f"{_MARK.get(st.marks[v], '·')} {txt}")
            elif v == st.step.get("value"):
                cells.append(f"[{_TAG_REQ}] {txt} [/]")
            else:
                cells.append(f"[{_DIM}]{txt}[/]")
        parts.append("  " + f" [{_DIM}]→[/] ".join(cells))
    dur = st.step.get("duration_s")
    if dur:
        el = min(st.prog.get("elapsed", 0.0), dur)
        parts.append(f"  {_bar(el / dur, 40)} {el:.0f}/{dur:g} s")
    recent = st.history[-max(0, min(5, height - 24)):] if height > 24 else []
    if recent:
        parts.append(Panel("\n".join(recent), title=f"[{_DIM}]fet fins ara[/]",
                           title_align="left", box=box.ROUNDED, border_style="grey37",
                           padding=(0, 1)))
    parts.append(f"[{_DIM}]  ✔ net   ▲ errors   ✖ peta   ■ sostre de l'adaptador   ·   "
                 f"Ctrl-C atura i desa l'informe parcial[/]")
    return Group(*parts)


# ------------------------------------------------------------------ proces de la vista
def main() -> None:  # pragma: no cover - bucle de pantalla
    import signal

    from rich.console import Console
    from rich.live import Live

    signal.signal(signal.SIGINT, signal.SIG_IGN)      # el Ctrl-C es per a la central
    inbox: queue.Queue[dict[str, Any] | None] = queue.Queue()

    def reader() -> None:
        for raw in sys.stdin:
            try:
                inbox.put(json.loads(raw))
            except ValueError:
                continue
        inbox.put(None)                               # la central ha acabat

    threading.Thread(target=reader, daemon=True).start()
    console = Console()
    st = ViewState()
    held: dict[str, Any] | None = None                # canvi de fase que s'espera
    shown_at = time.monotonic()
    with Live(console=console, screen=True, auto_refresh=False) as live:
        while True:
            try:
                while True:
                    msg = held or inbox.get_nowait()
                    held = None
                    if msg is None:
                        return
                    if msg.get("k") == "stage":
                        now = time.monotonic()
                        if st.stage and now - shown_at < MIN_STAGE_S:
                            held = msg                # la mesura no s'espera, nomes el dibuix
                            break
                        shown_at = now
                    st.apply(msg)
            except queue.Empty:
                pass
            live.update(render(st, time.monotonic() - st.t_start,
                               console.width, console.height), refresh=True)
            time.sleep(1 / 15)


# ------------------------------------------------------------------ costat de la central
class LiveView:
    """Engega la vista i li envia missatges sense bloquejar mai la mesura.

    El text de sempre es guarda i s'imprimeix en tancar, aixi queda al terminal.
    Si la vista mor, es continua linia a linia com si no hi hagues estat.
    """

    def __init__(self, cmd: list[str] | None = None) -> None:
        # corrides de dies: en tancar nomes queda escrit el tram final
        self._held: deque[str] = deque(maxlen=500)
        self._alive = True
        self._q: queue.Queue[bytes | None] = queue.Queue(maxsize=200)
        self._proc = subprocess.Popen(cmd or [sys.executable, "-m",
                                              "rs485_labtest.bus_view"],
                                      stdin=subprocess.PIPE)
        self._thread = threading.Thread(target=self._writer, daemon=True)
        self._thread.start()

    def _writer(self) -> None:
        pipe = self._proc.stdin
        assert pipe is not None
        try:
            while True:
                data = self._q.get()
                if data is None:
                    break
                pipe.write(data)
                pipe.flush()
            pipe.close()
        except (OSError, ValueError):
            self._alive = False                       # vista tancada o morta

    def emit(self, k: str, **msg: Any) -> None:
        if not self._alive:
            return
        try:
            self._q.put_nowait((json.dumps(dict(k=k, **msg)) + "\n").encode())
        except queue.Full:
            pass                                      # millor perdre un fotograma

    def say(self, text: str) -> None:
        self._held.append(text)
        if not self._alive:
            self._flush()

    def _flush(self) -> None:
        for text in self._held:
            print(text, flush=True)
        self._held.clear()

    def close(self) -> None:
        """Tanca la vista i deixa al terminal tot el que s'ha anat dient."""
        try:
            self._q.put(None, timeout=1)
        except queue.Full:
            pass
        try:
            self._proc.wait(timeout=MIN_STAGE_S + 2)
        except subprocess.TimeoutExpired:
            self._proc.kill()
            self._proc.wait()
        self._alive = False
        self._flush()


def make_view(mode: str) -> LiveView | None:
    """``auto``: animada si hi ha terminal. ``rich``: sempre. ``plain``: mai."""
    if mode == "plain" or (mode == "auto" and not sys.stdout.isatty()):
        return None
    return LiveView()


if __name__ == "__main__":  # pragma: no cover
    main()
