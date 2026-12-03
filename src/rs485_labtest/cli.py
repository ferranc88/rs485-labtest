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
from typing import Any

from . import __version__
from .battery import lat_stats, run_battery, verdict
from .catalog import FULL_DUPLEX_ONLY, HALF_DUPLEX_ONLY, TEST_ORDER, unknown_tests
from .engine import TestEngine
from .interfaces import (
    DEFAULT_INTERFACE,
    INTERFACES,
    interface_duplex,
    interface_for_wires,
)
from .slave import run_slave
from .transport import BaudNotSupported, PortUnavailable, open_port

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

    sub.add_parser("wizard", help="assistent interactiu: et pregunta i llança")
    sub.add_parser("notify-test", help="prova la config de notificacions Telegram")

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
    cmd = [sys.executable, "-m", "rs485_labtest", "slave",
           "--port", args.slave_port, "--baud", str(args.baud),
           "--parity", args.parity, "--stopbits", str(args.stopbits)]
    log.info("[duo] arrencant slave a %s ...", args.slave_port)
    slave = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                             stderr=subprocess.PIPE)
    time.sleep(1.0)
    if slave.poll() is not None:
        err = slave.stderr.read() if slave.stderr is not None else b""
        sys.exit(f"[duo] el slave ha mort en arrencar:\n{err.decode(errors='replace').strip()}")
    return slave


def _stop_slave(slave: subprocess.Popen[bytes]) -> None:
    slave.terminate()
    try:
        slave.wait(timeout=3)
    except subprocess.TimeoutExpired:
        slave.kill()
    log.info("[duo] slave aturat")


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
    if args.mode == "slave":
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
    import os

    from .notify import ENV_CHAT, ENV_TOKEN, TelegramNotifier, discover_chat_ids

    token = os.environ.get(ENV_TOKEN)
    chat = os.environ.get(ENV_CHAT)
    if not token:
        sys.exit(f"falta {ENV_TOKEN} (te'l dona @BotFather a Telegram)")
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
