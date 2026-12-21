"""Captura amb un analitzador logic Saleae mentre corre el transit del bus.

Fa servir l'API oficial (``pip install logic2-automation``), que porta el seu
propi servidor: no cal tenir el Logic 2 obert (de fet, ha d'estar tancat).
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Callable

from .bus import BusMaster
from .bus_stress import Install, install_traffic
from .logic2 import add_analyzers
from .wire import (
    CHANNELS_FILE,
    Route,
    Signal,
    analyze,
    estimate_baud,
    load_capture,
    report_lines,
)

DEFAULT_RATE = 25_000_000          # val per a Logic 8, Pro 8 i Pro 16
FIND_S = 12.0                      # espera que aparegui el Saleae
LOGIC2_PORT = 10430                # el del servidor d'automatitzacio del Logic 2
SAMPLES_PER_BIT = 16               # per sota d'aixo les mesures de temps no valen


class ProbeError(Exception):
    """El Saleae no es pot fer servir; el missatge diu que cal fer."""


def parse_channels(items: list[str]) -> dict[int, str]:
    """``['0=conv1.RO', '1=conv2.DE']`` -> ``{0: 'conv1.RO', 1: 'conv2.DE'}``."""
    out: dict[int, str] = {}
    for item in items:
        num, sep, name = item.partition("=")
        name = name.strip()
        if not sep or not num.strip().isdigit() or not 0 <= int(num) <= 15:
            raise ValueError(f"canal mal escrit: {item!r} (ha de ser p.ex. 0=conv1.RO)")
        prefix, dot, pin = name.rpartition(".")
        if not dot or not prefix or pin.upper() not in ("DI", "RO", "DE") or "," in name:
            raise ValueError(f"nom de punt mal escrit: {name!r} (convertidor.PIN, amb PIN = "
                             f"DI, RO o DE)")
        if int(num) in out or f"{prefix}.{pin.upper()}" in out.values():
            raise ValueError(f"canal o nom repetit: {item!r}")
        out[int(num)] = f"{prefix}.{pin.upper()}"
    return out


class SaleaeProbe:
    """Context: obre el servidor i el dispositiu, i fa captures digitals."""

    def __init__(self, channels: dict[int, str], rate: int = DEFAULT_RATE,
                 threshold: float = 3.3, simulate: bool = False, logic2: bool = False,
                 port: int = LOGIC2_PORT) -> None:
        self.channels = channels
        self.rate = rate
        self.threshold = threshold
        self.simulate = simulate
        self.logic2, self.port = logic2, port
        self.model = ""
        self._shown: Any = None         # la captura que es veu ara al Logic 2
        self.bitrate = 0                # si no es 0, s'hi posen els analitzadors
        self.stopbits = 1.0

    def __enter__(self) -> SaleaeProbe:
        try:
            from saleae import automation
        except ImportError as exc:
            raise ProbeError("falta l'API de Saleae:  pip install logic2-automation") from exc
        logging.getLogger("saleae").setLevel(logging.WARNING)      # soroll de la connexio
        self._api: Any = automation
        try:
            self._manager: Any = (
                automation.Manager.connect(port=self.port, connect_timeout_seconds=10)
                if self.logic2 else
                automation.Manager.launch(headless=True, connect_timeout_seconds=40))
        except automation.Logic2AlreadyRunningError as exc:
            raise ProbeError("el Logic 2 esta obert i te el Saleae agafat: tanca'l, o "
                             "afegeix --logic2 per fer-lo servir i veure-hi el senyal") from exc
        except Exception as exc:
            raise ProbeError(
                f"no em puc connectar al Logic 2 (port {self.port}). Obre'l amb "
                f"--automation, o activa el servidor d'automatitzacio al final de les "
                f"preferencies: {exc}" if self.logic2 else
                f"no arrenca el servidor de Saleae: {exc}") from exc
        try:
            self._pick_device()
        except BaseException:
            self._manager.close()
            raise
        return self

    def _pick_device(self) -> None:
        kinds = self._api.DeviceType
        # acabat d'endollar carrega el firmware i desapareix uns segons de l'USB
        t_end = time.monotonic() + FIND_S
        while True:
            found = self._manager.get_devices(include_simulation_devices=self.simulate)
            usable = [d for d in found if d.is_simulation == self.simulate and d.device_type in
                      (kinds.LOGIC_8, kinds.LOGIC_PRO_8, kinds.LOGIC_PRO_16)]
            if usable or time.monotonic() >= t_end:
                break
            time.sleep(0.5)
        if not usable:
            other = ", ".join(d.device_type.name for d in found if not d.is_simulation)
            raise ProbeError(
                f"aquest model no el suporta l'API: {other}" if other else
                "no es veu cap Saleae. Esta endollat per USB i amb el Logic 2 tancat? A "
                "Linux cal la regla udev de Saleae (docs/SONDA_SALEAE.md)")
        dev = usable[0]
        self.model = dev.device_type.name
        if self.model == "LOGIC_8" or self.model == "LOGIC_PRO_8":
            high = [c for c in self.channels if c > 7]
            if high:
                raise ProbeError(f"{self.model} nomes te els canals 0 a 7; sobren {high}")
        self._device = dev

    def __exit__(self, *exc: object) -> None:
        self._manager.close()

    def reconnect(self) -> None:
        """Torna a connectar-se, despres que el Logic 2 s'hagi tancat i obert."""
        try:
            self._manager.close()
        except Exception:                       # l'altre extrem ja no hi es
            pass
        self._shown = None
        self.__enter__()

    @contextmanager
    def capture(self, folder: str) -> Iterator[Callable[[], None]]:
        """Captura el que passi dins del ``with`` i ho desa a ``folder``.

        Dona una funcio per aturar-la abans (es pot cridar des d'un altre fil).
        """
        api = self._api
        os.makedirs(folder, exist_ok=True)
        config = api.LogicDeviceConfiguration(
            enabled_digital_channels=[api.LogicChannel(i, n)
                                      for i, n in self.channels.items()],
            digital_sample_rate=self.rate,
            digital_threshold_volts=self.threshold if "PRO" in self.model else None)
        try:
            cap = self._manager.start_capture(device_id=self._device.device_id,
                                              device_configuration=config)
        except api.SaleaeError as exc:
            raise ProbeError(f"el Saleae no pot comencar la captura: {exc}") from exc
        lock = threading.Lock()
        stopped = False

        def stop() -> None:
            nonlocal stopped
            with lock:
                if not stopped:
                    stopped = True
                    cap.stop()

        try:
            yield stop
        finally:
            try:
                stop()
                # en binari: llegir-lo es desenes de vegades mes rapid que el CSV
                cap.export_raw_data_binary(os.path.abspath(folder),
                                           digital_channels=list(self.channels))
                # i en .sal, que es el que obre el Logic 2
                cap.save_capture(os.path.abspath(os.path.join(folder, "captura.sal")))
                with open(os.path.join(folder, CHANNELS_FILE), "w", encoding="utf-8") as f:
                    json.dump({str(i): n for i, n in self.channels.items()}, f)
                if self.logic2 and self.bitrate:
                    add_analyzers(cap, self.channels, self.bitrate, self.stopbits)
            except api.SaleaeError as exc:
                raise ProbeError(f"la captura ha fallat: {exc}") from exc
            finally:
                self._release(cap)

    def _release(self, cap: Any) -> None:
        """Tanca la captura. Al Logic 2, l'ultima es deixa oberta: es la que es mira."""
        old, self._shown = (self._shown, cap) if self.logic2 else (cap, None)
        if old is not None:
            try:
                old.close()
            except self._api.SaleaeError:
                pass                            # l'usuari ja n'havia tancat la pestanya


# ------------------------------------------------------------------ comprovacio
def check_lines(signals: dict[str, Signal]) -> list[str]:
    """Que es veu a cada punta, per saber si estan ben posades."""
    out = []
    for name, s in signals.items():
        if not s.edges:
            out.append(f"  {name:<12} quiet a {'1' if s.initial else '0'}: sense activitat")
            continue
        baud = None if name.endswith(".DE") else \
            estimate_baud(s if s.idle_level() else s.inverted())
        out.append(f"  {name:<12} {len(s.edges)} canvis, en repos a {s.idle_level()}"
                   + (f", uns {baud:.0f} bps" if baud else ""))
    return out


# ------------------------------------------------------------------ campanya
def probe_traffic(k: int) -> tuple[int, int]:
    """Com el d'una instal.lacio, amb alguna trama llarga per mesurar mes bits."""
    return (64, 64) if k % 5 == 4 else install_traffic(k)


def run_probe(master: BusMaster, probe: Any, bauds: list[int], seconds: float,
              inst: Install, folder: str, meta: dict[str, Any],
              say: Callable[[str], None] = print) -> dict[str, Any]:
    """Una captura per velocitat, amb la traca de tot el que s'ha generat."""
    runs: list[dict[str, Any]] = []
    meta = dict(meta, runs=runs)
    for baud in bauds:
        if not master.can_do(baud):
            say(f"  {baud} bps: l'adaptador de la central no hi arriba, me'l salto")
            continue
        if probe.rate < SAMPLES_PER_BIT * baud:
            say(f"  AVIS: a {baud} bps, {probe.rate / 1e6:g} MS/s es just; puja --sample-rate")
        say(f"  {baud} bps: capturant {seconds:g} s...")
        master.trace = []
        sub = os.path.join(folder, str(baud))
        # la captura comenca abans de canviar de baud: si no, els moduls podrien
        # tornar sols al de partida mentre el Saleae arrenca
        with probe.capture(sub):
            master.go(baud)
            res = master.run_traffic(probe_traffic, inst.gap_ms, int(inst.turn_ms * 1000),
                                     seconds)
        trace, master.trace = master.trace, None
        with open(os.path.join(sub, "traca.json"), "w", encoding="utf-8") as f:
            json.dump(trace, f)
        runs.append(dict(baud=baud, folder=str(baud), polls=len(trace)))
        mute, _ = master.go_home()
        if mute:
            say(f"  moduls que no tornen despres de {baud} bps: {mute}. No continuo.")
            break
        if res["interrupted"]:
            break
    with open(os.path.join(folder, "sonda.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, indent=2)
    return meta


def analyze_folder(folder: str, say: Callable[[str], None] = print) -> str:
    """Analitza (o torna a analitzar) una carpeta de captures. Retorna el .md."""
    with open(os.path.join(folder, "sonda.json"), encoding="utf-8") as f:
        meta = json.load(f)
    route: Route | None = None
    results = []
    lines: list[str] = []
    for run in meta["runs"]:
        sub = os.path.join(folder, run["folder"])
        with open(os.path.join(sub, "traca.json"), encoding="utf-8") as f:
            trace = json.load(f)
        say(f"  analitzant {run['baud']} bps ({len(trace)} interrogacions)...")
        res, learnt = analyze(load_capture(sub), trace, run["baud"],
                              meta["parity"], meta["stopbits"], meta["de_active_low"], route)
        # el cami s'apren de la primera captura on passa alguna cosa
        if route is None and learnt.req:
            route = learnt
        results.append(res)
        lines += report_lines(res)

    path = f"preguntes: {' → '.join(route.req) or '-'}" if route else "no s'ha vist cap trama"
    if route:
        path += "".join(f" · respostes del mòdul {a}: {' → '.join(r) or '-'}"
                        for a, r in route.rsp.items())
    md = [f"# Sonda al driver: {meta['label']}", "",
          f"- **Data (UTC):** {meta['timestamp_utc']} · **Saleae:** {meta['model']} a "
          f"{meta['sample_rate'] / 1e6:g} MS/s",
          "- **Puntes:** " + ", ".join(f"{i} = {n}" for i, n in meta["channels"].items()),
          f"- **Camí vist:** {path}", "", *lines,
          "## Com llegir-ho", "",
          "- **On es perd:** cada interrogació fallada es busca punt per punt; el tram que "
          "surt és l'últim on encara hi era i el primer on ja no.",
          "- **Zeros +X%**: els bits a 0 surten més llargs (i els 1, més curts). Cap al "
          "40-50% el receptor ja no els distingeix.",
          "- **Deixa anar el bus**: fins llavors ningú més hi pot parlar. A partir d'aquí el "
          "driver és en alta impedància.",
          f"- Resolució de temps: {1e9 / meta['sample_rate']:.0f} ns.", ""]
    with open(os.path.join(folder, "analisi.json"), "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2)
    out = os.path.join(folder, "analisi.md")
    with open(out, "w", encoding="utf-8") as f:
        f.write("\n".join(md))
    for ln in [f"Camí vist: {path}", "", *lines]:
        say(ln.replace("**", "").replace("### ", "== "))
    return out


def stamp_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
