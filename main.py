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
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from dotenv import load_dotenv
from telethon import TelegramClient, events

from parser import parse_signal, is_tradeable, signature
from ai_parser import read_best
from executor_mt5 import Executor
from planuri import Planuri
import video_plan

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
    "RISK_MIN": os.environ.get("RISK_MIN") or os.environ.get("RISK_PERCENT") or "3",
    "RISK_MAX": os.environ.get("RISK_MAX") or os.environ.get("RISK_PERCENT") or "5",
    "FIXED_LOT": os.environ.get("FIXED_LOT") or None,
    "MAX_LOT": os.environ.get("MAX_LOT", "1.0"),
    "MAGIC": os.environ.get("MAGIC", "777001"),
}

executor = Executor(CFG)
# planurile din analizele video: "daca pretul ajunge acolo, intram"
planuri = Planuri(executor,
                  risc=float(os.environ.get("RISK_VIDEO") or 3),
                  zile=float(os.environ.get("VIDEO_ZILE") or 3),
                  permite_real=os.environ.get("VIDEO_REAL", "false").lower() == "true")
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


async def anunta(text):
    """Mesaj la tine, in Saved Messages."""
    log.info("ANUNT: %s", text)
    try:
        await client.send_message("me", text)
    except Exception as e:
        log.warning("nu am putut trimite anuntul: %s", e)


def _e_video(msg):
    return bool(getattr(msg, "video", None) or getattr(msg, "video_note", None))


async def proceseaza_video(msg):
    """Descarca video-ul, scoate planurile si le pune sub urmarire."""
    if msg.id in planuri.date["video"]:
        return
    log.info("VIDEO nou (mesaj %s) - il analizez...", msg.id)
    try:
        with tempfile.TemporaryDirectory() as d:
            cale = await client.download_media(msg, os.path.join(d, "video.mp4"))
            r = await asyncio.to_thread(video_plan.analizeaza, cale, msg.message or "")
        noi = planuri.adauga(r["planuri"], msg.id, msg.date.timestamp())
    except Exception as e:
        log.exception("video neanalizat")
        await anunta(f"⚠️ Nu am putut analiza video-ul de pe War Zone: {e}")
        return
    log.info("TRANSCRIERE:\n%s", r["transcriere"])
    linii = [f"🎥 Analiza video: {msg.message or ''}", r["rezumat"], ""]
    for p in noi:
        ce = (p["stare"] if p["stare"] != "asteapta" else
              f"intru singur, risc {planuri.risc:g}%" if p["auto"] else f"doar alerta ({p['motiv']})")
        linii.append(f"• {p['side']} {p['symbol']} zona {p['lo']:g}-{p['hi']:g} | SL {p['sl'] or '?'} | "
                     f"TP {', '.join(f'{t:g}' for t in p['tps']) or '?'}\n   -> {ce}")
    await anunta("\n".join(linii if noi else linii + ["Niciun plan de intrare clar in video."]))


async def urmareste_planurile():
    while True:
        try:
            for m in planuri.verifica():
                await anunta(m)
        except Exception:
            log.exception("eroare la urmarirea planurilor")
        await asyncio.sleep(2)


async def video_recente(ore=48):
    """La pornire: video-urile din ultimele 48h pe care nu le-am citit inca."""
    for ch in CANALE:
        async for m in client.iter_messages(ch, limit=60):
            if time.time() - m.date.timestamp() > ore * 3600:
                break
            if _e_video(m):
                await proceseaza_video(m)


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
    if _e_video(event.message):
        await proceseaza_video(event.message)
        return
    text = event.message.message or ""
    img = await _imagine(event.message)
    if not text.strip() and not img:
        return

    # 1) AI citeste ca un om (text SI poza); daca pica, cad pe reguli (doar text)
    sig = await asyncio.to_thread(read_best, text, image_b64=img)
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
    if planuri.anuleaza(sig["symbol"], "inlocuit de semnal scris"):
        log.info("Planul din video pe %s cade: am semnal scris.", sig["symbol"])
    try:
        r = executor.execute(sig)
        if r.get("error"):
            await anunta(f"⚠️ Semnal {sig['side']} {sig['symbol']} NEexecutat: {r['error']}")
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
            sig = await asyncio.to_thread(read_best, text, image_b64=img)
            if sig is None:
                sig = parse_signal(text)
            if sig and sig.get("is_management"):
                continue
            if sig and is_tradeable(sig):
                gasite += 1
                log.info("  [vechi] %s %s entry=%s SL=%s TP=%s%s",
                         sig["side"], sig["symbol"], sig["entry"], sig["sl"], sig["tps"],
                         "  (modelele NU-s de acord, nu l-as executa)" if sig.get("needs_review") else "")
    log.info("--- Gata previzualizarea: %d semnale citite din trecut. De-acum astept semnale NOI. ---", gasite)


def main():
    executor.connect()
    log.info("Pornit. DRY_RUN=%s. Ascult canalele: %s",
             CFG["DRY_RUN"], CANALE or "(toate)")
    log.info("Prima data va cere codul de logare Telegram (de pe telefonul tau).")
    client.start()
    client.loop.create_task(urmareste_planurile())
    client.loop.create_task(video_recente())
    client.loop.run_until_complete(previzualizare())
    client.run_until_disconnected()


if __name__ == "__main__":
    main()
