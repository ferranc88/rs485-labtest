"""Obre el programa Logic 2 al costat del terminal, a punt per gravar en directe.

El Logic 2 es una aplicacio d'escriptori: s'obre a la pantalla de l'equip on hi
ha el Saleae, encara que el test es llanci per SSH.
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import time
from pathlib import Path
from typing import Any

ENV_PATH = "RS485_LOGIC2"          # ruta del programa, si no es on s'espera
# X11: sota Wayland cap programa pot col.locar la finestra d'un altre. I alli el
# Logic 2 dona per dolentes grafiques que van be si no es fa cas de la llista.
OPTIONS = ("--automation", "--ozone-platform=x11", "--ignore-gpu-blocklist")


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
        tile_right()
        return ""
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
