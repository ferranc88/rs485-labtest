"""Mode bus verificat amb el Saleae: captures en directe i panell."""

import glob
import io
import json
import threading
import time
from contextlib import contextmanager

import pytest
from rich.console import Console

from fake_bus import FakeBus
from rs485_labtest import cli
from rs485_labtest.bus import ADDR, OP_POLL, BusMaster, filler
from rs485_labtest.bus_stress import INSTALLS, BusStress, Options, exit_code, summary_lines
from rs485_labtest.protocol import T_BUS_RSP, build_frame
from rs485_labtest.saleae_live import LIVE_FILE, StepVerifier, find_live, panel
from test_wire import Scene, write_bin


class PacedBus(FakeBus):
    """Bus fals que respecta el temps que triguen els bytes a passar pel cable."""

    def _wire(self, n):
        time.sleep(n * 10 / self.baudrate)

    def write(self, data):
        self._wire(len(data))
        return super().write(data)

    def _run_nodes(self):
        before = len(self.rx)
        super()._run_nodes()
        if len(self.rx) > before:
            self._wire(len(self.rx) - before)

OPTS = Options(nominal_s=0.3, step_s=0.2, soak_s=0.3, max_baud=460800)


class FakeSaleae:
    """Dibuixa al cable el que la central ha enviat mentre 'capturava'.

    ``cable_baud``: a quina velocitat surt de veritat (un adaptador que fa trampa).
    ``all_answers``: les respostes arriben totes al cable, encara que la central
    en doni alguna per perduda.
    """

    rate = 25_000_000
    model = "FALS"

    def __init__(self, master, cable_baud=lambda b: b, all_answers=False):
        self.master, self.cable_baud, self.all_answers = master, cable_baud, all_answers
        self.captures = 0

    @contextmanager
    def capture(self, folder):
        self.captures += 1
        window = [time.perf_counter()]
        stopped = threading.Event()

        def stop():
            if not stopped.is_set():
                stopped.set()
                window.append(time.perf_counter())

        try:
            yield stop
        finally:
            stop()
            seen = [p for p in list(self.master.trace or [])
                    if window[0] <= p["t"] <= window[1]]
            sc = Scene(n=0, baud=self.cable_baud(self.master.ser.baudrate))
            t, last, wire = 2e-3, None, 0.0
            for p in seen:
                req = bytes.fromhex(p["req"])
                rsp = build_frame(T_BUS_RSP, p["seq"], ADDR.pack(p["addr"], OP_POLL)
                                  + filler(p["addr"], p["seq"], p["resp"]))
                if last is not None:          # la pausa de veritat entre interrogacions
                    t += max(5e-4, p["t"] - last - wire)
                last, wire = p["t"], sc.length(req) + 3e-4 + sc.length(rsp)
                sc.reqs.append((t, req))
                t += sc.length(req) + 3e-4
                if p["status"] == "ok" or self.all_answers:
                    sc.rsps.append((t, rsp))
                t += sc.length(rsp)
            sig = sc.signals()
            write_bin(folder, {n: sig[n] for n in ("conv1.RO", "conv2.DI", "conv2.DE",
                                                    "conv2.RO", "conv1.DI")})


def campaign(tmp_path, bus, **saleae):
    m = BusMaster(bus, list(bus.slaves), seed=1, timeout=0.03, revert_s=0.3)
    probe = FakeSaleae(m, **saleae)
    v = StepVerifier(probe, m, str(tmp_path / "live"), chunk_s=0.5)
    try:
        doc = BusStress(m, {a: f"P{a}" for a in bus.slaves}, INSTALLS["generic"], OPTS,
                        say=lambda s: None, verify=v).run()
    finally:
        v.close()
    return doc, probe


def checked(doc):
    return [s for s in doc["steps"] if s.get("wire")]


def test_an_honest_run_is_confirmed_step_by_step(tmp_path):
    doc, probe = campaign(tmp_path, PacedBus(2))
    steps = checked(doc)
    assert len(steps) >= 10 and probe.captures >= len(steps)
    assert all(s["wire"]["ok"] for s in steps), [s["wire"]["notes"] for s in steps]
    line = next(ln for ln in summary_lines(doc, INSTALLS["generic"]) if "Saleae" in ln)
    assert f"{len(steps)} de {len(steps)} esglaons" in line
    live = json.load(open(tmp_path / "live" / LIVE_FILE, encoding="utf-8"))
    assert live["finished"] and live["history"]
    # les captures bones no es guarden
    assert not glob.glob(str(tmp_path / "live" / "*" / "digital_*.bin"))


def test_an_adapter_that_cheats_on_speed_is_caught(tmp_path):
    doc, _ = campaign(tmp_path, PacedBus(2), cable_baud=lambda b: min(b, 230400))
    by = {(s["stage"], s["value"]): s for s in checked(doc)}
    assert by[("instal.lacio", 115200)]["wire"]["ok"]
    bad = by[("velocitat", 307200)]["wire"]
    assert not bad["ok"]
    assert bad["generated"]["req"]["baud"] == pytest.approx(230400, rel=1e-3)
    assert any("la central diu 307200 bps i al cable van a 2304" in n
               or "i al cable van a 2303" in n for n in bad["notes"])
    assert glob.glob(str(tmp_path / "live" / "*" / "digital_*.bin"))   # aquestes si
    text = "\n".join(summary_lines(doc, INSTALLS["generic"]))
    assert "No coincideixen" in text and "velocitat 307200 bps" in text
    assert exit_code(doc) == 0             # la instal.lacio quadra: trobar-ho no es error


def test_if_even_the_normal_installation_does_not_match_the_run_fails(tmp_path):
    doc, _ = campaign(tmp_path, PacedBus(1), cable_baud=lambda b: b * 0.9)
    assert not checked(doc)[0]["wire"]["ok"] and exit_code(doc) == 1


def test_answers_that_reach_the_cable_but_not_the_test(tmp_path):
    bus = PacedBus(1)
    bus.drop_resp = {1: 7}                  # el PC en perd 1 de cada 7...
    doc, _ = campaign(tmp_path, bus, all_answers=True)    # ...pero al cable hi son
    nominal = checked(doc)[0]["wire"]
    assert not nominal["ok"]
    assert any("arriben senceres al cable" in n for n in nominal["notes"])


def test_only_polls_fully_inside_the_capture_count():
    trace = [dict(t=10.0, dur=0.005), dict(t=10.5, dur=0.005),     # ha comencat abans
             dict(t=10.95, dur=0.05),                               # acaba despres
             dict(t=10.6, dur=0.2)]                                 # timeout sencer: val
    assert StepVerifier._inside(trace, 10.0, 11.0) == [trace[1], trace[3]]


def test_a_dead_analysis_process_is_replaced(tmp_path):
    bus = PacedBus(1)
    m = BusMaster(bus, [1], seed=1, timeout=0.03, revert_s=0.3)
    v = StepVerifier(FakeSaleae(m), m, str(tmp_path), chunk_s=0.3)
    try:
        v.pool.shutdown()
        v.pool._broken = "mort"                        # com si hagues caigut
        v._submit(str(tmp_path / "x"), [], dict(stage="s", value=1, unit="", baud=115200),
                  0.3, 0.3)
        assert v._step[0].result(timeout=60)["polls"] == 0
    finally:
        v.close()


# ------------------------------------------------------------------ panell
def show(data, now=None):
    con = Console(width=120, record=True, file=io.StringIO())
    con.print(panel(data, now))
    return con.export_text()


LIVE = dict(updated=100.0, step=dict(stage="velocitat", value=307200, unit="bps",
                                     baud=307200, gap_ms=0),
            chunk=12, coverage=0.97, ok=False, notes=["la central diu 307200 bps i al cable "
                                                      "van a 230400 (-25.00%)"],
            cable="230400 bps",
            generated=dict(req=dict(baud=230400.0, seen=40, expected=40, point="conv1.RO"),
                           pause_us=dict(p50=900.0, min=850.0, max=990.0, n=40),
                           reply_us=dict(p50=310.0, min=300.0, max=330.0, n=40)),
            points={"conv1.RO": dict(req=40, rsp=0, baud_req=230400.0, baud_rsp=None,
                                     skew=1.5, activity=900)},
            enables={"conv2.DE": dict(hold_us=dict(p50=12.0, min=11.0, max=13.0, n=40),
                                      free_us=dict(p50=290.0, min=280.0, max=300.0, n=40),
                                      overlaps=0)},
            history=[dict(ok=True, baud=115200.0, claimed=115200),
                     dict(ok=False, baud=230400.0, claimed=307200)])


def test_panel_shows_speed_claimed_and_measured():
    text = show(LIVE, now=101.0)
    assert "diem 307200 bps" in text and "al cable 230400 bps (-25.00%)" in text
    assert "NO COINCIDEIX" in text and "pausa real 0.90 ms" in text
    assert "deixa anar en 12.0 µs" in text and "temps mirat 97%" in text


def test_panel_says_when_data_is_stale_or_finished():
    assert "sense dades fa 30 s" in show(LIVE, now=130.0)
    assert "ACABAT" in show(dict(LIVE, finished=True), now=500.0)
    assert "Esperant" in show(None)


def test_panel_finds_the_newest_live_folder(tmp_path):
    for name in ("vell", "nou"):
        (tmp_path / name).mkdir()
        (tmp_path / name / LIVE_FILE).write_text("{}", encoding="utf-8")
        time.sleep(0.05)
    assert find_live(str(tmp_path)).endswith("nou")


# ------------------------------------------------------------------ CLI
def test_cli_bus_with_saleae(monkeypatch, tmp_path, capsys):
    bus = PacedBus(2)

    class Probe(FakeSaleae):
        def __init__(self, channels, *a):
            super().__init__(None)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    made = []

    def fake_verifier(probe, master, *a, **k):
        probe.master = master
        made.append(StepVerifier(probe, master, *a, **k))
        return made[-1]

    monkeypatch.setattr("rs485_labtest.probe.SaleaeProbe", Probe)
    monkeypatch.setattr("rs485_labtest.saleae_live.StepVerifier", fake_verifier)
    monkeypatch.setattr(cli, "open_port", lambda *a: bus)
    monkeypatch.setattr(cli, "_start_slave", lambda a: type("P", (), {"poll": lambda s: None})())
    monkeypatch.setattr(cli, "_stop_slave", lambda p: None)
    with pytest.raises(SystemExit) as ei:
        cli.main(["bus", "--port", "M", "--slave-ports", "A", "B", "--install", "generic",
                  "--nominal", "0.3", "--duration", "0.2", "--soak", "0.3",
                  "--max-baud", "230400", "--label", "t", "--live", "plain", "--notify", "off",
                  "--ch", "0=conv1.RO", "1=conv2.DI", "2=conv2.DE", "--no-panel",
                  "--outdir", str(tmp_path)])
    assert ei.value.code == 0
    out = capsys.readouterr().out
    assert "verifica cada esglao" in out and "rs485-labtest saleae-panell" in out
    assert "al cable:" in out
    md = open(glob.glob(str(tmp_path / "rs485bus_t_*.md"))[0], encoding="utf-8").read()
    assert "El que diu el test i el que hi ha al cable" in md
    assert json.load(open(glob.glob(str(tmp_path / "*_saleae" / LIVE_FILE))[0],
                          encoding="utf-8"))["finished"]


def test_half_screen_panel_fits_and_names_every_signal():
    """Mitja pantalla del laboratori: 91 columnes i 44 files."""
    from rs485_labtest.wire import analyze

    sc = Scene(n=20)
    sig = sc.signals(hold=22e-6)
    r, _ = analyze({f"conv1.{p}": sig[f"conv2.{p}"] for p in ("DE", "DI", "RO")}, sc.trace,
                   115200)
    data = dict(LIVE, ok=True, notes=[], waves=r["waves"], generated=r["generated"],
                points={n: dict(req=p["req"]["seen"], rsp=p["rsp"]["seen"], skew=0.1,
                                baud_req=(p["req"]["bits"] or {}).get("baud"),
                                baud_rsp=(p["rsp"]["bits"] or {}).get("baud"),
                                activity=p["activity"]) for n, p in r["points"].items()},
                enables=r["enables"])
    con = Console(width=91, height=44, record=True, file=io.StringIO())
    con.print(panel(data, 101.0, height=44, width=91))
    lines = con.export_text().rstrip().splitlines()
    text = "\n".join(lines)
    assert len(lines) <= 44 and max(map(len, lines)) <= 91
    assert "conv1.DI   entra al driver · 20 preguntes · 1152" in text
    assert "conv1.RO   surt del receptor · 20 respostes" in text
    assert "a dalt parla, a baix escolta · deixa anar en 22.0 µs" in text
    assert "intercanvi sencer" in text and "0xA5" in text


def test_inside_tmux_the_panel_goes_to_the_right_half(monkeypatch):
    from rs485_labtest import saleae_live

    calls = []

    def run(cmd, **k):
        calls.append(cmd[1:])
        out = {"list-panes": "%1 \n%7 1\n", "split-window": "%9\n"}.get(cmd[1], "")
        return type("R", (), {"stdout": out})()

    monkeypatch.setenv("TMUX", "x")
    monkeypatch.setenv("TMUX_PANE", "%1")
    monkeypatch.setattr(saleae_live.subprocess, "run", run)
    assert "dreta" in saleae_live.open_panel("carpeta")
    assert ["kill-pane", "-t", "%7"] in calls              # el d'abans
    split = next(c for c in calls if c[0] == "split-window")
    assert "-h" in split and "50%" in split and "saleae-panell" in split[-1]
    assert ["set-option", "-p", "-t", "%9", "@saleae", "1"] in calls
