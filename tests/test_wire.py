"""Tests de la sonda (Saleae): senyals sintetics amb defectes coneguts."""

import json
import os
import time
from contextlib import contextmanager

import pytest

from fake_bus import FakeBus
from rs485_labtest import cli
from rs485_labtest.bus import ADDR, OP_POLL, POLL, BusMaster, filler
from rs485_labtest.bus_stress import INSTALLS
from rs485_labtest.probe import analyze_folder, check_lines, parse_channels, run_probe
from rs485_labtest.protocol import T_BUS_REQ, T_BUS_RSP, build_frame
from rs485_labtest.wire import (
    Signal,
    analyze,
    decode_uart,
    estimate_baud,
    load_csv,
    report_lines,
)

TICK = 40e-9                                        # 25 MS/s


def snap(t):
    return round(t / TICK) * TICK


def wave(frames, baud, stretch_zeros=0.0, stopbits=1, end=None):
    """Linia en repos a 1 amb ``frames`` = [(t0, bytes)].

    ``stretch_zeros``: fraccio de bit que s'allarga cada tram a 0.
    """
    bit = 1 / baud
    edges, level = [], 1
    for t0, data in frames:
        for i, byte in enumerate(data):
            base = t0 + i * (9 + stopbits) * bit
            for b, v in enumerate([0] + [byte >> k & 1 for k in range(8)] + [1]):
                if v != level:
                    edges.append(snap(base + b * bit + (stretch_zeros * bit if v else 0)))
                    level = v
    return Signal(1, edges, end or (edges[-1] + 1e-3 if edges else 1e-3))


def spans(pairs):
    return Signal(0, [snap(t) for p in pairs for t in p])


class Scene:
    """N interrogacions amb dos convertidors pel mig: conv1 (central) i conv2 (modul)."""

    FIBER = 2e-6

    def __init__(self, n=40, baud=115200, resp=16, addrs=(1,)):
        self.baud, self.trace, self.reqs, self.rsps = baud, [], [], []
        bit = 1 / baud
        t = 2e-3
        for k in range(n):
            seq, addr = 100 + k, addrs[k % len(addrs)]
            req = build_frame(T_BUS_REQ, seq, ADDR.pack(addr, OP_POLL) + POLL.pack(resp, 0)
                              + bytes([k & 0xFF, 0x55, 0x00, 0xFF]))
            rsp = build_frame(T_BUS_RSP, seq, ADDR.pack(addr, OP_POLL) + filler(addr, seq, resp))
            self.reqs.append((t, req))
            t_rsp = t + len(req) * 10 * bit + 300e-6
            self.rsps.append((t_rsp, rsp))
            t = t_rsp + len(rsp) * 10 * bit + 2e-3
            self.trace.append(dict(seq=seq, addr=addr, req=req.hex(), resp=resp,
                                   status="ok", rtt_ms=1.0))

    def length(self, data):
        return len(data) * 10 / self.baud

    def shift(self, frames, by, skip=()):
        return [(t + by, d) for k, (t, d) in enumerate(frames) if k not in skip]

    def signals(self, lost_req=(), lost_rsp=(), hold=10e-6, stretch=0.0, baud=None):
        """lost_*: interrogacions que es perden a la fibra."""
        b = baud or self.baud
        for k in (*lost_req, *lost_rsp):
            self.trace[k]["status"] = "timeout"
        c2_di = self.shift(self.reqs, self.FIBER, lost_req)
        c1_di = self.shift(self.rsps, self.FIBER, (*lost_req, *lost_rsp))
        return {
            "conv1.RO": wave(self.reqs, b),
            "conv2.DI": wave(c2_di, b, stretch),
            "conv2.DE": spans([(t - 5e-6, t + self.length(d) + hold) for t, d in c2_di]),
            "conv2.RO": wave(self.shift(self.rsps, 0, lost_req), b),
            "conv1.DI": wave(c1_di, b),
        }


# ------------------------------------------------------------------ UART
@pytest.mark.parametrize("baud,parity,stop", [(9600, "N", 2), (307200, "N", 1), (2_000_000, "N", 1)])
def test_decoder_recovers_the_bytes(baud, parity, stop):
    data = bytes(range(256))
    chars, glitches = decode_uart(wave([(1e-3, data)], baud, stopbits=stop), baud, parity, stop)
    assert bytes(c.value for c in chars) == data
    assert all(c.ok for c in chars) and glitches == 0


def test_decoder_ignores_a_spike_and_flags_a_bad_stop_bit():
    s = wave([(1e-3, b"\x41")], 9600)
    spiky = Signal(1, [5e-4, 5e-4 + 2e-6, *s.edges], s.end)
    chars, glitches = decode_uart(spiky, 9600)
    assert [c.value for c in chars] == [0x41] and glitches == 1
    low = Signal(1, [1e-3], 1e-2)                     # linia enganxada a 0
    assert decode_uart(low, 9600)[0][0].ok is False


def test_real_speed_is_measured_without_decoding():
    sc = Scene(baud=235200)
    assert estimate_baud(wave(sc.reqs, 230770)) == pytest.approx(230770, rel=0.005)
    # zeros allargats un 20%: la velocitat no s'ha de moure
    assert estimate_baud(wave(sc.reqs, 115200, 0.2)) == pytest.approx(115200, rel=0.005)


# ------------------------------------------------------------------ comparacio
def test_clean_path_is_learnt_and_everything_matches():
    sc = Scene()
    r, route = analyze(sc.signals(), sc.trace, 115200)
    assert route.req == ["conv1.RO", "conv2.DI"]
    assert route.rsp == {1: ["conv2.RO", "conv1.DI"]}
    assert r["lost"] == {} and r["answered"] == 40
    assert r["points"]["conv2.DI"]["req"]["seen"] == 40
    assert r["points"]["conv2.DI"]["req"]["bits"]["baud"] == pytest.approx(115200, rel=2e-3)
    assert abs(r["points"]["conv2.DI"]["req"]["bits"]["skew_pct"]) < 1
    hop = next(h for h in r["hops"] if h["to"] == "conv2.DI")
    assert hop["delay_us"]["p50"] == pytest.approx(2.0, abs=0.1)     # retard de la fibra


def test_losses_are_located_hop_by_hop():
    sc = Scene()
    r, _ = analyze(sc.signals(lost_req=(3, 4), lost_rsp=(10,)), sc.trace, 115200)
    assert r["lost"] == {"pregunta: entre conv1.RO i conv2.DI": 2,
                         "resposta: entre conv2.RO i conv1.DI": 1}


def test_silent_module_is_not_blamed_on_the_fiber():
    sc = Scene()
    sig = sc.signals()
    sc.trace[7]["status"] = "timeout"
    mute = [f for k, f in enumerate(sc.rsps) if k != 7]
    sig["conv2.RO"] = wave(mute, 115200)
    sig["conv1.DI"] = wave([(t + sc.FIBER, d) for t, d in mute], 115200)
    r, _ = analyze(sig, sc.trace, 115200)
    assert r["lost"] == {"resposta: entre conv2.DI / mòdul 1 i conv2.RO": 1}


def test_answer_lost_after_the_last_probe():
    sc = Scene()
    sc.trace[5]["status"] = "timeout"
    r, _ = analyze(sc.signals(), sc.trace, 115200)
    assert r["lost"] == {"després de conv1.DI, cap al PC central": 1}


def test_each_module_has_its_own_return_path():
    sc = Scene(addrs=(1, 2))
    sig = sc.signals()                                # la sonda nomes es al conv. del 1
    only1 = [f for k, f in enumerate(sc.rsps) if k % 2 == 0]
    sig["conv2.RO"] = wave(only1, 115200)
    r, route = analyze(sig, sc.trace, 115200)
    assert route.rsp == {1: ["conv2.RO", "conv1.DI"], 2: ["conv1.DI"]}
    assert r["points"]["conv2.RO"]["rsp"] == {**r["points"]["conv2.RO"]["rsp"],
                                              "seen": 20, "expected": 20}


def test_bus_release_time_is_measured():
    sc = Scene()
    r, _ = analyze(sc.signals(hold=25e-6), sc.trace, 115200)
    de = r["enables"]["conv2.DE"]
    assert de["hold_us"]["p50"] == pytest.approx(25, abs=0.2)
    assert de["lead_us"]["p50"] == pytest.approx(5, abs=0.2)
    assert de["overlaps"] == 0 and de["cut"] == 0 and de["uncovered"] == 0
    assert de["free_us"]["p50"] == pytest.approx(300 - 2 - 25, abs=1)


def test_driver_that_lets_go_too_late_or_too_early():
    sc = Scene()
    late, _ = analyze(sc.signals(hold=400e-6), sc.trace, 115200)     # el modul contesta a 300
    assert late["enables"]["conv2.DE"]["overlaps"] == 40
    early, _ = analyze(sc.signals(hold=-50e-6), sc.trace, 115200)
    assert early["enables"]["conv2.DE"]["cut"] == 40
    text = "\n".join(report_lines(late))
    assert "encara no l'havia deixat anar" in text


def test_active_low_enable():
    sc = Scene()
    sig = sc.signals(hold=25e-6)
    sig["conv2.DE"] = sig["conv2.DE"].inverted()
    r, _ = analyze(sig, sc.trace, 115200, de_active_low=True)
    assert r["enables"]["conv2.DE"]["hold_us"]["p50"] == pytest.approx(25, abs=0.2)


def test_stretched_zeros_show_up_only_where_they_happen():
    sc = Scene()
    r, _ = analyze(sc.signals(stretch=0.2), sc.trace, 115200)
    assert r["points"]["conv1.RO"]["req"]["bits"]["skew_pct"] == pytest.approx(0, abs=1)
    assert r["points"]["conv2.DI"]["req"]["bits"]["skew_pct"] == pytest.approx(20, abs=1.5)


def test_adapter_that_does_not_honour_the_requested_speed_is_unmasked():
    # es demanen 250000 bps, pero l'adaptador es queda a 230400 sense dir res
    sc = Scene(baud=230400)
    for p in sc.trace:
        p["status"] = "timeout"
    r, _ = analyze(sc.signals(), sc.trace, 250000)
    p = r["points"]["conv1.RO"]
    assert p["baud_seen"] == pytest.approx(230400, rel=0.005)
    assert p["req"]["bits"]["baud"] == pytest.approx(230400, rel=0.005)
    assert "-7.84%" in "\n".join(report_lines(r))


def test_dead_speed_uses_the_path_learnt_before():
    good = Scene()
    _, route = analyze(good.signals(), good.trace, 115200)
    bad = Scene()
    for p in bad.trace:
        p["status"] = "timeout"
    sig = bad.signals()
    quiet = Signal(1, [], 1.0)
    sig.update({"conv2.DI": quiet, "conv2.RO": quiet, "conv1.DI": quiet,
                "conv2.DE": Signal(0, [], 1.0)})
    r, _ = analyze(sig, bad.trace, 115200, route=route)
    assert r["lost"] == {"pregunta: entre conv1.RO i conv2.DI": 40}
    assert r["points"]["conv2.DI"]["req"] == dict(seen=0, expected=40, bits=None)
    assert "cap canvi de nivell" in "\n".join(report_lines(r))


def test_inverted_wiring_is_handled():
    sc = Scene()
    sig = sc.signals()
    sig["conv1.RO"] = sig["conv1.RO"].inverted()
    r, _ = analyze(sig, sc.trace, 115200)
    assert r["points"]["conv1.RO"]["inverted"] and r["points"]["conv1.RO"]["req"]["seen"] == 40


# ------------------------------------------------------------------ fitxers
def write_csv(path, signals):
    """El mateix format que exporta el Logic 2."""
    times = sorted({t for s in signals.values() for t in s.edges})
    level = {n: s.initial for n, s in signals.items()}
    flips = {n: set(s.edges) for n, s in signals.items()}
    with open(path, "w", encoding="utf-8") as f:
        f.write("Time [s]," + ",".join(signals) + "\n")
        f.write("0.000000000," + ",".join(str(level[n]) for n in signals) + "\n")
        for t in times:
            for n in signals:
                level[n] ^= t in flips[n]
            f.write(f"{t:.9f}," + ",".join(str(level[n]) for n in signals) + "\n")


def write_bin(folder, signals):
    """El mateix format binari que exporta el Logic 2, amb ``canals.json``."""
    import struct

    from rs485_labtest.wire import BIN_HEADER
    os.makedirs(folder, exist_ok=True)
    names = {}
    for i, (name, s) in enumerate(signals.items()):
        names[str(i)] = name
        with open(os.path.join(folder, f"digital_{i}.bin"), "wb") as f:
            f.write(BIN_HEADER.pack(b"<SALEAE>", 0, 0, s.initial, 0.0, s.end, len(s.edges)))
            f.write(struct.pack(f"<{len(s.edges)}d", *s.edges))
    with open(os.path.join(folder, "canals.json"), "w", encoding="utf-8") as f:
        json.dump(names, f)


def test_binary_export_roundtrip(tmp_path):
    from rs485_labtest.wire import load_capture
    sig = Scene(n=3).signals()
    write_bin(str(tmp_path), sig)
    back = load_capture(str(tmp_path))
    assert list(back) == list(sig)
    for n in sig:
        assert back[n].initial == sig[n].initial and back[n].edges == sig[n].edges


def test_csv_roundtrip(tmp_path):
    sig = Scene(n=3).signals()
    write_csv(tmp_path / "digital.csv", sig)
    back = load_csv(str(tmp_path / "digital.csv"))
    assert list(back) == list(sig)
    for n in sig:
        assert back[n].initial == sig[n].initial
        assert back[n].edges == pytest.approx(sig[n].edges, abs=1e-9)


def test_parse_channels():
    assert parse_channels(["0=conv1.RO", "3=Conv 2.de"]) == {0: "conv1.RO", 3: "Conv 2.DE"}
    for bad in (["conv1.RO"], ["0=conv1"], ["0=conv1.XX"], ["16=c.RO"], ["0=a.RO", "0=b.RO"],
                ["0=a.RO", "1=a.RO"]):
        with pytest.raises(ValueError):
            parse_channels(bad)


def test_check_tells_quiet_probes_apart():
    sc = Scene()
    lines = check_lines({"conv1.RO": wave(sc.reqs, 115200), "conv2.DI": Signal(1, [], 1.0)})
    assert "115" in lines[0] and "bps" in lines[0]
    assert "quiet a 1" in lines[1]


# ------------------------------------------------------------------ campanya sencera
class WireTap:
    """Saleae fals: dibuixa el senyal de cada trama que la central ha enviat."""

    rate = 25_000_000
    model = "FALS"

    def __init__(self, master, break_above=None):
        self.master, self.break_above = master, break_above

    @contextmanager
    def capture(self, folder):
        yield
        m = self.master
        sc = Scene(n=0, baud=m.ser.baudrate)
        t = 2e-3
        for p in m.trace:
            req = bytes.fromhex(p["req"])
            rsp = build_frame(T_BUS_RSP, p["seq"], ADDR.pack(p["addr"], OP_POLL)
                              + filler(p["addr"], p["seq"], p["resp"]))
            sc.reqs.append((t, req))
            sc.rsps.append((t + sc.length(req) + 3e-4, rsp))
            t += sc.length(req) + sc.length(rsp) + 2e-3
        os.makedirs(folder, exist_ok=True)
        sig = sc.signals()
        if self.break_above and m.ser.baudrate > self.break_above:
            sig = {n: s if n == "conv1.RO" else Signal(s.initial, [], t)
                   for n, s in sig.items()}
        write_csv(os.path.join(folder, "digital.csv"), sig)


def test_campaign_captures_each_speed_and_finds_the_broken_hop(tmp_path):
    bus = FakeBus(1)
    bus.node_limit = {1: 230400}                      # per sobre, no hi arriba res
    master = BusMaster(bus, [1], seed=1, timeout=0.03, revert_s=0.3)
    meta = dict(label="t", timestamp_utc="T", parity="N", stopbits=1, de_active_low=False,
                model="FALS", sample_rate=25_000_000, channels={"0": "conv1.RO"})
    folder = str(tmp_path / "cap")
    os.makedirs(folder)
    run_probe(master, WireTap(master, 230400), [115200, 307200], 0.3, INSTALLS["generic"],
              folder, meta, say=lambda s: None)
    assert bus.baudrate == 115200 and master.trace is None
    said = []
    md = open(analyze_folder(folder, said.append), encoding="utf-8").read()
    res = json.load(open(os.path.join(folder, "analisi.json"), encoding="utf-8"))
    assert res[0]["lost"] == {} and res[0]["polls"] > 5
    assert list(res[1]["lost"]) == ["pregunta: entre conv1.RO i conv2.DI"]
    assert "conv1.RO → conv2.DI" in md and "### 307200 bps" in md
    # es pot tornar a analitzar des de la CLI, sense maquinari
    cli.main(["sonda", "--replay", folder])


def test_cli_explains_what_is_missing():
    for argv, text in ((["sonda"], "falta dir on va cada punta"),
                       (["sonda", "--ch", "0=x"], "nom de punt mal escrit")):
        with pytest.raises(SystemExit) as ei:
            cli.main(argv)
        assert text in str(ei.value.code)


def test_real_saleae_api_with_its_simulated_device(tmp_path, capsys):
    """L'API de debo, amb el dispositiu simulat que porta: arrenca, captura i exporta."""
    pytest.importorskip("saleae.automation")
    cli.main(["sonda", "--check", "--simulate", "--seconds", "0.3", "--outdir", str(tmp_path),
              "--ch", "0=conv1.RO", "2=conv2.DE"])
    out = capsys.readouterr().out
    assert "Saleae LOGIC" in out and "conv1.RO" in out and "canvis" in out


def test_wizard_namespace_has_everything_the_mode_uses():
    from rs485_labtest.wizard import build_namespace

    _, ns = build_namespace(dict(mode="sonda", port="M", slave_ports=["A"],
                                 ch=["0=conv1.RO"], bauds=[115200, 230400]))
    parsed = cli.build_parser().parse_args(["sonda"])
    assert set(vars(parsed)) <= set(vars(ns))
    assert ns.bauds == [115200, 230400] and ns.baud is None


def test_phantom_motherboard_ports_are_hidden():
    from types import SimpleNamespace as P

    from rs485_labtest.transport import real_ports

    usb = P(device="/dev/ttyACM0", hwid="USB VID:PID=1A86:55D3")
    ghosts = [P(device=f"/dev/ttyS{i}", hwid="n/a") for i in range(3)]
    assert real_ports([*ghosts, usb]) == [usb]
    assert real_ports(ghosts) == ghosts              # si no hi ha res mes, es mostren


def test_capture_through_an_already_running_logic2(tmp_path):
    """--logic2 es connecta a un servidor que ja corre (aqui, el sense finestra)."""
    automation = pytest.importorskip("saleae.automation")
    from rs485_labtest.probe import ProbeError, SaleaeProbe
    from rs485_labtest.wire import load_capture

    with pytest.raises(ProbeError, match="Obre'l amb"):
        with SaleaeProbe({0: "c.DI"}, logic2=True, port=10987):
            pass
    with automation.Manager.launch(headless=True, port=10988, connect_timeout_seconds=40):
        with SaleaeProbe({0: "c.DI", 2: "c.DE"}, simulate=True, logic2=True,
                         port=10988) as probe:
            for name in ("a", "b"):              # la segona tanca la primera
                with probe.capture(str(tmp_path / name)):
                    time.sleep(0.3)
            assert probe._shown is not None      # l'ultima es queda a la vista
    assert list(load_capture(str(tmp_path / "b"))) == ["c.DI", "c.DE"]
    assert (tmp_path / "b" / "captura.sal").stat().st_size > 0


# ------------------------------------------------------------------ dibuix
def test_strip_draws_levels_edges_and_busy_parts():
    from rs485_labtest.wire import strip

    s = Signal(1, [2.5, 6.5, 8.1, 8.2, 8.3], 10.0)     # baixa, puja, i un tram atapeit
    top, bottom = strip(s, 0.0, 10.0, cols=10)
    assert top == "──┐   ┌─█ "
    assert bottom == "  └───┘ █─"


def test_waveforms_show_the_exchange_the_first_byte_and_the_release():
    from rs485_labtest.wire import wave_rows

    sc = Scene()
    r, _ = analyze(sc.signals(hold=25e-6), sc.trace, 115200)
    titles = [w["title"] for w in r["waves"]]
    assert titles[0].startswith("intercanvi sencer amb el mòdul 1")
    assert "0xA5" in titles[1] and titles[2] == "conv2.DE deixant anar el bus"
    assert set(r["waves"][0]["signals"]) == set(sc.signals())
    # 0xA5 = 1010 0101: start a 0, i despres 1 0 1 0 0 1 0 1 i stop
    assert len(wave_rows(r["waves"][1], 50)["conv1.RO"][0]) == 50     # a mida
    top, _ = wave_rows(r["waves"][1])["conv1.RO"]
    bits = "".join("1" if top[round((i + 1.5) * len(top) / 12)] == "─" else "0"
                   for i in range(10))
    assert bits == "0101001011"


def test_a_failed_exchange_is_shown_first():
    sc = Scene()
    r, _ = analyze(sc.signals(lost_rsp=(10,)), sc.trace, 115200)
    assert "FALLADA" in r["waves"][0]["title"]


def test_raw_signal_is_shown_when_nothing_is_recognised():
    sc = Scene()
    r, _ = analyze({"conv.DI": wave([(1e-3, b"\x00\x01\x02")], 9600)}, sc.trace, 115200)
    assert "en brut" in r["waves"][0]["title"]


def test_one_sample_spikes_on_the_enable_are_not_activations():
    sc = Scene()
    sig = sc.signals(hold=25e-6)
    de = sig["conv2.DE"]
    spikes = [t for k in range(30) for t in (1e-4 + k * 1e-5, 1e-4 + k * 1e-5 + 4e-8)]
    sig["conv2.DE"] = Signal(0, sorted([*spikes, *de.edges]), de.end)
    r, _ = analyze(sig, sc.trace, 115200)
    e = r["enables"]["conv2.DE"]
    assert e["activations"] == 40 and e["glitches"] == 30
    assert e["hold_us"]["p50"] == pytest.approx(25, abs=0.2)


def test_a_fixed_release_timer_is_recognised():
    sc = Scene()
    sig = sc.signals()
    di = sig["conv2.DI"]
    falls = []
    for f0, d in sc.shift(sc.reqs, sc.FIBER):
        last = max(t for t in di.edges if t <= f0 + sc.length(d))
        falls.append((f0 + 6e-7, last + 100e-6))      # 100 us des de l'ultim canvi
    sig["conv2.DE"] = spans(falls)
    r, _ = analyze(sig, sc.trace, 115200)
    assert r["enables"]["conv2.DE"]["timer_us"]["p50"] == pytest.approx(100, abs=0.2)
    assert "temporitzador fix: cau sempre 100 µs" in "\n".join(report_lines(r))


def test_a_pause_much_longer_than_requested_is_reported():
    from rs485_labtest.wire import verdict

    sc = Scene()
    r, _ = analyze(sc.signals(), sc.trace, 115200)
    assert verdict(r, 115200, 0.0, pause_matters=True) == (True, [])      # real: 2 ms
    r["generated"]["pause_us"] = dict(min=10300.0, p50=11420.0, max=16000.0, n=40)
    ok, notes = verdict(r, 115200, 0.0, pause_matters=True)
    assert not ok and "la real és de 11.4 ms" in notes[0]
    assert verdict(r, 115200, 0.0)[0]            # a les altres proves la pausa no es la dada
