"""Proves guiades de fibra: perdua de llum i reinici del convertidor.

Son fenomens que nomes es poden provocar amb una accio fisica de l'operador
(desconnectar la fibra, tallar l'alimentacio). L'eina guia pas a pas: per a
cada fase demana l'accio, mesura el bus RS-485 mentre passa i ho jutja.

Que se li demana a un mediaconverter ben fet:

- amb la fibra desconnectada, el senyal NO ha d'arribar a l'altre extrem
  (si arriba, la fibra no es al cami: hi ha un pont de coure o un cablejat
  equivocat) i el bus de coure ha de quedar MUT (sense brossa);
- en tallar i en restablir la llum o l'alimentacio, cap byte espuri;
- en tornar, recuperar-se sol en un temps raonable i tornar a anar net.

La interaccio (``ask``/``say``) s'injecta: la CLI hi posa ``input()`` i
``print()``, i els tests hi posen funcions que simulen l'operador.
"""

from __future__ import annotations

from typing import Any, Callable

from .battery import lat_stats
from .engine import TestEngine

Ask = Callable[[str], None]   # mostra una instruccio i espera que l'operador confirmi
Say = Callable[[str], None]


def _result(name: str, baud: int, reasons: list[str], **kw: Any) -> dict[str, Any]:
    res: dict[str, Any] = dict(name=name, baud=baud, tx=0, ok=0, crc_err=0,
                               mismatch=0, seq_err=0, timeout=0, junk_bytes=0,
                               guided=True, lat={})
    res.update(kw)
    res["verdict"] = "FAIL" if reasons else "PASS"
    res["reasons"] = reasons
    return res


def _silence(eng: TestEngine, name: str, seconds: float, what: str) -> dict[str, Any]:
    """Escolta el bus mentre passa l'accio: qualsevol byte es brossa."""
    idle = eng.run_idle_monitor(name, seconds)
    raw = idle["raw_bytes"]
    reasons = [f"{raw}B al bus {what}"] if raw else []
    return _result(name, eng.ser.baudrate, reasons, duration_s=seconds,
                   raw_bytes=raw, junk_bytes=raw)


def _recovery(eng: TestEngine, name: str, max_s: float,
              traffic_s: float) -> dict[str, Any]:
    """Temps fins que el link torna a respondre + una rafega curta neta."""
    baud = eng.ser.baudrate
    t = eng.ping_until_ok(max_s)
    if t is None:
        return _result(name, baud, [f"no s'ha recuperat en {max_s:g} s"],
                       recovery_s=None)
    tr = eng.run_traffic_test(name, "random", 32, 0, traffic_s)
    errs = tr["crc_err"] + tr["mismatch"] + tr["seq_err"] + tr["timeout"]
    reasons = []
    if tr["tx"] == 0:
        reasons.append("cap trama despres de recuperar")
    elif errs:
        reasons.append(f"FER {100 * errs / tr['tx']:.4f}% despres de recuperar")
    if tr["junk_bytes"]:
        reasons.append(f"{tr['junk_bytes']}B de brossa despres de recuperar")
    return _result(name, baud, reasons, tx=tr["tx"], ok=tr["ok"],
                   crc_err=tr["crc_err"], mismatch=tr["mismatch"],
                   seq_err=tr["seq_err"], timeout=tr["timeout"],
                   junk_bytes=tr["junk_bytes"], recovery_s=round(t, 2),
                   lat=lat_stats(tr["latencies_ms"]))


def run_fiber_events(eng: TestEngine, ask: Ask, say: Say, *,
                     window_s: float = 15.0, cut_s: float = 10.0,
                     recovery_s: float = 60.0, traffic_s: float = 5.0,
                     include_power: bool = True,
                     results: list[dict[str, Any]] | None = None
                     ) -> list[dict[str, Any]]:
    """Sequencia guiada completa. Retorna resultats amb format de bateria.

    Si es passa ``results``, s'hi van afegint a mesura que es mesuren: aixi un
    Ctrl-C a mitges conserva el que ja s'ha fet per a l'informe parcial.
    """
    if results is None:
        results = []
    baud = eng.ser.baudrate

    # 0) punt de partida: si el link no va d'entrada, res del que segueix te sentit
    ok, tries = eng.sanity_ping(tries=3)
    pre = _result("pre_check", baud,
                  [] if ok == tries else [f"el link no respon abans de comencar ({ok}/{tries})"],
                  tx=tries, ok=ok, timeout=tries - ok)
    results.append(pre)
    if pre["verdict"] == "FAIL":
        say("El link no funciona d'entrada: revisa el muntatge abans de continuar.")
        return results

    # A) tall de fibra
    say("\n--- A. Perdua de llum (fibra desconnectada) ---")
    ask(f"Prem Enter i, dins dels propers {window_s:g} s, DESCONNECTA la fibra "
        f"(els dos sentits).")
    results.append(_silence(eng, "fiber_cut_glitch", window_s,
                            "mentre es desconnectava la fibra"))
    ask("Comprova que la fibra esta desconnectada i prem Enter.")
    ok, tries = eng.sanity_ping(tries=3)
    results.append(_result(
        "fiber_cut_isolates", baud,
        [f"{ok}/{tries} pings responen amb la fibra desconnectada: la fibra NO "
         f"es al cami del senyal (pont de coure o cablejat equivocat)"] if ok else [],
        tx=tries, ok=ok))
    results.append(_silence(eng, "fiber_cut_silent", cut_s,
                            "amb la fibra desconnectada: el convertidor injecta brossa"))

    # B) reconnexio
    say("\n--- B. Restabliment de la llum ---")
    ask(f"Prem Enter i, dins dels propers {window_s:g} s, RECONNECTA la fibra.")
    results.append(_silence(eng, "fiber_reconnect_glitch", window_s,
                            "en reconnectar la fibra"))
    results.append(_recovery(eng, "fiber_recovery", recovery_s, traffic_s))

    if not include_power:
        return results

    # C) reinici del convertidor
    say("\n--- C. Reinici del convertidor (alimentacio) ---")
    ask(f"Prem Enter i, dins dels propers {window_s:g} s, APAGA el convertidor "
        f"que vulguis provar.")
    results.append(_silence(eng, "power_off_glitch", window_s,
                            "en apagar el convertidor (o bus sense bias)"))
    ask(f"Prem Enter i, dins dels propers {window_s:g} s, torna a ENGEGAR el "
        f"convertidor.")
    results.append(_silence(eng, "power_on_glitch", window_s,
                            "mentre arrencava el convertidor"))
    results.append(_recovery(eng, "power_recovery", recovery_s, traffic_s))
    return results
