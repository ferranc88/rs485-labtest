"""Tests del mode bus (central + N moduls) sobre un bus simulat amb defectes."""

import glob
import json
import time

import pytest

from fake_bus import FakeBus
from rs485_labtest import cli
from rs485_labtest.bus import BusMaster
from rs485_labtest.bus_stress import (
    BROKEN,
    ERRORS,
    INSTALLS,
    NET,
    BusStress,
    Options,
    exit_code,
    install_traffic,
    summary_lines,
)
from rs485_labtest.compare import compare_reports
from rs485_labtest.protocol import T_ACK, T_BUS_REQ, FrameReader, build_frame, crc16
from rs485_labtest.wizard import build_namespace

FAST = dict(nominal_s=0.3, step_s=0.15, soak_s=0.3, max_baud=921600)


def _master(bus, n, **kw):
    kw.setdefault("timeout", 0.03)
    kw.setdefault("revert_s", 0.3)
    return BusMaster(bus, list(range(1, n + 1)), seed=1, **kw)


def _stress(bus, n=3, **opts):
    m = _master(bus, n)
    camp = BusStress(m, {a: f"P{a}" for a in range(1, n + 1)}, INSTALLS["generic"],
                     Options(**{**FAST, **opts}), say=lambda s: None)
    return camp.run()


# ------------------------------------------------------------------ protocol
def test_crc_is_still_ccitt_false():
    assert crc16(b"123456789") == 0x29B1            # vector de referencia
    assert crc16(b"") == 0xFFFF


def test_classic_reader_still_rejects_bus_frames():
    r = FrameReader()
    assert r.max_type == T_ACK
    assert r.feed(build_frame(T_BUS_REQ, 1, b"\x01\x00")) == []
    assert r.junk > 0


# ------------------------------------------------------------------ adreces
def test_only_the_addressed_module_answers():
    bus = FakeBus(3)
    m = _master(bus, 3)
    for a in (1, 2, 3, 2):
        assert m.poll(a, 4, 8, 0)[0] == "ok"
    assert [m.stats(a)["poll_rx"] for a in (1, 2, 3)] == [1, 2, 1]
    assert m.line == dict(junk=0, crc_err=0, late=0, local_echo=0)


def test_absent_address_times_out():
    m = _master(FakeBus(2), 2)
    assert m.poll(9, 4, 8, 0)[0] == "timeout"


def test_local_echo_is_not_mistaken_for_an_answer():
    bus = FakeBus(2)
    bus.local_echo = True
    m = _master(bus, 2)
    assert m.poll(1, 4, 8, 0)[0] == "ok"
    assert m.line["local_echo"] == 1
    bus.dead = {1}                                  # nomes queda l'eco propi
    assert m.poll(1, 4, 8, 0)[0] == "timeout"


# ------------------------------------------------------------------ baud remot
def test_bus_changes_baud_together_and_comes_back():
    bus = FakeBus(3)
    m = _master(bus, 3)
    m.go(460800)
    assert m.wait_all(1.0)[0] == []
    assert {p.baudrate for p in bus.ports.values()} == {460800}
    assert m.go_home()[0] == []
    assert {p.baudrate for p in bus.ports.values()} == {115200}


def test_module_lost_at_high_baud_comes_home_by_itself():
    bus = FakeBus(2)
    bus.node_limit = {2: 115200}                    # el modul 2 no sent res a 460800
    m = _master(bus, 2)
    m.go(460800)
    assert m.poll(2, 4, 8, 0)[0] == "timeout"
    mute, _ = m.go_home()
    assert mute == []
    assert bus.slaves[2].stats["reverts"] >= 1


def test_slave_drops_a_truncated_frame_instead_of_answering_late():
    bus = FakeBus(1)
    m = _master(bus, 1)
    bus.ports[1].rx += build_frame(T_BUS_REQ, 7, b"\x01\x00" + bytes(200))[:40]
    bus.slaves[1].step()
    time.sleep(0.06)
    bus.slaves[1].step()                            # silenci: la trama a mitges cau
    assert not bus.slaves[1].reader.buf
    assert m.poll(1, 4, 8, 0)[0] == "ok"


# ------------------------------------------------------------------ trafic
def test_every_module_gets_every_kind_of_message():
    # amb 2 moduls i un patro de periode 2, n a seques els aparellaria per sempre
    seen = {1: set(), 2: set()}
    bus = FakeBus(2)
    m = _master(bus, 2)
    real = m.poll

    def spy(addr, req, resp, turn):
        seen[addr].add(req)
        return real(addr, req, resp, turn)

    m.poll = spy
    m.run_traffic(lambda k: (4, 8) if k % 2 else (100, 100), 0, 0, 0.1)
    assert seen[1] == seen[2] == {4, 100}


def test_install_traffic_mixes_polls_texts_and_events():
    kinds = {install_traffic(k) for k in range(200)}
    assert kinds == {(4, 8), (40, 4), (4, 40)}


# ------------------------------------------------------------------ campanya
def test_healthy_bus_never_breaks():
    doc = _stress(FakeBus(3))
    assert doc["nominal"]["state"] == NET and exit_code(doc) == 0
    v = doc["ramps"]["velocitat"]
    assert v["clean"] == 921600 and v["broken"] is None
    assert doc["ramps"]["pausa"]["clean"] == 0
    assert doc["ramps"]["mida"]["clean"] == 1000
    assert doc["sustained"]["state"] == NET and doc["sustained"]["baud"] == 921600
    assert doc["clash"]["mute"] == []
    assert all(v == 0 for fl in doc["flood"] for v in fl["loss"].values())
    assert any("no ha fallat en tot el rang" in ln for ln in
               summary_lines(doc, INSTALLS["generic"]))


def test_finds_the_speed_limit_and_the_guilty_module():
    bus = FakeBus(3)
    bus.node_limit = {2: 500_000}
    doc = _stress(bus)
    v = doc["ramps"]["velocitat"]
    assert 460800 <= v["clean"] <= 500_000 < v["broken"]
    assert v["broken"] - v["clean"] < 15_000        # la biseccio ha afinat
    assert doc["sustained"]["state"] == NET
    assert doc["lost"] == [] and exit_code(doc) == 0    # petar pujant no es FAIL
    text = "\n".join(summary_lines(doc, INSTALLS["generic"]))
    assert "Punt feble: modul 2 (P2)" in text
    bad = next(s for s in doc["steps"] if s["state"] == BROKEN)
    assert bad["nodes"][2]["lost_req"] == bad["nodes"][2]["tx"]   # falla l'ANADA
    assert bad["nodes"][1]["ok"] == bad["nodes"][1]["tx"]


def test_lost_responses_are_blamed_on_the_return_path():
    bus = FakeBus(2)
    bus.drop_resp = {1: 40}
    m = _master(bus, 2)
    camp = BusStress(m, {1: "P1", 2: "P2"}, INSTALLS["generic"], Options(),
                     say=lambda s: None)
    rec = camp.step("x", 1, "ms", install_traffic, 0, 0, 0.4)
    assert rec["state"] == ERRORS
    n = rec["nodes"][1]
    assert n["lost_req"] == 0 and n["lost_resp"] == n["tx"] - n["ok"] > 0
    assert rec["nodes"][2]["fer"] == 0


def test_mute_module_stops_before_testing():
    bus = FakeBus(3)
    bus.dead = {3}
    doc = _stress(bus)
    assert doc["nominal"] is None and doc["lost"] == [3] and exit_code(doc) == 1
    assert "No contesten els moduls [3]" in summary_lines(doc, INSTALLS["generic"])[0]


def test_module_that_latches_after_a_clash_is_reported():
    bus = FakeBus(3)
    bus.latch_on_clash = {2}
    doc = _stress(bus)
    assert doc["clash"]["mute"] == [2] and doc["lost"] == [2]
    assert exit_code(doc) == 1


def test_adapter_ceiling_is_not_called_a_bus_failure():
    bus = FakeBus(2)
    bus.max_baud = 300_000
    doc = _stress(bus, n=2)
    v = doc["ramps"]["velocitat"]
    assert v["clean"] == 230400 and v["ceiling"] == 307200 and v["broken"] is None


# ------------------------------------------------------------------ CLI
class _Proc:
    def poll(self):
        return None


def _cli(monkeypatch, tmp_path, bus, *extra):
    monkeypatch.setattr(cli, "open_port", lambda *a: bus)
    started = []
    monkeypatch.setattr(cli, "_start_slave",
                        lambda a: started.append((a.slave_port, a.addr)) or _Proc())
    monkeypatch.setattr(cli, "_stop_slave", lambda p: None)
    with pytest.raises(SystemExit) as ei:
        cli.main(["bus", "--port", "M", "--slave-ports", "A", "B", "--install", "generic",
                  "--nominal", "0.2", "--duration", "0.1", "--soak", "0.2",
                  "--max-baud", "230400", "--label", "t", "--notify", "off",
                  "--outdir", str(tmp_path), *extra])
    return ei.value.code, started


def test_cli_assigns_addresses_and_writes_reports(monkeypatch, tmp_path, capsys):
    code, started = _cli(monkeypatch, tmp_path, FakeBus(2))
    assert code == 0
    assert started == [("A", 1), ("B", 2)]          # les adreces les posa l'eina
    doc = json.load(open(glob.glob(str(tmp_path / "rs485bus_t_*.json"))[0],
                         encoding="utf-8"))
    assert doc["meta"]["kind"] == "bus" and doc["meta"]["nodes"] == {"1": "A", "2": "B"}
    md = open(glob.glob(str(tmp_path / "rs485bus_t_*.md"))[0], encoding="utf-8").read()
    assert "CORRECTE" in md and "no el protocol del fabricant" in md
    assert "=== RESULTAT ===" in capsys.readouterr().out


def test_cli_rejects_repeated_ports():
    with pytest.raises(SystemExit) as ei:
        cli.main(["bus", "--port", "A", "--slave-ports", "B", "A"])
    assert "repetits" in str(ei.value.code)


def test_auto_ports_excludes_the_master(monkeypatch):
    monkeypatch.setattr(cli, "available_ports", lambda: ["X", "M", "Y"])
    assert cli._bus_ports("M", ["auto"]) == ["X", "Y"]


# ------------------------------------------------------------------ comparacio
def _report(clean, sustained, gap=0.0, p50=2.0):
    return dict(
        meta=dict(kind="bus", install="spc", baud=307200, nodes={"1": "A"}),
        nominal=dict(state=NET, lat=dict(p50=p50)),
        ramps=dict(pausa=dict(clean=gap), mida=dict(clean=1000),
                   velocitat=dict(clean=clean)),
        sustained=dict(state=NET, baud=sustained, interrupted=False))


def test_compare_bus_flags_what_the_fiber_costs():
    md, reg = compare_reports(_report(2_000_000, 1_500_000),
                              _report(921_600, 921_600, gap=1.0, p50=2.4))
    assert reg == 3                                  # pausa, velocitat i sostingut
    assert "+0.400 ms" in md


def test_compare_bus_equal_runs_have_no_regressions():
    md, reg = compare_reports(_report(2_000_000, 1_500_000), _report(1_990_000, 1_500_000))
    assert reg == 0 and "REGRESSIO" not in md


# ------------------------------------------------------------------ wizard
def test_wizard_namespace_takes_the_format_from_the_installation():
    mode, ns = build_namespace(dict(mode="bus", port="M", slave_ports=["A", "B"],
                                    install="galaxy", soak=600))
    assert mode == "bus" and ns.slave_ports == ["A", "B"]
    assert (ns.baud, ns.parity, ns.stopbits) == (9600, "N", 2)
    assert ns.soak == 600 and ns.max_baud == Options().max_baud


def test_wizard_namespace_has_everything_the_cli_mode_uses():
    _, ns = build_namespace(dict(mode="bus", port="M", slave_ports=["A"]))
    parsed = cli.build_parser().parse_args(["bus", "--port", "M", "--slave-ports", "A"])
    assert set(vars(parsed)) <= set(vars(ns))
