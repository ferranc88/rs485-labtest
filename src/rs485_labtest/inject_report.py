"""Report periodic del mode ``injecta`` per Telegram, amb dues imatges.

Una es el Logic 2 tal com es veu a la pantalla. L'altra es dibuixa amb la captura:
el comencament d'un missatge al driver del master i al del modul, l'un sota l'altre,
prou a prop per veure-hi els bits.
"""

from __future__ import annotations

import io
import threading
import time
from collections.abc import Callable
from typing import Any

from .notify import human_duration
from .wire import Signal

FIRST_S = 60.0                     # el primer, de seguida: aixi es veu que funciona
SHOWN_BITS = 31                    # tres bytes i una mica

COLORS = {"C.RO": "#ff9f43", ".DI": "#f6e05e", ".DE": "#a78bfa"}


# ------------------------------------------------------------------ dibuix
def _start_of_a_message(sig: Signal) -> float | None:
    """La baixada que obre un missatge, cap al mig de la captura."""
    heads = [t for i, t in enumerate(sig.edges)
             if sig.before(i) == 1 and (not i or t - sig.edges[i - 1] > 1.5e-3)]
    return heads[len(heads) // 2] if heads else None


def draw(signals: dict[str, Signal], baud: int, title: str) -> bytes | None:
    """PNG amb els primers bits d'un missatge a cada punta. None si no es pot."""
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        return None
    names = [n for n in signals if n.upper() == "C.RO"
             or (not n.upper().startswith("C.") and n.upper().endswith((".DI", ".DE")))]
    names.sort(key=lambda n: (n.upper() != "C.RO", n.upper().endswith(".DE")))
    base = next((t for n in names if not n.upper().endswith(".DE")
                 and (t := _start_of_a_message(signals[n])) is not None), None)
    if base is None:
        return None

    def font(size: int) -> Any:
        for name in ("DejaVuSans.ttf", "Ubuntu[wdth,wght].ttf", "arial.ttf"):
            try:
                return ImageFont.truetype(name, size)
            except OSError:
                continue
        return ImageFont.load_default(size)

    width, left, top, row = 1500, 130, 90, 150
    img = Image.new("RGB", (width, top + row * len(names) + 50), "#16181d")
    d = ImageDraw.Draw(img)
    bit = 1 / baud
    t0, t1 = base - 1.5 * bit, base + SHOWN_BITS * bit

    def x(t: float) -> float:
        return left + (min(max(t, t0), t1) - t0) / (t1 - t0) * (width - left - 20)

    d.text((20, 18), title, font=font(26), fill="#ffffff")
    d.text((20, 54), f"ratlles: un bit cada {bit * 1e6:.2f} µs, des que comença el missatge al "
           "primer punt", font=font(17), fill="#9aa3b2")
    bottom = top + row * len(names)
    for k in range(SHOWN_BITS + 1):
        d.line([(x(base + k * bit), top), (x(base + k * bit), bottom)],
               fill="#4a5160" if k % 10 == 0 else "#2a2f3a", width=2 if k % 10 == 0 else 1)
        if k % 10 == 0 and k < 30:
            d.text((x(base + k * bit) + 6, bottom + 8), f"byte {k // 10 + 1}", font=font(17),
                   fill="#9aa3b2")
    for r, n in enumerate(names):
        sig = signals[n]
        color = next((c for key, c in COLORS.items() if n.upper().endswith(key)), "#ffffff")
        high, low = top + r * row + 30, top + r * row + 115
        d.text((20, high + 25), n, font=font(24), fill=color)
        inside = [(t, sig.before(i)) for i, t in enumerate(sig.edges) if t0 <= t <= t1]
        before = [i for i, t in enumerate(sig.edges) if t < t0]
        level = inside[0][1] if inside else (
            1 - sig.before(before[-1]) if before else sig.initial)
        path: list[tuple[float, float]] = [(x(t0), high if level else low)]
        for t, was in inside:
            path += [(x(t), high if was else low), (x(t), low if was else high)]
        path.append((x(t1), path[-1][1]))
        d.line(path, fill=color, width=3)
    out = io.BytesIO()
    img.save(out, "PNG", optimize=True)
    return out.getvalue()


# ------------------------------------------------------------------ report
class HourlyReport:
    """Acumula les comprovacions i, cada ``every_s``, les envia amb les imatges."""

    def __init__(self, notifier: Any, label: str, every_s: float = 3600.0,
                 first_s: float = FIRST_S, say: Callable[[str], None] = print,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.notifier, self.label, self.every_s = notifier, label, every_s
        self.say, self.clock = say, clock
        self.begun = self.since = clock()
        self.next = self.begun + first_s
        self.checks: list[dict[str, Any]] = []
        self.sent = self.total = 0
        self.thread: threading.Thread | None = None

    def due(self) -> bool:
        return self.clock() >= self.next

    def add(self, check: dict[str, Any]) -> None:
        # nomes el que surt al report: donant voltes dies, la resta s'acumularia
        self.checks.append({k: check[k] for k in ("baud", "pc_ok", "conv_ok", "pc_why",
                                                  "conv_why", "points", "enables")})

    def count(self, messages: int) -> None:
        self.sent += messages
        self.total += messages

    def text(self) -> str:
        now = self.clock()
        bad = any(c["conv_ok"] is False or c["pc_ok"] is False for c in self.checks)
        unsure = any(c["conv_ok"] is None for c in self.checks)
        head = "❌ NO" if bad else "❔ no es pot dir" if unsure or not self.checks else "✅ SÍ"
        out = [f"{head} — el mediaconverter passa bé el senyal?" if head[0] != "❔" else
               "❔ el mediaconverter passa bé el senyal? No es pot dir",
               f"{self.label} · últims {human_duration(now - self.since)} "
               f"(en marxa fa {human_duration(now - self.begun)})",
               f"Enviats: {self.sent} missatges ({self.total} en total)"]
        for baud in dict.fromkeys(c["baud"] for c in self.checks):
            mine = [c for c in self.checks if c["baud"] == baud]
            out += ["", f"{baud} bps · {len(mine)} comprovacions"]
            for key, what in (("pc_ok", "PC → driver màster"),
                              ("conv_ok", "driver màster → driver mòdul")):
                out.append(f"  {what}: {sum(c[key] is True for c in mine)} de {len(mine)} bé")
            pts = [p for c in mine for p in c["points"].values() if p["out"]]
            if pts:
                out.append(f"  missatges idèntics: {sum(p['arrived'] for p in pts)} de "
                           f"{sum(p['expected'] for p in pts)}")
            last = mine[-1]
            first = [p["first_pct"] for p in sorted(last["points"].values(),
                                                    key=lambda p: p["out"])]
            first += [e["first_pct"] for e in last["enables"].values()]
            out.append("  primer bit (màster → mòdul → bus): "
                       + " → ".join("?" if v is None else f"{v:.0f}%" for v in first))
            why = dict.fromkeys(w for c in mine for w in (*c["pc_why"], *c["conv_why"]))
            out += [f"  - {w}" for w in list(why)[:4]]
        return "\n".join(out)

    def send(self, photos: list[tuple[str, bytes | None]]) -> None:
        """Envia sense aturar el test, i torna a comencar a comptar."""
        text = self.text()
        self.checks, self.sent, self.since = [], 0, self.clock()
        while self.next <= self.since:
            self.next += self.every_s

        def work() -> None:
            ok = self.notifier.send(text)
            for caption, png in photos:
                if png:
                    ok = self.notifier.send_photo(png, caption) and ok
            self.say("   report enviat per Telegram" if ok else
                     "   el report de Telegram no ha arribat (el test continua)")

        self.thread = threading.Thread(target=work, name="telegram", daemon=True)
        self.thread.start()

    def close(self) -> None:
        if self.thread is not None:
            self.thread.join(timeout=60)
