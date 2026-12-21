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
    assert (q.type, q.data["modul"], q.data["seq"]) == ("pregunta", 2, 548)
    assert (a.type, a.data["modul"], a.data["seq"]) == ("resposta", 2, 548)
    assert q.start_time == 0 and q.end_time == pytest.approx((len(REQ) - 1) * 1e-4 + 9e-5)


def test_bad_crc_cut_frames_and_noise_are_shown(hla):
    bad = bytearray(REQ)
    bad[12] ^= 1
    assert [f.data["que"] for f in feed(hla, bad)] == ["CRC DOLENT"]
    got = feed(hla, REQ[:9]) + feed(hla, RSP, 0.05)          # l'altra no se'n ressent
    assert [f.type for f in got] == ["dolenta", "resposta"]
    assert got[0].data["que"] == "trama a mitges"
    got = feed(hla, b"\x00\xFF" + REQ, 0.1)
    assert [f.type for f in got][-1] == "pregunta"
    assert "byte trencat" in [f.data["que"] for f in feed(hla, REQ, 0.2, broken={5})
                              if f.type == "dolenta"]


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

        def add_high_level_analyzer(self, folder, name, *, input_analyzer, label):
            calls.append((name, label, input_analyzer))

    add_analyzers(Cap(), {1: "C.DE", 3: "C.RO"}, 230400, 2)
    assert calls == [("Async Serial", "C.RO bytes",
                      {"Input Channel": 3, "Bit Rate (Bits/s)": 230400,
                       "Stop Bits": "2 Stop Bits"}),
                     (FRAMES, "C.RO trames", "C.RO bytes")]


def test_only_the_last_recordings_stay_open():
    from rs485_labtest.logic2 import KEEP_TABS, Logic2Window

    w = Logic2Window.__new__(Logic2Window)
    w.tabs, closed, now = [], [], {}
    w._js = lambda e: f"Logic 2 [Logic 8 - Connected] [Session {now['n']}]"
    w._click = lambda e: closed.append(e.split('==="')[1].split('"')[0]) or True
    for n in (1, 2, 2, 3, 4, 5, 6, 7):               # la 2, gravada dos cops
        now["n"] = n
        w._remember_tab()
    assert closed == ["Session 1", "Session 2"]
    assert w.tabs == [f"Session {n}" for n in range(3, 3 + KEEP_TABS)]


def test_the_button_is_pressed_until_it_obeys():
    from rs485_labtest.logic2 import Logic2Window

    w = Logic2Window.__new__(Logic2Window)
    clicks = []
    w.recording = lambda: len(clicks) < 2            # no fa cas fins al segon clic
    w._click = lambda e: clicks.append(1) or True
    assert w.stop() is True and len(clicks) == 2
