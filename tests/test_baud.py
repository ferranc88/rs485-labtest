"""Tests de baud rates alts i no estandard (p.ex. 307200) i del seu maneig."""

import struct
import types

import pytest

import rs485_labtest.transport as transport
from fakes import FakeTransport, PerfectDUT
from rs485_labtest.battery import battery_plan
from rs485_labtest.cli import build_parser
from rs485_labtest.engine import TestEngine, min_exchange_timeout
from rs485_labtest.protocol import HDR_LEN, T_CMD_BAUD, FrameReader
from rs485_labtest.transport import BaudNotSupported, open_port


# --------------------------------------- timeout escala amb baud i mida de trama
def test_min_exchange_timeout_keeps_base_for_small_fast_frames():
    # 64 B a 307200: el temps fisic es negligible, es mante el base (0.5)
    assert min_exchange_timeout(307200, 64, 0.5) == 0.5


def test_min_exchange_timeout_grows_for_big_frames_at_low_baud():
    # 250 B a 9600: anada+tornada ~0.54 s > 0.5 s -> el timeout ha de creixer
    t = min_exchange_timeout(9600, 250, 0.5)
    frame_bits = (HDR_LEN + 250 + 2) * 10
    rtt = frame_bits / 9600 * 2.0
    assert t > rtt                      # deixa marge per sobre del temps fisic
    assert t > 0.5                      # i supera el base fix


def test_failsafe_paused_at_9600_would_not_false_timeout():
    # el cas real del camp: 250 B a 9600 necessita mes de 0.5 s
    assert min_exchange_timeout(9600, 250, 0.5) >= 0.54 * 1.5


# --------------------------------------------------- el valor passa pel pipeline
def test_cmd_baud_payload_roundtrips_nonstandard_value():
    # 307200 (no estandard) ha de cabre net al camp uint32 de CMD_BAUD
    payload = struct.pack("<I", 307200)
    assert struct.unpack("<I", payload)[0] == 307200


def test_battery_plan_accepts_high_and_nonstandard_bauds():
    plan = battery_plan("smoke", [307200, 2000000], 115200)
    names = [n for n, _, _ in plan]
    assert "__setbaud__307200" in names
    assert "turnaround_gap0@307200" in names
    assert "idle_monitor@2000000" in names


# ------------------------------------------------- canvi remot a baud no estandard
def test_set_remote_baud_to_nonstandard_value():
    tp = FakeTransport(PerfectDUT())
    eng = TestEngine(tp, seed=1)
    assert eng.set_remote_baud(307200) is True
    assert tp.baudrate == 307200


def test_engine_reports_running_baud_in_results():
    tp = FakeTransport(PerfectDUT(), baudrate=307200)
    eng = TestEngine(tp, seed=1)
    res = eng.run_traffic_test("sanity", "counter", 8, 0, duration_s=0.2)
    assert res["baud"] == 307200


# ------------------------------------------- sostre de l'adaptador: fallo net
def test_set_remote_baud_above_ceiling_returns_false_not_crash():
    # El slave accepta el CMD_BAUD, pero el nostre extrem no pot amb aquest baud:
    # ha de retornar False (aquell baud es salta) sense tombar la bateria.
    tp = FakeTransport(PerfectDUT(), max_baud=1_000_000)
    eng = TestEngine(tp, seed=1)
    assert eng.set_remote_baud(3_000_000) is False


# ------------------------------------------------ open_port tradueix l'error
def _fake_serial_module(raise_exc):
    ns = types.SimpleNamespace(
        PARITY_NONE="N", PARITY_EVEN="E", PARITY_ODD="O",
        STOPBITS_ONE=1, STOPBITS_ONE_POINT_FIVE=1.5, STOPBITS_TWO=2,
        SerialTimeoutException=transport.WriteTimeout)

    def _serial(**kwargs):
        raise raise_exc
    ns.Serial = _serial
    return ns


def test_open_port_translates_baud_valueerror(monkeypatch):
    monkeypatch.setattr(transport, "serial",
                        _fake_serial_module(ValueError("invalid baudrate")))
    with pytest.raises(BaudNotSupported) as ei:
        open_port("/dev/ttyUSB0", 5_000_000)
    assert "5000000" in str(ei.value)


def test_open_port_missing_device_gives_clean_error(monkeypatch):
    from rs485_labtest.transport import PortUnavailable
    monkeypatch.setattr(transport, "serial", _fake_serial_module(
        FileNotFoundError(2, "No such file or directory")))
    monkeypatch.setattr(transport, "available_ports",
                        lambda: ["/dev/ttyACM0", "/dev/ttyACM1"])
    with pytest.raises(PortUnavailable) as ei:
        open_port("/dev/ttyUSB0", 115200)
    msg = str(ei.value)
    assert "/dev/ttyUSB0" in msg                 # el port que ha fallat
    assert "/dev/ttyACM0" in msg                 # i els que si que hi son
    assert "ttyACM0" in msg and "no such file" in msg.lower()


def test_open_port_permission_denied_hints_dialout(monkeypatch):
    from rs485_labtest.transport import PortUnavailable
    monkeypatch.setattr(transport, "serial", _fake_serial_module(
        PermissionError(13, "Permission denied")))
    monkeypatch.setattr(transport, "available_ports", lambda: [])
    with pytest.raises(PortUnavailable) as ei:
        open_port("/dev/ttyACM0", 115200)
    assert "dialout" in str(ei.value)


def test_serial_transport_baud_setter_translates_error():
    class _Ser:
        baudrate = 115200

        def __setattr__(self, k, v):
            if k == "baudrate":
                raise OSError("device busy")
            object.__setattr__(self, k, v)

    st = transport.SerialTransport.__new__(transport.SerialTransport)
    st._ser = _Ser()
    with pytest.raises(BaudNotSupported):
        st.baudrate = 921600


def test_run_baud_offset_within_tolerance_passes():
    from fakes import BaudSensitiveDUT
    from rs485_labtest.battery import verdict

    tp = FakeTransport(BaudSensitiveDUT(nominal=115200, tolerance_pct=1.5))
    eng = TestEngine(tp, seed=1)
    res = eng.run_baud_offset_test("baud_offset+1%", 1.0, duration_s=0.3, timeout=0.05)
    assert res["ok"] > 0
    assert tp.baudrate == 115200            # baud restaurat al nominal
    assert res["baud"] == 115200            # el resultat referencia el nominal
    assert res["baud_skewed"] == 116352
    res["offset_required"] = True
    assert verdict(res, 0.0, 0.0)[0] == "PASS"


def test_run_baud_offset_beyond_tolerance_reports_margin_as_info():
    from fakes import BaudSensitiveDUT
    from rs485_labtest.battery import verdict

    tp = FakeTransport(BaudSensitiveDUT(nominal=115200, tolerance_pct=1.5))
    eng = TestEngine(tp, seed=1)
    res = eng.run_baud_offset_test("baud_offset+3%", 3.0, duration_s=0.3, timeout=0.05)
    assert res["ok"] == 0                   # el link ja no aguanta el desajust
    assert tp.baudrate == 115200
    res["offset_required"] = False
    v, reasons = verdict(res, 0.0, 0.0)
    assert v == "INFO"
    assert "desajust +3.0%" in reasons[0]


def test_run_baud_offset_ceiling_restores_and_verdicts():
    from rs485_labtest.battery import verdict

    tp = FakeTransport(PerfectDUT(), max_baud=115200)   # no pot pujar gens
    eng = TestEngine(tp, seed=1)
    res = eng.run_baud_offset_test("baud_offset+2%", 2.0, duration_s=0.1)
    assert res.get("baud_set_failed")
    assert tp.baudrate == 115200
    res["offset_required"] = False
    assert verdict(res, 0.0, 0.0)[0] == "INFO"
    res["offset_required"] = True
    assert verdict(res, 0.0, 0.0)[0] == "FAIL"


def test_battery_plan_includes_offset_entries_at_base_baud():
    from rs485_labtest.battery import BAUD_OFFSETS_PCT

    plan = battery_plan("smoke", [], 115200)
    offs = [n for n, k, _ in plan if k == "offset"]
    assert offs == [f"baud_offset{o:+g}%@115200" for o in BAUD_OFFSETS_PCT]


def test_battery_plan_offsets_excluded_when_not_selected():
    plan = battery_plan("smoke", [], 115200, tests=["sanity"])
    assert not any(k == "offset" for _, k, _ in plan)


def test_battery_plan_offsets_included_when_selected():
    plan = battery_plan("smoke", [], 115200, tests=["baud_offset"])
    kinds = [k for _, k, _ in plan]
    assert kinds.count("offset") == 6
    assert kinds.count("traffic") == 0


# ----------------------------------------- escombrat fi del marge (find_baud_margin)
def test_find_baud_margin_locates_the_breaking_point():
    from fakes import BaudSensitiveDUT
    tp = FakeTransport(BaudSensitiveDUT(nominal=115200, tolerance_pct=2.0))
    eng = TestEngine(tp, seed=1)
    r = eng.find_baud_margin(+1, step_pct=0.25, max_pct=4.0, duration_s=0.1)
    assert r["first_bad_pct"] is not None            # s'ha trobat el trencament
    assert 1.8 <= r["margin_pct"] <= 2.25            # a prop de la tolerancia real
    assert not r["ceiling"] and not r["reached_max"]
    assert tp.baudrate == 115200                     # baud restaurat al final


def test_find_baud_margin_negative_direction():
    from fakes import BaudSensitiveDUT
    tp = FakeTransport(BaudSensitiveDUT(nominal=115200, tolerance_pct=2.0))
    eng = TestEngine(tp, seed=1)
    r = eng.find_baud_margin(-1, step_pct=0.25, max_pct=4.0, duration_s=0.1)
    assert r["margin_pct"] < 0                        # marge negatiu
    assert -2.25 <= r["margin_pct"] <= -1.8


def test_find_baud_margin_perfect_dut_reaches_max():
    tp = FakeTransport(PerfectDUT())
    eng = TestEngine(tp, seed=1)
    r = eng.find_baud_margin(+1, step_pct=0.5, max_pct=1.0, duration_s=0.1)
    assert r["reached_max"] is True
    assert r["first_bad_pct"] is None
    assert r["margin_pct"] == pytest.approx(1.0)


def test_find_baud_margin_reports_adapter_ceiling():
    # l'adaptador no pot pujar gaire: el limit es el SOSTRE, no el link
    tp = FakeTransport(PerfectDUT(), max_baud=115776)   # ~ +0.5% de 115200
    eng = TestEngine(tp, seed=1)
    r = eng.find_baud_margin(+1, step_pct=0.25, max_pct=4.0, duration_s=0.1)
    assert r["ceiling"] is True
    assert r["margin_pct"] < 1.0


def test_cli_margin_parser():
    args = build_parser().parse_args(
        ["margin", "--port", "A", "--slave-port", "B", "--step", "0.1",
         "--max-offset", "5", "--no-refine"])
    assert args.mode == "margin"
    assert args.step == 0.1 and args.max_offset == 5.0
    assert args.refine is False
    assert build_parser().parse_args(["margin", "--port", "A"]).refine is True


def test_slave_obeys_nonstandard_remote_baud():
    # El costat slave: en rebre CMD_BAUD a 307200, ha de fixar-lo al seu port.
    from rs485_labtest.slave import run_slave

    class OneShot(FakeTransport):
        """Slave que atura el bucle despres del primer canvi de baud."""

        def __init__(self):
            super().__init__(PerfectDUT())
            self._cmds = FrameReader()

        def read(self, size=1):
            data = super().read(size)
            if self.baudrate == 307200:
                raise KeyboardInterrupt
            return data

    tp = OneShot()
    from rs485_labtest.protocol import build_frame
    tp.rx.extend(build_frame(T_CMD_BAUD, 0, struct.pack("<I", 307200)))
    run_slave("fake", 115200, transport=tp)
    assert tp.baudrate == 307200
