"""Notificacions per Telegram: alerta a cada FAIL i resum en acabar.

Pensat per a corrides llargues (soak) on no estas mirant el terminal. Fa
servir nomes la stdlib (``urllib``) contra la Bot API de Telegram, i es
**resilient**: si no hi ha xarxa, l'enviament falla en silenci i mai atura ni
bloqueja la bateria (timeout curt + captura d'excepcions).

Configuracio per variables d'entorn (el token no ha d'anar mai a la linia
d'ordres, que queda a l'historial del shell):

    export RS485_TELEGRAM_TOKEN="123456:ABC-..."
    export RS485_TELEGRAM_CHAT_ID="987654321"

Per notificar diverses persones, posa'n els chat_id separats per coma:

    export RS485_TELEGRAM_CHAT_ID="987654321,123456789"

Cadascu ha d'haver iniciat el bot (Start) abans de poder rebre res. El token
el dona @BotFather; els chat_id es descobreixen amb ``notify-test``.

Alternativa recomanada: ``rs485-labtest notify-setup`` ho demana (el token no
es mostra) i ho desa a ``~/.config/rs485-labtest/telegram.env``, nomes llegible
per l'usuari. Aixi funciona igual des d'un terminal, per SSH o dins de tmux:
el ``~/.bashrc`` no es llegeix en shells no interactius. Si hi ha variables
d'entorn, manen sobre el fitxer.
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from pathlib import Path
from typing import Any
from urllib import parse as urlparse
from urllib import request as urlrequest

from .interfaces import DEFAULT_INTERFACE, describe_interface

log = logging.getLogger(__name__)

ENV_TOKEN = "RS485_TELEGRAM_TOKEN"
ENV_CHAT = "RS485_TELEGRAM_CHAT_ID"
_API = "https://api.telegram.org/bot{token}/{method}"
CONFIG_PATH = Path.home() / ".config" / "rs485-labtest" / "telegram.env"


def load_config(path: Path | str | None = None) -> dict[str, str]:
    """Llegeix ``CLAU=valor`` per linia; fitxer absent o il.legible = res."""
    try:
        text = Path(path if path is not None else CONFIG_PATH).read_text(encoding="utf-8")
    except OSError:
        return {}
    out: dict[str, str] = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        key = key.strip().removeprefix("export ").strip()    # linies copiades d'un .bashrc
        if sep and key in (ENV_TOKEN, ENV_CHAT):
            out[key] = value.strip().strip('"').strip("'")
    return out


def save_config(token: str, chat: str, path: Path | str | None = None) -> Path:
    """Desa token i chat_id en un fitxer que nomes pot llegir l'usuari."""
    p = Path(path if path is not None else CONFIG_PATH)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(f"{ENV_TOKEN}={token}\n{ENV_CHAT}={chat}\n")
    os.chmod(p, 0o600)                 # per si ja existia amb mes permisos
    return p


def settings() -> dict[str, str]:
    """Token i chat_id vigents: el fitxer, i a sobre les variables d'entorn."""
    out = load_config()
    out.update({k: os.environ[k] for k in (ENV_TOKEN, ENV_CHAT) if os.environ.get(k)})
    return out


def parse_chat_ids(raw: str) -> list[str]:
    """'123, 456 789' -> ['123','456','789'] (dedupe, ordre conservat).

    Permet notificar diverses persones: separa per coma o espais. Cadascu ha
    d'haver iniciat el bot (Start) abans de poder rebre res.
    """
    out: list[str] = []
    for tok in raw.replace(",", " ").split():
        if tok not in out:
            out.append(tok)
    return out


# ------------------------------------------------------------------ format
def human_duration(seconds: float) -> str:
    """3661 s -> '1h 1m 1s'."""
    s = int(seconds)
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    parts = []
    if h:
        parts.append(f"{h}h")
    if h or m:                    # si hi ha hores, mostra els minuts encara que 0
        parts.append(f"{m}m")
    parts.append(f"{sec}s")
    return " ".join(parts)


def format_start(meta: dict[str, Any], n_tests: int) -> str:
    iface = describe_interface(meta.get("interface", DEFAULT_INTERFACE))
    return (f"🚀 rs485-labtest — inici\n"
            f"DUT: {meta.get('label', '?')}\n"
            f"Interfície: {iface['title'] if iface else '?'}\n"
            f"Perfil: {meta.get('profile', '?')} · baud {meta.get('base_baud', '?')}\n"
            f"{n_tests} tests")


def format_fail(res: dict[str, Any], meta: dict[str, Any]) -> str:
    reasons = res.get("reasons") or []
    detail = "; ".join(reasons[:3]) if reasons else "veure informe"
    return (f"⚠️ FAIL — {res.get('name', '?')}\n"
            f"{detail}\n"
            f"(DUT {meta.get('label', '?')})")


def format_summary(meta: dict[str, Any], results: list[dict[str, Any]],
                   n_fail: int, elapsed_s: float, base: str) -> str:
    iface = describe_interface(meta.get("interface", DEFAULT_INTERFACE))
    n = len(results)
    aborted = meta.get("aborted")
    if aborted:
        head = "🟠 rs485-labtest — INTERROMPUT"
    elif n_fail:
        head = "❌ rs485-labtest — FAIL"
    else:
        head = "✅ rs485-labtest — PASS"

    lines = [
        head,
        f"DUT: {meta.get('label', '?')}",
        f"Interfície: {iface['title'] if iface else '?'}",
        f"Perfil: {meta.get('profile', '?')} · baud {meta.get('base_baud', '?')}",
        f"Durada: {human_duration(elapsed_s)}",
        f"Resultat: {n - n_fail}/{n} PASS · {n_fail} FAIL",
    ]
    fails = [r for r in results if r.get("verdict") == "FAIL"]
    if fails:
        lines.append("")
        lines.append("Tests fallits:")
        for r in fails[:10]:
            reason = (r.get("reasons") or ["-"])[0]
            lines.append(f"✗ {r.get('name', '?')} — {reason}")
        if len(fails) > 10:
            lines.append(f"…i {len(fails) - 10} més")
    lines.append("")
    lines.append(f"Informes: {os.path.basename(base)}.{{json,md,csv}}")
    return "\n".join(lines)


# ------------------------------------------------------------------ transport
class TelegramNotifier:
    """Enviament de missatges a un o mes chats de Telegram. Mai llença.

    ``chat_ids`` pot ser una cadena (un o diversos ids separats per coma/espai)
    o una llista. Cada destinatari ha d'haver iniciat el bot (Start) abans.
    """

    def __init__(self, token: str, chat_ids: str | list[str],
                 timeout: float = 10.0) -> None:
        self.token = token
        self.chat_ids = (parse_chat_ids(chat_ids) if isinstance(chat_ids, str)
                         else list(chat_ids))
        self.timeout = timeout

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> TelegramNotifier | None:
        e = env if env is not None else settings()
        token, chat = e.get(ENV_TOKEN), e.get(ENV_CHAT)
        if token and chat and parse_chat_ids(chat):
            return cls(token, chat)
        return None

    def _send_one(self, chat_id: str, text: str) -> bool:
        return self._post(chat_id, "sendMessage", urlparse.urlencode(
            {"chat_id": chat_id, "text": text}).encode())

    def send_photo(self, png: bytes, caption: str = "") -> bool:
        """Envia una imatge PNG a tots els destinataris. Tampoc no llença mai."""
        cut = uuid.uuid4().hex
        results = []
        for cid in self.chat_ids:
            fields = "".join(f'--{cut}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n'
                             f"{v}\r\n" for k, v in (("chat_id", cid), ("caption", caption[:1000])))
            data = (fields + f'--{cut}\r\nContent-Disposition: form-data; name="photo"; '
                    'filename="captura.png"\r\nContent-Type: image/png\r\n\r\n').encode() \
                + png + f"\r\n--{cut}--\r\n".encode()
            results.append(self._post(cid, "sendPhoto", data,
                                      f"multipart/form-data; boundary={cut}"))
        return bool(results) and all(results)

    def _post(self, chat_id: str, method: str, data: bytes, kind: str = "") -> bool:
        url = _API.format(token=self.token, method=method)
        try:
            req = urlrequest.Request(url, data=data,
                                     headers={"Content-Type": kind} if kind else {})
            with urlrequest.urlopen(req, timeout=self.timeout) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            if not body.get("ok"):
                log.warning("[telegram] chat %s rebutjat: %s",
                            chat_id, body.get("description"))
                return False
            return True
        except Exception as exc:                  # xarxa, timeout, JSON, el que sigui
            log.warning("[telegram] chat %s: no s'ha pogut enviar: %s", chat_id, exc)
            return False

    def send(self, text: str) -> bool:
        """Envia a tots els destinataris. True si TOTS l'accepten.

        Sense ``parse_mode``: els noms de test porten ``_`` i ``@``, que en
        Markdown de Telegram es menjarien o donarien error. Un destinatari que
        falla no impedeix la resta (cadascu es independent).
        """
        results = [self._send_one(cid, text) for cid in self.chat_ids]
        return bool(results) and all(results)


def discover_chat_ids(token: str, timeout: float = 10.0) -> list[tuple[str, str]]:
    """Chats que han escrit al bot (via getUpdates), per trobar el chat_id."""
    url = _API.format(token=token, method="getUpdates")
    try:
        with urlrequest.urlopen(url, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        log.warning("[telegram] getUpdates ha fallat: %s", exc)
        return []
    seen: dict[str, str] = {}
    for upd in body.get("result", []):
        chat = (upd.get("message") or upd.get("channel_post") or {}).get("chat", {})
        cid = chat.get("id")
        if cid is not None:
            name = chat.get("title") or chat.get("username") \
                or " ".join(filter(None, [chat.get("first_name"),
                                          chat.get("last_name")])) or "?"
            seen[str(cid)] = name
    return list(seen.items())


def build_notifier(args: Any) -> TelegramNotifier | None:
    """Crea el notifier segons ``--notify`` (auto|telegram|off) i l'entorn."""
    mode = getattr(args, "notify", "auto")
    if mode == "off":
        return None
    notifier = TelegramNotifier.from_env()
    if notifier is None and mode == "telegram":
        log.warning("[telegram] --notify telegram pero no esta configurat "
                    "(rs485-labtest notify-setup); notificacions desactivades")
    return notifier
