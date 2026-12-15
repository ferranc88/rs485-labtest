"""Comparacio de dues corrides: referencia (cobre) contra DUT (fibra).

Metodologia diferencial: el mateix banc i la mateixa bateria, canviant nomes
el medi. El que passa en cobre i falla en fibra es atribuible als
mediaconverters; el que falla als dos es del banc. Les diferencies de
latencia i de marge de baud mesuren el que AFEGEIX el convertidor.

Accepta informes de bateria (``battery``/``duo``), de ``margin`` o de ``bus``;
no es poden barrejar.
"""

from __future__ import annotations

import json
import statistics
from typing import Any

# Si difereixen, la comparacio no es justa (la seed no: nomes canvia el payload)
FAIR_BATTERY = ("script_version", "profile", "base_baud", "interface", "parity", "stopbits")
FAIR_MARGIN = ("baud", "step", "size", "duration", "max_fer")
FAIR_BUS = ("script_version", "install", "baud", "format", "nodes", "max_baud",
            "nominal", "duration", "soak", "max_fer", "break_fer")
_OK = ("PASS", "INFO")


def load_report(path: str) -> dict[str, Any]:
    with open(path, encoding="utf-8") as f:
        doc: dict[str, Any] = json.load(f)
    return doc


def report_kind(doc: dict[str, Any]) -> str:
    """``battery``, ``margin`` o ``bus`` segons l'estructura de l'informe."""
    if doc.get("meta", {}).get("kind") == "bus":
        return "bus"
    if doc.get("meta", {}).get("kind") == "margin" or "margins" in doc:
        return "margin"
    if "results" in doc:
        return "battery"
    raise ValueError("format d'informe desconegut (ni bateria, ni margin, ni bus)")


# ------------------------------------------------------------------ utilitats
def _fer(r: dict[str, Any]) -> float | None:
    tx = r.get("tx", 0)
    if not tx:
        return None
    errs = (r.get("crc_err", 0) + r.get("mismatch", 0)
            + r.get("seq_err", 0) + r.get("timeout", 0))
    return float(errs) / tx


def _junk(r: dict[str, Any]) -> int:
    return int(r.get("junk_bytes", r.get("raw_bytes", 0)) or 0)


def _p50(r: dict[str, Any]) -> float | None:
    v = (r.get("lat") or {}).get("p50")
    return None if v is None else float(v)


def _pct(x: float | None) -> str:
    return "-" if x is None else f"{100 * x:.4f}%"


def _ms(x: float | None) -> str:
    return "-" if x is None else f"{x:.3f}"


def _status(vb: str | None, vd: str | None) -> str:
    if vb is None:
        return "nomes fibra"
    if vd is None:
        return "nomes cobre"
    if vb in _OK and vd == "FAIL":
        return "**REGRESSIO**"
    if vb == "FAIL" and vd in _OK:
        return "millora"
    return "igual"


def _fairness(mb: dict[str, Any], md: dict[str, Any], keys: tuple[str, ...]) -> list[str]:
    return [f"`{k}`: {mb.get(k)!r} vs {md.get(k)!r}" for k in keys
            if mb.get(k) != md.get(k)]


# ------------------------------------------------------------------ bateria
def compare_battery(base: dict[str, Any], dut: dict[str, Any],
                    base_name: str, dut_name: str) -> tuple[str, int]:
    mb, md = base.get("meta", {}), dut.get("meta", {})
    out = [f"# Comparacio: {base_name} (referencia) vs {dut_name}", "",
           f"- **Referencia:** {mb.get('label', '?')} · {mb.get('timestamp_utc', '?')}",
           f"- **DUT:** {md.get('label', '?')} · {md.get('timestamp_utc', '?')}", ""]

    unfair = _fairness(mb, md, FAIR_BATTERY)
    if unfair:
        out += ["> ⚠️ **Les corrides no son del tot comparables:** "
                + "; ".join(unfair), ""]

    rb = {r["name"]: r for r in base.get("results", [])}
    rd = {r["name"]: r for r in dut.get("results", [])}
    names = list(rb) + [n for n in rd if n not in rb]

    out += ["| Test | Ref. | DUT | Estat | FER ref → DUT | Junk ref → DUT "
            "| p50 ref → DUT (ms) | Δp50 |",
            "|---|---|---|---|---|---|---|---|"]
    regressions: list[str] = []
    improvements = 0
    deltas: list[float] = []
    for n in names:
        b, d = rb.get(n), rd.get(n)
        vb = b.get("verdict") if b else None
        vd = d.get("verdict") if d else None
        st = _status(vb, vd)
        if st == "**REGRESSIO**":
            regressions.append(n)
        elif st == "millora":
            improvements += 1
        pb = _p50(b) if b else None
        pd = _p50(d) if d else None
        delta = "-"
        if pb is not None and pd is not None:
            deltas.append(pd - pb)
            delta = f"{pd - pb:+.3f}"
        out.append(
            f"| {n} | {vb or '-'} | {vd or '-'} | {st} "
            f"| {_pct(_fer(b)) if b else '-'} → {_pct(_fer(d)) if d else '-'} "
            f"| {_junk(b) if b else '-'} → {_junk(d) if d else '-'} "
            f"| {_ms(pb)} → {_ms(pd)} | {delta} |")

    out += ["", "## Resum", ""]
    out.append(f"- **Regressions** (passen a la referencia i fallen al DUT): "
               f"**{len(regressions)}**")
    out.append(f"- Millores: {improvements}")
    if deltas:
        med = statistics.median(deltas)
        out.append(f"- **Retard afegit** (mediana de Δp50, anada i tornada): "
                   f"**{med:+.3f} ms** — uns {med / 2:+.3f} ms per sentit. "
                   f"Es el que afegeixen els convertidors + la fibra.")
    if mb.get("seed") != md.get("seed"):
        out.append("- (seeds diferents: els payloads aleatoris no son identics; "
                   "no afecta la comparacio)")

    if regressions:
        out += ["", "## Regressions (atribuibles al medi del DUT)", ""]
        for n in regressions:
            for reason in (rd[n].get("reasons") or ["veure informe"]):
                out.append(f"- **{n}**: {reason}")
    else:
        out += ["", "Cap test que passi a la referencia falla al DUT."]
    out.append("")
    return "\n".join(out), len(regressions)


# ------------------------------------------------------------------ margin
def compare_margin(base: dict[str, Any], dut: dict[str, Any],
                   base_name: str, dut_name: str,
                   hard_pct: float = 1.0, recommended_pct: float = 2.0
                   ) -> tuple[str, int]:
    mb, md = base.get("meta", {}), dut.get("meta", {})
    out = [f"# Comparacio de marge de baud: {base_name} vs {dut_name}", "",
           f"- **Baud central:** {mb.get('baud', '?')} (ref.) · {md.get('baud', '?')} (DUT)", ""]
    unfair = _fairness(mb, md, FAIR_MARGIN)
    if unfair:
        out += ["> ⚠️ **Les corrides no son del tot comparables:** "
                + "; ".join(unfair), ""]

    out += ["| Direccio | Referencia | DUT | Δ (punts) | Nota |",
            "|---|---|---|---|---|"]
    regressions = 0
    losses: list[float] = []
    for key in ("+", "-"):
        b = base.get("margins", {}).get(key, {})
        d = dut.get("margins", {}).get(key, {})
        mbv, mdv = b.get("margin_pct"), d.get("margin_pct")
        note = []
        if d.get("ceiling"):
            note.append("DUT limitat pel sostre de l'adaptador")
        delta = "-"
        if mbv is not None and mdv is not None:
            loss = abs(mbv) - abs(mdv)
            losses.append(loss)
            delta = f"{-loss:+.2f}"
            if abs(mdv) < hard_pct <= abs(mbv):
                regressions += 1
                note.append(f"**per sota de ±{hard_pct}%**")
            elif abs(mdv) < recommended_pct:
                note.append(f"per sota del ±{recommended_pct}% recomanat")
        out.append(f"| {key} | {mbv if mbv is not None else '-'}% "
                   f"| {mdv if mdv is not None else '-'}% | {delta} | "
                   f"{'; '.join(note) or '-'} |")

    out += ["", "## Resum", ""]
    if losses:
        avg = sum(losses) / len(losses)
        out.append(f"- El DUT **consumeix de mitjana {avg:.2f} punts** del "
                   f"pressupost de temps respecte de la referencia "
                   f"(distorsio d'amplada de pols + jitter del convertidor).")
    out.append(f"- Direccions que cauen per sota del criteri dur ±{hard_pct}%: "
               f"**{regressions}**")
    out.append("")
    return "\n".join(out), regressions


# ------------------------------------------------------------------ bus
def compare_bus(base: dict[str, Any], dut: dict[str, Any],
                base_name: str, dut_name: str) -> tuple[str, int]:
    """Limits del mateix bus en dos medis. Regressio = el DUT en te un de pitjor."""
    out = [f"# Comparacio de bus: {base_name} (referencia) vs {dut_name}", ""]
    unfair = _fairness(base["meta"], dut["meta"], FAIR_BUS)
    if unfair:
        out += ["> ⚠️ **Les corrides no son del tot comparables:** "
                + "; ".join(unfair), ""]

    def nominal_ok(d: dict[str, Any]) -> float | None:
        return None if d["nominal"] is None else float(d["nominal"]["state"] == "net")

    def ramp(key: str) -> Any:
        return lambda d: d["ramps"].get(key, {}).get("clean")

    def sustained(d: dict[str, Any]) -> float | None:
        s = d["sustained"]
        return s["baud"] if s and s["state"] == "net" and not s["interrupted"] else None

    def latency(d: dict[str, Any]) -> float | None:
        return None if d["nominal"] is None else d["nominal"]["lat"].get("p50")

    # (titol, valor, unitat, mes gran es millor, tolerancia relativa)
    rows: list[tuple[str, Any, str, bool, float]] = [
        ("Instal.lacio nominal neta", nominal_ok, "", True, 0.0),
        ("Pausa minima neta", ramp("pausa"), "ms", False, 0.0),
        ("Trama maxima neta", ramp("mida"), "B", True, 0.0),
        ("Velocitat maxima neta", ramp("velocitat"), "bps", True, 0.05),
        ("Velocitat sostinguda", sustained, "bps", True, 0.05),
    ]
    out += ["| Limit | Referencia | DUT | Estat |", "|---|---|---|---|"]
    regressions = 0

    def show(v: float | None, unit: str) -> str:
        if not unit:
            return "si" if v else "no"
        return "cap" if v is None else f"{v:.0f} bps" if unit == "bps" else f"{v:g} {unit}"

    for title, get, unit, higher, tol in rows:
        b, d = get(base), get(dut)
        if b is None and d is None:
            state = "-"
        elif b is None or d is None:
            state = "**REGRESSIO**" if d is None else "millora"
        else:
            gain = (d - b) if higher else (b - d)
            state = ("igual" if abs(gain) <= tol * abs(b)
                     else "millora" if gain > 0 else "**REGRESSIO**")
        regressions += state == "**REGRESSIO**"
        out.append(f"| {title} | {show(b, unit)} | {show(d, unit)} | {state} |")

    lb, ld = latency(base), latency(dut)
    if lb is not None and ld is not None:
        out += ["", f"- **Retard afegit** a la instal.lacio nominal (p50, anada i "
                    f"tornada): **{ld - lb:+.3f} ms**"]
    out += ["", f"- Limits que empitjoren respecte de la referencia: **{regressions}**", ""]
    return "\n".join(out), regressions


def compare_reports(base: dict[str, Any], dut: dict[str, Any],
                    base_name: str = "referencia",
                    dut_name: str = "DUT") -> tuple[str, int]:
    """Compara dos informes del mateix tipus. Retorna (markdown, regressions)."""
    kb, kd = report_kind(base), report_kind(dut)
    if kb != kd:
        raise ValueError(f"no es poden comparar informes de tipus diferent "
                         f"({kb} vs {kd})")
    if kb == "bus":
        return compare_bus(base, dut, base_name, dut_name)
    if kb == "margin":
        return compare_margin(base, dut, base_name, dut_name)
    return compare_battery(base, dut, base_name, dut_name)
