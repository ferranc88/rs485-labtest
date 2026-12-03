"""Tests de les eines per validar mediaconverters de fibra.

- control d'eco local (detecta un cami que retorna el que el master transmet)
- comparacio de corrides (cobre vs fibra)
- campanya cobre-fibra (les dues fases i la comparacio, d'una tirada)
"""

import glob
import json

import pytest

from fakes import (
    BaudSensitiveDUT,
    FakeTransport,
    LocalEchoDUT,
    NoisyIdleDUT,
    PerfectDUT,
)
from rs485_labtest import cli
from rs485_labtest.battery import battery_plan, verdict
from rs485_labtest.compare import compare_reports, report_kind
from rs485_labtest.engine import TestEngine


# ============================================================ eco local
def test_local_echo_check_passes_on_a_clean_path():
    eng = TestEngine(FakeTransport(PerfectDUT()), seed=1)
    res = eng.run_local_echo_check("local_echo_check", frames=10, timeout=0.02)
    assert res["local_echo_frames"] == 0 and res["junk_bytes"] == 0
    assert verdict(res, 0.0, 0.0)[0] == "PASS"


def test_local_echo_check_catches_a_loopback():
    eng = TestEngine(FakeTransport(LocalEchoDUT()), seed=1)
    res = eng.run_local_echo_check("local_echo_check", frames=10, timeout=0.02)
    assert res["local_echo_frames"] == 10
    v, reasons = verdict(res, 0.0, 0.0)
    assert v == "FAIL"
    assert any("ECO LOCAL" in r for r in reasons)


def test_local_echo_check_flags_noise_too():
    eng = TestEngine(FakeTransport(NoisyIdleDUT(rate_bps=5000)), seed=1)
    res = eng.run_local_echo_check("local_echo_check", frames=5, timeout=0.05)
    assert res["junk_bytes"] > 0
    assert verdict(res, 0.0, 0.0)[0] == "FAIL"


def test_loopback_would_fool_the_traffic_test_without_the_check():
    # el motiu de tot: amb eco local, el test de trafic dona PASS en fals
    eng = TestEngine(FakeTransport(LocalEchoDUT()), seed=1)
    res = eng.run_traffic_test("t", "random", 16, 0, duration_s=0.2)
    assert res["ok"] > 0                     # sembla que funciona...
    chk = eng.run_local_echo_check("chk", frames=5, timeout=0.02)
    assert verdict(chk, 0.0, 0.0)[0] == "FAIL"   # ...pero el control ho destapa


@pytest.mark.parametrize("duplex", ["half", "full"])
def test_local_echo_check_runs_right_after_sanity(duplex):
    names = [n.split("@")[0] for n, _, _ in battery_plan("smoke", [], 115200,
                                                        duplex=duplex)]
    assert names[:2] == ["sanity", "local_echo_check"]


def test_local_echo_check_stays_second_with_stress_first():
    names = [n.split("@")[0] for n, _, _ in battery_plan(
        "endurance", [], 115200, duplex="full", stress_first=True)]
    assert names[:2] == ["sanity", "local_echo_check"]


# ============================================================ comparacio
def _bat(results, **meta):
    m = dict(label="x", timestamp_utc="T", profile="smoke", base_baud=307200,
             interface="rs485-full", parity="N", stopbits=1.0, seed=1)
    m.update(meta)
    return dict(meta=m, results=results)


def _r(name, verdict_, errs=0, junk=0, p50=None, reasons=()):
    return dict(name=name, verdict=verdict_, tx=100, ok=100 - errs, crc_err=0,
                mismatch=0, seq_err=0, timeout=errs, junk_bytes=junk,
                lat=({"p50": p50} if p50 is not None else {}),
                reasons=list(reasons))


def test_compare_flags_regression_attributable_to_fiber():
    base = _bat([_r("sanity@307200", "PASS", p50=2.0),
                 _r("pattern_0x00_DC@307200", "PASS", p50=3.0)])
    dut = _bat([_r("sanity@307200", "PASS", p50=2.5),
                _r("pattern_0x00_DC@307200", "FAIL", errs=7, p50=3.6,
                   reasons=["FER 7% > 0%"])])
    md, regressions = compare_reports(base, dut, "cobre", "fibra")
    assert regressions == 1
    assert "REGRESSIO" in md
    assert "FER 7% > 0%" in md                  # el motiu del DUT surt al resum
    assert "+0.550 ms" in md                     # mediana de Δp50 = retard afegit


def test_compare_counts_improvements_and_no_regression_message():
    base = _bat([_r("a", "FAIL", errs=1)])
    dut = _bat([_r("a", "PASS")])
    md, regressions = compare_reports(base, dut)
    assert regressions == 0
    assert "Millores: 1" in md
    assert "Cap test que passi a la referencia falla al DUT" in md


def test_compare_warns_when_runs_are_not_comparable():
    md, _ = compare_reports(_bat([_r("a", "PASS")]),
                            _bat([_r("a", "PASS")], base_baud=115200))
    assert "no son del tot comparables" in md
    assert "base_baud" in md


def test_compare_lists_tests_present_in_only_one_run():
    md, _ = compare_reports(_bat([_r("a", "PASS")]), _bat([_r("b", "PASS")]))
    assert "nomes cobre" in md and "nomes fibra" in md


def _mg(pos, neg, **meta):
    m = dict(kind="margin", baud=307200, step=0.25, size=64, duration=2.0,
             max_fer=0.0)
    m.update(meta)
    return dict(meta=m, margins={"+": dict(margin_pct=pos), "-": dict(margin_pct=neg)})


def test_compare_margins_measures_budget_consumed_by_converter():
    md, regressions = compare_reports(_mg(2.4, -2.5), _mg(1.9, -0.8))
    assert regressions == 1                      # -0.8% cau per sota del ±1% dur
    assert "1.10 punts" in md                    # mitjana de (0.5, 1.7)


def test_compare_refuses_mixed_report_kinds():
    with pytest.raises(ValueError):
        compare_reports(_bat([_r("a", "PASS")]), _mg(2.0, -2.0))


def test_report_kind_unknown_raises():
    with pytest.raises(ValueError):
        report_kind({"foo": 1})


def test_cli_compare_exit_code_and_out_file(tmp_path):
    a, b, out = tmp_path / "a.json", tmp_path / "b.json", tmp_path / "cmp.md"
    a.write_text(json.dumps(_bat([_r("s", "PASS")])), encoding="utf-8")
    b.write_text(json.dumps(_bat([_r("s", "FAIL", errs=3)])), encoding="utf-8")
    with pytest.raises(SystemExit) as ei:
        cli.main(["compare", str(a), str(b), "--out", str(out)])
    assert ei.value.code == 1                    # hi ha regressio
    assert "REGRESSIO" in out.read_text(encoding="utf-8")
    with pytest.raises(SystemExit) as ei:
        cli.main(["compare", str(a), str(a)])
    assert ei.value.code == 0


def test_margin_cli_writes_json_that_compare_understands(tmp_path, monkeypatch):
    # cobre aguanta ±2%, fibra nomes ±1%: la comparacio ho ha de veure
    def fake_open(port, baud, parity="N", stopbits=1):
        tol = 2.0 if port == "cobre" else 1.0
        return FakeTransport(BaudSensitiveDUT(nominal=baud, tolerance_pct=tol),
                             baudrate=baud)

    monkeypatch.setattr(cli, "open_port", fake_open)
    for port in ("cobre", "fibra"):
        cli.main(["margin", "--port", port, "--baud", "115200", "--step", "0.5",
                  "--max-offset", "3", "--duration", "0.08", "--no-refine",
                  "--label", port, "--outdir", str(tmp_path)])
    files = {p: glob.glob(str(tmp_path / f"rs485margin_{p}_*.json"))[0]
             for p in ("cobre", "fibra")}
    docs = {p: json.load(open(f, encoding="utf-8")) for p, f in files.items()}
    assert docs["cobre"]["meta"]["kind"] == "margin"
    assert docs["cobre"]["margins"]["+"]["margin_pct"] == pytest.approx(2.0)
    assert docs["fibra"]["margins"]["+"]["margin_pct"] == pytest.approx(1.0)
    md, _ = compare_reports(docs["cobre"], docs["fibra"], "cobre", "fibra")
    assert "1.00 punts" in md                    # el convertidor menja 1 punt


# ============================================================ campanya cobre-fibra
def _campaign(monkeypatch, tmp_path, duts, extra, answers=("",)):
    """Corre 'cobre-fibra' amb transports falsos.

    ``duts`` = {"cobre": fabrica, "fibra": fabrica}; la fase activa la fixa
    l'operador simulat quan l'eina li demana el canvi de muntatge.
    """
    from rs485_labtest import battery

    state = {"phase": None}
    replies = list(answers)

    def fake_input(msg=""):
        if "COBRE" in msg:
            state["phase"] = "cobre"
        elif "MEDIACONVERTERS" in msg:
            state["phase"] = "fibra"
        return replies.pop(0) if replies and "[s/N]" in msg else ""

    def fake_open(port, baud, parity="N", stopbits=1):
        return FakeTransport(duts[state["phase"]](baud), baudrate=baud)

    monkeypatch.setattr("builtins.input", fake_input)
    monkeypatch.setattr(cli, "open_port", fake_open)
    monkeypatch.setattr(battery, "open_port", fake_open)
    monkeypatch.setattr(cli, "_start_slave", lambda a: None)   # sense subprocessos
    monkeypatch.setattr(cli, "_stop_slave", lambda s: None)
    with pytest.raises(SystemExit) as ei:
        cli.main(["cobre-fibra", "--port", "A", "--slave-port", "B",
                  "--baud", "115200", "--profile", "smoke",
                  "--tests", "sanity", "local_echo_check",
                  "--label", "t", "--outdir", str(tmp_path),
                  "--live", "plain", "--notify", "off", *extra])
    return ei.value.code


def test_campaign_runs_copper_then_fiber_and_compares(monkeypatch, tmp_path):
    # cobre perfecte; la fibra passa la bateria pero nomes aguanta ±0.5% de baud
    code = _campaign(monkeypatch, tmp_path,
                     {"cobre": lambda b: PerfectDUT(),
                      "fibra": lambda b: BaudSensitiveDUT(nominal=b, tolerance_pct=0.5)},
                     ["--margin-step", "1", "--margin-max", "2",
                      "--margin-duration", "0.05"])
    assert code == 1                                  # el marge de la fibra cau < ±1%
    cobre = json.load(open(glob.glob(str(tmp_path / "rs485_t_cobre_*.json"))[0],
                           encoding="utf-8"))
    fibra = json.load(open(glob.glob(str(tmp_path / "rs485_t_fibra_*.json"))[0],
                           encoding="utf-8"))
    assert cobre["meta"]["seed"] == fibra["meta"]["seed"]    # mateixa seed
    assert glob.glob(str(tmp_path / "rs485margin_t_cobre_*.json"))
    assert glob.glob(str(tmp_path / "rs485margin_t_fibra_*.json"))
    md = open(glob.glob(str(tmp_path / "rs485_t_cobre_vs_fibra_*.md"))[0],
              encoding="utf-8").read()
    assert "Cap test que passi a la referencia falla al DUT" in md   # bateria igual
    assert "Comparacio de marge de baud" in md
    assert "per sota de ±1.0%" in md


def test_campaign_without_margin_and_no_regressions(monkeypatch, tmp_path):
    code = _campaign(monkeypatch, tmp_path,
                     {"cobre": lambda b: PerfectDUT(), "fibra": lambda b: PerfectDUT()},
                     ["--no-margin"])
    assert code == 0
    assert not glob.glob(str(tmp_path / "rs485margin_*.json"))
    assert glob.glob(str(tmp_path / "rs485_t_cobre_vs_fibra_*.md"))


def test_campaign_stops_if_copper_bench_has_local_echo(monkeypatch, tmp_path):
    # banc que fa eco local: la comparacio no valdria res; l'operador diu que no
    code = _campaign(monkeypatch, tmp_path,
                     {"cobre": lambda b: LocalEchoDUT(), "fibra": lambda b: PerfectDUT()},
                     ["--no-margin"], answers=("n",))
    assert "eco local" in str(code)
    assert not glob.glob(str(tmp_path / "rs485_t_fibra_*.json"))   # no ha seguit
