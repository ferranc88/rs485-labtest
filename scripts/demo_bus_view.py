#!/usr/bin/env python3
"""Demo de la vista animada del mode ``bus``, sense maquinari.

    python scripts/demo_bus_view.py           # l'anima al terminal (~1 min)
    python scripts/demo_bus_view.py --svg     # desa un fotograma a docs/img

Les dades son inventades: el modul 2 comenca a fallar a 1 Mbps.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rs485_labtest.bus_view import LiveView, ViewState, render  # noqa: E402

NODES = {"1": "/dev/ttyACM1", "2": "/dev/ttyACM2", "3": "/dev/ttyACM3"}
START = dict(k="start", title="SPC (X-BUS) · 307200 bps 8N1", label="DEMO",
             baud=307200, nodes=NODES)
BAUDS = [307200, 460800, 614400, 921600, 1_000_000, 1_500_000]


def prog(elapsed: float, bad: int = 0) -> dict:
    tx = int(170 * elapsed) + 1
    return dict(k="prog", elapsed=elapsed, rate=510.0,
                nodes={"1": [tx, tx], "2": [tx, tx - tx * bad // 100], "3": [tx, tx]})


def script(dur: float = 4.0):
    """(segons a esperar, missatge)"""
    yield 0, START
    yield 2.5, dict(k="stage", n=1)
    for stage, value, unit, gap in ((2, 307200, "bps", 2), (3, 1, "ms", 1), (4, 250, "B", 0)):
        yield 0, dict(k="stage", n=stage)
        yield 0, dict(k="step", stage="demo", value=value, unit=unit, baud=307200,
                      gap_ms=gap, duration_s=dur)
        for i in range(int(dur * 5)):
            yield 0.2, prog(i / 5)
        yield 0, dict(k="done", stage="demo", value=value, unit=unit, state="net",
                      tx=2040, fer=0.0)
    yield 0, dict(k="stage", n=5)
    yield dur, dict(k="prog", elapsed=dur, rate=384.0)
    yield 0, dict(k="stage", n=6)
    yield dur, dict(k="info", text="20 xocs: tots recuperats en 0.02 s")
    yield 0, dict(k="stage", n=7)
    yield 0, dict(k="ladder", values=BAUDS, unit="bps")
    for b in BAUDS[:5]:
        bad = 9 if b == 1_000_000 else 0
        yield 0, dict(k="step", stage="velocitat", value=b, unit="bps", baud=b,
                      gap_ms=0, duration_s=dur)
        for i in range(int(dur * 5)):
            yield 0.2, prog(i / 5, bad)
        yield 0, dict(k="done", stage="velocitat", value=b, unit="bps",
                      state="peta" if bad else "net", tx=2040, fer=bad / 300)


def main() -> None:
    if "--svg" in sys.argv:
        from rich.console import Console
        st = ViewState()
        for _, msg in script():
            if msg["k"] == "done" and msg["value"] == 1_000_000:
                break
            st.apply(msg)
        rec = Console(record=True, width=108)
        rec.print(render(st, 1.1, 108, 40))
        rec.save_svg(str(ROOT / "docs" / "img" / "live_bus.svg"), title="rs485-labtest bus")
        return
    view = LiveView()
    try:
        for wait, msg in script():
            view.emit(**msg)
            time.sleep(wait)
    finally:
        view.close()


if __name__ == "__main__":
    main()
