"""Analitzador per al Logic 2: ensenya les trames del rs485-labtest sobre el senyal.

Corre dins del Logic 2, damunt d'un "Async Serial". No importa res del paquet:
el Logic 2 fa servir el seu propi Python.
"""

import binascii
import struct

from saleae.analyzers import AnalyzerFrame, HighLevelAnalyzer, NumberSetting

SOF = 0xA5
HDR = struct.Struct("<BBIH")                    # SOF, tipus, sequencia, llargada
MAX_PAYLOAD = 1024
KINDS = {0: "eco", 1: "canvi de baud", 2: "ACK", 3: "pregunta", 4: "resposta"}
OPS = {0: "interroga", 1: "comptadors", 2: "difusió", 3: "xoc", 4: "canvi de baud"}
GAP_S = 0.004                                   # silenci que talla una trama a mitges
NOISE_BYTES = 3                                 # menys bytes solts no val la pena ensenyar-los
CHAR_BITS = 10


def span(seconds):
    return f"{seconds * 1e3:.2f} ms" if seconds >= 1e-3 else f"{seconds * 1e6:.0f} us"


class BusFrames(HighLevelAnalyzer):
    baud = NumberSetting(label="Velocitat demanada (bps)", min_value=0, max_value=20000000)

    result_types = {
        "pregunta": {"format": "→ mòdul {{data.modul}} · #{{data.num}} · {{data.velocitat}} bps "
                               "({{data.dif}}) · {{data.bytes}} B · CRC {{data.crc}}"},
        "resposta": {"format": "← mòdul {{data.modul}} · #{{data.num}} · {{data.velocitat}} bps "
                               "({{data.dif}}) · {{data.bytes}} B · CRC {{data.crc}}"},
        "tothom": {"format": "→ TOTHOM · #{{data.num}} · {{data.velocitat}} bps ({{data.dif}}) · "
                             "{{data.bytes}} B · CRC {{data.crc}}"},
        "altra": {"format": "{{data.que}} · #{{data.num}} · CRC {{data.crc}}"},
        "dolenta": {"format": "✖ {{data.que}} ({{data.bytes}} B)"},
    }

    def __init__(self):
        self.items = []                         # trama que s'esta rebent: (byte, inici, final)
        self.noise = []                         # bytes solts, fora de cap trama
        self.last_end = None

    def _speed(self, items):
        """Velocitat de debo: el temps entre els flancs d'inici de cada byte."""
        steps = sorted(float(b[1] - a[1]) for a, b in zip(items, items[1:]))
        if len(steps) < 3 or steps[len(steps) // 2] <= 0:
            return "?", "?"
        real = CHAR_BITS / steps[len(steps) // 2]
        asked = float(self.baud or 0)
        return f"{real:.0f}", f"{round(100 * (real / asked - 1), 1) + 0.0:+.1f}%" if asked else "?"

    def _emit(self, kind, items, num="-", modul="-", crc="-", que=""):
        speed, dif = self._speed(items)
        gap = "-" if self.last_end is None else span(float(items[0][1] - self.last_end))
        self.last_end = items[-1][2]
        # text i no numeros: el Logic 2 ensenya els numeros en hexadecimal
        return AnalyzerFrame(kind, items[0][1], items[-1][2], {
            "num": str(num), "modul": str(modul), "velocitat": speed, "dif": dif, "crc": crc,
            "bytes": str(len(items)), "silenci": gap, "que": que})

    def _flush_noise(self):
        noise, self.noise = self.noise, []
        return [self._emit("dolenta", noise, que="soroll")] if len(noise) >= NOISE_BYTES else []

    def _broken(self, why):
        items, self.items = self.items, []
        return [*self._flush_noise(), self._emit("dolenta", items, que=why, crc="DOLENT"
                                                 if why == "CRC DOLENT" else "-")]

    def _good(self, raw):
        items, self.items = self.items, []
        out = self._flush_noise()
        _, ftype, seq, _ = HDR.unpack_from(raw)
        if ftype not in (3, 4) or len(raw) < HDR.size + 4:
            return [*out, self._emit("altra", items, num=seq, crc="bo", que=KINDS[ftype])]
        addr, op = raw[HDR.size], raw[HDR.size + 1]
        kind = "resposta" if ftype == 4 else "tothom" if addr == 0xFF else "pregunta"
        return [*out, self._emit(kind, items, num=seq, modul="tots" if addr == 0xFF else addr,
                                 crc="bo", que=OPS.get(op, "?"))]

    def decode(self, frame):
        if frame.type != "data":
            return None
        out = []
        before = self.items or self.noise
        if before and float(frame.start_time - before[-1][2]) > GAP_S:
            out += self._broken("trama a mitges") if self.items else self._flush_noise()
        here = (frame.data["data"][0], frame.start_time, frame.end_time)
        if "error" in frame.data:               # bit de stop o paritat malament
            if self.items:
                self.items.append(here)
                out += self._broken("byte trencat")
            else:
                self.noise.append(here)
            return out or None
        self.items.append(here)
        while self.items:
            raw = bytes(i[0] for i in self.items)
            if raw[0] != SOF or (len(raw) > 1 and raw[1] not in KINDS):
                self.noise.append(self.items.pop(0))
                continue
            if len(raw) < HDR.size:
                break
            length = HDR.unpack_from(raw)[3]
            if length > MAX_PAYLOAD:
                self.noise.append(self.items.pop(0))
                continue
            if len(raw) == HDR.size + length + 2:
                good = binascii.crc_hqx(raw[:-2], 0xFFFF) == int.from_bytes(raw[-2:], "little")
                out += self._good(raw) if good else self._broken("CRC DOLENT")
            break
        return out or None
