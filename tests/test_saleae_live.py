"""Mode bus verificat amb el Saleae mentre corre."""

import glob
import threading
import time
from contextlib import contextmanager

import pytest

from fake_bus import FakeBus
from rs485_labtest import cli
from rs485_labtest.bus import ADDR, OP_POLL, BusMaster, filler
from rs485_labtest.bus_stress import INSTALLS, BusStress, Options, exit_code, summary_lines
from rs485_labtest.protocol import T_BUS_RSP, build_frame
from rs485_labtest.saleae_live import StepVerifier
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
        v._submit(str(tmp_path / "x"), [], dict(stage="s", baud=115200))
        assert v._step[0].result(timeout=60)["polls"] == 0
    finally:
        v.close()


class FakeWindow:
    """El Logic 2: apunta quan li fan gravar."""

    def __init__(self, works=True):
        self.log, self.works, self.view_ms = [], works, 0

    def only_frames(self, names):
        self.names = names

    def record(self):
        self.log.append("grava")
        return self.works

    def stop(self):
        self.log.append("atura")


@pytest.mark.parametrize("works", [True, False])
def test_with_logic2_each_step_is_measured_and_then_recorded_live(tmp_path, monkeypatch, works):
    monkeypatch.setattr("rs485_labtest.saleae_live.MEASURE_S", 0.5)
    m = BusMaster(PacedBus(1), [1], seed=1, timeout=0.03, revert_s=0.3)
    probe, window = FakeSaleae(m), FakeWindow(works)
    v = StepVerifier(probe, m, str(tmp_path), window=window)
    rec = dict(stage="genera", value=115200, unit="bps", baud=115200)
    try:
        with v.around(rec):
            m.run_traffic(lambda k: (4, 8), 0, 0, 1.8)
        wire = v.check(rec)
    finally:
        v.close()
    assert probe.bitrate == 115200 and wire["ok"]
    if works:                                    # una captura de mesura, i en directe
        assert probe.captures == 1 and window.log == ["atura", "grava", "atura"]
    else:                                        # si la finestra falla, es mesura igual
        assert probe.captures > 1


# ------------------------------------------------------------------ CLI
def test_logic2_can_be_frozen_and_starts_over_now_and_then(tmp_path, monkeypatch):
    monkeypatch.setattr("rs485_labtest.saleae_live.MEASURE_S", 0.3)
    monkeypatch.setattr("rs485_labtest.saleae_live.LIVE_S", 0.5)
    m = BusMaster(PacedBus(1), [1], seed=1, timeout=0.03, revert_s=0.3)
    window, said = FakeWindow(), []
    v = StepVerifier(FakeSaleae(m), m, str(tmp_path), window=window)
    v.say = said.append
    timers = [threading.Timer(t, v.freeze) for t in (1.8, 2.9)]       # congela i descongela
    try:
        for t in timers:
            t.start()
        with v.around(dict(stage="genera", value=230400, unit="bps", baud=230400)):
            m.run_traffic(lambda k: (4, 8), 0, 0, 3.4)
    finally:
        v.close()
    assert window.log[:4] == ["atura", "grava", "atura", "grava"]     # cada LIVE_S, de nou
    assert "CONGELAT" in said[0] and "en directe" in said[1]
    assert window.log[-1] == "atura" and 4 < window.view_ms < 7


def test_a_step_shorter_than_the_measure_does_not_start_a_recording(tmp_path):
    m = BusMaster(PacedBus(1), [1], seed=1, timeout=0.03, revert_s=0.3)
    window = FakeWindow()
    v = StepVerifier(FakeSaleae(m), m, str(tmp_path), window=window)
    try:
        with v.around(dict(stage="genera", value=115200, unit="bps", baud=115200)):
            m.run_traffic(lambda k: (4, 8), 0, 0, 0.5)
    finally:
        v.close()
    assert window.log == ["atura"]


def test_cli_bus_with_saleae(monkeypatch, tmp_path, capsys):
    bus = PacedBus(2)

    class Probe(FakeSaleae):
        master = property(lambda self: made[-1].master, lambda self, v: None)

        def __init__(self, channels, *a):
            super().__init__(None)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    made = []

    def fake_verifier(probe, master, *a, **k):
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
                  "--ch", "0=conv1.RO", "1=conv2.DI", "2=conv2.DE", "--headless",
                  "--outdir", str(tmp_path)])
    assert ei.value.code == 0
    out = capsys.readouterr().out
    assert "FALS · 0=conv1.RO" in out and "no s'obre: has demanat --headless" in out
    assert "al cable:" in out
    md = open(glob.glob(str(tmp_path / "rs485bus_t_*.md"))[0], encoding="utf-8").read()
    assert "El que diu el test i el que hi ha al cable" in md
