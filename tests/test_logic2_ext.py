"""L'analitzador que corre dins del Logic 2, amb el modul de Saleae de mentida."""

import importlib.util
import sys
import types
from pathlib import Path

import pytest

from rs485_labtest.bus import ADDR, OP_POLL, POLL, filler
from rs485_labtest.logic2 import EXTENSION, FRAMES
from rs485_labtest.protocol import T_BUS_REQ, T_BUS_RSP, build_frame


class Frame:
    def __init__(self, type, start_time, end_time, data):
        self.type, self.start_time, self.end_time, self.data = type, start_time, end_time, data


@pytest.fixture
def hla(monkeypatch):
    stub = types.ModuleType("saleae.analyzers")
    stub.AnalyzerFrame, stub.HighLevelAnalyzer = Frame, object
    stub.NumberSetting = lambda **k: 100000            # la velocitat demanada
    monkeypatch.setitem(sys.modules, "saleae.analyzers", stub)
    spec = importlib.util.spec_from_file_location("hla", Path(EXTENSION) / "HighLevelAnalyzer.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.BusFrames()


def feed(hla, data, t=0.0, broken=()):
    out = []
    for i, b in enumerate(data):
        info = {"data": bytes([b])}
        if i in broken:
            info["error"] = "framing"
        got = hla.decode(Frame("data", t + i * 1e-4, t + i * 1e-4 + 9e-5, info))
        out += got if isinstance(got, list) else [got] if got else []
    return out


REQ = build_frame(T_BUS_REQ, 548, ADDR.pack(2, OP_POLL) + POLL.pack(8, 0) + b"\xA5\x00")
RSP = build_frame(T_BUS_RSP, 548, ADDR.pack(2, OP_POLL) + filler(2, 548, 8))


def test_question_and_answer_carry_module_and_number(hla):
    q, a = feed(hla, REQ) + feed(hla, RSP, 0.01)
    assert (q.type, q.data["modul"], q.data["num"]) == ("pregunta", "2", "548")
    assert (a.type, a.data["modul"], a.data["num"]) == ("resposta", "2", "548")
    # un byte cada 100 us son 10 bits a 100000 bps, i de l'una a l'altra van 7,8 ms
    assert (q.data["velocitat"], q.data["dif"], q.data["crc"]) == ("100000", "+0.0%", "bo")
    assert a.data["silenci"].endswith("ms") and q.data["silenci"] == "-"
    assert list(q.data) == list(a.data)              # les mateixes columnes a la taula
    assert q.start_time == 0 and q.end_time == pytest.approx((len(REQ) - 1) * 1e-4 + 9e-5)


def test_real_speed_is_measured_on_each_frame(hla):
    out = []
    for i, b in enumerate(REQ):                      # un 7,2% mes de pressa
        t = i * 1e-4 / 1.072
        out += hla.decode(Frame("data", t, t + 8e-5, {"data": bytes([b])})) or []
    assert (out[0].data["velocitat"], out[0].data["dif"]) == ("107200", "+7.2%")


def test_bad_crc_cut_frames_and_noise_are_shown(hla):
    bad = bytearray(REQ)
    bad[12] ^= 1
    got = feed(hla, bad)
    assert [(f.data["que"], f.data["crc"]) for f in got] == [("CRC DOLENT", "DOLENT")]
    got = feed(hla, REQ[:9], 0.05) + feed(hla, RSP, 0.1)      # l'altra no se'n ressent
    assert [f.type for f in got] == ["dolenta", "resposta"]
    assert got[0].data["que"] == "trama a mitges"
    assert [f.data["que"] for f in feed(hla, REQ, 0.2, broken={5})][0] == "byte trencat"


def test_stray_bytes_are_one_mark_and_a_couple_are_ignored(hla):
    got = feed(hla, b"\x00\xFF\x10\x20" + REQ)
    assert [(f.type, f.data["bytes"]) for f in got] == [("dolenta", "4"),
                                                        ("pregunta", str(len(REQ)))]
    assert [f.type for f in feed(hla, b"\x00" + REQ, 0.1)] == ["pregunta"]
    assert [f.type for f in feed(hla, REQ, 0.2)] == ["pregunta"]


def test_extension_declares_the_name_the_program_asks_for():
    import json

    ext = json.loads((Path(EXTENSION) / "extension.json").read_text(encoding="utf-8"))
    assert list(ext["extensions"]) == [FRAMES]


def test_analyzers_go_on_data_signals_at_the_right_speed():
    from rs485_labtest.logic2 import add_analyzers

    calls = []

    class Cap:
        def add_analyzer(self, name, *, label, settings):
            calls.append((name, label, settings))
            return label

        def add_high_level_analyzer(self, folder, name, *, input_analyzer, settings, label):
            calls.append((name, label, input_analyzer, settings))

    add_analyzers(Cap(), {1: "C.DE", 3: "C.RO"}, 230400, 2)
    assert calls == [("Async Serial", "C.RO bytes",
                      {"Input Channel": 3, "Bit Rate (Bits/s)": 230400,
                       "Stop Bits": "2 Stop Bits"}),
                     (FRAMES, "C.RO trames", "C.RO bytes",
                      {"baud": 230400})]


def test_only_the_last_recordings_stay_open():
    from rs485_labtest.logic2 import KEEP_TABS, Logic2Window

    w = Logic2Window.__new__(Logic2Window)
    w.tabs, closed, now = [], [], {}
    w._js = lambda e: f"Logic 2 [Logic 8 - Connected] [Session {now['n']}]"
    w._close_tab = closed.append
    for n in (1, 2, 2, 3, 4, 5, 6, 7):               # la 2, gravada dos cops
        now["n"] = n
        w._remember_tab()
    assert closed == [f"Session {n}" for n in range(1, 8 - KEEP_TABS)]
    assert w.tabs == [f"Session {n}" for n in range(8 - KEEP_TABS, 8)]


def test_the_button_is_pressed_until_it_obeys():
    from rs485_labtest.logic2 import Logic2Window

    w = Logic2Window.__new__(Logic2Window)
    clicks = []
    w.recording = lambda: len(clicks) < 2            # no fa cas fins al segon clic
    w._click = lambda e: clicks.append(1) or True
    assert w.stop() is True and len(clicks) == 2


def test_the_view_fits_one_exchange_at_each_speed():
    from rs485_labtest.logic2 import view_for

    assert 10 < view_for(57600) < 16 and 4 < view_for(230400) < 7


def test_it_does_not_record_if_the_computer_runs_out_of_memory(monkeypatch):
    from rs485_labtest import logic2

    w = logic2.Logic2Window.__new__(logic2.Logic2Window)
    monkeypatch.setattr(logic2, "free_mb", lambda: 500)
    assert w.record() is False


def test_a_bloated_logic2_is_reopened(monkeypatch):
    from rs485_labtest import logic2

    log = []
    monkeypatch.setattr(logic2, "is_open", lambda port: not log)
    monkeypatch.setattr(logic2, "logic2_mb", lambda: 4300)
    monkeypatch.setattr(logic2, "_close_logic2", lambda: log.append("tancat"))
    monkeypatch.setattr(logic2, "find_logic2", lambda: None)
    assert "no trobo" in logic2.open_logic2(1) and log == ["tancat"]


@pytest.mark.parametrize("stopbits", [1, 2])
def test_the_real_logic2_accepts_our_analyzers(tmp_path, stopbits):
    """Contra el servidor de debo: un Logic 2 fals s'empassa qualsevol parametre."""
    import time

    automation = pytest.importorskip("saleae.automation")
    from rs485_labtest.logic2 import add_analyzers

    with automation.Manager.launch(headless=True, port=10990 + stopbits,
                                   connect_timeout_seconds=40) as m:
        dev = next(d for d in m.get_devices(include_simulation_devices=True)
                   if d.device_type.name == "LOGIC_8")
        with m.start_capture(device_id=dev.device_id,
                             device_configuration=automation.LogicDeviceConfiguration(
                                 enabled_digital_channels=[1, 3],
                                 digital_sample_rate=25_000_000)) as cap:
            time.sleep(0.2)
            cap.stop()
            add_analyzers(cap, {1: "C.DE", 3: "C.RO"}, 57600, stopbits)


def test_the_table_is_cleaned_only_once_per_tab():
    from rs485_labtest.logic2 import Logic2Window

    w = Logic2Window.__new__(Logic2Window)
    w._cleaned, clicks, title = None, [], ["Session 1"]
    w._js = lambda e: title[0] if e == "document.title" else True
    w._wait_for = lambda *a: True
    w._click = lambda e, button="left": clicks.append(button) or True
    w._cdp = lambda *a, **k: {}
    w.only_frames(["C.RO"])
    w.only_frames(["C.RO"])
    assert clicks == ["right", "left"]
    title[0] = "Session 2"
    w.only_frames(["C.RO"])
    assert clicks == ["right", "left"] * 2
