"""
Copiatorul de semnale - programul principal.
Asculta un canal Telegram (cu contul tau, userbot) si, la fiecare mesaj nou,
analizeaza semnalul si il executa in MT5 (sau doar il arata, in DRY_RUN).

Porneste:  python3 main.py
Prima data cere codul de logare Telegram (de pe telefonul tau) - o singura data.

Setarile vin din .env (vezi .env.example). CHEILE NU se scriu in cod.
"""

import os
import sys
import time
import base64
import logging
import asyncio

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from dotenv import load_dotenv
from telethon import TelegramClient, events

from parser import parse_signal, is_tradeable, signature
from ai_parser import read_best
from executor_mt5 import Executor

load_dotenv(os.path.join(HERE, ".env"), override=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    handlers=[logging.StreamHandler(),
              logging.FileHandler(os.path.join(HERE, "semnale.log"), encoding="utf-8")],
)
log = logging.getLogger("main")

API_ID = int(os.environ["TG_API_ID"])
API_HASH = os.environ["TG_API_HASH"]
# canalul: @username, link, sau id numeric. Mai multe separate prin virgula.
def _chan(c):
    c = c.strip()
    return int(c) if c.lstrip("-").isdigit() else c
CANALE = [_chan(c) for c in os.environ.get("TG_CHANNELS", "").split(",") if c.strip()]

CFG = {
    "DRY_RUN": os.environ.get("DRY_RUN", "true").lower() != "false",
    "MT5_LOGIN": os.environ.get("MT5_LOGIN"),
    "MT5_PASSWORD": os.environ.get("MT5_PASSWORD"),
    "MT5_SERVER": os.environ.get("MT5_SERVER", "RoboForex-Demo"),
    "SYMBOL_SUFFIX": os.environ.get("SYMBOL_SUFFIX", ""),
    "RISK_PERCENT": os.environ.get("RISK_PERCENT", "0.5"),
    "FIXED_LOT": os.environ.get("FIXED_LOT") or None,
    "MAX_LOT": os.environ.get("MAX_LOT", "1.0"),
    "MAGIC": os.environ.get("MAGIC", "777001"),
}

executor = Executor(CFG)
client = TelegramClient(os.path.join(HERE, "sesiune_telegram"), API_ID, API_HASH)

# --- protectie la dubluri (acelasi semnal postat/forwardat de 2 ori) ---
DEDUP_MIN = float(os.environ.get("DEDUP_MINUTES", "30"))
_vazute = {}  # signature -> timestamp


def e_duplicat(sig):
    now = time.time()
    # curatam cele vechi
    for k in [k for k, t in _vazute.items() if now - t > DEDUP_MIN * 60]:
        _vazute.pop(k, None)
    key = signature(sig)
    if key in _vazute:
        return True
    _vazute[key] = now
    return False


async def _imagine(msg):
    """Daca mesajul are poza, o descarca si o da ca base64 pentru AI (vede imaginea)."""
    if not getattr(msg, "photo", None):
        return None
    try:
        raw = await client.download_media(msg, bytes)
        return base64.b64encode(raw).decode()
    except Exception as e:
        log.warning("nu am putut descarca poza: %s", e)
        return None


_last_ai_alert = 0


async def alerta_ai_jos():
    """Trimite un mesaj la tine (Saved Messages) cand AI-ul nu raspunde. Max o data la 10 min."""
    global _last_ai_alert
    now = time.time()
    if now - _last_ai_alert < 600:
        return
    _last_ai_alert = now
    try:
        await client.send_message(
            "me",
            "⚠️ Copiator semnale: AI-ul NU raspunde (cheie/credit/net). "
            "Am citit semnalul cu regulile de rezerva. Verifica OpenRouter.")
    except Exception as e:
        log.warning("nu am putut trimite alerta: %s", e)


@client.on(events.NewMessage(chats=CANALE if CANALE else None))
async def on_message(event):
    text = event.message.message or ""
    img = await _imagine(event.message)
    if not text.strip() and not img:
        return

    # 1) AI citeste ca un om (text SI poza); daca pica, cad pe reguli (doar text)
    sig = read_best(text, image_b64=img)
    ai_jos = sig is None
    if sig is None:
        sig = parse_signal(text)

    # mesaj de gestionare (close half / SL pe BE / closed) - deocamdata doar il notam
    if sig.get("is_management"):
        log.info("MESAJ DE GESTIONARE (nu deschide ordin nou): %s", text.strip()[:120])
        return
    if sig.get("is_signal") is False:
        return
    if not sig.get("symbol") and not sig.get("side"):
        return  # nu e semnal, il ignoram in liniste

    log.info("MESAJ NOU pe %s:\n%s", getattr(event.chat, "username", event.chat_id), text.strip())
    log.info("citit cu: %s", sig.get("source", "reguli"))
    log.info("ANALIZAT: %s %s %s entry=%s SL=%s TP=%s",
             sig["side"], sig["symbol"], sig["order_type"], sig["entry"], sig["sl"], sig["tps"])
    if sig["warnings"]:
        log.warning("avertismente: %s", "; ".join(sig["warnings"]))
    if not is_tradeable(sig):
        log.warning("NU se executa (lipsesc date / directie pe dos: symbol/side/SL/TP).")
        return
    if ai_jos:
        log.warning("AI jos - citit cu regulile de rezerva. Te anunt pe Telegram.")
        await alerta_ai_jos()
    if sig.get("needs_review"):
        log.warning("VERIFICA MANUAL: modelele nu-s de acord - nu execut automat.")
        return
    if e_duplicat(sig):
        log.info("DUPLICAT (acelasi semnal vazut recent) - nu-l execut din nou.")
        return
    try:
        executor.execute(sig)
    except Exception as e:
        log.exception("eroare la executie: %s", e)


async def previzualizare(n=25):
    """La pornire, citeste ultimele mesaje (text SI poze) si arata ce a inteles - FARA sa execute."""
    log.info("--- Previzualizare ultimele %d mesaje (NU execut, doar arat ce citesc) ---", n)
    gasite = 0
    for ch in CANALE:
        async for m in client.iter_messages(ch, limit=n):
            text = m.message or ""
            img = await _imagine(m)
            if not text.strip() and not img:
                continue
            sig = read_best(text, image_b64=img)
            if sig is None:
                sig = parse_signal(text)
            if sig and sig.get("is_management"):
                continue
            if sig and is_tradeable(sig):
                gasite += 1
                log.info("  [vechi] %s %s entry=%s SL=%s TP=%s",
                         sig["side"], sig["symbol"], sig["entry"], sig["sl"], sig["tps"])
    log.info("--- Gata previzualizarea: %d semnale citite din trecut. De-acum astept semnale NOI. ---", gasite)


def main():
    executor.connect()
    log.info("Pornit. DRY_RUN=%s. Ascult canalele: %s",
             CFG["DRY_RUN"], CANALE or "(toate)")
    log.info("Prima data va cere codul de logare Telegram (de pe telefonul tau).")
    client.start()
    client.loop.run_until_complete(previzualizare())
    client.run_until_disconnected()


if __name__ == "__main__":
    main()
