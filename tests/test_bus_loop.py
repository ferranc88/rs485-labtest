"""Tests del mode bus a voltes i dels informes periodics."""

import glob
import json

import pytest

from fake_bus import FakeBus
from rs485_labtest import cli
from rs485_labtest.bus import BusMaster
from rs485_labtest.bus_loop import LoopStats, run_loop
from rs485_labtest.bus_stress import INSTALLS, BusStress, Options
from rs485_labtest.bus_view import ViewState

OPTS = Options(nominal_s=0.2, step_s=0.1, soak_s=0.2, max_baud=230400)


class Rig:
    """Un bus simulat i tot el que el bucle deixa anar."""

    def __init__(self, n=2):
        self.bus = FakeBus(n)
        self.names = {a: f"P{a}" for a in range(1, n + 1)}
        self.master = BusMaster(self.bus, list(self.names), seed=1, timeout=0.03,
                                revert_s=0.3)
        self.stats = LoopStats("L", "Generic", self.names)
        self.sent, self.saved, self.before = [], [], {}

    def lap(self, n):
        self.before.get(n, lambda: None)()
        return BusStress(self.master, self.names, INSTALLS["generic"], OPTS,
                         say=lambda s: None).run()

    def run(self, laps, report_s=1e9):
        run_loop(self.lap, self.stats, report_s=report_s, send=self.sent.append,
                 say=lambda s: None, save_lap=lambda s, d: self.saved.append(s),
                 max_laps=laps, sleep=lambda s: None)


def test_laps_accumulate_and_the_report_says_so():
    rig = Rig()
    rig.run(2, report_s=0)
    assert rig.stats.laps == 2 and rig.stats.failed == 0
    assert [s["lap"] for s in rig.saved] == [1, 2]
    assert len(rig.sent) == 2                        # un informe per volta (report_s=0)
    text = rig.sent[-1]
    assert "Voltes: 2 (1 des de l'últim informe) · amb fallada: 0" in text
    assert "neta a 2 de 2 voltes" in text and "perdudes: 0" in text
    assert "Velocitat màxima neta: 230400 bps sempre" in text
    assert "Sostingut net: 230400 bps sempre" in text


def test_no_periodic_report_before_its_time():
    rig = Rig()
    rig.run(2)
    assert rig.sent == []


def test_alerts_when_a_module_drops_and_when_it_comes_back():
    rig = Rig(3)
    rig.before = {2: lambda: rig.bus.dead.add(2), 3: lambda: rig.bus.dead.clear()}
    rig.run(3)
    assert len(rig.sent) == 2
    assert "FALLADA a la volta 2" in rig.sent[0] and "no contesten els mòduls [2]" in rig.sent[0]
    assert "recuperat a la volta 3" in rig.sent[1]
    assert rig.stats.failed == 1 and rig.stats.laps == 3
    final = rig.stats.report(final=True)
    assert "amb fallada: 1" in final and "Última fallada: volta 2" in final
    assert "neta a 2 de 3 voltes" in final
    assert "(2 de 3 voltes)" in final                # la volta caiguda no te limit


def test_losses_are_reported_per_module():
    rig = Rig()
    rig.bus.drop_resp = {1: 5}                       # el modul 1 perd 1 de cada 5
    rig.run(1)
    text = rig.stats.report()
    assert "mòdul 1 (P1):" in text and "mòdul 2" not in text
    assert rig.stats.failed == 1                     # errors a la instal.lacio normal


def test_an_interrupted_lap_stops_the_loop_and_does_not_count():
    rig = Rig()
    rig.lap = lambda n: dict(aborted=True)
    rig.run(None)                                    # sense final: ha de sortir sol
    assert rig.stats.laps == 0 and rig.saved == []


def test_ctrl_c_between_laps_ends_cleanly():
    rig = Rig()

    def boom(text):
        raise KeyboardInterrupt

    run_loop(rig.lap, rig.stats, report_s=0, send=boom, say=lambda s: None,
             save_lap=lambda s, d: None, max_laps=None)
    assert rig.stats.laps == 1


def test_view_starts_a_fresh_round_of_stages_each_lap():
    st = ViewState()
    for n in (1, 2, 9):
        st.apply(dict(k="stage", n=n))
    assert st.done_stages == {1, 2}
    st.apply(dict(k="lap", n=2))
    st.apply(dict(k="stage", n=1))
    assert st.lap == 2 and st.done_stages == set()
    for i in range(200):
        st.apply(dict(k="info", text=str(i)))
    assert len(st.history) == 50


# ------------------------------------------------------------------ CLI
class _Proc:
    def poll(self):
        return None


class _Notifier:
    def __init__(self):
        self.sent = []

    def send(self, text):
        self.sent.append(text)
        return True


def test_cli_laps_writes_one_line_per_lap_and_notifies(monkeypatch, tmp_path, capsys):
    notifier = _Notifier()
    monkeypatch.setattr("rs485_labtest.notify.build_notifier", lambda a: notifier)
    monkeypatch.setattr(cli, "open_port", lambda *a: FakeBus(2))
    monkeypatch.setattr(cli, "_start_slave", lambda a: _Proc())
    monkeypatch.setattr(cli, "_stop_slave", lambda p: None)
    with pytest.raises(SystemExit) as ei:
        cli.main(["bus", "--port", "M", "--slave-ports", "A", "B", "--install", "generic",
                  "--nominal", "0.2", "--duration", "0.1", "--soak", "0.2",
                  "--max-baud", "230400", "--label", "t", "--live", "plain",
                  "--laps", "2", "--report-min", "0", "--outdir", str(tmp_path)])
    assert ei.value.code == 0
    laps = [json.loads(ln) for ln in
            open(glob.glob(str(tmp_path / "rs485bus_t_*_voltes.jsonl"))[0], encoding="utf-8")]
    assert [s["lap"] for s in laps] == [1, 2] and all(s["ok"] for s in laps)
    assert len(glob.glob(str(tmp_path / "rs485bus_t_volta1_*.json"))) == 1   # nomes la 1a
    assert not glob.glob(str(tmp_path / "rs485bus_t_volta2_*.json"))
    assert "resum final" in open(glob.glob(str(tmp_path / "*_resum.md"))[0],
                                 encoding="utf-8").read()
    kinds = [t.split(":")[1].split("(")[0].strip() for t in notifier.sent]
    assert kinds[0].startswith("estres de bus a voltes")          # inici
    assert kinds.count("informe") == 2 and kinds[-1] == "aturat, resum final"
    assert "VOLTA 2" in capsys.readouterr().out


def test_cli_loop_warns_when_telegram_is_missing(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(cli, "open_port", lambda *a: FakeBus(1))
    monkeypatch.setattr(cli, "_start_slave", lambda a: _Proc())
    monkeypatch.setattr(cli, "_stop_slave", lambda p: None)
    monkeypatch.setattr(cli, "run_loop", lambda *a, **k: (_ for _ in ()).throw(SystemExit(7)))
    with pytest.raises(SystemExit):
        cli.main(["bus", "--port", "M", "--slave-ports", "A", "--install", "generic",
                  "--loop", "--notify", "off", "--live", "plain", "--outdir", str(tmp_path)])
    out = capsys.readouterr().out
    assert "sense final" in out and "Telegram no esta configurat" in out
