"""Assistent interactiu de llançament.

Fa preguntes (mode, ports, bauds, quins tests, etiquetes, criteris) i en
treu un ``argparse.Namespace`` equivalent al que hi hauria posat la CLI, de
manera que despres es despatxa pel mateix cami que ``battery`` / ``duo`` /
``slave``.

La logica de construccio (``build_namespace``) i el parseig
(``parse_baud_list`` / ``parse_test_selection``) son purs i testejables;
``run_wizard`` nomes hi posa la interaccio (rich.prompt).
"""

from __future__ import annotations

import argparse
import json
from datetime import datetime
from pathlib import Path
from typing import Any

from .bus_stress import INSTALLS, Options
from .catalog import TEST_ORDER, describe
from .interfaces import (
    DEFAULT_INTERFACE,
    INTERFACES,
    interface_duplex,
    interface_for_wires,
)
from .transport import real_ports

_MODES = ("duo", "battery", "slave", "margin", "cobre-fibra", "bus", "sonda", "genera")
_LIVE = ("auto", "rich", "plain")
_PROFILES = ("smoke", "standard", "soak", "endurance")

# on es desen les configuracions de l'assistent (JSON: nom -> respostes)
PRESETS_PATH = Path.home() / ".config" / "rs485-labtest" / "presets.json"


def load_presets(path: Path | str | None = None) -> dict[str, dict[str, Any]]:
    """Carrega les configuracions desades; fitxer absent o corrupte = cap."""
    p = Path(path) if path is not None else PRESETS_PATH
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}
    return data if isinstance(data, dict) else {}


def save_preset(name: str, answers: dict[str, Any],
                path: Path | str | None = None) -> Path:
    """Desa (o sobreescriu) una configuracio amb el nom donat."""
    p = Path(path) if path is not None else PRESETS_PATH
    p.parent.mkdir(parents=True, exist_ok=True)
    data = load_presets(p)
    entry = {k: v for k, v in answers.items() if not k.startswith("_")}
    entry["_saved_at"] = datetime.now().isoformat(timespec="seconds")
    data[name] = entry
    p.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    return p


def preset_answers(entry: dict[str, Any]) -> dict[str, Any]:
    """Neteja les claus internes (_saved_at...) abans de reconstruir la config."""
    return {k: v for k, v in entry.items() if not k.startswith("_")}


def preset_summary(name: str, entry: dict[str, Any]) -> str:
    """Una linia descriptiva d'un preset per al llistat del wizard."""
    parts = [entry.get("mode", "?"), str(entry.get("port", "?")),
             f"{entry.get('baud', 115200)}bps", str(entry.get("profile", "-"))]
    if entry.get("mode") == "bus":
        parts[2:] = [f"{len(entry.get('slave_ports', []))} mòduls",
                     str(entry.get("install", "spc"))]
    elif entry.get("mode") == "sonda":
        parts[2:] = [f"{len(entry.get('ch', []))} puntes"]
    if entry.get("label"):
        parts.append(str(entry["label"]))
    when = entry.get("_saved_at", "")
    date = when.split("T")[0] if when else ""
    return f"{name}: " + " · ".join(parts) + (f"  ({date})" if date else "")


def parse_baud_list(text: str) -> list[int]:
    """'9600, 307200 921600' -> [9600, 307200, 921600] (dedupe, ordre conservat)."""
    out: list[int] = []
    for tok in text.replace(",", " ").split():
        v = int(tok)
        if v <= 0:
            raise ValueError(f"baud invàlid: {tok}")
        if v not in out:
            out.append(v)
    return out


def parse_test_selection(text: str) -> list[str]:
    """Accepta noms o índexs 1-based (segons TEST_ORDER) separats per coma/espai.

    '1 3 idle_monitor' -> ['sanity', 'min_frames', 'idle_monitor'].
    Retorna els noms en l'ordre canònic, sense duplicats. Llença ValueError
    amb el token dolent si algun no és vàlid.
    """
    picked: set[str] = set()
    for tok in text.replace(",", " ").split():
        if tok.isdigit():
            i = int(tok)
            if not (1 <= i <= len(TEST_ORDER)):
                raise ValueError(f"índex fora de rang: {tok}")
            picked.add(TEST_ORDER[i - 1])
        elif tok in TEST_ORDER:
            picked.add(tok)
        else:
            raise ValueError(f"test desconegut: {tok}")
    return [n for n in TEST_ORDER if n in picked]


def resolve_interface(answers: dict[str, Any]) -> str:
    """Interficie de les respostes, migrant els presets antics amb ``wires``."""
    iface = answers.get("interface")
    if iface in INTERFACES:
        return str(iface)
    if answers.get("wires") is not None:          # preset desat abans de --interface
        return interface_for_wires(int(answers["wires"]))
    return DEFAULT_INTERFACE


def build_namespace(answers: dict[str, Any]) -> tuple[str, argparse.Namespace]:
    """Construeix (mode, Namespace) a partir de les respostes de l'assistent."""
    mode = answers["mode"]
    ns = argparse.Namespace(
        mode=mode,
        port=answers["port"],
        baud=int(answers.get("baud", 115200)),
        parity=answers.get("parity", "N"),
        stopbits=float(answers.get("stopbits", 1)),
        profile=answers.get("profile", "standard"),
        stress_first=bool(answers.get("stress_first", False)),
        interface=resolve_interface(answers),
        wires=None,                    # ja resolt a interface; l'alias no aplica
        bauds=list(answers.get("bauds", []) or []),
        tests=answers.get("tests") or None,
        label=answers.get("label", ""),
        notes=answers.get("notes", ""),
        outdir=answers.get("outdir", "results"),
        seed=answers.get("seed"),
        max_fer=float(answers.get("max_fer", 0.0)),
        max_p99=float(answers.get("max_p99", 0.0)),
        baud_margin=float(answers.get("baud_margin", 1.0)),
        notify=answers.get("notify", "auto"),
        live=answers.get("live", "auto"),
        turnaround_us=int(answers.get("turnaround_us", 0)),
        verbose=False,
        quiet=False,
    )
    if mode == "duo":
        ns.slave_port = answers["slave_port"]
    elif mode == "margin":
        ns.slave_port = answers.get("slave_port")       # pot ser None (slave ja corrent)
        ns.step = float(answers.get("step", 0.25))
        ns.max_offset = float(answers.get("max_offset", 6.0))
        ns.size = int(answers.get("size", 64))
        ns.duration = float(answers.get("duration", 2.0))
        ns.refine = bool(answers.get("refine", True))
    elif mode == "cobre-fibra":
        ns.slave_port = answers["slave_port"]
        ns.margin = bool(answers.get("margin", True))
        ns.margin_step = float(answers.get("margin_step", 0.25))
        ns.margin_max = float(answers.get("margin_max", 6.0))
        ns.margin_duration = float(answers.get("margin_duration", 2.0))
    elif mode == "bus":
        o = Options()
        inst = INSTALLS[answers.get("install", "spc")]
        ns.install = answers.get("install", "spc")
        ns.slave_ports = list(answers["slave_ports"])
        ns.baud = int(answers.get("baud") or inst.baud)
        ns.parity = answers.get("parity") or inst.parity
        ns.stopbits = float(answers.get("stopbits") or inst.stopbits)
        ns.max_baud = int(answers.get("max_baud", o.max_baud))
        ns.nominal = float(answers.get("nominal", o.nominal_s))
        ns.duration = float(answers.get("duration", o.step_s))
        ns.soak = float(answers.get("soak", o.soak_s))
        ns.break_fer = float(answers.get("break_fer", o.break_fer))
        ns.loop = bool(answers.get("loop", False))
        ns.ch = list(answers.get("ch") or []) or None
        ns.sample_rate = int(answers.get("sample_rate", 25_000_000))
        ns.threshold = float(answers.get("threshold", 3.3))
        ns.de_active_low = bool(answers.get("de_active_low", False))
        ns.simulate = False
        ns.saleae_chunk = float(answers.get("saleae_chunk", 2.0))
        ns.headless = bool(answers.get("headless", False))
        ns.keep_captures = bool(answers.get("keep_captures", False))
        ns.laps = int(answers.get("laps", 1))
        ns.report_min = float(answers.get("report_min", 60.0))
    elif mode == "sonda":
        ns.ch = list(answers["ch"])
        ns.slave_ports = list(answers["slave_ports"])
        ns.install = answers.get("install", "generic")
        ns.bauds = list(answers.get("bauds") or []) or None
        ns.baud = ns.parity = ns.stopbits = None         # els de la instal.lacio
        ns.seconds = float(answers.get("seconds", 3.0))
        ns.sample_rate = int(answers.get("sample_rate", 25_000_000))
        ns.threshold = float(answers.get("threshold", 3.3))
        ns.de_active_low = bool(answers.get("de_active_low", False))
        ns.check = ns.simulate = False
        ns.logic2 = bool(answers.get("logic2", False))
        ns.replay = None
    elif mode == "genera":
        ns.slave_ports = list(answers["slave_ports"])
        ns.install = answers.get("install", "generic")
        ns.bauds = list(answers.get("bauds") or []) or None
        ns.parity = ns.stopbits = None                   # els de la instal.lacio
        ns.seconds = float(answers.get("seconds", 30.0))
        ns.manual = bool(answers.get("manual", False))
        ns.loop = bool(answers.get("loop", False))
        ns.ch = list(answers.get("ch") or []) or None
        ns.sample_rate = int(answers.get("sample_rate", 25_000_000))
        ns.threshold = float(answers.get("threshold", 3.3))
        ns.saleae_chunk = float(answers.get("saleae_chunk", 2.0))
        ns.headless = bool(answers.get("headless", False))
        ns.de_active_low = ns.simulate = ns.keep_captures = False
    return mode, ns


# --------------------------------------------------------------- interactiu
def _discover_ports() -> list[tuple[str, str]]:
    try:
        from serial.tools import list_ports
    except ImportError:  # pragma: no cover
        return []
    return [(p.device, (p.description or "").strip())
            for p in real_ports(list_ports.comports())]


def _ask_port(console: Any, prompt: str) -> str:
    from rich.prompt import Prompt

    ports = _discover_ports()
    if ports:
        console.print(f"[dim]{prompt} — ports detectats:[/]")
        for i, (dev, desc) in enumerate(ports, 1):
            console.print(f"  [cyan]{i}[/] {dev}  [dim]{desc}[/]")
        console.print("  [dim]…o escriu una ruta (recomanat /dev/serial/by-id/…)[/]")
        ans = Prompt.ask(f"[bold]{prompt}[/]")
        if ans.isdigit() and 1 <= int(ans) <= len(ports):
            return ports[int(ans) - 1][0]
        return ans
    return Prompt.ask(f"[bold]{prompt}[/] [dim](p.ex. /dev/serial/by-id/…)[/]")


def _ask_tests(console: Any) -> list[str] | None:
    from rich.prompt import Confirm, Prompt

    if Confirm.ask("Corro [bold]tots[/] els tests?", default=True):
        return None
    console.print("[dim]Tests disponibles:[/]")
    for i, name in enumerate(TEST_ORDER, 1):
        info = describe(name)
        icon = f"{info['icon']} " if info else ""
        title = info["title"] if info else ""
        console.print(f"  [cyan]{i:>2}[/] {icon}{name}  [dim]{title}[/]")
    while True:
        raw = Prompt.ask("Quins? [dim](números o noms, separats per espai)[/]")
        try:
            sel = parse_test_selection(raw)
        except ValueError as exc:
            console.print(f"[red]{exc}[/]")
            continue
        if sel:
            return sel
        console.print("[red]cap test seleccionat[/]")


def _explain(console: Any, *lines: str) -> None:  # pragma: no cover - nomes UI
    """Comentari breu abans d'una pregunta: que es i que conve respondre."""
    console.print()
    for line in lines:
        console.print(f"[dim]💬 {line}[/]")


def _ask_interface(console: Any) -> str:  # pragma: no cover - interactiu
    """Primera pregunta de totes: que anem a testejar."""
    from rich.prompt import Prompt

    console.print()
    console.print("[bold bright_white]Què anem a testejar?[/]")
    keys = list(INTERFACES)
    for i, key in enumerate(keys, 1):
        info = INTERFACES[key]
        console.print(f"  [cyan]{i}[/] {info['icon']} [bold]{key}[/] — "
                      f"{info['title']}")
        console.print(f"      [dim]{info['what']}[/]")
        console.print(f"      [dim]cablejat: {info['wiring']}[/]")
    _explain(console,
             "Determina quins tests apliquen (en half-duplex hi ha colisions; "
             "en full-duplex, carrega simultania) i com s'interpreten els "
             "errors a l'informe.")
    while True:
        raw = Prompt.ask("Interfície (número o nom)", default=DEFAULT_INTERFACE)
        if raw.isdigit() and 1 <= int(raw) <= len(keys):
            return keys[int(raw) - 1]
        if raw in INTERFACES:
            return raw
        console.print("[red]no existeix[/]")


def _ask_bus(console: Any, answers: dict[str, Any]) -> None:  # pragma: no cover
    """Preguntes propies del mode bus."""
    from rich.prompt import Confirm, FloatPrompt, IntPrompt, Prompt

    _explain(console,
             "Quina instal.lacio imitem: baud, format i pauses de partida. Despres "
             "es puja per sobre fins que peta.")
    keys = list(INSTALLS)
    for i, key in enumerate(keys, 1):
        inst = INSTALLS[key]
        console.print(f"  [cyan]{i}[/] [bold]{key}[/] — {inst.title}, {inst.baud} bps "
                      f"8{inst.parity}{inst.stopbits:g}")
    while True:
        raw = Prompt.ask("Instal·lació (número o nom)", default="spc")
        if raw.isdigit() and 1 <= int(raw) <= len(keys):
            raw = keys[int(raw) - 1]
        if raw in INSTALLS:
            break
        console.print("[red]no existeix[/]")
    answers["install"] = raw

    answers["port"] = _ask_port(console, "Port que fa de CENTRAL")
    _explain(console,
             "Un port per modul. Les adreces 1, 2, 3... les poso jo, en l'ordre en "
             "que me'ls diguis.")
    n = IntPrompt.ask("Quants mòduls (slaves) hi ha?", default=2)
    answers["slave_ports"] = [_ask_port(console, f"Port del mòdul {i}")
                              for i in range(1, n + 1)]

    _explain(console,
             "Fins on pujo la velocitat si abans no ha petat. Posa-hi el sostre dels "
             "teus adaptadors.")
    answers["max_baud"] = IntPrompt.ask("Velocitat màxima (bps)",
                                        default=Options().max_baud)
    _explain(console,
             "Estona sostinguda al limit trobat, en MINUTS (1440 = 24 h). Com mes "
             "llarga, mes fiable el resultat.")
    answers["soak"] = 60 * FloatPrompt.ask("Minuts sostinguts al límit",
                                           default=Options().soak_s / 60)
    _explain(console,
             "Sense final: en acabar torna a comencar, volta rere volta, fins que "
             "l'aturis amb Ctrl-C. Avisa per Telegram si una volta falla i envia un "
             "informe cada cert temps.")
    answers["loop"] = Confirm.ask("Sense final (donant voltes)?", default=False)
    _explain(console,
             "Amb un Saleae als pins del driver (DI, DE/RE, RO), cada esglao es captura "
             "i es comprova que el que diu el test (velocitat, pausa, trames) es el que "
             "hi ha al cable. Massa comuna i sense injectar mode comu.")
    if Confirm.ask("Verificar cada esglaó amb el Saleae?", default=False):
        answers["ch"] = _ask_channels(console, "1=C.DE 2=C.DI 3=C.RO 5=M1.DE 6=M1.DI 7=M1.RO")
    if answers["loop"]:
        answers["report_min"] = FloatPrompt.ask("Informe cada quants minuts",
                                                default=60.0)
    _explain(console,
             "Surt al nom de l'informe. Ex: BUS_coure i BUS_fibra, per comparar-los "
             "despres amb 'rs485-labtest compare'.")
    answers["label"] = Prompt.ask("Etiqueta", default="")
    answers["notes"] = Prompt.ask("Notes de l'operador", default="")


def _ask_channels(console: Any, default: str) -> list[str]:  # pragma: no cover
    from rich.prompt import Prompt

    from .probe import parse_channels

    _explain(console,
             "On va cada punta: canal=convertidor.PIN, amb PIN = DI (entrada del driver), "
             "DE (DE i RE units) o RO (sortida del receptor).")
    while True:
        raw = Prompt.ask("Puntes del Saleae", default=default)
        try:
            parse_channels(raw.split())
            return raw.split()
        except ValueError as exc:
            console.print(f"[red]{exc}[/]")


def _ask_logic2(console: Any) -> bool:  # pragma: no cover
    from rich.prompt import Confirm

    _explain(console,
             "Si tens el programa Logic 2 obert amb l'automatitzacio activada, la captura "
             "es pot fer a traves seu i hi veus el senyal. Si no, digues que no i tanca'l.")
    return Confirm.ask("Capturar a través del Logic 2 obert?", default=False)


def _ask_sonda(console: Any, answers: dict[str, Any]) -> None:  # pragma: no cover
    """Preguntes propies del mode sonda (Saleae)."""
    from rich.prompt import FloatPrompt, IntPrompt, Prompt


    _explain(console,
             "On va cada punta del Saleae: canal=convertidor.PIN, amb PIN = DI "
             "(entrada del driver), RO (sortida del receptor) o DE (habilitacio).",
             "Massa comuna i sense injectar mode comu: el Saleae no esta aillat.")
    answers["ch"] = _ask_channels(console, "0=conv1.RO 1=conv2.DI 2=conv2.DE "
                                           "3=conv2.RO 4=conv1.DI")
    answers["logic2"] = _ask_logic2(console)
    answers["port"] = _ask_port(console, "Port que fa de CENTRAL")
    n = IntPrompt.ask("Quants mòduls (slaves) hi ha?", default=2)
    answers["slave_ports"] = [_ask_port(console, f"Port del mòdul {i}")
                              for i in range(1, n + 1)]
    _explain(console,
             "Es fa una captura per velocitat. La primera ha de ser una que vagi be: "
             "d'alla s'apren per on passa cada trama.")
    while True:
        try:
            answers["bauds"] = parse_baud_list(Prompt.ask(
                "Velocitats a capturar", default="115200 230400 235200"))
            break
        except ValueError as exc:
            console.print(f"[red]{exc}[/]")
    answers["install"] = "generic"
    answers["seconds"] = FloatPrompt.ask("Segons per captura", default=3.0)
    answers["label"] = Prompt.ask("Etiqueta", default="")
    answers["notes"] = Prompt.ask("Notes de l'operador", default="")


def _ask_genera(console: Any, answers: dict[str, Any]) -> None:  # pragma: no cover
    """Preguntes propies del mode genera."""
    from rich.prompt import Confirm, FloatPrompt, IntPrompt, Prompt

    answers["port"] = _ask_port(console, "Port que fa de CENTRAL")
    n = IntPrompt.ask("Quants mòduls (slaves) hi ha?", default=2)
    answers["slave_ports"] = [_ask_port(console, f"Port del mòdul {i}")
                              for i in range(1, n + 1)]
    _explain(console,
             "En l'ordre en que les escriguis. La primera ha de ser una que vagi be. "
             "Millor estandard: hi ha adaptadors que a les altres no fan la que es demana.")
    while True:
        try:
            answers["bauds"] = parse_baud_list(Prompt.ask(
                "Velocitats", default="57600 115200 230400 307200 460800"))
            break
        except ValueError as exc:
            console.print(f"[red]{exc}[/]")
    answers["manual"] = Confirm.ask("Canviar de velocitat a mà, prement Enter?", default=True)
    if not answers["manual"]:
        answers["seconds"] = FloatPrompt.ask("Segons a cada velocitat", default=30.0)
        answers["loop"] = Confirm.ask("En acabar, torno a començar?", default=False)
    if Confirm.ask("Veure el senyal en directe amb el Saleae?", default=True):
        _explain(console,
                 "C = convertidor de la central, M1 = el del modul 1. Noms curts, que al "
                 "Logic 2 hi capiguen.")
        answers["ch"] = _ask_channels(console, "1=C.DE 2=C.DI 3=C.RO 5=M1.DE 6=M1.DI 7=M1.RO")
    answers["label"] = Prompt.ask("Etiqueta", default="")


def _ask_notify(console: Any, answers: dict[str, Any]) -> None:  # pragma: no cover

    from rich.prompt import Confirm

    from .notify import ENV_CHAT, ENV_TOKEN, settings

    have = bool(settings().get(ENV_TOKEN) and settings().get(ENV_CHAT))
    _explain(console,
             "Avisa per Telegram a cada FAIL i envia un resum en acabar; ideal "
             "per a corrides llargues (soak).",
             ("Telegram ja esta configurat en aquest equip."
              if have else
              "Telegram NO esta configurat: surt i fes 'rs485-labtest notify-setup'. "
              "Sense aixo, no s'enviara res."))
    if have:
        answers["notify"] = "auto" if Confirm.ask(
            "Vols notificacions Telegram?", default=True) else "off"
    else:
        answers["notify"] = "auto"        # si mes tard hi son, funcionara sol


def _offer_presets(console: Any) -> dict[str, Any] | None:  # pragma: no cover
    """Si hi ha configuracions desades, ofereix-les. Retorna les respostes
    del preset triat, o None si l'operador vol una configuracio nova."""
    from rich.prompt import Prompt

    presets = load_presets()
    if not presets:
        return None
    names = list(presets)
    _explain(console,
             "Tens configuracions desades d'altres corrides. Tria'n una per "
             "llançar-la tal qual, o Enter per configurar-ne una de nova.")
    for i, name in enumerate(names, 1):
        console.print(f"  [cyan]{i}[/] {preset_summary(name, presets[name])}")
    raw = Prompt.ask("Configuració desada (número o nom; buit = nova)", default="")
    if not raw.strip():
        return None
    key = None
    if raw.strip().isdigit() and 1 <= int(raw) <= len(names):
        key = names[int(raw) - 1]
    elif raw.strip() in presets:
        key = raw.strip()
    if key is None:
        console.print("[red]no existeix; configuració nova[/]")
        return None
    return preset_answers(presets[key])


def _maybe_save(console: Any, answers: dict[str, Any]) -> None:  # pragma: no cover
    from rich.prompt import Confirm, Prompt

    _explain(console,
             "Si la deses, el proper cop el wizard te l'oferirà d'entrada "
             "(es guarda a ~/.config/rs485-labtest/presets.json).")
    if not Confirm.ask("Vols desar aquesta configuració?", default=True):
        return
    default_name = str(answers.get("label") or answers.get("mode") or "config")
    name = Prompt.ask("Nom del preset", default=default_name)
    path = save_preset(name, answers)
    console.print(f"[green]✓ desada com «{name}»[/] [dim]({path})[/]")


def run_wizard() -> tuple[str, argparse.Namespace]:  # pragma: no cover - interactiu
    from rich.console import Console
    from rich.prompt import Confirm, FloatPrompt, IntPrompt, Prompt

    console = Console()
    console.rule("[bold bright_cyan]⚡ rs485-labtest · assistent[/]")

    saved = _offer_presets(console)
    if saved is not None:
        mode, ns = build_namespace(saved)
        _print_summary(console, mode, ns)
        if Confirm.ask("[bold]Llenço amb aquesta configuració?[/]", default=True):
            return mode, ns
        console.print("[dim]d'acord, configurem-ne una de nova…[/]")

    answers: dict[str, Any] = {}

    answers["interface"] = _ask_interface(console)

    _explain(console,
             "duo = tot des d'aquest PC (arrenca el slave sol i corre la bateria).",
             "battery = nomes el master (el slave ja corre en un altre PC).",
             "slave = nomes l'extrem que fa eco (per a l'altre PC).",
             "margin = troba EXACTAMENT quin desajust de baud aguanta el link.",
             "cobre-fibra = campanya: la bateria en coure, canvies als "
             "mediaconverters, la mateixa en fibra, i ho compara sol.",
             "bus = una central i N moduls al mateix bus: imita una instal.lacio "
             "d'intrusio i l'empeny fins que peta.",
             "genera = parla amb els moduls una estona a cada velocitat, sense aturar-se "
             "si falla, per veure el senyal en directe amb el Saleae.",
             "sonda = captura els pins del driver amb un Saleae i els compara amb "
             "el que s'ha generat.")
    answers["mode"] = Prompt.ask(
        "Mode", choices=list(_MODES), default="duo")

    if answers["mode"] in ("bus", "sonda", "genera"):
        if answers["mode"] == "bus":
            _ask_bus(console, answers)
            _ask_notify(console, answers)
        elif answers["mode"] == "genera":
            _ask_genera(console, answers)
        else:
            _ask_sonda(console, answers)
        mode, ns = build_namespace(answers)
        _print_summary(console, mode, ns)
        _maybe_save(console, answers)
        if not Confirm.ask("[bold]Llenço?[/]", default=True):
            raise SystemExit("cancel·lat per l'usuari")
        return mode, ns

    _explain(console,
             "El port de l'adaptador USB-RS485 que orquestra el test.",
             "Millor una ruta /dev/serial/by-id/... : els ttyUSBn ballen entre "
             "replugs i pots acabar testejant el link al reves.")
    answers["port"] = _ask_port(console, "Port màster (A)")
    if answers["mode"] in ("duo", "cobre-fibra"):
        _explain(console,
                 "El port de l'altre extrem del link (el que fara eco).",
                 "Ha de ser un adaptador diferent del master, connectat a "
                 "l'altra banda del DUT.")
        answers["slave_port"] = _ask_port(console, "Port slave (B)")
    elif answers["mode"] == "margin":
        _explain(console,
                 "El slave pot arrencar aqui mateix (com duo) o ja estar corrent "
                 "a l'altre extrem del link.")
        if Confirm.ask("Arrenco jo el slave en un altre port?", default=True):
            answers["slave_port"] = _ask_port(console, "Port slave (B)")

    _explain(console,
             "Velocitat de treball del test. S'accepta qualsevol valor, tambe "
             "no estandard (p.ex. 307200).",
             "Els dos extrems s'hi posaran; el barrido de bauds extra es "
             "pregunta despres.")
    answers["baud"] = IntPrompt.ask("Baud base", default=115200)

    _explain(console,
             "N (cap) es l'habitual en RS-485. Toca-ho nomes si el teu equip "
             "usa paritat parell (E) o senar (O).")
    answers["parity"] = Prompt.ask("Paritat", choices=["N", "E", "O"], default="N")

    if answers["mode"] == "slave":
        _explain(console,
                 "Retard afegit abans de cada eco, per simular un esclau lent.",
                 "0 = respondre tan rapid com es pugui (el normal).")
        answers["turnaround_us"] = IntPrompt.ask(
            "Retard artificial abans de l'eco (µs)", default=0)
        _maybe_save(console, answers)
        return build_namespace(answers)

    if answers["mode"] == "margin":
        _explain(console,
                 "El marge es mesura CENTRAT en aquest baud: s'escombra el baud "
                 "del master +/- fins que el link es trenca (ja l'has posat a dalt).",
                 "Pas de l'escombrat en %: mes petit = mes precis pero mes lent.")
        answers["step"] = FloatPrompt.ask("Pas de l'escombrat (%)", default=0.25)
        _explain(console,
                 "Desajust maxim a provar en %: si no es trenca abans, para aqui.")
        answers["max_offset"] = FloatPrompt.ask("Desajust màxim (%)", default=6.0)
        _explain(console,
                 "FER tolerat abans de considerar-ho trencat (0 = cap error).")
        answers["max_fer"] = FloatPrompt.ask("Llindar FER", default=0.0)
        answers["size"] = IntPrompt.ask("Mida de trama (bytes)", default=64)
        _explain(console, "Segons de trafic per cada punt de l'escombrat.")
        answers["duration"] = FloatPrompt.ask("Durada per punt (s)", default=2.0)
        _explain(console,
                 "Etiqueta de la corrida; surt al nom de l'informe JSON i serveix "
                 "per comparar-lo despres. Ex: NDR6_cobre o NDR6_fibra")
        answers["label"] = Prompt.ask("Etiqueta", default="")
        mode, ns = build_namespace(answers)
        _print_summary(console, mode, ns)
        _maybe_save(console, answers)
        if not Confirm.ask("[bold]Llenço?[/]", default=True):
            raise SystemExit("cancel·lat per l'usuari")
        return mode, ns

    _explain(console,
             "A cada baud extra es repeteix un subconjunt representatiu de "
             "tests (canvi remot automatic al slave, no cal tocar res).",
             "Buit = nomes el baud base. Exemple: 9600 307200 921600")
    extra = Prompt.ask(
        "Bauds addicionals per al barrido", default="")
    try:
        answers["bauds"] = parse_baud_list(extra)
    except ValueError:
        console.print("[red]bauds ignorats (format invàlid)[/]")
        answers["bauds"] = []

    _explain(console,
             "smoke ~2 min: validar el muntatge. standard ~15 min: qualificacio "
             "habitual. soak ~2 h: BER i deriva termica. endurance ~24 h: "
             "burn-in intensiu (estres sostingut tot un dia).")
    answers["profile"] = Prompt.ask(
        "Perfil", choices=list(_PROFILES), default="standard")

    _explain(console,
             "Comenca la bateria pels tests de carrega sostinguda (full-duplex, "
             "saturacio, BER) just despres del sanity, en lloc de deixar-los al "
             "final. Recomanat per a burn-in / endurance.")
    fd = interface_duplex(resolve_interface(answers)) == "full"
    answers["stress_first"] = Confirm.ask(
        "Comencar pels tests de carrega?",
        default=(answers["profile"] == "endurance" or fd))

    _explain(console,
             "Tots = la bateria completa (recomanat per qualificar).",
             "Un subconjunt es util per iterar rapid sobre un problema concret.")
    answers["tests"] = _ask_tests(console)

    _explain(console,
             "Identifica el DUT i la condicio de la corrida; surt al nom dels "
             "informes. Exemple: NDR6_protoB_Vcm+7V")
    answers["label"] = Prompt.ask("Etiqueta", default="")

    _explain(console,
             "Text lliure per a l'informe: font d'alimentacio, Vcm real "
             "mesurada, temperatura, terminacions...")
    answers["notes"] = Prompt.ask("Notes de l'operador", default="")

    _explain(console,
             "Fraccio de trames amb error tolerada (0.01 = 1%).",
             "0 = cap error tolerat: es el criteri de qualificacio per "
             "defecte, no el relaxis sense motiu.")
    answers["max_fer"] = FloatPrompt.ask("Llindar FER", default=0.0)

    _explain(console,
             "Si el 99% de les respostes han d'arribar dins d'un temps maxim "
             "(aplicacions amb timeout), posa'l aqui en ms.",
             "0 = no aplicar cap llindar de latencia.")
    answers["max_p99"] = FloatPrompt.ask("Llindar p99 latència en ms", default=0.0)

    _explain(console,
             "rich = quadre viu amb grafics al terminal. plain = linia a "
             "linia classica (millor per a logs). auto = decideix sol.")
    answers["live"] = Prompt.ask(
        "Vista en directe", choices=list(_LIVE), default="rich")

    _ask_notify(console, answers)

    if answers["mode"] == "cobre-fibra":
        _explain(console,
                 "A cada fase es mesura tambe el marge de baud (margin): la "
                 "diferencia cobre/fibra diu quant pressupost de temps es menja "
                 "el convertidor. Allarga una mica cada fase.")
        answers["margin"] = Confirm.ask("Mesurar tambe el marge de baud a cada fase?",
                                        default=True)

    mode, ns = build_namespace(answers)
    _print_summary(console, mode, ns)
    _maybe_save(console, answers)
    if not Confirm.ask("[bold]Llenço?[/]", default=True):
        raise SystemExit("cancel·lat per l'usuari")
    return mode, ns


def _print_summary(console: Any, mode: str, ns: argparse.Namespace) -> None:  # pragma: no cover
    from rich.panel import Panel

    if mode == "margin":
        sp = getattr(ns, "slave_port", None)
        lines = ["[bold]mode[/] margin (marge de baud)",
                 f"[bold]port[/] {ns.port}",
                 (f"[bold]slave[/] {sp}" if sp
                  else "[bold]slave[/] ja corrent a l'altre extrem"),
                 f"[bold]baud central[/] {ns.baud}",
                 f"[bold]escombrat[/] pas {ns.step}% · màx ±{ns.max_offset}% "
                 f"· FER≤{ns.max_fer} · {ns.duration}s/punt"]
        console.print(Panel("\n".join(lines), title="[bright_cyan]resum[/]",
                            border_style="bright_cyan", title_align="left"))
        return

    if mode == "genera":
        lines = ["[bold]mode[/] genera (comunicació sostinguda)",
                 f"[bold]central[/] {ns.port}",
                 *(f"[bold]mòdul {i}[/] {p}" for i, p in enumerate(ns.slave_ports, 1)),
                 f"[bold]velocitats[/] {ns.bauds} · "
                 + ("canvi a mà, amb Enter" if ns.manual else f"{ns.seconds:g} s cadascuna")
                 + (" · sense final" if ns.loop else ""),
                 "[bold]Saleae[/] " + ("  ".join(ns.ch) if ns.ch else "no")]
        console.print(Panel("\n".join(lines), title="[bright_cyan]resum[/]",
                            border_style="bright_cyan", title_align="left"))
        return
    if mode == "sonda":
        lines = ["[bold]mode[/] sonda (Saleae)",
                 "[bold]puntes[/] " + "  ".join(ns.ch),
                 f"[bold]central[/] {ns.port}",
                 *(f"[bold]mòdul {i}[/] {p}" for i, p in enumerate(ns.slave_ports, 1)),
                 f"[bold]velocitats[/] {ns.bauds} · {ns.seconds:g} s cadascuna"]
        console.print(Panel("\n".join(lines), title="[bright_cyan]resum[/]",
                            border_style="bright_cyan", title_align="left"))
        return
    if mode == "bus":
        lines = [f"[bold]mode[/] bus · {INSTALLS[ns.install].title}",
                 f"[bold]central[/] {ns.port}",
                 *(f"[bold]mòdul {i}[/] {p}" for i, p in enumerate(ns.slave_ports, 1)),
                 f"[bold]baud[/] {ns.baud} 8{ns.parity}{ns.stopbits:g} "
                 f"→ pujant fins a {ns.max_baud}",
                 f"[bold]sostingut[/] {ns.soak / 60:g} min",
                 "[bold]voltes[/] " + (f"sense final · informe cada {ns.report_min:g} min"
                                        if ns.loop else str(ns.laps)),
                 "[bold]Saleae[/] " + ("  ".join(ns.ch) + " · verifica cada esglaó"
                                       if ns.ch else "no")]
        console.print(Panel("\n".join(lines), title="[bright_cyan]resum[/]",
                            border_style="bright_cyan", title_align="left"))
        return

    lines = [f"[bold]mode[/] {mode}", f"[bold]port[/] {ns.port}"]
    if mode == "cobre-fibra":
        lines[0] = ("[bold]mode[/] cobre-fibra (coure → canvi als mediaconverters → "
                    "fibra → comparacio)"
                    + ("  · amb marge de baud" if getattr(ns, "margin", False) else ""))
    if mode in ("duo", "cobre-fibra"):
        lines.append(f"[bold]slave[/] {ns.slave_port}")
    lines.append(f"[bold]baud[/] {ns.baud}"
                 + (f"  +{ns.bauds}" if ns.bauds else ""))
    info = INTERFACES.get(ns.interface)
    lines.insert(0, f"[bold]interfície[/] {info['icon'] if info else ''} "
                    f"{info['title'] if info else ns.interface}")
    lines.append(f"[bold]perfil[/] {ns.profile}"
                 + ("  ⚠️ ~24 h" if ns.profile == "endurance" else "")
                 + ("  · carrega primer" if getattr(ns, "stress_first", False) else ""))
    lines.append("[bold]tests[/] " + ("tots" if ns.tests is None
                                        else ", ".join(ns.tests)))
    lines.append(f"[bold]label[/] {ns.label or '—'}   "
                 f"[bold]FER≤[/] {ns.max_fer}   [bold]live[/] {ns.live}")
    console.print(Panel("\n".join(lines), title="[bright_cyan]resum[/]",
                        border_style="bright_cyan", title_align="left"))
