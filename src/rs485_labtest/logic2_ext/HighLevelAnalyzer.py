"""Analitzador per al Logic 2: ensenya les trames del rs485-labtest sobre el senyal.

Corre dins del Logic 2, damunt d'un "Async Serial". No importa res del paquet:
el Logic 2 fa servir el seu propi Python.
"""

import binascii
import struct

from saleae.analyzers import AnalyzerFrame, HighLevelAnalyzer

SOF = 0xA5
HDR = struct.Struct("<BBIH")                    # SOF, tipus, sequencia, llargada
MAX_PAYLOAD = 1024
KINDS = {0: "eco", 1: "canvi de baud", 2: "ACK", 3: "pregunta", 4: "resposta"}
OPS = {0: "interroga", 1: "comptadors", 2: "difusió", 3: "xoc", 4: "canvi de baud"}
GAP_S = 0.004                                   # silenci que talla una trama a mitges


class BusFrames(HighLevelAnalyzer):
    result_types = {
        "pregunta": {"format": "→ mòdul {{data.modul}} · #{{data.seq}} · {{data.bytes}} B · CRC bo"},
        "resposta": {"format": "← mòdul {{data.modul}} · #{{data.seq}} · {{data.bytes}} B · CRC bo"},
        "tothom": {"format": "→ TOTHOM · #{{data.seq}} · {{data.que}} · CRC bo"},
        "altra": {"format": "{{data.que}} · #{{data.seq}} · CRC bo"},
        "dolenta": {"format": "✖ {{data.que}} ({{data.bytes}} B)"},
    }

    def __init__(self):
        self.items = []                         # [(byte, inici, final)]

    def _emit(self, kind, items, **data):
        return AnalyzerFrame(kind, items[0][1], items[-1][2], dict(data, bytes=len(items)))

    def _broken(self, items, why):
        return self._emit("dolenta", items, que=why)

    def _good(self, items, raw):
        _, ftype, seq, _ = HDR.unpack_from(raw)
        kind = KINDS.get(ftype, "?")
        if ftype not in (3, 4) or len(raw) < HDR.size + 4:
            return self._emit("altra", items, seq=seq, que=kind)
        addr, op = raw[HDR.size], raw[HDR.size + 1]
        que = OPS.get(op, "?")
        if ftype == 3 and addr == 0xFF:
            return self._emit("tothom", items, seq=seq, que=que)
        return self._emit("pregunta" if ftype == 3 else "resposta", items, modul=addr,
                          seq=seq, que=que)

    def decode(self, frame):
        out = []
        if frame.type != "data":
            return None
        if self.items and float(frame.start_time - self.items[-1][2]) > GAP_S:
            out.append(self._broken(self.items, "trama a mitges"))
            self.items = []
        if "error" in frame.data:               # bit de stop o paritat malament
            out.append(self._broken([*self.items, (0, frame.start_time, frame.end_time)],
                                    "byte trencat"))
            self.items = []
            return out
        self.items.append((frame.data["data"][0], frame.start_time, frame.end_time))
        raw = bytes(i[0] for i in self.items)
        if raw[0] != SOF or (len(raw) > 1 and raw[1] not in KINDS):
            # fora de trama: s'espera a l'inici de la seguent
            nxt = raw.find(bytes([SOF]), 1)
            cut = nxt if nxt > 0 else len(raw)
            out.append(self._broken(self.items[:cut], "fora de trama"))
            self.items = self.items[cut:]
            return out
        if len(raw) < HDR.size:
            return out or None
        length = HDR.unpack_from(raw)[3]
        if length > MAX_PAYLOAD:
            out.append(self._broken(self.items, "capçalera dolenta"))
            self.items = []
            return out
        if len(raw) == HDR.size + length + 2:
            good = binascii.crc_hqx(raw[:-2], 0xFFFF) == int.from_bytes(raw[-2:], "little")
            out.append(self._good(self.items, raw) if good
                       else self._broken(self.items, "CRC DOLENT"))
            self.items = []
        return out or None
