"""Mode genera: comunicacio sostinguda a cada velocitat."""

import glob
from contextlib import contextmanager

import pytest

from rs485_labtest import cli
from rs485_labtest.bus import BusMaster
from rs485_labtest.bus_stress import INSTALLS
from rs485_labtest.generate import Keys, answers, conclusion, generate, table
from rs485_labtest.saleae_live import StepVerifier
from rs485_labtest.transport import BaudNotSupported
from rs485_labtest.wire import pc_signal
from rs485_labtest.wizard import build_namespace
from test_saleae_live import FakeSaleae, PacedBus


def sessions(limit=None, refuse=()):
    """Cada velocitat, un bus nou ja a aquella velocitat (com fa el programa)."""
    opened = []

    @contextmanager
    def session(baud):
        if baud in refuse:
            raise BaudNotSupported(f"{baud} no")
        opened.append(baud)
        bus = PacedBus(2, baud)
        if limit:
            bus.node_limit = {2: limit}
        yield BusMaster(bus, [1, 2], seed=1)

    return session, opened


def test_it_stays_the_whole_time_even_when_a_module_is_deaf():
    session, opened = sessions(limit=115200)
    said = []
    rows = generate(session, [115200, 230400], 2.0, INSTALLS["generic"], say=said.append)
    assert opened == [115200, 230400]
    good, bad = rows
    assert all(n["ok"] == n["tx"] > 10 for n in good["nodes"].values())
    assert bad["nodes"][1]["ok"] == bad["nodes"][1]["tx"] > 5      # l'altre segueix parlant
    assert bad["nodes"][2]["ok"] == 0 and bad["nodes"][2]["tx"] > 5


def test_a_dead_speed_does_not_cut_the_time_short():
    import time

    session, _ = sessions(limit=1)
    t0 = time.monotonic()

    @contextmanager
    def dead(baud):
        with session(baud) as m:
            m.ser.node_limit = {1: 1, 2: 1}
            yield m

    rows = generate(dead, [115200], 2.5, INSTALLS["generic"], say=lambda s: None)
    assert time.monotonic() - t0 >= 2.5
    assert sum(n["ok"] for n in rows[0]["nodes"].values()) == 0


def test_a_speed_the_adapter_refuses_is_skipped():
    session, opened = sessions(refuse=(230400,))
    rows = generate(session, [230400, 115200], 0.3, INSTALLS["generic"], say=lambda s: None)
    assert opened == [115200] and rows[0]["error"] == "230400 no"
    lines = table(rows, {1: "A", 2: "B"})
    assert "230400 no" in lines[2] and "100.0% de" in lines[3]
    assert conclusion(rows) == []                     # sense Saleae no es pot dir res del PC


def test_loop_repeats_until_ctrl_c():
    session, opened = sessions()

    def say(text):
        if "volta 3" in text:
            raise KeyboardInterrupt

    rows = generate(session, [115200], 0.2, INSTALLS["generic"], loop=True, say=say)
    assert [r["lap"] for r in rows] == [1, 2] and opened == [115200, 115200]


def test_the_table_unmasks_a_module_at_another_speed(tmp_path):
    session, _ = sessions()
    probe = FakeSaleae(None, cable_baud=lambda b: 153600 if b == 144000 else b)
    v = StepVerifier(probe, None, str(tmp_path), chunk_s=0.5)

    @contextmanager
    def tapped(baud):
        with session(baud) as m:
            probe.master = m
            yield m

    try:
        rows = generate(tapped, [115200, 144000], 1.2, INSTALLS["generic"], v,
                        say=lambda s: None)
    finally:
        v.close()
    assert rows[0]["wire"]["ok"] and not rows[1]["wire"]["ok"]
    good, bad = table(rows, {1: "A", 2: "B"})[2:4]
    assert "| SÍ: demanat 115200, mesurat 115" in good and "idèntics, byte a byte" in good
    assert "| **NO**: la velocitat real és 153" in bad and "(+6.7%)" in bad
    text = conclusion(rows)
    assert "genera el que toca a 115200 bps" in text[0]
    assert "A 144000 bps el senyal ja no és bo a conv1.RO: pot ser el PC" in text[-1]


def test_cli_without_saleae(monkeypatch, tmp_path, capsys):
    started = []
    monkeypatch.setattr(cli, "open_port", lambda port, baud, *a: PacedBus(2, baud))
    monkeypatch.setattr(cli, "_start_slave", lambda a: started.append((a.addr, a.baud)))
    monkeypatch.setattr(cli, "_stop_slave", lambda p: None)
    cli.main(["genera", "--port", "M", "--slave-ports", "A", "B", "--bauds", "57600", "115200",
              "--seconds", "0.3", "--label", "t", "--outdir", str(tmp_path)])
    assert started == [(1, 57600), (2, 57600), (1, 115200), (2, 115200)]
    assert "| 115200 | sense Saleae | 100.0% de" in capsys.readouterr().out
    assert "| 57600 |" in open(glob.glob(str(tmp_path / "genera_t_*.md"))[0],
                               encoding="utf-8").read()


def test_wizard_namespace_has_everything_the_mode_uses():
    _, ns = build_namespace(dict(mode="genera", port="M", slave_ports=["A", "B"]))
    parsed = cli.build_parser().parse_args(["genera", "--port", "M", "--slave-ports", "A"])
    assert set(vars(parsed)) <= set(vars(ns)) and ns.seconds == 30


@pytest.mark.parametrize("insist,cut", [(True, False), (False, True)])
def test_only_insist_keeps_talking_to_nobody(insist, cut):
    bus = PacedBus(1)
    bus.dead = {1}
    m = BusMaster(bus, [1], timeout=0.03)
    assert m.run_traffic(lambda k: (4, 8), 0, 0, 2.2, insist=insist)["cut"] is cut


# ------------------------------------------------------------------ Logic 2
def test_logic2_is_found_and_reported_when_missing(monkeypatch, tmp_path):
    from rs485_labtest import logic2

    monkeypatch.setattr(logic2.Path, "home", lambda: tmp_path)
    monkeypatch.delenv(logic2.ENV_PATH, raising=False)
    monkeypatch.setattr(logic2.shutil, "which", lambda n: None)
    assert logic2.find_logic2() is None
    assert "no trobo el Logic 2" in logic2.open_logic2(10999)
    exe = tmp_path / "Logic2" / "squashfs-root" / "AppRun"
    exe.parent.mkdir(parents=True)
    exe.write_text("x")
    exe.chmod(0o755)
    assert logic2.find_logic2() == str(exe)


# ------------------------------------------------------------------ respostes clares
def _part(seen=60, expected=60, baud=230400.0, worst=8.0):
    return dict(point="C.RO", seen=seen, expected=expected, baud=baud, worst_pct=worst)


def test_the_pc_is_judged_apart_from_the_modules():
    """Els moduls fallen la meitat, pero el que genera el PC es perfecte."""
    pc = pc_signal([_part(), None, _part(40, 40, 231000.0)], 230400)
    assert pc["ok"] and (pc["seen"], pc["expected"]) == (100, 100)
    row = dict(baud=230400, error=None, wire=dict(pc=pc), nodes={1: dict(tx=100, ok=52)})
    lines = answers(row)
    assert lines[0].endswith("SÍ ✔") and lines[2].endswith("NO ✖")
    assert "de C.RO cap enllà, no del PC" in conclusion([row])[1]


@pytest.mark.parametrize("parts,why", [
    ([_part(seen=59)], "1 de 60 missatges no hi arriben idèntics"),
    ([_part(baud=236000.0)], "la velocitat real és 236000 bps (+2.4%)"),
    ([_part(worst=41.0)], "els bits surten deformats (41% d'un bit)"),
    ([], "no hi veu cap missatge del PC"),
    ([_part(seen=0, baud=None, worst=None)], "no hi veu cap missatge del PC"),
])
def test_anything_wrong_in_the_signal_is_a_no_with_its_reason(parts, why):
    pc = pc_signal(parts, 230400)
    assert not pc["ok"] and why in "; ".join(pc["why"])


# ------------------------------------------------------------------ canvi a ma
class Typed:
    """Un teclat: deixa anar cada linia quan el test ja fa una estona que hi es."""

    def __init__(self, *lines, wait=0.35):
        self.lines, self.wait = lines, wait

    def __iter__(self):
        import time
        for line in self.lines:
            time.sleep(self.wait)
            yield line + "\n"


def test_manual_moves_only_when_told_and_wherever_told():
    session, opened = sessions()
    said = []
    # endavant, endavant, enrere, una velocitat que no era a la llista, i prou
    keys = Keys(Typed("", "", "a", "38400", "q", wait=0.5), said.append)
    rows = generate(session, [57600, 115200, 230400], 0.01, INSTALLS["generic"],
                    say=said.append, keys=keys)
    assert opened == [57600, 115200, 230400, 115200, 38400]
    assert all(n["ok"] == n["tx"] > 1 for r in rows for n in r["nodes"].values())
    assert "Enter = següent" in "\n".join(said) and "fins que ho diguis" in said[0]


def test_manual_wraps_around_and_ignores_what_it_does_not_understand():
    session, opened = sessions()
    said = []
    keys = Keys(Typed("hola", "12", "a", "q"), said.append)
    generate(session, [57600, 115200], 1, INSTALLS["generic"], say=said.append, keys=keys)
    assert opened == [57600, 115200]                 # enrere des de la primera: a l'ultima
    assert sum("no ho entenc" in s for s in said) == 2


def test_manual_v_freezes_without_changing_speed():
    session, opened = sessions()
    frozen = []
    keys = Keys(Typed("v", "v", "q"), lambda s: None)
    keys.on_view = lambda: frozen.append(1)
    generate(session, [57600, 115200], 1, INSTALLS["generic"], say=lambda s: None, keys=keys)
    assert frozen == [1, 1] and opened == [57600]


def test_manual_waits_even_if_the_adapter_refuses_a_speed():
    session, opened = sessions(refuse=(230400,))
    keys = Keys(Typed("", "q"), lambda s: None)
    rows = generate(session, [230400, 115200], 1, INSTALLS["generic"], say=lambda s: None,
                    keys=keys)
    assert rows[0]["error"] and opened == [115200]


def test_manual_ends_if_the_keyboard_goes_away():
    session, opened = sessions()
    generate(session, [57600, 115200], 1, INSTALLS["generic"], say=lambda s: None,
             keys=Keys([]))
    assert opened == [57600]
