"""Mode injecta: al driver del modul hi surt el mateix que entra al del master?"""

import json
import time
from contextlib import contextmanager

import pytest

from rs485_labtest import cli
from rs485_labtest.generate import Keys
from rs485_labtest.inject import (
    PATTERNS,
    conclusion,
    examine,
    lines,
    run,
    send_messages,
    table,
)
from rs485_labtest.wire import Signal
from test_wire import spans, wave, write_bin


class Cable:
    """Port de la central: apunta el que s'hi escriu."""

    def __init__(self, baud=115200):
        self.baudrate, self.out = baud, []

    def write(self, data):
        self.out.append(bytes(data))

    def flush(self): ...

    def close(self): ...


def messages(n=36, baud=115200):
    ser, step = Cable(baud), len(PATTERNS)
    return [m for k in range(n // step)
            for m in send_messages(ser, 0, k, lambda s: None, first=1 + k * step)]


def cable(sent, baud=115200, lose=(), late=0.0, stretch=0.0):
    """Senyal amb aquests missatges; ``lose`` no hi surten."""
    t, frames = 2e-3, []
    for m in sent:
        data = bytes.fromhex(m["frame"])
        if m["seq"] not in lose:
            frames.append((t + late, data))
        t += len(data) * 10 / baud + 3e-3
    return wave(frames, baud, stretch), frames


def test_the_same_on_both_drivers_is_yes_twice():
    sent = messages()
    entry, _ = cable(sent)
    exit_, frames = cable(sent, late=4e-6, stretch=0.1)
    de = spans([(t - 1e-6, t + len(d) * 10 / 115200 + 90e-6) for t, d in frames])
    r = examine({"C.RO": entry, "M1.DI": exit_, "M1.DE": de}, sent, 115200)
    assert (r["pc_ok"], r["conv_ok"], r["pc_why"], r["conv_why"]) == (True, True, [], [])
    p = r["points"]["M1.DI"]
    assert p["arrived"] == p["expected"] == 36
    assert all(s == t == 6 for s, t in p["kinds"].values())
    assert p["same"]["delay_us"] == pytest.approx(4, abs=0.1) and p["same"]["pct"] == 100
    assert r["enables"]["M1.DE"]["drops"] == 0
    assert "| 115200 | SÍ | SÍ | 6/6 |" in table([r])[2]
    text = "\n".join(lines(r, lambda ok: "SI" if ok else "NO"))
    assert "driver del màster?  SI" in text and "36 de 36 missatges idèntics" in text


def test_a_pattern_lost_in_the_converter_is_named():
    sent = messages()
    zeros = {m["seq"] for m in sent if m["kind"] == "tot zeros"}
    r = examine({"C.RO": cable(sent)[0], "M1.DI": cable(sent, lose=zeros)[0]}, sent, 115200)
    assert r["pc_ok"] is True and r["conv_ok"] is False
    assert "falten 6 de 36 missatges (tot zeros 6 de 6)" in r["conv_why"][0]
    assert "NO passa bé el senyal a 115200" in conclusion([r])[0]


def test_what_already_goes_in_wrong_is_not_the_converters_fault():
    sent = messages()
    half = {m["seq"] for m in sent if m["seq"] % 2}
    bad = cable(sent, lose=half)[0]
    r = examine({"C.RO": bad, "M1.DI": bad}, sent, 115200)
    assert r["pc_ok"] is False and r["conv_ok"] is True       # surt el mateix que hi entra
    assert r["points"]["M1.DI"]["expected"] == 18
    assert "ja no arriba bé al driver del màster" in conclusion([r])[1]


def test_with_nothing_good_going_in_the_signals_are_compared_edge_by_edge():
    sent = messages()
    junk = wave([(2e-3 + k * 0.02, bytes([k, 255 - k, 7]) * 9) for k in range(40)], 115200)
    later = Signal(1, [t + 5e-6 for t in junk.edges], junk.end)
    r = examine({"C.RO": junk, "M1.DI": later}, sent, 115200)
    assert (r["pc_ok"], r["conv_ok"]) == (False, True)
    # una altra cosa a l'altra banda: no es dona per bo ni se'l culpa
    other = wave([(2e-3 + k * 0.02, bytes([3, k, 99]) * 9) for k in range(40)], 115200)
    r = examine({"C.RO": junk, "M1.DI": other}, sent, 115200)
    assert r["conv_ok"] is None and "no es pot dir" in "".join(table([r]))
    r = examine({"C.RO": junk, "M1.DI": Signal(1, [], 1.0)}, sent, 115200)
    assert r["conv_ok"] is False and "cap senyal" in r["conv_why"][0]


def test_a_driver_off_during_ones_is_a_note_and_during_zeros_a_no():
    sent = messages()
    exit_, frames = cable(sent)
    bit = 1 / 115200

    def de(kind):
        pairs = []
        for m, (t, d) in zip(sent, frames):
            end = t + len(d) * 10 * bit
            if m["kind"] == kind:                    # s'apaga 3 bits al mig del byte 30
                off = t + 303 * bit
                pairs += [(t, off), (off + 3 * bit, end + 5e-5)]
            else:
                pairs.append((t, end + 5e-5))
        return spans(pairs)

    sig = {"C.RO": exit_, "M1.DI": exit_}
    r = examine({**sig, "M1.DE": de("tot uns")}, sent, 115200)
    assert r["enables"]["M1.DE"]["drops"] == 6 and r["enables"]["M1.DE"]["lost"] == 0
    assert r["conv_ok"] is True and "no es perd res" in lines(r, str)[-1]
    r = examine({**sig, "M1.DE": de("tot zeros")}, sent, 115200)
    assert r["enables"]["M1.DE"]["lost"] == 6 and r["conv_ok"] is False


def test_silence_missing_and_swapped_probes_are_told_apart():
    sent = messages(12)
    good = cable(sent)[0]
    r = examine({"C.RO": good, "M1.DI": Signal(1, [], 1.0)}, sent, 115200)
    assert r["conv_why"] == ["a M1.DI no hi arriba cap senyal"]
    r = examine({"C.RO": good, "M1.DI": Signal(1, [], 1.0), "M1.RO": good}, sent, 115200)
    assert "es veuen a M1.RO, no a M1.DI" in r["conv_why"][0]
    r = examine({"C.RO": good}, sent, 115200)
    assert r["conv_ok"] is None and "no hi ha cap punta al DI" in r["conv_why"][0]
    r = examine({"M1.DI": good}, sent, 115200)
    assert r["pc_ok"] is None and r["conv_ok"] is True


def fake_probe(ports):
    class Probe:
        model, bitrate = "FALS", 0

        def __init__(self, *a):
            self.channels = a[0] if a else {}

        def __enter__(self):
            return self

        def __exit__(self, *a): ...

        @contextmanager
        def capture(self, folder):
            yield lambda: None
            ser = ports[-1]
            t, frames = 2e-3, []
            for d in ser.out:
                frames.append((t, d))
                t += len(d) * 10 / ser.baudrate + 3e-3
            good = ser.baudrate <= 115200              # per sobre, gairebe no passa res
            write_bin(folder, {"C.RO": wave(frames, ser.baudrate),
                               "M1.DI": wave(frames if good else frames[:3], ser.baudrate)})

    return Probe


def test_cli_end_to_end(monkeypatch, tmp_path, capsys):
    ports = []
    monkeypatch.setattr("rs485_labtest.probe.SaleaeProbe", fake_probe(ports))
    monkeypatch.setattr("rs485_labtest.inject.SETTLE_S", 0.0)
    monkeypatch.setattr(cli, "open_port", lambda p, b, *a: ports.append(Cable(b)) or ports[-1])
    with pytest.raises(SystemExit) as ei:
        cli.main(["injecta", "--port", "M", "--bauds", "115200", "230400", "--seconds", "0.3",
                  "--ch", "3=C.RO", "4=M1.DI", "--outdir", str(tmp_path), "--headless"])
    assert ei.value.code == 1
    out = capsys.readouterr().out
    assert "passa bé el senyal a 115200 bps" in out and "NO passa bé el senyal a 230400" in out
    res = json.load(open(next(tmp_path.glob("injecta_*.json")), encoding="utf-8"))
    assert [(r["pc_ok"], r["conv_ok"]) for r in res] == [(True, True), (True, False)]


class Typed:
    """Teclat fals: cada ordre, al cap d'una estona."""

    def __init__(self, *orders):
        self.orders = orders

    def __iter__(self):
        for o in self.orders:
            time.sleep(1.0)
            yield o + "\n"


def test_manual_keeps_sending_live_until_enter(monkeypatch, tmp_path):
    monkeypatch.setattr("rs485_labtest.inject.SETTLE_S", 0.0)
    ports, shown, said = [], [], []

    class Window:
        def stop(self):
            shown.append("atura")

    class Verifier:
        window, probe = Window(), fake_probe(ports)()

        def freeze(self):
            shown.append("congela")

        def show_live(self, baud, stop):
            shown.append(baud)
            stop.wait()

    res = run(lambda b: ports.append(Cable(b)) or ports[-1], Verifier(), [57600, 115200], 0.1,
              str(tmp_path), "N", 1, False, said.append, str,
              keys=Keys(Typed("v", "", "a", "q"), said.append))
    assert [r["baud"] for r in res] == [57600, 115200, 57600]
    assert shown[:4] == ["atura", 57600, "congela", "atura"]
    assert len(ports[0].out) > res[0]["sent"]        # ha seguit enviant despres de mesurar
    nums = [int.from_bytes(d[2:6], "little") for d in ports[0].out]
    assert nums == list(range(1, len(nums) + 1))


def test_a_first_bit_eaten_on_the_way_is_measured_and_named():
    sent, baud = messages(), 460800
    entry, frames = cable(sent, baud)
    bit = 1 / baud
    starts = {round(t, 9) for t, _ in frames}

    def late(us):                                    # la baixada despres del silenci, tard
        return Signal(1, [t + us * 1e-6 if any(abs(t - x) < 1e-7 for x in starts) else t
                          for t in entry.edges], entry.end)

    def de(us):
        return spans([(t + us * 1e-6, t + len(d) * 10 * bit + 5e-5) for t, d in frames])

    r = examine({"C.RO": entry, "M1.DI": late(0.43), "M1.DE": de(0.87)}, sent, baud)
    assert r["points"]["C.RO"]["first_pct"] == pytest.approx(100, abs=2)
    assert r["points"]["M1.DI"]["first_pct"] == pytest.approx(80, abs=2)
    assert r["enables"]["M1.DE"]["first_pct"] == pytest.approx(60, abs=2)
    assert r["conv_ok"] is True and "s'escurça pel camí" in "".join(lines(r, str))
    assert "100% → 80% → 6" in table([r])[2]
    assert r["enables"]["M1.DE"]["drops"] == 0       # engegar-se tard no es apagar-se
    r = examine({"C.RO": entry, "M1.DI": late(0.43), "M1.DE": de(1.4)}, sent, baud)
    assert r["conv_ok"] is False and "només hi surt el 3" in r["conv_why"][0]
