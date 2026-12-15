"""Tests de la vista animada del mode bus."""

import io
import json
import sys
import time

import pytest
from rich.console import Console

from fake_bus import FakeBus
from rs485_labtest.bus import BusMaster
from rs485_labtest.bus_stress import INSTALLS, BusStress, Options
from rs485_labtest.bus_view import (
    DROP,
    NAME,
    STAGES,
    TRUNK,
    LiveView,
    ViewState,
    make_view,
    render,
    scene,
    short_port,
    taps,
)

START = dict(k="start", title="T", label="L", baud=115200, nodes={"1": "A", "2": "B"})


def _state(stage, *msgs):
    st = ViewState()
    for m in (START, dict(k="stage", n=stage), *msgs):
        st.apply(m)
    return st


def _text(st, t=0.0, width=110):
    con = Console(width=width, record=True, file=io.StringIO())
    con.print(render(st, t, width, 40))
    return con.export_text()


def _campaign():
    """Tots els missatges d'una corrida de veritat sobre el bus simulat."""
    sent = []
    bus = FakeBus(2)
    bus.node_limit = {2: 300_000}
    m = BusMaster(bus, [1, 2], timeout=0.03, revert_s=0.3)
    BusStress(m, {1: "A", 2: "B"}, INSTALLS["generic"],
              Options(nominal_s=0.5, step_s=0.3, soak_s=0.5, max_baud=460800),
              say=lambda s: None,
              emit=lambda k, **msg: sent.append(dict(k=k, **msg))).run()
    return sent


def test_a_real_run_can_be_drawn_at_every_message():
    st = ViewState()
    st.apply(START)
    sent = _campaign()
    assert [m["n"] for m in sent if m["k"] == "stage"] == list(STAGES)
    assert any(m["k"] == "prog" and m.get("nodes") for m in sent)
    assert any(m["k"] == "done" and m["state"] == "peta" for m in sent)
    for i, m in enumerate(sent):
        st.apply(json.loads(json.dumps(m)))          # com arriba pel pipe
        render(st, i * 0.13, 100, 40)
    assert st.stage == 9 and st.done_stages == set(range(1, 9))


def test_the_poll_goes_out_and_comes_back_in_turn():
    st = _state(2)
    speakers = []
    for k in range(400):
        fr = scene(st, k * 0.02, 80)
        if fr.speaker and (not speakers or speakers[-1] != (fr.speaker, fr.active)):
            speakers.append((fr.speaker, fr.active))
    assert speakers[:4] == [("central", 0), ("modul", 0), ("central", 1), ("modul", 1)]


def test_it_is_drawn_as_one_line_with_everyone_hanging_from_it():
    cv = scene(_state(99), 0, 80).canvas             # bus en repos
    xs = taps(2, 80)
    trunk = cv.row_text(TRUNK)
    assert trunk.startswith(" CENTRAL ═")
    assert [i for i, ch in enumerate(trunk) if ch == "╤"] == xs
    assert set(trunk[9:xs[-1]]) == {"═", "╤"}        # un sol cable, sense branques
    assert all(cv.row_text(DROP)[x] == "│" for x in xs)
    assert "MÒDUL 1" in cv.row_text(NAME) and "MÒDUL 2" in cv.row_text(NAME)


def test_everyone_hears_the_question_but_only_one_answers():
    st = _state(2)
    xs = taps(2, 80)
    drops = [scene(st, k * 0.01, 80) for k in range(120)]
    assert any(all(f.canvas.row_text(DROP)[x] == "▼" for x in xs)
               for f in drops if f.speaker == "central")
    for f in drops:
        if f.speaker == "modul":
            assert f.canvas.row_text(DROP).count("▲") == 1


@pytest.mark.parametrize("n,width", [(1, 60), (3, 74), (8, 94), (16, 94), (40, 60)])
def test_any_number_of_modules_fits_the_screen(n, width):
    st = ViewState()
    st.apply(dict(START, nodes={str(a): f"/dev/ttyACM{a}" for a in range(1, n + 1)}))
    for stage in STAGES:
        st.apply(dict(k="stage", n=stage))
        st.apply(dict(k="step", stage="x", value=1000, unit="B", baud=921600, gap_ms=0,
                      duration_s=1))
        for k in range(60):
            cv = scene(st, k * 0.05, width).canvas
            assert all(len(row) == width for row in cv.cells)
    if n == 40:
        assert "mòduls més que no caben" in _text(st, width=width)


def test_drawing_is_sent_in_runs_not_letter_by_letter():
    text = scene(_state(2), 0.3, 94).canvas.renderable()
    assert len(text.spans) < 60                      # 5 files de 94 caracters


def test_by_id_ports_show_what_tells_them_apart():
    a = short_port("/dev/serial/by-id/usb-FTDI_FT232R_A50285BI-if00-port0", 12)
    b = short_port("/dev/serial/by-id/usb-FTDI_FT232R_B7012XYZ-if00-port0", 12)
    assert a != b and "if00" not in a
    assert short_port("/dev/ttyACM3", 12) == "ttyACM3"


def test_losses_are_visible_and_blamed_on_the_module():
    st = _state(7, dict(k="prog", elapsed=1, rate=9, nodes={"1": [100, 100], "2": [100, 80]}))
    text = _text(st)
    assert "✖ 20%" in text and "el mòdul 2 en perd 20 de 100" in text
    assert any("no contesta" in scene(st, k * 0.05, 80).phrase for k in range(400))


def test_shows_what_the_stage_does_and_why():
    for n, s in STAGES.items():
        text = _text(_state(n))
        assert s.what in text and s.why in text


def test_flood_inside_another_stage_draws_the_flood():
    st = _state(8, dict(k="step", stage="difusio", value=921600, unit="bps", baud=921600,
                        gap_ms=0, duration_s=1, anim="flood"))
    assert "tothom" in scene(st, 0, 80).phrase


# ------------------------------------------------------------------ la mesura no s'espera
def test_a_stuck_view_never_blocks_the_master(capsys):
    view = LiveView([sys.executable, "-c", "import time; time.sleep(30)"])   # no llegeix
    view.say("una linia")
    t0 = time.monotonic()
    for _ in range(5000):
        view.emit("prog", text="x" * 500)
    assert time.monotonic() - t0 < 1.0
    view._proc.kill()
    view.close()
    assert "una linia" in capsys.readouterr().out    # el registre no es perd


def test_if_the_view_dies_the_log_goes_to_the_terminal(capsys):
    view = LiveView([sys.executable, "-c", "pass"])
    view._proc.wait()
    for _ in range(50):
        view.emit("prog")
        time.sleep(0.01)
    view.say("segueixo")
    assert "segueixo" in capsys.readouterr().out
    view.close()


@pytest.mark.parametrize("mode", ["plain", "auto"])
def test_no_view_without_a_terminal(mode, monkeypatch):
    monkeypatch.setattr(sys, "stdout", io.StringIO())
    assert make_view(mode) is None
