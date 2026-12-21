"""Obre el programa Logic 2 al costat del terminal, a punt per gravar en directe.

El Logic 2 es una aplicacio d'escriptori: s'obre a la pantalla de l'equip on hi
ha el Saleae, encara que el test es llanci per SSH.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import time
from pathlib import Path
from typing import Any
from urllib.request import urlopen

ENV_PATH = "RS485_LOGIC2"          # ruta del programa, si no es on s'espera
# X11: sota Wayland cap programa pot col.locar la finestra d'un altre. I alli el
# Logic 2 dona per dolentes grafiques que van be si no es fa cas de la llista.
DEBUG_PORT = 9223                  # nomes escolta a 127.0.0.1
OPTIONS = ("--automation", "--ozone-platform=x11", "--ignore-gpu-blocklist",
           f"--remote-debugging-port={DEBUG_PORT}")
EXTENSION = str(Path(__file__).with_name("logic2_ext"))
KEEP_TABS = 2                      # gravacions que es queden obertes per tornar-hi
FRAMES = "Trames rs485-labtest"    # el nostre analitzador (logic2_ext)
ASKED = "baud"                     # el parametre: el nom de l'atribut, no l'etiqueta
# Els analitzadors en directe guarden cada byte i no en deixen anar cap: una hora
# seguida arriba a 4 GB. Per aixo es torna a comencar cada poc.
MAX_LOGIC2_MB = 1800               # si ja en gasta mes, s'obre de nou
FULL_MB, LOW_FREE_MB = 2500, 1800  # gravant: amb tant de gros i tan poc lliure, tambe
HUGE_MB = 4500
MIN_FREE_MB = 900                  # amb menys lliures a l'equip, no es grava


def desktop_env() -> dict[str, str] | None:
    """Entorn de l'escriptori obert en aquest equip; None si no n'hi ha cap."""
    env = dict(os.environ)
    if not (env.get("DISPLAY") or env.get("WAYLAND_DISPLAY")):
        try:                        # per SSH: l'escriptori de l'usuari, si te sessio oberta
            out = subprocess.run(["systemctl", "--user", "show-environment"],
                                 capture_output=True, text=True, timeout=5).stdout
        except (OSError, subprocess.SubprocessError):
            return None
        for line in out.splitlines():
            key, _, value = line.partition("=")
            if key in ("DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "DBUS_SESSION_BUS_ADDRESS",
                       "XDG_RUNTIME_DIR", "XDG_CURRENT_DESKTOP"):
                env[key] = value
    return env if env.get("DISPLAY") or env.get("WAYLAND_DISPLAY") else None


def find_logic2() -> str | None:
    """El programa: la variable d'entorn, extret a ``~/Logic2`` o un AppImage."""
    home = Path.home()
    candidates = [os.environ.get(ENV_PATH), str(home / "Logic2/squashfs-root/AppRun"),
                  *(str(p) for d in ("Logic2", "", "Downloads", "Baixades", "Applications")
                    for p in sorted((home / d).glob("Logic-2*.AppImage"), reverse=True)),
                  shutil.which("Logic")]
    return next((c for c in candidates if c and os.access(c, os.X_OK)), None)


def is_open(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def open_logic2(port: int, wait_s: float = 30.0) -> str:
    """Assegura que hi ha un Logic 2 escoltant. Retorna '' o que ha fallat."""
    if is_open(port):
        if logic2_mb() < MAX_LOGIC2_MB:
            tile_right()
            return ""
        _close_logic2()
    exe = find_logic2()
    if exe is None:
        return ("no trobo el Logic 2 en aquest equip (posa'l a ~/Logic2 o digues on es amb "
                f"{ENV_PATH})")
    env = desktop_env()
    if env is None:
        return "aquest equip no te cap escriptori obert on ensenyar el Logic 2"
    subprocess.Popen([exe, *OPTIONS], env=env, stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)       # que un Ctrl-C al test no el tanqui
    t_end = time.monotonic() + wait_s
    while time.monotonic() < t_end:
        if is_open(port):
            time.sleep(2.0)                        # la finestra triga una mica mes
            tile_right()
            return ""
        time.sleep(0.5)
    return "el Logic 2 s'ha obert pero no escolta: activa l'automatitzacio a les preferencies"


def _logic2_processes() -> list[tuple[int, int]]:
    """(pid, MB) de cada proces del Logic 2 (Linux)."""
    out = []
    for entry in Path("/proc").glob("[0-9]*"):
        try:
            if "Logic" not in (entry / "comm").read_text():
                # el proces que dibuixa es diu "exe"; es reconeix per la carpeta
                if "logic" not in os.readlink(entry / "exe").lower():
                    continue
            pages = int((entry / "statm").read_text().split()[1])
            out.append((int(entry.name), pages * 4096 // 2**20))
        except (OSError, ValueError, IndexError):
            continue
    return out


def logic2_mb() -> int:
    return sum(mb for _, mb in _logic2_processes())


def free_mb() -> int | None:
    """Memoria que queda a l'equip; None si no es pot saber."""
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    except (OSError, ValueError):
        pass
    return None


def is_bloated() -> bool:
    """S'ha fet tan gros que val mes tornar-lo a obrir abans que ofegui l'equip?"""
    mb, free = logic2_mb(), free_mb()
    return mb > HUGE_MB or (mb > FULL_MB and free is not None and free < LOW_FREE_MB)


def _close_logic2() -> None:
    for sig in (signal.SIGTERM, getattr(signal, "SIGKILL", signal.SIGTERM)):
        for pid, _ in _logic2_processes():
            try:
                os.kill(pid, sig)
            except OSError:
                pass
        t_end = time.monotonic() + 8
        while time.monotonic() < t_end:
            if not _logic2_processes():
                return
            time.sleep(0.3)


def tile_right() -> bool:
    """Posa la finestra del Logic 2 a la meitat dreta de la pantalla."""
    env = desktop_env()
    try:
        from Xlib import X, display
        from Xlib.protocol import event
    except ImportError:
        return False
    if env is None or "DISPLAY" not in env:
        return False
    old = {k: os.environ.get(k) for k in ("DISPLAY", "XAUTHORITY")}
    os.environ.update({k: env[k] for k in old if k in env})
    try:
        d = display.Display()
        root = d.screen().root

        def send(win: Any, kind: str, data: list[int]) -> None:
            root.send_event(event.ClientMessage(
                window=win, client_type=d.intern_atom(kind),
                data=(32, (data + [0] * 5)[:5])),
                event_mask=X.SubstructureRedirectMask | X.SubstructureNotifyMask)

        ids = root.get_full_property(d.intern_atom("_NET_CLIENT_LIST"), X.AnyPropertyType)
        area = root.get_full_property(d.intern_atom("_NET_WORKAREA"), X.AnyPropertyType)
        if not ids or not area:
            return False
        x, y, width, height = list(area.value)[:4]
        done = False
        for i in ids.value:
            win = d.create_resource_object("window", i)
            if "logic" not in " ".join(win.get_wm_class() or ()).lower():
                continue
            send(win, "_NET_WM_STATE", [0, d.intern_atom("_NET_WM_STATE_MAXIMIZED_VERT"),
                                        d.intern_atom("_NET_WM_STATE_MAXIMIZED_HORZ"), 1])
            d.sync()
            time.sleep(0.4)
            half = width // 2
            send(win, "_NET_MOVERESIZE_WINDOW", [1 | 0xF00 | (2 << 12), x + half, y, half, height])
            send(win, "_NET_ACTIVE_WINDOW", [2])
            done = True
        d.sync()
        d.close()
        return done
    except Exception:              # nomes es estetica: mai ha d'aturar una prova
        return False
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def add_analyzers(cap: Any, channels: dict[int, str], baud: int, stopbits: float = 1) -> None:
    """Posa a cada senyal de dades els bytes i, a sobre, les nostres trames."""
    for ch, name in channels.items():
        if name.upper().endswith(".DE"):
            continue
        settings: dict[str, str | int] = {"Input Channel": ch, "Bit Rate (Bits/s)": baud}
        if stopbits == 2:
            settings["Stop Bits"] = "2 Stop Bits"
        serial = cap.add_analyzer("Async Serial", label=f"{name} bytes", settings=settings)
        cap.add_high_level_analyzer(EXTENSION, FRAMES, input_analyzer=serial,
                                    settings={ASKED: baud}, label=f"{name} trames")


class Logic2Window:
    """Prem el boto de gravar del Logic 2.

    L'API no deixa posar analitzadors mentre grava, ni tornar a gravar en una
    pestanya que ja en te. El programa si: per aixo, un cop posats, s'engega des
    del seu propi boto i descodifica en directe. Es fa pel port de depuracio de la
    finestra, que no mou el ratoli ni toca cap altre programa.
    """

    BUTTON = '[class*="captureButtons"] [class*="mainToolbarItem"]'
    UNITS = {"s": 1000.0, "ms": 1.0, "µs": 1e-3, "μs": 1e-3, "us": 1e-3}

    def __init__(self, view_ms: float = 20.0, port: int = DEBUG_PORT) -> None:
        import websocket  # paquet websocket-client

        with urlopen(f"http://127.0.0.1:{port}/json", timeout=5) as r:
            pages = json.load(r)
        url = next(p["webSocketDebuggerUrl"] for p in pages if p["type"] == "page")
        self._ws: Any = websocket.create_connection(url, timeout=10, suppress_origin=True)
        self._n = 0
        self.view_ms = view_ms
        self._cleaned: str | None = None        # pestanya amb la taula ja neta
        self.tabs: list[str] = []   # les nostres gravacions, de mes vella a mes nova

    def _cdp(self, method: str, **params: Any) -> dict[str, Any]:
        self._n += 1
        self._ws.send(json.dumps(dict(id=self._n, method=method, params=params)))
        while True:
            reply = json.loads(self._ws.recv())
            if reply.get("id") == self._n:
                return dict(reply.get("result") or {})

    def _js(self, expression: str) -> Any:
        return self._cdp("Runtime.evaluate", expression=expression,
                         returnByValue=True).get("result", {}).get("value")

    def recording(self) -> bool:
        # el boto es un quadrat (aturar) mentre grava i un triangle quan no
        return bool(self._js(f"!!document.querySelector('{self.BUTTON} rect')"))

    def _press(self, want: bool) -> bool:
        """Deixa el boto com es vol. Hi insisteix: acabat d'engegar no fa cas."""
        for _ in range(6):
            if self.recording() == want:
                time.sleep(0.3)                 # que no fos un estat de pas
                if self.recording() == want:
                    return True
                continue
            self._click(f"document.querySelector('{self.BUTTON}')")
            t_end = time.monotonic() + 1.5
            while time.monotonic() < t_end and self.recording() != want:
                time.sleep(0.1)
        return self.recording() == want

    def _click(self, element: str, button: str = "left") -> bool:
        """Clica al mig d'un element de la pagina (una expressio JavaScript)."""
        box = self._js(f"(()=>{{const e={element};if(!e)return null;const r="
                       f"e.getBoundingClientRect();return [r.x+r.width/2,r.y+r.height/2]}})()")
        if not box:
            return False
        for kind in ("mouseMoved", "mousePressed", "mouseReleased"):
            moved = kind == "mouseMoved"
            self._cdp("Input.dispatchMouseEvent", type=kind, x=box[0], y=box[1],
                      button="none" if moved else button, clickCount=0 if moved else 1)
        return True

    def _remember_tab(self) -> None:
        """Apunta la pestanya que grava i tanca les nostres mes velles.

        Cada una ocupa desenes de MB: donant voltes sense final omplirien la memoria.
        """
        found = re.search(r"\[(Session \d+)\]", self._js("document.title") or "")
        if not found or found[1] in self.tabs:
            return
        self.tabs.append(found[1])
        while len(self.tabs) > KEEP_TABS:
            self._close_tab(self.tabs.pop(0))

    def _tab_names(self) -> list[str]:
        return list(self._js("[...document.querySelectorAll('[class*=\"staticName\"]')]"
                             ".map(e=>e.textContent.trim())") or [])

    def _close_tab(self, name: str) -> None:
        # directe a l'element: amb moltes pestanyes, la creu queda fora de la vista
        self._js("(()=>{const e=[...document.querySelectorAll('[class*=\"staticName\"]')]"
                 f".find(e=>e.textContent.trim()==={json.dumps(name)});"
                 "const x=e&&e.closest('[class*=\"tab-\"]')?.querySelector('svg');"
                 "if(x)x.dispatchEvent(new MouseEvent('click',{bubbles:true}))})()")

    # ---- taula de trames
    @staticmethod
    def _leaf(text: str) -> str:
        """Expressio que troba l'ultim element (mes a la dreta) amb aquest text."""
        return ("[...document.querySelectorAll('*')].filter(e=>e.children.length==0&&"
                f"e.textContent.trim()==={json.dumps(text)}).sort((a,b)=>"
                "b.getBoundingClientRect().x-a.getBoundingClientRect().x)[0]")

    def _wait_for(self, text: str, seconds: float = 1.5) -> bool:
        t_end = time.monotonic() + seconds
        while time.monotonic() < t_end:
            if self._js(f"!!({self._leaf(text)})"):
                return True
            time.sleep(0.05)
        return False

    def only_frames(self, names: list[str]) -> None:
        """Obre la taula i en treu els bytes solts: nomes hi queden les trames."""
        try:
            tab = self._js("document.title")
            if tab and tab == self._cleaned:
                return                  # l'opcio es commuta: un segon cop els hi tornaria
            if not self._wait_for("Analyzers", 0.2):
                self._click("[...document.querySelectorAll('[data-testid]')].find(e=>"
                            "/analyzer/i.test(e.dataset.testid)&&"
                            "e.getBoundingClientRect().x>innerWidth-70)||"
                            "document.elementFromPoint(innerWidth-23, 358)")
                if not self._wait_for("Analyzers"):
                    return
            for name in names:
                if not self._js(f"!!({self._leaf(f'{name} bytes')})"):
                    continue
                self._click(self._leaf(f"{name} bytes"), button="right")
                if self._wait_for("Show in Data Table"):
                    self._click(self._leaf("Show in Data Table"))
                time.sleep(0.15)
                self._cdp("Input.dispatchKeyEvent", type="rawKeyDown", key="Escape",
                          code="Escape", windowsVirtualKeyCode=27)
                self._cdp("Input.dispatchKeyEvent", type="keyUp", key="Escape",
                          code="Escape", windowsVirtualKeyCode=27)
                time.sleep(0.15)
            self._cleaned = tab
        except Exception:           # nomes es comoditat
            pass

    def width_ms(self) -> float | None:
        """Quant de temps es veu a la pantalla (ho diu la barra de sota)."""
        text = self._js("[...document.querySelectorAll('[class*=\"footerButton\"]')]"
                        ".map(e=>e.innerText).join('|')") or ""
        found = re.search(r"([\d.]+)\s*(s|ms|µs|μs|us)\b", text)
        return float(found[1]) * self.UNITS[found[2]] if found else None

    def zoom(self) -> None:
        """S'apropa fins que hi capiga una pregunta amb la seva resposta."""
        size = self._js("[innerWidth, innerHeight]")
        for _ in range(60):
            now = self.width_ms()
            if now is None or self.view_ms / 2 <= now <= self.view_ms:
                return
            # al terc esquerre: a la dreta hi pot haver la taula
            self._cdp("Input.dispatchMouseEvent", type="mouseWheel", x=size[0] * 0.35,
                      y=size[1] * 0.5, deltaX=0, deltaY=-120 if now > self.view_ms else 120)
            time.sleep(0.05)

    def record(self) -> bool:
        """Grava en directe a la pestanya que hi ha davant. False si no s'ha pogut."""
        try:
            free = free_mb()
            if free is not None and free < MIN_FREE_MB:
                return False        # abans el test que el dibuix
            self.zoom()
            started = self._press(True)
            if started:
                self._remember_tab()
            return started
        except Exception:           # la finestra es per mirar: el test ha de continuar
            return False

    def photo(self) -> bytes | None:
        """El que es veu ara a la finestra, en PNG."""
        try:
            return base64.b64decode(self._cdp("Page.captureScreenshot", format="png")["data"])
        except Exception:
            return None

    def stop(self) -> bool:
        try:
            return self._press(False)
        except Exception:
            return False


def view_for(baud: int) -> float:
    """Mil.lisegons que ocupa un intercanvi curt a aquesta velocitat, amb marge."""
    return 1.3 * (42 * 10_000 / baud + 2.5)


def reopen_window(port: int) -> tuple[Logic2Window | None, str]:
    """Tanca el Logic 2 i n'obre un de net."""
    _close_logic2()
    return open_window(port)


def open_window(port: int) -> tuple[Logic2Window | None, str]:
    """Obre el Logic 2 a la dreta. Retorna (finestra, '') o (None, que ha fallat)."""
    problem = open_logic2(port)
    if problem:
        return None, problem
    try:
        return Logic2Window(), ""
    except ImportError:
        return None, "falta un paquet:  pip install websocket-client"
    except Exception as exc:
        return None, ("el Logic 2 que hi ha obert no es deixa controlar; tanca'l i ja "
                      f"l'obrire jo ({type(exc).__name__})")
