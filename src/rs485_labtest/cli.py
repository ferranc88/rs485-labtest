"""CLI del banc de proves: modes slave | master | battery | duo."""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from typing import Any, Callable

from . import __version__
from .battery import lat_stats, run_battery, verdict
from .bus import BusMaster, run_bus_slave
from .bus_loop import MAX_FAILED_REPORTS, LoopStats, run_loop
from .bus_stress import (
    INSTALLS,
    BusStress,
    Options,
    exit_code,
    summary_lines,
    write_bus_report,
)
from .bus_view import make_view
from .catalog import FULL_DUPLEX_ONLY, HALF_DUPLEX_ONLY, TEST_ORDER, unknown_tests
from .engine import TestEngine
from .interfaces import (
    DEFAULT_INTERFACE,
    INTERFACES,
    interface_duplex,
    interface_for_wires,
)
from .slave import run_slave
from .transport import BaudNotSupported, PortUnavailable, available_ports, open_port

log = logging.getLogger(__name__)

DESCRIPTION = """\
Bateria d'estres laboratory-grade per a links RS-485 half-duplex
(p.ex. convertidors RS-485 <-> fibra optica com el NDR6).

Perfils: smoke (~2 min) | standard (~15 min) | soak (~2 h)

El master controla el baud del slave remotament (protocol CMD/ACK), aixi el
barrido de bauds es fa sense tocar l'extrem B.

Criteris PASS/FAIL per defecte (ajustables):
  - Frame Error Rate  == 0        (--max-fer per relaxar)
  - Bytes de brossa   == 0        (soroll fora de trama: failsafe/bias)
  - Idle monitor      == 0 bytes  (bus en repos ha de callar)
  - Recuperacio post-colisio      (el bus no es queda encallat)
"""


def _common(p: argparse.ArgumentParser) -> None:
    p.add_argument("--port", required=True)
    p.add_argument("--baud", type=int, default=115200,
                   help="baud base; s'accepta qualsevol valor, tambe alt o no "
                        "estandard (p.ex. 307200), fins on arribi l'adaptador")
    p.add_argument("--parity", choices=["N", "E", "O"], default="N")
    p.add_argument("--stopbits", type=float, choices=[1, 1.5, 2], default=1)


def _battery_opts(p: argparse.ArgumentParser) -> None:
    """Opcions comunes de battery i duo."""
    p.add_argument("--interface", choices=list(INTERFACES), default=DEFAULT_INTERFACE,
                   help="interficie sota prova. Determina el pla (half-duplex "
                        "-> colisions; full-duplex -> carrega simultania) i la "
                        "guia d'interpretacio de l'informe")
    p.add_argument("--wires", type=int, choices=[2, 4], default=None,
                   help="alias antic de --interface (2 = rs485-half, "
                        "4 = rs485-full)")
    p.add_argument("--profile", choices=["smoke", "standard", "soak", "endurance"],
                   default="standard",
                   help="durada: smoke ~2min · standard ~15min · soak ~2h · "
                        "endurance ~24h (burn-in)")
    p.add_argument("--stress-first", action="store_true",
                   help="comenca la bateria pels tests de carrega sostinguda "
                        "(full-duplex, saturacio, BER) just despres del sanity")
    p.add_argument("--bauds", type=int, nargs="*", default=[],
                   help="bauds addicionals per al barrido (canvi remot al slave); "
                        "s'accepten valors alts/no estandard, p.ex. "
                        "--bauds 9600 307200 921600 2000000")
    p.add_argument("--tests", nargs="*", default=None, metavar="TEST",
                   help="corre nomes aquests tests del nucli (per defecte tots); "
                        f"noms valids: {', '.join(TEST_ORDER)}")
    p.add_argument("--label", default="", help="identificador del DUT/condicio (Vcm, temp...)")
    p.add_argument("--notes", default="", help="notes de l'operador per a l'informe")
    p.add_argument("--outdir", default="results")
    p.add_argument("--seed", type=int, default=None, help="llavor RNG (reproduibilitat)")
    p.add_argument("--max-fer", type=float, default=0.0, help="llindar FER (0 = cap error)")
    p.add_argument("--max-p99", type=float, default=0.0,
                   help="llindar p99 latencia en ms (0 = sense llindar)")
    p.add_argument("--baud-margin", type=float, default=1.0,
                   help="desajust de baud (%%) que el link HA de tolerar al test "
                        "baud_offset; els desajustos mes grans son caracteritzacio "
                        "informativa (per defecte 1.0)")
    p.add_argument("--live", choices=["auto", "rich", "plain"], default="auto",
                   help="feedback en directe: auto (TUI si hi ha terminal), "
                        "rich (forca la TUI), plain (linia a linia)")
    p.add_argument("--notify", choices=["auto", "telegram", "off"], default="auto",
                   help="notificacions Telegram (alerta a cada FAIL i resum "
                        "final): auto = actiu si hi ha RS485_TELEGRAM_TOKEN i "
                        "RS485_TELEGRAM_CHAT_ID; off = mai")


def _saleae_opts(p: argparse.ArgumentParser, verify: bool = False) -> None:
    """Opcions del Saleae, compartides per 'sonda' i per 'bus' verificat."""
    p.add_argument("--ch", nargs="+", metavar="N=PUNT",
                   help=("captura mentre corre, amb un Saleae. " if verify else "")
                   + "On va cada punta: canal=convertidor.PIN amb PIN = DI, RO o DE "
                     "(DE i RE units, un sol canal); p.ex. 0=conv.DI 1=conv.DE 2=conv.RO")
    p.add_argument("--sample-rate", type=int, default=25_000_000,
                   help="mostres per segon del Saleae (per defecte %(default)s)")
    p.add_argument("--threshold", type=float, choices=[1.2, 1.8, 3.3], default=3.3,
                   help="tensio logica del Saleae, nomes als Pro (per defecte %(default)s)")
    p.add_argument("--de-active-low", action="store_true",
                   help="el DE habilita a 0 en lloc d'a 1")
    p.add_argument("--simulate", action="store_true",
                   help="fa servir un Saleae simulat (per provar la instal.lacio)")
    if not verify:
        p.add_argument("--logic2", action="store_true",
                       help="captura a traves del Logic 2 obert (amb --automation)")
    if verify:
        p.add_argument("--saleae-chunk", type=float, default=2.0, metavar="S",
                       help="segons de cada captura en directe (per defecte %(default)s)")
        p.add_argument("--headless", action="store_true",
                       help="no obris el Logic 2: nomes mesura")
        p.add_argument("--keep-captures", action="store_true",
                       help="desa tambe les captures dels esglaons que coincideixen")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="rs485-labtest", description=DESCRIPTION,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action="version",
                    version=f"%(prog)s {__version__}")
    ap.add_argument("--verbose", action="store_true",
                    help="sortida de diagnostic (nivell DEBUG)")
    ap.add_argument("--quiet", action="store_true",
                    help="nomes avisos i errors; sense progres per consola")
    sub = ap.add_subparsers(dest="mode", required=True)

    ps = sub.add_parser("slave", help="extrem que fa eco")
    _common(ps)
    ps.add_argument("--turnaround-us", type=int, default=0,
                    help="retard artificial abans de l'eco")
    ps.add_argument("--addr", type=int, default=None, metavar="N",
                    help="fa de modul N d'un bus multipunt (mode bus) en lloc "
                         "d'eco punt a punt")

    sub.add_parser("wizard", help="assistent interactiu: et pregunta i llança")
    sub.add_parser("notify-test", help="prova la config de notificacions Telegram")
    sub.add_parser("notify-setup",
                   help="configura Telegram en aquest equip (demana el token sense "
                        "mostrar-lo i el desa nomes per al teu usuari)")

    pb = sub.add_parser("battery", help="bateria automatitzada (master)")
    _common(pb)
    _battery_opts(pb)

    pm = sub.add_parser("master", help="test individual manual")
    _common(pm)
    pm.add_argument("--pattern", default="random")
    pm.add_argument("--size", type=int, default=64)
    pm.add_argument("--gap", type=float, default=0.0)
    pm.add_argument("--duration", type=float, default=60.0)
    pm.add_argument("--timeout", type=float, default=0.5)
    pm.add_argument("--collide", action="store_true")

    pd = sub.add_parser("duo", help="bateria completa amb els 2 extrems al mateix PC")
    _common(pd)                       # --port = extrem master (A)
    pd.add_argument("--slave-port", required=True,
                    help="port de l'extrem que fa eco (B), p.ex. /dev/ttyUSB1")
    _battery_opts(pd)

    pmg = sub.add_parser("margin",
                         help="troba EXACTAMENT quin desajust de baud aguanta el link")
    _common(pmg)
    pmg.add_argument("--slave-port", default=None,
                     help="arrenca el slave aqui (com duo); si no, ha d'estar ja corrent")
    pmg.add_argument("--step", type=float, default=0.25,
                     help="pas de l'escombrat, en %% (per defecte 0.25)")
    pmg.add_argument("--max-offset", type=float, default=6.0,
                     help="desajust maxim a provar, en %% (per defecte 6.0)")
    pmg.add_argument("--max-fer", type=float, default=0.0,
                     help="FER tolerat abans de considerar-ho trencat (0 = cap)")
    pmg.add_argument("--size", type=int, default=64, help="mida de trama (bytes)")
    pmg.add_argument("--duration", type=float, default=2.0,
                     help="segons de trafic per cada punt de l'escombrat")
    pmg.add_argument("--no-refine", dest="refine", action="store_false",
                     help="no afinar per biseccio (nomes l'escombrat gruixut)")
    pmg.add_argument("--label", default="", help="identificador (p.ex. NDR6_cobre)")
    pmg.add_argument("--notes", default="", help="notes de l'operador per a l'informe")
    pmg.add_argument("--outdir", default="results")

    pcmp = sub.add_parser("compare",
                          help="compara dues corrides (p.ex. cobre vs fibra)")
    pcmp.add_argument("base", help="informe JSON de referencia (p.ex. el de cobre)")
    pcmp.add_argument("dut", help="informe JSON a comparar (p.ex. el de fibra)")
    pcmp.add_argument("--out", default=None, help="desa la comparacio en aquest .md")

    pcf = sub.add_parser("cobre-fibra",
                         help="campanya: bateria en coure, canvi als mediaconverters, "
                              "la mateixa bateria en fibra i comparacio automatica")
    _common(pcf)
    pcf.add_argument("--slave-port", required=True,
                     help="port de l'extrem que fa eco (B), al mateix PC")
    _battery_opts(pcf)
    pcf.add_argument("--no-margin", dest="margin", action="store_false",
                     help="no mesurar el marge de baud a cada fase")
    pcf.add_argument("--margin-step", type=float, default=0.25,
                     help="pas de l'escombrat del marge, en %% (per defecte 0.25)")
    pcf.add_argument("--margin-max", type=float, default=6.0,
                     help="desajust maxim del marge, en %% (per defecte 6.0)")
    pcf.add_argument("--margin-duration", type=float, default=2.0,
                     help="segons de trafic per punt del marge (per defecte 2)")

    o = Options()
    pbus = sub.add_parser("bus",
                          help="bus multipunt: una central i N moduls; simula una "
                               "instal.lacio i l'empeny fins que peta")
    pbus.add_argument("--port", required=True, help="port que fa de central")
    pbus.add_argument("--slave-ports", nargs="+", required=True, metavar="PORT",
                      help="un port per modul; les adreces 1, 2, 3... es posen soles "
                           "en aquest ordre. 'auto' = la resta de ports detectats")
    pbus.add_argument("--install", choices=list(INSTALLS), default="spc",
                      help="instal.lacio a simular: " + "; ".join(
                          f"{k} = {v.title} ({v.baud} bps)" for k, v in INSTALLS.items()))
    pbus.add_argument("--baud", type=int, default=None,
                      help="baud de partida (per defecte, el de la instal.lacio)")
    pbus.add_argument("--parity", choices=["N", "E", "O"], default=None)
    pbus.add_argument("--stopbits", type=float, choices=[1, 1.5, 2], default=None)
    pbus.add_argument("--max-baud", type=int, default=o.max_baud,
                      help="fins on pujar la velocitat (per defecte %(default)s)")
    pbus.add_argument("--nominal", type=float, default=o.nominal_s,
                      help="segons de funcionament normal (per defecte %(default)s)")
    pbus.add_argument("--duration", type=float, default=o.step_s,
                      help="segons per esglao de cada pujada (per defecte %(default)s)")
    pbus.add_argument("--soak", type=float, default=o.soak_s,
                      help="segons sostinguts al limit (per defecte %(default)s; "
                           "p.ex. 86400 = 24 h)")
    pbus.add_argument("--loop", action="store_true",
                      help="sense final: repeteix la campanya sencera fins que "
                           "l'aturis amb Ctrl-C, amb informes periodics per Telegram")
    pbus.add_argument("--laps", type=int, default=1, metavar="N",
                      help="repeteix la campanya N vegades i para (per defecte 1)")
    pbus.add_argument("--report-min", type=float, default=60.0, metavar="MIN",
                      help="amb --loop/--laps: informe cada tants minuts "
                           "(per defecte %(default)s)")
    pbus.add_argument("--max-fer", type=float, default=o.max_fer,
                      help="FER tolerat per considerar net un esglao (0 = cap error)")
    pbus.add_argument("--break-fer", type=float, default=o.break_fer,
                      help="FER d'un modul a partir del qual es diu que peta "
                           "(per defecte %(default)s)")
    pbus.add_argument("--live", choices=["auto", "rich", "plain"], default="auto",
                      help="rich = animacio del que passa al bus; plain = linia a "
                           "linia; auto = animacio si hi ha terminal")
    pbus.add_argument("--label", default="", help="identificador (p.ex. BUS_fibra)")
    pbus.add_argument("--notes", default="", help="notes de l'operador per a l'informe")
    pbus.add_argument("--outdir", default="results")
    pbus.add_argument("--seed", type=int, default=None)
    pbus.add_argument("--notify", choices=["auto", "telegram", "off"], default="auto",
                      help="resum per Telegram en acabar")
    _saleae_opts(pbus, verify=True)

    pgn = sub.add_parser("genera",
                         help="genera comunicacio amb els moduls una estona a cada "
                              "velocitat, sense aturar-se si falla, per veure-ho en "
                              "directe amb el Saleae")
    pgn.add_argument("--port", required=True, help="port que fa de central")
    pgn.add_argument("--slave-ports", nargs="+", required=True, metavar="PORT",
                     help="un port per modul (com al mode bus)")
    pgn.add_argument("--bauds", type=int, nargs="+", default=None,
                     help="velocitats, en ordre; la primera ha d'anar be (per defecte "
                          "57600 115200 230400 307200 460800)")
    pgn.add_argument("--seconds", type=float, default=30.0,
                     help="segons a cada velocitat (per defecte %(default)s)")
    pgn.add_argument("--manual", action="store_true",
                     help="s'esta a cada velocitat fins que premis Enter; tambe es pot "
                          "tornar enrere (a), escriure una velocitat o acabar (q)")
    pgn.add_argument("--loop", action="store_true",
                     help="en acabar torna a comencar, fins que l'aturis amb Ctrl-C")
    pgn.add_argument("--install", choices=list(INSTALLS), default="generic",
                     help="format i pauses del transit (per defecte generic)")
    pgn.add_argument("--parity", choices=["N", "E", "O"], default=None)
    pgn.add_argument("--stopbits", type=float, choices=[1, 1.5, 2], default=None)
    pgn.add_argument("--label", default="")
    pgn.add_argument("--outdir", default="results")
    _saleae_opts(pgn, verify=True)

    pin = sub.add_parser("injecta",
                         help="la central envia missatges coneguts i el Saleae comprova que "
                              "surtin iguals a l'altra banda dels mediaconverters (sense "
                              "moduls)")
    pin.add_argument("--port", required=True, help="port que fa de central")
    pin.add_argument("--bauds", type=int, nargs="+", default=None,
                     help="velocitats (per defecte 57600 115200 230400 307200 460800)")
    pin.add_argument("--seconds", type=float, default=3.0,
                     help="segons de mesura a cada velocitat (per defecte %(default)s)")
    pin.add_argument("--manual", action="store_true",
                     help="segueix enviant a cada velocitat fins que premis Enter")
    pin.add_argument("--report-every", type=float, default=60.0, metavar="MIN",
                     help="amb --manual, minuts entre reports per Telegram (per defecte "
                          "%(default)s; 0 = cap)")
    pin.add_argument("--notify", choices=["auto", "telegram", "off"], default="auto",
                     help="reports per Telegram")
    pin.add_argument("--parity", choices=["N", "E", "O"], default="N")
    pin.add_argument("--stopbits", type=float, choices=[1, 1.5, 2], default=1)
    pin.add_argument("--label", default="")
    pin.add_argument("--outdir", default="results")
    _saleae_opts(pin, verify=True)

    psn = sub.add_parser("sonda",
                         help="captura els pins del driver amb un Saleae mentre corre el "
                              "bus i compara el que es genera amb el que hi arriba")
    _saleae_opts(psn)
    psn.add_argument("--check", action="store_true",
                     help="nomes comprova el Saleae i que es veu a cada punta, sense bus")
    psn.add_argument("--replay", default=None, metavar="CARPETA",
                     help="torna a analitzar una captura desada, sense maquinari")
    psn.add_argument("--port", default=None, help="port que fa de central")
    psn.add_argument("--slave-ports", nargs="+", default=None, metavar="PORT",
                     help="un port per modul (com al mode bus)")
    psn.add_argument("--install", choices=list(INSTALLS), default="generic",
                     help="format i pauses del transit (per defecte generic)")
    psn.add_argument("--bauds", type=int, nargs="+", default=None,
                     help="velocitats a capturar, la primera ha d'anar be; p.ex. "
                          "115200 230400 235200 (per defecte, la de la instal.lacio)")
    psn.add_argument("--baud", type=int, default=None, help="baud de partida dels moduls")
    psn.add_argument("--parity", choices=["N", "E", "O"], default=None)
    psn.add_argument("--stopbits", type=float, choices=[1, 1.5, 2], default=None)
    psn.add_argument("--seconds", type=float, default=3.0,
                     help="segons de captura per velocitat (per defecte %(default)s)")
    psn.add_argument("--label", default="")
    psn.add_argument("--notes", default="")
    psn.add_argument("--outdir", default="results")
    psn.add_argument("--seed", type=int, default=None)
    return ap


def _stamp() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _env_meta() -> dict[str, Any]:
    import platform
    try:
        import serial
        ver = serial.VERSION
    except ImportError:  # pragma: no cover
        ver = "absent"
    return dict(platform=platform.platform(), python=sys.version.split()[0],
                pyserial=ver)


def _start_slave(args: argparse.Namespace) -> subprocess.Popen[bytes]:
    """Arrenca el slave com a subproces al mateix PC (mode duo/margin)."""
    # --quiet: ningu llegeix el stderr del slave mentre corre. Amb els logs
    # d'INFO, en una corrida de moltes hores el pipe (64 KB) s'omplia i el slave
    # es quedava bloquejat escrivint-hi: timeouts que no eren del link.
    cmd = [sys.executable, "-m", "rs485_labtest", "--quiet", "slave",
           "--port", args.slave_port, "--baud", str(args.baud),
           "--parity", args.parity, "--stopbits", str(args.stopbits)]
    if getattr(args, "addr", None) is not None:
        cmd += ["--addr", str(args.addr)]
    log.info("[slave] arrencant a %s ...", args.slave_port)
    slave = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                             stderr=subprocess.PIPE)
    time.sleep(1.0)
    if slave.poll() is not None:
        err = slave.stderr.read() if slave.stderr is not None else b""
        sys.exit(f"[slave] ha mort en arrencar:\n{err.decode(errors='replace').strip()}")
    return slave


def _stop_slave(slave: subprocess.Popen[bytes]) -> None:
    slave.terminate()
    try:
        slave.wait(timeout=3)
    except subprocess.TimeoutExpired:
        slave.kill()
    log.info("[slave] aturat")


def _run_duo(args: argparse.Namespace) -> None:
    """Arrenca el slave com a subproces i corre la bateria des del mateix PC."""
    slave = _start_slave(args)
    try:
        run_battery(args)          # fa sys.exit amb 0/1
    finally:
        _stop_slave(slave)


def _run_margin(args: argparse.Namespace) -> str:
    """Escombra el desajust de baud i troba EXACTAMENT on es trenca el link.

    Retorna la ruta del JSON desat (per poder-lo comparar).
    """
    slave = _start_slave(args) if getattr(args, "slave_port", None) else None
    path = ""
    try:
        ser = open_port(args.port, args.baud, args.parity, args.stopbits)
        eng = TestEngine(ser, seed=0)
        nominal = ser.baudrate
        print(f"\n=== MARGE DE TOLERANCIA DE BAUD === nominal {nominal} bps "
              f"(pas {args.step}%, max +/-{args.max_offset}%, FER<={args.max_fer})\n")

        def show(res: dict) -> None:
            off = res.get("baud_offset_pct", 0.0)
            if res.get("baud_set_failed"):
                print(f"   {off:+6.2f}%  l'adaptador no arriba a "
                      f"{res.get('baud_skewed')} bps (sostre)")
                return
            tx = res.get("tx", 0)
            errs = res["crc_err"] + res["mismatch"] + res["seq_err"] + res["timeout"]
            fer = (errs / tx) if tx else 1.0
            tag = "ok" if fer <= args.max_fer else "TRENCAT"
            print(f"   {off:+6.2f}%  FER {100 * fer:7.3f}%  tx={tx:<5} {tag}")

        margins = {}
        full: dict[str, dict[str, Any]] = {}
        for direction, label in ((1, "+"), (-1, "-")):
            print(f"  direccio {label} (master {'per sobre' if direction > 0 else 'per sota'}):")
            r = eng.find_baud_margin(direction, step_pct=args.step,
                                     max_pct=args.max_offset, max_fer=args.max_fer,
                                     size=args.size, duration_s=args.duration,
                                     refine=args.refine, on_step=show)
            margins[direction] = r["margin_pct"]
            full[label] = r
            if r["ceiling"]:
                extra = " (limitat pel SOSTRE de l'adaptador, no pel link)"
            elif r["reached_max"]:
                extra = f" (sense trencament fins a {args.max_offset}%)"
            else:
                extra = ""
            print(f"   -> marge {r['margin_pct']:+.2f}%{extra}\n")
        ser.close()

        pos, neg = margins[1], margins[-1]
        lo = int(round(nominal * (1 + neg / 100.0)))
        hi = int(round(nominal * (1 + pos / 100.0)))
        print(f"=== El link aguanta de {neg:+.2f}% a {pos:+.2f}% "
              f"respecte de {nominal} bps ===")
        print(f"    (el master pot anar de {lo} a {hi} bps; el slave fix a {nominal})")

        # JSON per poder comparar-lo despres (p.ex. cobre vs fibra)
        def clean(v: Any) -> Any:
            return None if isinstance(v, float) and not math.isfinite(v) else v

        stamp = _stamp()
        label = getattr(args, "label", "") or "unlabeled"
        outdir = getattr(args, "outdir", "results")
        os.makedirs(outdir, exist_ok=True)
        path = os.path.join(outdir, f"rs485margin_{label}_{stamp}.json")
        doc = dict(
            meta=dict(kind="margin", script_version=__version__, timestamp_utc=stamp,
                      label=label, port=args.port, baud=nominal, step=args.step,
                      max_offset=args.max_offset, max_fer=args.max_fer,
                      size=args.size, duration=args.duration,
                      operator_notes=getattr(args, "notes", ""), **_env_meta()),
            margins={k: dict(margin_pct=v["margin_pct"],
                             first_bad_pct=v["first_bad_pct"],
                             ceiling=v["ceiling"], reached_max=v["reached_max"])
                     for k, v in full.items()},
            steps={k: [{kk: clean(vv) for kk, vv in s.items()} for s in v["steps"]]
                   for k, v in full.items()})
        with open(path, "w", encoding="utf-8") as f:
            json.dump(doc, f, indent=2)
        print(f"Informe: {path}")
    finally:
        if slave is not None:
            _stop_slave(slave)
    return path


def _run_compare(args: argparse.Namespace) -> None:
    """Compara dues corrides i surt amb 1 si hi ha regressions."""
    from .compare import compare_reports, load_report

    try:
        base, dut = load_report(args.base), load_report(args.dut)
        md, regressions = compare_reports(base, dut, os.path.basename(args.base),
                                          os.path.basename(args.dut))
    except (OSError, ValueError) as exc:
        sys.exit(f"[compare] {exc}")
    print(md)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(md)
        print(f"Desat a: {args.out}")
    sys.exit(1 if regressions else 0)


_PHASES = (
    ("cobre", "Connecta el muntatge de COBRE: adaptador A ── cable curt "
              "(120 ohm als extrems) ── adaptador B."),
    ("fibra", "Ara posa els MEDIACONVERTERS al mig: adaptador A → conv. → fibra "
              "→ conv. → adaptador B. No canviis res mes del banc."),
)


def _echo_failed(results: list[dict[str, Any]]) -> bool:
    return any(r["name"].startswith("local_echo_check") and r["verdict"] == "FAIL"
               for r in results)


def _run_cobre_fibra(args: argparse.Namespace) -> None:
    """Campanya: bateria en coure, canvi de muntatge, la mateixa en fibra, comparar.

    Les dues fases fan servir els mateixos parametres i la MATEIXA seed, de
    manera que l'unica diferencia es el medi. Al final es compara tot sol i
    es desa un informe de comparacio; surt amb 1 si hi ha regressions.
    """
    import copy
    import random

    from .battery import execute_battery
    from .compare import compare_reports, load_report
    from .notify import build_notifier

    if args.seed is None:                      # mateixos payloads als dos medis
        args.seed = random.randrange(2**31)
    label = args.label or "dut"
    done: dict[str, dict[str, Any]] = {}

    for tag, instruction in _PHASES:
        print(f"\n{'=' * 72}\n  FASE {tag.upper()}   (seed {args.seed})\n{'=' * 72}")
        input(f">>> {instruction}\n    Prem Enter quan estigui llest. ")
        a = copy.copy(args)
        a.label = f"{label}_{tag}"
        slave = _start_slave(a)
        try:
            out = execute_battery(a)
        finally:
            _stop_slave(slave)
        done[tag] = dict(battery=out["json"])
        if out["aborted"]:
            sys.exit(f"[cobre-fibra] fase {tag} interrompuda: campanya aturada")
        if tag == "cobre" and _echo_failed(out["results"]):
            ans = input("\n!! El control d'eco local ha FALLAT en coure: el banc no "
                        "es fiable i la comparacio tampoc ho seria.\n"
                        "   Continuar igualment? [s/N] ")
            if ans.strip().lower() not in ("s", "si", "sí", "y", "yes"):
                sys.exit("[cobre-fibra] aturat: arregla l'eco local del banc abans "
                         "de comparar")
        if args.margin:
            m = argparse.Namespace(
                port=a.port, slave_port=a.slave_port, baud=a.baud, parity=a.parity,
                stopbits=a.stopbits, step=args.margin_step,
                max_offset=args.margin_max, max_fer=a.max_fer, size=64,
                duration=args.margin_duration, refine=True, label=a.label,
                notes=a.notes, outdir=a.outdir)
            done[tag]["margin"] = _run_margin(m)

    # ---- comparacio automatica
    parts: list[str] = []
    total = 0
    for key in ("battery", "margin"):
        if done["cobre"].get(key) and done["fibra"].get(key):
            md, reg = compare_reports(load_report(done["cobre"][key]),
                                      load_report(done["fibra"][key]),
                                      f"{label}_cobre", f"{label}_fibra")
            parts.append(md)
            total += reg
    report = "\n\n".join(parts)
    path = os.path.join(args.outdir, f"rs485_{label}_cobre_vs_fibra_{_stamp()}.md")
    with open(path, "w", encoding="utf-8") as f:
        f.write(report)
    print("\n" + report)
    print(f"=== COBRE vs FIBRA: {total} regressions ===")
    print(f"Comparacio desada a: {path}")

    notifier = build_notifier(args)
    if notifier is not None:
        extra = [ln.replace("*", "").lstrip("- ") for ln in report.splitlines()
                 if ln.startswith("- **Retard afegit**") or "consumeix de mitjana" in ln]
        notifier.send("\n".join([f"🔁 rs485-labtest — {label}: cobre vs fibra",
                                 f"Regressions: {total}", *extra,
                                 f"Informe: {os.path.basename(path)}"]))
    sys.exit(1 if total else 0)


def _bus_ports(master: str, wanted: list[str]) -> list[str]:
    """Ports dels moduls, comprovant que cap es repeteix (ni es el de la central)."""
    if wanted == ["auto"]:
        wanted = [p for p in available_ports()
                  if os.path.realpath(p) != os.path.realpath(master)]
        if not wanted:
            sys.exit("[bus] no hi ha cap altre port serie a part del de la central")
    real = [os.path.realpath(p) for p in [master, *wanted]]
    if len(set(real)) != len(real):
        sys.exit("[bus] hi ha ports repetits: cada modul necessita el seu adaptador, "
                 "diferent del de la central")
    return wanted


@contextmanager
def _bus_session(args: argparse.Namespace, names: dict[int, str], seed: int
                 ) -> Iterator[tuple[BusMaster, dict[int, subprocess.Popen[bytes]]]]:
    """Arrenca un proces per modul i obre la central; ho tanca tot en sortir."""
    import copy

    slaves: dict[int, subprocess.Popen[bytes]] = {}
    try:
        for a, p in names.items():
            s = copy.copy(args)
            s.slave_port, s.addr = p, a
            slaves[a] = _start_slave(s)
        ser = open_port(args.port, args.baud, args.parity, args.stopbits)
        try:
            yield BusMaster(ser, list(names), seed=seed,
                            char_bits=9 + (args.parity != "N") + args.stopbits), slaves
        finally:
            ser.close()
    finally:
        for proc in slaves.values():
            _stop_slave(proc)


def _run_sonda(args: argparse.Namespace) -> None:
    """Transit del bus + captura amb el Saleae, i comparacio trama a trama."""
    import random

    from .probe import (
        ProbeError,
        SaleaeProbe,
        analyze_folder,
        check_lines,
        parse_channels,
        run_probe,
        stamp_utc,
    )
    from .wire import load_capture

    if args.replay:
        print(f"\nInforme: {analyze_folder(args.replay)}")
        return
    if not args.ch:
        sys.exit("[sonda] falta dir on va cada punta, p.ex.  --ch 0=conv1.RO 1=conv2.DI "
                 "2=conv2.DE")
    try:
        channels = parse_channels(args.ch)
    except ValueError as exc:
        sys.exit(f"[sonda] {exc}")

    label = args.label or "sonda"
    stamp = stamp_utc()
    folder = os.path.join(args.outdir, f"sonda_{label}_{stamp}")
    try:
        with SaleaeProbe(channels, args.sample_rate, args.threshold, args.simulate,
                         args.logic2) as probe:
            print(f"\n=== SONDA AL DRIVER === Saleae {probe.model}, "
                  f"{args.sample_rate / 1e6:g} MS/s")
            for i, n in channels.items():
                print(f"  canal {i}  {n}")
            if args.check:
                with probe.capture(folder):
                    time.sleep(args.seconds)
                print("\n".join(check_lines(load_capture(folder))))
                return
            if not args.port or not args.slave_ports:
                sys.exit("[sonda] falten --port (central) i --slave-ports (moduls)")
            inst = INSTALLS[args.install]
            bauds = list(dict.fromkeys(args.bauds or [inst.baud]))
            args.baud = args.baud or inst.baud
            args.parity = args.parity or inst.parity
            args.stopbits = args.stopbits or inst.stopbits
            seed = random.randrange(2**31) if args.seed is None else args.seed
            names = dict(enumerate(_bus_ports(args.port, args.slave_ports), 1))
            meta = dict(kind="sonda", script_version=__version__, timestamp_utc=stamp,
                        label=label, install=args.install, port=args.port,
                        nodes={str(a): p for a, p in names.items()}, parity=args.parity,
                        stopbits=args.stopbits, seed=seed, model=probe.model,
                        sample_rate=args.sample_rate, de_active_low=args.de_active_low,
                        channels={str(i): n for i, n in channels.items()},
                        operator_notes=args.notes, **_env_meta())
            with _bus_session(args, names, seed) as (master, _slaves):
                mute, _ = master.wait_all(3.0)
                if mute:
                    sys.exit(f"[sonda] no contesten els moduls {mute}: revisa el muntatge "
                             f"abans de capturar")
                run_probe(master, probe, bauds, args.seconds, inst, folder, meta)
    except ProbeError as exc:
        sys.exit(f"[sonda] {exc}")
    print(f"\nInforme: {analyze_folder(folder)}\nCaptures: {folder}")


@contextmanager
def _saleae_verifier(args: argparse.Namespace, folder: str) -> Iterator[Any]:
    """El Saleae que verifica mentre corre el test; None si no s'ha demanat.

    Si es pot, obre el Logic 2 a la dreta amb els canals i els analitzadors posats.
    """
    if not getattr(args, "ch", None):
        yield None
        return
    from .logic2 import open_window
    from .probe import LOGIC2_PORT, ProbeError, SaleaeProbe, parse_channels
    from .saleae_live import StepVerifier

    window = None
    try:
        channels = parse_channels(args.ch)
        why = "has demanat --headless"
        if not (args.headless or args.simulate):
            window, why = open_window(LOGIC2_PORT)
        with SaleaeProbe(channels, args.sample_rate, args.threshold, args.simulate,
                         window is not None) as probe:
            probe.stopbits = args.stopbits
            print(f"  Saleae    {probe.model} · "
                  + ", ".join(f"{i}={n}" for i, n in channels.items()))
            print("  Logic 2   " + ("a la dreta, gravant en directe amb els analitzadors"
                                    if window is not None else f"no s'obre: {why}"))
            with closing(StepVerifier(probe, None, folder, args.parity, args.stopbits,
                                      args.de_active_low, args.saleae_chunk,
                                      args.keep_captures, window)) as verifier:
                yield verifier
    except (ValueError, ProbeError) as exc:
        sys.exit(f"[Saleae] {exc}")


def _run_injecta(args: argparse.Namespace) -> None:
    """La central envia i el Saleae mira si surt igual al driver de l'altra banda."""
    from .generate import DEFAULT_BAUDS, Keys, _mark
    from .inject import conclusion, run, table
    from .inject_report import HourlyReport
    from .notify import build_notifier

    base = os.path.join(args.outdir, f"injecta_{args.label or 'conv'}_{_stamp()}")
    os.makedirs(args.outdir, exist_ok=True)
    bauds = list(dict.fromkeys(args.bauds or DEFAULT_BAUDS))
    print("\n=== INJECTA === el mateix a les dues bandes del mediaconverter? · "
          + ", ".join(str(b) for b in bauds) + " bps")
    print(f"  central   {args.port}")
    notifier = build_notifier(args) if args.manual and args.report_every > 0 else None
    report = None
    if notifier is not None:
        report = HourlyReport(notifier, args.label or "injecta", args.report_every * 60)
        print(f"  Telegram  un report d'aquí a un minut i després cada {args.report_every:g} min")
    elif args.manual:
        print("  Telegram  sense reports (rs485-labtest notify-setup per activar-los)")
    with _saleae_verifier(args, base + "_saleae") as verifier:
        results = run(lambda b: open_port(args.port, b, args.parity, args.stopbits), verifier,
                      bauds, args.seconds, base + "_saleae", args.parity, args.stopbits,
                      args.de_active_low, print, _mark, keys=Keys() if args.manual else None,
                      report=report)
    if report is not None:
        report.close()
    text = [*table(results), "", *conclusion(results)]
    with open(base + ".md", "w", encoding="utf-8") as f:
        f.write("\n".join(["# El mediaconverter passa bé el senyal?", "",
                           f"- **Central:** {args.port}",
                           "- **Puntes:** " + ", ".join(args.ch), "", *text, ""]))
    with open(base + ".json", "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2)
    print("\n=== RESULTAT ===")
    print("\n".join(text))
    print(f"\nInforme: {base}.md")
    good = bool(results) and all(not r["error"] and r["conv_ok"] and r["pc_ok"] is not False
                                 for r in results)
    sys.exit(0 if good else 1)


def _run_genera(args: argparse.Namespace) -> None:
    """Comunicacio sostinguda a cada velocitat, amb el panell del Saleae al davant."""
    import copy

    from .generate import DEFAULT_BAUDS, Keys, conclusion, generate, table

    inst = INSTALLS[args.install]
    args.parity = args.parity or inst.parity
    args.stopbits = args.stopbits or inst.stopbits
    bauds = list(dict.fromkeys(args.bauds or DEFAULT_BAUDS))
    names = dict(enumerate(_bus_ports(args.port, args.slave_ports), 1))
    label = args.label or "genera"
    base = os.path.join(args.outdir, f"genera_{label}_{_stamp()}")
    os.makedirs(args.outdir, exist_ok=True)

    print("\n=== GENERADOR === "
          + ("canvi a mà: " if args.manual else f"{args.seconds:g} s a cada velocitat: ")
          + ", ".join(str(b) for b in bauds) + " bps"
          + (" · sense final (Ctrl-C per aturar)" if args.loop and not args.manual else ""))
    print(f"  central   {args.port}")
    for a, p in names.items():
        print(f"  modul {a:>2}  {p}")

    @contextmanager
    def session(baud: int) -> Iterator[BusMaster]:
        s = copy.copy(args)
        s.baud = baud
        with _bus_session(s, names, 0) as (master, _slaves):
            yield master

    with _saleae_verifier(args, base + "_saleae") as verifier:
        rows = generate(session, bauds, args.seconds, inst, verifier, args.loop,
                        keys=Keys() if args.manual else None)

    lines = [*table(rows, names), "", *conclusion(rows)]
    with open(base + ".md", "w", encoding="utf-8") as f:
        f.write("\n".join([f"# Generador: {label}", "",
                           f"- **Central:** {args.port}",
                           *(f"- **Mòdul {a}:** {p}" for a, p in names.items()),
                           "- **Temps a cada velocitat:** "
                           + ("a mà" if args.manual else f"{args.seconds:g} s"), "",
                           *lines, ""]))
    print("\n=== RESULTAT ===")
    print("\n".join(lines))
    print(f"\nInforme: {base}.md")


def _run_bus(args: argparse.Namespace) -> None:
    """Una central i N moduls en aquest PC: simula, empeny i informa."""
    import random

    from .notify import build_notifier

    inst = INSTALLS[args.install]
    args.baud = args.baud or inst.baud
    args.parity = args.parity or inst.parity
    args.stopbits = args.stopbits or inst.stopbits
    seed = random.randrange(2**31) if args.seed is None else args.seed
    names = dict(enumerate(_bus_ports(args.port, args.slave_ports), 1))
    fmt = f"8{args.parity}{args.stopbits:g}"
    label = args.label or f"bus_{args.install}"
    max_laps = None if getattr(args, "loop", False) else max(1, getattr(args, "laps", 1))
    looping = max_laps != 1
    notifier = build_notifier(args)

    def meta_for(lap_label: str) -> dict[str, Any]:
        return dict(kind="bus", script_version=__version__, timestamp_utc=_stamp(),
                    label=lap_label, install=args.install, port=args.port,
                    nodes={str(a): p for a, p in names.items()},
                    baud=args.baud, format=fmt, seed=seed, max_baud=args.max_baud,
                    nominal=args.nominal, duration=args.duration, soak=args.soak,
                    max_fer=args.max_fer, break_fer=args.break_fer,
                    operator_notes=args.notes, **_env_meta())

    print(f"\n=== ESTRES DE BUS === {inst.title} · {args.baud} bps {fmt} · seed {seed}")
    print(f"  central   {args.port}")
    for a, p in names.items():
        print(f"  modul {a:>2}  {p}")
    if looping:
        print("  voltes    " + ("sense final (Ctrl-C per aturar)" if max_laps is None
                               else str(max_laps))
              + f" · informe cada {args.report_min:g} min")
        if notifier is None:
            print("  AVIS: Telegram no esta configurat; els informes nomes quedaran "
                  "en aquest terminal i als fitxers (rs485-labtest notify-setup)")

    os.makedirs(args.outdir, exist_ok=True)
    laps_path = os.path.join(args.outdir, f"rs485bus_{label}_{_stamp()}_voltes.jsonl")
    stats = LoopStats(label, inst.title, names)
    doc: dict[str, Any] | None = None
    dead: list[int] = []
    # el Saleae es tanca l'ultim, tambe si falla obrir els ports
    with _saleae_verifier(args, laps_path[:-len("_voltes.jsonl")] + "_saleae") as verifier, \
            _bus_session(args, names, seed) as (master, slaves):
        if verifier is not None:
            verifier.master = master
        opts = Options(nominal_s=args.nominal, step_s=args.duration,
                       soak_s=args.soak, max_baud=args.max_baud,
                       max_fer=args.max_fer, break_fer=args.break_fer)
        view = make_view("plain" if args.quiet else args.live)
        say: Callable[[str], None] = print if view is None else view.say
        emit = None if view is None else view.emit
        if view is not None:
            view.emit("start", title=f"{inst.title} · {args.baud} bps {fmt}",
                      label=label, baud=args.baud,
                      nodes={str(a): p for a, p in names.items()})

        def run_lap(n: int) -> dict[str, Any]:
            nonlocal doc
            if looping:
                say(f"\n========== VOLTA {n} ==========")
                if emit is not None:
                    emit("lap", n=n)
            doc = BusStress(master, names, inst, opts, say=say, emit=emit,
                            verify=verifier).run()
            return doc

        def save_lap(summary: dict[str, Any], lap_doc: dict[str, Any]) -> None:
            with open(laps_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(summary) + "\n")
            # informe complet de la primera volta i de les que fallen
            if summary["lap"] == 1 or (not summary["ok"]
                                       and stats.failed <= MAX_FAILED_REPORTS):
                write_bus_report(lap_doc, meta_for(f"{label}_volta{summary['lap']}"),
                                 inst, args.outdir)

        def send(text: str) -> None:
            say(text)
            if emit is not None:
                emit("info", text=text.splitlines()[0])
            if notifier is not None:
                notifier.send(text)

        try:
            if not looping:
                run_lap(1)
            else:
                if notifier is not None:
                    notifier.send(
                        f"🚀 rs485-labtest — {label}: estres de bus a voltes, "
                        f"{inst.title} amb {len(names)} moduls. "
                        f"Informe cada {args.report_min:g} min.")
                try:
                    run_loop(run_lap, stats, report_s=args.report_min * 60,
                             send=send, say=say, save_lap=save_lap,
                             max_laps=max_laps)
                except Exception as exc:
                    send(f"💥 rs485-labtest — {label}: aturat per un error a la "
                         f"volta {stats.laps + 1}: {exc}")
                    raise
        finally:
            if view is not None:
                view.close()
        if doc is not None and not doc["aborted"]:
            dead = [a for a, proc in slaves.items() if proc.poll() is not None]
    assert doc is not None

    if looping:
        text = stats.report(final=True)
        if dead:
            text += f"\nEl proces dels moduls {dead} ha mort: adaptador desconnectat?"
        base = laps_path[:-len("_voltes.jsonl")]
        with open(base + "_resum.md", "w", encoding="utf-8") as f:
            f.write(f"# Estres de bus a voltes: {label}\n\n```\n{text}\n```\n")
        print("\n=== RESULTAT ===")
        print(text)
        print(f"\nVoltes: {laps_path}\nResum:  {base}_resum.md")
        if notifier is not None:
            notifier.send(text)
        sys.exit(1 if stats.failed or dead else 0)

    base = write_bus_report(doc, meta_for(label), inst, args.outdir)
    lines = [ln.replace("**", "") for ln in summary_lines(doc, inst)]
    if dead:
        lines.append(f"El proces dels moduls {dead} ha mort: adaptador desconnectat?")
    print("\n=== RESULTAT ===")
    for ln in lines:
        print(f"  {ln}")
    print(f"\nInforme: {base}.md  (i .json)")
    if notifier is not None:
        notifier.send("\n".join([f"🚌 rs485-labtest — {label}: estres de bus",
                                 *lines, f"Informe: {os.path.basename(base)}.md"]))
    sys.exit(1 if dead else exit_code(doc))


def _resolve_interface(args: argparse.Namespace) -> None:
    """``--wires`` (alias antic) mana nomes si s'ha donat explicitament."""
    if getattr(args, "wires", None) is not None:
        args.interface = interface_for_wires(args.wires)


def _validate_tests(args: argparse.Namespace) -> None:
    tests = getattr(args, "tests", None)
    if not tests:
        return
    bad = unknown_tests(tests)
    if bad:
        sys.exit(f"[tests] noms desconeguts: {', '.join(bad)}\n"
                 f"  valids: {', '.join(TEST_ORDER)}")
    iface = getattr(args, "interface", DEFAULT_INTERFACE)
    duplex = interface_duplex(iface)
    wrong = sorted(set(tests) &
                   (FULL_DUPLEX_ONLY if duplex == "half" else HALF_DUPLEX_ONLY))
    if wrong:
        need = "full-duplex" if duplex == "half" else "half-duplex"
        sys.exit(f"[tests] {', '.join(wrong)} nomes te sentit en {need}; "
                 f"has demanat --interface {iface} ({duplex}-duplex)")


def _dispatch(args: argparse.Namespace) -> None:
    if args.mode == "bus":
        _run_bus(args)
    elif args.mode == "sonda":
        _run_sonda(args)
    elif args.mode == "genera":
        _run_genera(args)
    elif args.mode == "injecta":
        if not args.ch:
            sys.exit("[injecta] falta dir on van les puntes, p.ex.  --ch 4=M1.DI 7=M1.DE "
                     "3=C.RO")
        _run_injecta(args)
    elif args.mode == "slave" and getattr(args, "addr", None) is not None:
        if not 1 <= args.addr <= 254:               # 255 es la difusio
            sys.exit("[slave] --addr ha d'estar entre 1 i 254")
        run_bus_slave(args.port, args.baud, args.addr, args.parity, args.stopbits)
    elif args.mode == "slave":
        run_slave(args.port, args.baud, args.parity, args.stopbits,
                  turnaround_us=args.turnaround_us)
    elif args.mode == "battery":
        args.bauds = list(dict.fromkeys(args.bauds))   # dedupe, conserva ordre
        _resolve_interface(args)
        _validate_tests(args)
        run_battery(args)
    elif args.mode == "duo":
        args.bauds = list(dict.fromkeys(args.bauds))
        _resolve_interface(args)
        _validate_tests(args)
        _run_duo(args)
    elif args.mode == "margin":
        _run_margin(args)
    elif args.mode == "compare":
        _run_compare(args)
    elif args.mode == "cobre-fibra":
        args.bauds = list(dict.fromkeys(args.bauds))
        _resolve_interface(args)
        _validate_tests(args)
        _run_cobre_fibra(args)
    else:
        ser = open_port(args.port, args.baud, args.parity, args.stopbits)
        eng = TestEngine(ser, seed=0)
        res = eng.run_traffic_test("manual", args.pattern, args.size,
                                   args.gap, args.duration,
                                   timeout=args.timeout, collide=args.collide)
        v, reasons = verdict(res, 0.0, 0.0)
        res["lat"] = lat_stats(res.pop("latencies_ms"))
        print(json.dumps(dict(res, verdict=v, reasons=reasons), indent=2))
        ser.close()


def _notify_test() -> None:
    """Envia un missatge de prova; si falta el chat_id, ajuda a trobar-lo."""

    from .notify import (
        ENV_CHAT,
        ENV_TOKEN,
        TelegramNotifier,
        discover_chat_ids,
        settings,
    )

    token = settings().get(ENV_TOKEN)
    chat = settings().get(ENV_CHAT)
    if not token:
        sys.exit("Telegram no esta configurat en aquest equip per a aquest usuari.\n"
                 "  Configura'l amb:  rs485-labtest notify-setup")
    if not chat:
        print(f"falta {ENV_CHAT}. Buscant chats que hagin escrit al bot…")
        ids = discover_chat_ids(token)
        if ids:
            for cid, name in ids:
                print(f"  chat_id={cid}  ({name})")
            print(f"Exporta {ENV_CHAT} amb un o diversos d'aquests "
                  f"(separats per coma) i torna a provar.")
        else:
            print("Cap. Escriu /start al bot des del teu Telegram i reintenta.")
        sys.exit(1)

    notifier = TelegramNotifier(token, chat)
    print(f"Provant {len(notifier.chat_ids)} destinatari(s)…")
    all_ok = True
    for cid in notifier.chat_ids:
        ok = notifier._send_one(
            cid, "🔔 rs485-labtest: prova de notificació correcta.")
        print(f"  chat_id={cid}: {'enviat ✓' if ok else 'FALLIT ✗'}")
        all_ok = all_ok and ok
    if all_ok:
        print("Tot correcte (mira els Telegram).")
    else:
        sys.exit("Algun destinatari ha fallat. Comprova que cadascu hagi "
                 "premut Start al bot i que el seu chat_id sigui correcte.")


def _notify_setup() -> None:
    """Demana token i chat_id, ho prova i ho desa per a aquest usuari."""
    import getpass

    from .notify import (
        ENV_CHAT,
        ENV_TOKEN,
        TelegramNotifier,
        discover_chat_ids,
        save_config,
        settings,
    )

    current = settings()
    print("Configuracio de Telegram per a aquest usuari.\n"
          "El token te'l dona @BotFather (/mybots -> el teu bot -> API Token).\n"
          "Mentre l'enganxes no es veu res: es normal.")
    keep = " (Enter = conservar l'actual)" if current.get(ENV_TOKEN) else ""
    token = getpass.getpass(f"Token del bot{keep}: ").strip() or current.get(ENV_TOKEN, "")
    if not token:
        sys.exit("Cal un token. No s'ha desat res.")

    found = discover_chat_ids(token)
    for cid, name in found:
        print(f"  chat_id={cid}  ({name})")
    default = current.get(ENV_CHAT) or ",".join(cid for cid, _ in found)
    if not found and not default:
        print("No he trobat cap xat: obre el bot al Telegram, prem Start i escriu-li "
              "qualsevol cosa.")
    chat = input("chat_id a avisar (diversos separats per coma)"
                 + (f" [{default}]" if default else "") + ": ").strip() or default
    if not chat:
        sys.exit("Cal almenys un chat_id. No s'ha desat res.")

    if not TelegramNotifier(token, chat).send(
            "🔔 rs485-labtest: Telegram configurat en aquest equip."):
        sys.exit("No s'ha pogut enviar el missatge de prova: revisa el token i que "
                 "cada destinatari hagi premut Start al bot. No s'ha desat res.")
    path = save_config(token, chat)
    print(f"Missatge de prova enviat. Desat a {path} (nomes el pot llegir el teu "
          f"usuari).")


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)

    level = logging.INFO
    if getattr(args, "verbose", False):
        level = logging.DEBUG
    elif getattr(args, "quiet", False):
        level = logging.WARNING
    logging.basicConfig(level=level, format="%(message)s")

    if args.mode == "notify-test":
        _notify_test()
        return
    if args.mode == "notify-setup":
        _notify_setup()
        return

    if args.mode == "wizard":
        from .wizard import run_wizard
        _, args = run_wizard()

    try:
        _dispatch(args)
    except BaudNotSupported as exc:
        sys.exit(f"[baud] {exc}")
    except PortUnavailable as exc:
        sys.exit(f"[port] {exc}")


if __name__ == "__main__":  # pragma: no cover
    main()
