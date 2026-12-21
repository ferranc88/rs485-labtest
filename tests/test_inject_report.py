"""Mode injecta deixat sol: comprovacions periodiques, report per Telegram i memoria."""

import io
import json
import threading

import pytest

from rs485_labtest import inject, notify, saleae_live
from rs485_labtest.generate import Keys
from rs485_labtest.inject import _add_up, examine, run
from rs485_labtest.inject_report import HourlyReport, draw
from rs485_labtest.notify import TelegramNotifier
from rs485_labtest.saleae_live import StepVerifier
from test_inject import Cable, Typed, cable, fake_probe, messages


class Phone:
    def __init__(self, works=True):
        self.texts, self.photos, self.works = [], [], works

    def send(self, text):
        self.texts.append(text)
        return self.works

    def send_photo(self, png, caption=""):
        self.photos.append((caption, png))
        return self.works


def checked(lose=(), baud=115200):
    sent = messages(baud=baud)
    signals = {"C.RO": cable(sent, baud)[0], "M1.DI": cable(sent, baud, lose=lose, late=1e-7)[0]}
    return examine(signals, sent, baud), signals


def test_the_report_adds_up_the_hour_and_starts_again():
    now, phone, said = [0.0], Phone(), []
    rep = HourlyReport(phone, "fibra", 3600, 60, said.append, lambda: now[0])
    assert not rep.due()
    good, signals = checked()
    rep.add(good)
    rep.add(checked(lose={3, 4})[0])
    rep.count(5000)
    now[0] = 61
    assert rep.due()
    rep.send([("a", b"png"), ("b", None)])
    rep.close()
    text = phone.texts[0]
    assert text.startswith("❌ NO") and "Enviats: 5000 missatges (5000 en total)" in text
    assert "115200 bps · 2 comprovacions" in text and "driver mòdul: 1 de 2 bé" in text
    assert "missatges idèntics: 70 de 72" in text and "100% → 100%" in text
    assert phone.photos == [("a", b"png")] and "enviat" in said[0]
    assert not rep.due() and rep.next == 3660
    rep.add(good)
    rep.count(10)
    now[0] = 3 * 3600 + 100                          # n'ha perdut dos: nomes un, i al dia
    assert rep.text().startswith("✅ SÍ") and "(5010 en total)" in rep.text()
    rep.send([])
    assert rep.next > now[0]


def test_a_dead_network_does_not_stop_the_test():
    said = []
    rep = HourlyReport(Phone(works=False), "x", say=said.append)
    rep.send([("a", b"png")])
    rep.close()
    assert "no ha arribat" in said[0]


def test_the_picture_shows_both_drivers():
    pytest.importorskip("PIL")
    from PIL import Image

    png = draw(checked()[1], 115200, "115200 bps · començament")
    img = Image.open(io.BytesIO(png))
    colors = {c for _, c in img.getcolors(1 << 24)}
    assert img.width == 1500 and {(255, 159, 67), (246, 224, 94)} <= colors
    from rs485_labtest.wire import Signal
    assert draw({"C.RO": Signal(1, [], 1.0)}, 115200, "res") is None


def test_photos_go_as_multipart_and_never_raise(monkeypatch):
    seen = []

    def post(req, timeout=None):
        seen.append(req)
        return io.BytesIO(json.dumps({"ok": True}).encode())

    monkeypatch.setattr(notify.urlrequest, "urlopen", post)
    assert TelegramNotifier("T", "1,2").send_photo(b"\x89PNG", "això")
    assert [r.full_url.endswith("botT/sendPhoto") for r in seen] == [True, True]
    assert b'name="chat_id"\r\n\r\n2\r\n' in seen[1].data and b"\x89PNG" in seen[1].data
    assert "boundary=" in seen[0].get_header("Content-type")

    def boom(req, timeout=None):
        raise OSError("sense xarxa")

    monkeypatch.setattr(notify.urlrequest, "urlopen", boom)
    assert TelegramNotifier("T", "1").send_photo(b"x") is False


def test_results_of_a_speed_keep_the_worst_check():
    good, bad = checked()[0], checked(lose={1})[0]
    total = _add_up(_add_up(good, bad), good)
    assert total["conv_ok"] is False and total["checks"] == 3 and total["sent"] == 108
    assert total["points"]["M1.DI"]["arrived"] == 107
    assert total["points"]["M1.DI"]["kinds"]["curt"] == [17, 18]


def test_left_alone_it_checks_again_and_reports(monkeypatch, tmp_path):
    monkeypatch.setattr(inject, "SETTLE_S", 0.0)
    monkeypatch.setattr(inject, "CHECK_S", 0.6)
    ports, said, phone = [], [], Phone()

    class Window:
        def stop(self): ...

    class Verifier:
        window, probe = Window(), fake_probe(ports)()
        freeze = None

        def show_live(self, baud, stop):
            stop.wait()

        def still(self, baud):
            return b"logic2"

    # cada captura falsa nomes ensenya el que s'ha enviat mentre durava
    real = inject.send_messages

    def only_new(ser, seconds, *a, **k):
        if k.get("until") is None:
            ser.out.clear()
        return real(ser, seconds, *a, **k)

    monkeypatch.setattr(inject, "send_messages", only_new)
    rep = HourlyReport(phone, "sol", 3600, 1.0, said.append)
    keys = Keys(Typed("v", "v", "v", "q"), said.append)
    res = run(lambda b: ports.append(Cable(b)) or ports[-1], Verifier(), [115200, 57600], 0.1,
              str(tmp_path), "N", 1, False, said.append, str, keys=keys, report=rep)
    rep.close()
    assert len(res) == 1 and res[0]["checks"] >= 3 and res[0]["conv_ok"] is True
    assert sum("comprovació: True" in s for s in said) == res[0]["checks"] - 1
    assert len(phone.texts) == 1 and phone.texts[0].startswith("✅ SÍ")
    assert phone.photos[0][1] == b"logic2" and "Logic 2" in phone.photos[0][0]


class LiveWindow:
    def __init__(self, name, log):
        self.name, self.log, self.view_ms = name, log, 0

    def only_frames(self, names): ...

    def zoom(self): ...

    def photo(self):
        return b"foto"

    def record(self):
        self.log.append(f"{self.name} grava")
        return True

    def stop(self):
        self.log.append(f"{self.name} atura")


def live_verifier(tmp_path, log):
    class Probe(fake_probe([Cable()])):
        port = 1

        def reconnect(self):
            log.append("connecta")

    v = StepVerifier(Probe({3: "C.RO"}), None, str(tmp_path), window=LiveWindow("vell", log))
    v.say = log.append
    return v


def test_a_bloated_logic2_is_reopened_while_the_test_goes_on(monkeypatch, tmp_path):
    log, stop = [], threading.Event()
    monkeypatch.setattr(saleae_live, "LIVE_S", 0.2)
    monkeypatch.setattr(saleae_live, "is_bloated", lambda: "connecta" not in log)
    monkeypatch.setattr(saleae_live, "reopen_window", lambda port: (LiveWindow("nou", log), ""))
    v = live_verifier(tmp_path, log)
    threading.Timer(1.2, stop.set).start()
    try:
        v.show_live(115200, stop)
    finally:
        v.close()
    assert log[:2] == ["vell grava", "vell atura"] and "omplia la memòria" in log[2]
    assert log[3:5] == ["connecta", "nou grava"] and log[-1] == "nou atura"
    assert v.probe.bitrate == 115200


def test_logic2_rests_when_nobody_looks_and_v_wakes_it(monkeypatch, tmp_path):
    log, stop = [], threading.Event()
    monkeypatch.setattr(saleae_live, "WATCH_S", 0.4)
    monkeypatch.setattr(saleae_live, "is_bloated", lambda: False)
    v = live_verifier(tmp_path, log)
    timers = [threading.Timer(1.0, v.freeze), threading.Timer(2.6, stop.set)]
    try:
        for t in timers:
            t.start()
        v.show_live(115200, stop)
        assert [x for x in log if "grava" in x or "atura" in x] == \
            ["vell grava", "vell atura"] * 2
        assert sum("descansa" in x for x in log) == 2 and "   Logic 2 en directe" in log
        # despres d'una comprovacio, a la mateixa velocitat, segueix descansant
        log.clear()
        stop.clear()
        threading.Timer(0.3, stop.set).start()
        v.show_live(115200, stop)
        assert log == []
        # a una altra, algu mira: torna al directe
        stop.clear()
        threading.Timer(0.2, stop.set).start()
        v.show_live(57600, stop)
        assert log == ["vell grava", "vell atura"]
        assert v.still(57600) == b"foto"
    finally:
        v.close()


def test_when_logic2_is_bloated(monkeypatch):
    from rs485_labtest import logic2

    for mb, free, want in ((1500, 1000, False), (3000, 3000, False), (3000, 1500, True),
                           (5000, 9000, True), (3000, None, False)):
        monkeypatch.setattr(logic2, "logic2_mb", lambda mb=mb: mb)
        monkeypatch.setattr(logic2, "free_mb", lambda free=free: free)
        assert logic2.is_bloated() is want
