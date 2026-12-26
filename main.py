"""
Copiatorul de semnale - programul principal.
Asculta un canal Telegram (cu contul tau, userbot) si, la fiecare mesaj nou,
analizeaza semnalul si il executa in MT5 (sau doar il arata, in DRY_RUN).

Porneste:  python3 main.py
Prima data cere codul de logare Telegram (de pe telefonul tau) - o singura data.

Setarile vin din .env (vezi .env.example). CHEILE NU se scriu in cod.
"""

import os
import re
import json
import urllib.request
import sys
import time
import base64
import logging
import asyncio
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from dotenv import load_dotenv
from datetime import timedelta
from telethon import TelegramClient, events, functions

from parser import parse_signal, is_tradeable
from ai_parser import read_best
from executor_mt5 import Executor
from planuri import Planuri
import video_plan
import ai_parser
import stil_mentor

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
    "RISC_CA_EL": os.environ.get("RISC_CA_EL") or "nu",
    "FIXED_LOT": os.environ.get("FIXED_LOT") or None,
    "MAX_LOT": os.environ.get("MAX_LOT", "1.0"),
    "MAGIC": os.environ.get("MAGIC", "777001"),
}

executor = Executor(CFG)
# planurile din analizele video: "daca pretul ajunge acolo, intram"
planuri = Planuri(executor,
                  risc=float(os.environ.get("RISK_VIDEO") or CFG["RISK_MAX"]),
                  zile=float(os.environ.get("VIDEO_ZILE") or 3),
                  permite_real=os.environ.get("VIDEO_REAL", "true").lower() == "true")
stil = stil_mentor.Stil(os.path.join(HERE, "stil.json"))   # cum risca el, din pozele cu contul lui
executor.risc_mentor = stil.risc_ca_el
_sl_lui = {}   # simbol -> ultimul SL citit din semnalul lui
client = TelegramClient(os.path.join(HERE, "sesiune_telegram"), API_ID, API_HASH)

# --- protectie la dubluri (acelasi semnal postat/forwardat de 2 ori) ---
DEDUP_MIN = float(os.environ.get("DEDUP_MINUTES", "30"))
_vazute = []   # (cand, semnal) - executate recent


def e_duplicat(sig):
    """Aceeasi pereche + directie + SL apropiat in ultimele DEDUP_MIN minute (poza, apoi textul ei)."""
    now = time.time()
    _vazute[:] = [(t, s) for t, s in _vazute if now - t <= DEDUP_MIN * 60]
    for _, s in _vazute:
        if (s["symbol"], s["side"]) != (sig["symbol"], sig["side"]):
            continue
        a, b = s.get("sl"), sig.get("sl")
        if a is None or b is None:
            return True
        baza = s["entry"] if s.get("entry") is not None else s["tps"][0]
        if abs(a - b) <= 0.25 * abs(baza - a):
            return True
    _vazute.append((now, sig))
    return False


# Mentorul trimite des poza si apoi textul (sau invers): tin minte ultimele mesaje.
LEGA_MIN = float(os.environ.get("LEGA_MINUTE") or 10)
_context = []   # {"t", "text", "img"}
_rand = asyncio.Lock()   # un mesaj odata, in ordine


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


async def alarma(text):
    """Ca anunta(), dar ca memento programat peste un minut: la mementouri Telegram suna."""
    log.warning("ALARMA: %s", text)
    try:
        await client.send_message("me", text, schedule=timedelta(seconds=60))
    except Exception:
        await anunta(text)


PULS = "🔴 COPIATORUL S-A OPRIT"


async def puls(la_min=10, dupa_min=30):
    """Telegram tine un mesaj programat; cat merge botul, il tot aman. Daca moare botul sau VPS-ul, mesajul pleaca singur."""
    vechi = []
    try:
        h = await client(functions.messages.GetScheduledHistoryRequest(peer="me", hash=0))
        vechi = [m.id for m in h.messages if (getattr(m, "message", "") or "").startswith(PULS)]
    except Exception as e:
        log.warning("puls: %s", e)
    while True:
        try:
            m = await client.send_message("me", f"{PULS}\nNu mai raspunde de vreo {dupa_min} minute, deci NU copiaza semnale. "
                                          "Intra pe VPS: MT5 sa fie deschis si porneste rulare_nonstop.bat.",
                                          schedule=timedelta(minutes=dupa_min))
            if vechi:
                await client(functions.messages.DeleteScheduledMessagesRequest(peer="me", id=vechi))
            vechi = [m.id]
        except Exception as e:
            log.warning("puls: %s", e)
        await asyncio.sleep(la_min * 60)


async def paza_mt5():
    """MT5 inchis, fara legatura, Algo Trading oprit, cont fara bani: alarma dupa 3 minute, apoi cand isi revine."""
    de_cate, spus, raport_zi = 0, None, ""
    while True:
        try:
            p = executor.sanatate()
            de_cate = de_cate + 1 if p else 0
            if de_cate >= 3 and p != spus:
                spus = p
                await alarma("🚨 Botul NU poate intra in trade-uri:\n- " + "\n- ".join(p))
            elif not p and spus:
                spus = None
                await anunta("✅ MT5 merge din nou.")
            azi = time.strftime("%Y-%m-%d")
            if time.localtime().tm_hour == 9 and raport_zi != azi:
                raport_zi = azi
                c = await asyncio.to_thread(_credit)
                await anunta("☀️ Botul merge." + (f" Cont: {executor.sold():.2f}." if executor.sold() else "")
                             + (f" Credit AI: {c:.2f}$." if c is not None else "") + (" PROBLEME: " + "; ".join(p) if p else ""))
        except Exception as e:
            log.warning("paza MT5: %s", e)
        await asyncio.sleep(60)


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
    await raporteaza(f"🎥 Analiza video: {msg.message or ''}", r, noi, msg)


async def raporteaza(titlu, r, noi, msg):
    linii = [titlu, r["rezumat"], ""]
    for p in noi:
        ce = (p["stare"] if p["stare"] != "asteapta" else
              f"intru singur, risc {planuri.risc:g}%" if p["auto"] else f"doar alerta ({p['motiv']})")
        linii.append(f"• {p['side']} {p['symbol']} zona {p['lo']:g}-{p['hi']:g} | SL {p['sl'] or 'dupa ultimul swing'} | "
                     f"TP {', '.join(f'{t:g}' for t in p['tps']) or '?'}\n   -> {ce}")
    for i in r["idei"]:
        if i["auto"] and i["symbol"] not in {p["symbol"] for p in noi}:
            ok, ce = planuri.intra_acum(i, msg.date.timestamp())
            if ok:   # textul/poza lui de dupa, pe acelasi trade, sa nu intre a doua oara
                _vazute.append((time.time(), {"symbol": i["symbol"], "side": i["side"], "sl": None}))
            linii.append(f"💡 {video_plan.text_idee(i)}\n{ce if ok else '   -> NU am intrat: ' + ce}")
        else:
            linii.append(f"💡 {video_plan.text_idee(i)}\n   -> doar anunt: {i['motiv'] or 'are plan cu zona mai sus'}")
    if not noi and not r["idei"]:
        linii.append("Niciun plan de intrare.")
    await anunta("\n".join(linii))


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
        c = await asyncio.to_thread(_credit)
    except Exception:
        c = None
    motiv = ("S-au terminat banii pe OpenRouter. Pune credit pe openrouter.ai -> Credits." if c is not None and c < 0.5
             else "Poate fi cheia, netul sau OpenRouter." + (f" Credit ramas: {c:.2f}$." if c is not None else ""))
    await alarma("🚨 AI-ul NU raspunde, am citit semnalul cu regulile de rezerva. " + motiv)


async def citeste(text, imgs):
    """(semnal, ai_jos)"""
    sig = await asyncio.to_thread(read_best, text, image_b64=imgs or None)
    return (sig, False) if sig is not None else (parse_signal(text), True)


def descrie(sig):
    return (f"{sig['side']} {sig['symbol']} {sig['order_type']} intrare {sig['entry'] or 'acum'} | "
            f"SL {sig['sl'] or sig.get('sl_pips')} | TP {', '.join(f'{t:g}' for t in sig['tps'])}")


@client.on(events.NewMessage(chats=CANALE if CANALE else None))
async def on_message(event):
    if _e_video(event.message):
        await proceseaza_video(event.message)
        return
    async with _rand:
        await proceseaza_mesaj(event.message)


_V = "USD EUR GBP JPY CHF CAD AUD NZD".split()
SIMBOLURI = {a + b for a in _V for b in _V if a != b} | {
    "XAUUSD", "XAGUSD", "GOLD", "AUR", "XAU", "US30", "NAS100", "US100", "US500", "UK100", "GER40", "BTCUSD"}


async def proceseaza_mesaj(msg):
    text = (msg.message or "").strip()
    img = await _imagine(msg)
    if not text and not img:
        return
    now = time.time()
    _context[:] = [c for c in _context if now - c["t"] <= LEGA_MIN * 60][-3:]
    inainte = list(_context)
    _context.append({"t": now, "text": text, "img": img})
    log.info("MESAJ NOU%s: %s", " (cu poza)" if img else "",
             text if len(text) <= 1500 else f"{text[:1500]} [... inca {len(text) - 1500} litere; AI-ul primeste tot mesajul]")
    if img:
        _sarcini.append(asyncio.create_task(invata_stil(img, msg.chat_id)))

    try:
        if text and await be_cerut_de_el(text):
            _context.clear()
            return
    except Exception as e:
        log.exception("BE")
        await alarma(f"⚠️ El a cerut BE, dar nu am putut muta SL-ul: {e}. Muta-l tu.")

    try:
        if text and await inchidere_ceruta(text):
            _context.clear()
            return
    except Exception as e:
        log.exception("inchidere")
        await alarma(f"⚠️ El a scris de inchidere, dar a aparut o eroare: {e}. Uita-te tu.")

    # "am deschis si eu setup-ul de pe NZDJPY": ordinul care astepta intra acum la piata
    if re.search(r"\bam\s+(deschis|intrat|activat|bagat)\b", text, re.I) and not re.search(r"\bSL\b", text, re.I):
        sym = next((x for x in re.findall(r"[A-Z0-9]+", text.upper().replace("/", "")) if x in SIMBOLURI), None)
        r = executor.confirmat_de_el({"GOLD": "XAUUSD", "AUR": "XAUUSD", "XAU": "XAUUSD"}.get(sym, sym))
        if r is not None:
            bune = [o for o in r.get("orders") or [] if o.get("ok")]
            await anunta(f"✅ A intrat si el: am trecut {r['symbol']} de pe asteptare pe intrare la piata ({len(bune)} ordine)."
                         if bune else f"⚠️ A intrat si el pe {r['symbol']}, dar intrarea noastra NU a mers: "
                                      f"{r.get('error') or r.get('orders')}")
            _context.clear()
            return

    # 1) mesajul singur; 2) daca nu e complet, impreuna cu cele de dinainte (poza + textul ei)
    sig, ai_jos = await citeste(text, [img] if img else [])
    tot_text, tot_img = text, [img] if img else []
    gest = sig.get("is_management")
    # "SL 86.10" trimis separat, dupa poza: completeaza semnalul de dinainte, nu e gestionare
    completare = re.search(r"\b(SL|TP|STOP|TARGET|INTRARE|ENTRY)\b[^\n]*\d{2}", text, re.I)
    if inainte and (completare or not gest) and (not is_tradeable(sig) or sig.get("needs_review")):
        lt = "\n---\n".join(c["text"] or "(photo)" for c in inainte + [_context[-1]])
        li = [c["img"] for c in inainte + [_context[-1]] if c["img"]]
        s2, jos2 = await citeste(lt, li)
        if not s2.get("is_management"):
            tot_text, tot_img = lt, li
            if is_tradeable(s2) or gest:
                sig, ai_jos, gest = s2, jos2, False
                log.info("Am legat mesajul de cele %d dinainte.", len(inainte))
    if gest:
        log.info("GESTIONARE / rezultat, nu deschid nimic.")
        _context.clear()
        return

    if not is_tradeable(sig) or sig.get("is_signal") is False:
        # nu e semnal de executat, dar poza poate arata ce ASTEAPTA el
        fara_sl = sig.get("symbol") and sig.get("side") and sig.get("sl") is None and sig.get("is_signal")
        if tot_img or fara_sl:
            _sarcini.append(asyncio.create_task(dupa_pauza(_context[-1], msg, tot_text, tot_img)))
        return
    if ai_jos:
        await alerta_ai_jos()
    if sig.get("needs_review"):
        await anunta(f"🔎 Semnal citit DIFERIT de cele doua modele, nu intru: {descrie(sig)}. Uita-te tu pe grup.")
        return
    if e_duplicat(sig):
        log.info("DUPLICAT - nu intru din nou.")
        return
    _context.clear()
    if sig.get("sl"):
        _sl_lui[sig["symbol"]] = sig["sl"]
    if planuri.anuleaza(sig["symbol"], "inlocuit de semnal scris"):
        log.info("Planul din analiza pe %s cade: am semnal.", sig["symbol"])
    sig["asteapta"] = bool(re.search(r"a[sșş]tept|limit|pending|(c[aâ]nd|dac[aă])\s+(ajunge|pre[tțţ]ul)", tot_text, re.I))
    try:
        r = executor.execute(sig)
    except Exception as e:
        log.exception("eroare la executie")
        r = {"error": str(e)}
    ordine = r.get("orders") or []
    bune = [o for o in ordine if o.get("ok") or r.get("dry_run")]
    if not bune:
        motiv = r.get("error") or "; ".join(str(o.get("mesaj")) for o in ordine)
        await anunta(f"⚠️ NU am intrat: {descrie(sig)}\nMotiv: {motiv}")
    else:
        await anunta(f"✅ {'(simulare) ' if r.get('dry_run') else ''}{descrie(sig)}\n"
                     + "\n".join(f"   {o['lot']} lot -> TP {o['tp']:g}" for o in bune)
                     + (f"\n   risc {executor.ultimul_risc:g}%" if executor.ultimul_risc else "")
                     + (f"\n⚠️ {len(ordine) - len(bune)} ordine respinse" if len(bune) < len(ordine) else ""))


_sarcini = []
ASTEAPTA_SEC = float(os.environ.get("ASTEAPTA_SEC") or 40)


async def ce_a_spus(chat, ore=48, maxim=25):
    """Mesajele si graficele lui de dinaintea tranzactiei."""
    mesaje, poze = [], []
    if chat is None:
        return mesaje, poze
    async for m in client.iter_messages(chat, limit=maxim):
        if time.time() - m.date.timestamp() > ore * 3600:
            break
        if m.message:
            mesaje.append(m.message[:600])
        if len(poze) < 3 and (i := await _imagine(m)):
            poze.append(i)
    return mesaje[::-1], poze[::-1]


async def invata_stil(img, chat=None):
    """In spate, sa nu intarzie intrarea in trade."""
    try:
        r = await asyncio.to_thread(stil_mentor.citeste, img)
        if not r:
            return
        noi, desch = stil.adauga(r, _sl_lui)
        bucati = []
        if desch:
            mesaje, poze = await ce_a_spus(chat)
            for t in desch:
                if not t.get("sl"):      # poza cu MT5 nu arata SL-ul: il caut pe graficul postat inainte
                    sl = await asyncio.to_thread(stil_mentor.sl_din_grafic, t, mesaje, poze)
                    if sl:
                        stil.pune_sl(t, sl, "grafic")
            bucati.append(stil_mentor.text_deschise(desch, CFG["RISK_MAX"], executor.sold()))
            for t in desch:
                de_ce = await asyncio.to_thread(stil_mentor.rationament, t, mesaje, poze)
                stil.pune_rationament(t, de_ce)
                if de_ce:
                    bucati.append(f"🧠 {t['symbol']}:\n" + stil_mentor.text_rationament(de_ce))
            bucati.append(stil.text_risc(executor.sold()))
        if noi:
            bucati.append(stil.raport(CFG["RISK_MAX"]))
        if any(bucati):
            await anunta("\n\n".join(b for b in bucati if b))
    except Exception as e:
        log.warning("nu am putut citi stilul din poza: %s", e)


def _credit():
    """Cati $ mai sunt pe OpenRouter (None = nu pot afla)."""
    if "openrouter" not in os.environ.get("AI_BASE_URL", ""):
        return None
    req = urllib.request.Request("https://openrouter.ai/api/v1/credits",
                                 headers={"Authorization": f"Bearer {ai_parser._api_key()}"})
    with urllib.request.urlopen(req, timeout=20, context=ai_parser._SSL_CTX) as r:
        d = json.loads(r.read())["data"]
    return d["total_credits"] - d["total_usage"]


async def paza_creditului(prag=3.0):
    """Fara credit nu mai citeste semnale: anunt din timp, cel mult o data la 12 ore."""
    ultima = 0
    while True:
        try:
            c = await asyncio.to_thread(_credit)
            if c is not None and c < prag and time.time() - ultima > 12 * 3600:
                ultima = time.time()
                await alarma(f"💳 Mai sunt doar {c:.2f}$ pe OpenRouter. Cand se termina, botul NU mai citeste semnale. "
                             "Pune credit pe openrouter.ai -> Credits.")
        except Exception as e:
            log.warning("nu pot verifica creditul: %s", e)
        await asyncio.sleep(1800)


def text_be(rez, motiv):
    L = [f"🛡 BE ({motiv}):"]
    for p, err in rez:
        L.append(f"   {p.symbol.upper()} {p.volume:g}: " + (f"SL mutat la intrare, {p.price_open:g}" if err is None else f"NU am mutat SL-ul, {err}"))
    return "\n".join(L)


async def paza_be():
    """TP1 luat -> restul semnalului pe BE."""
    esuate = {}
    while True:
        try:
            rez = executor.be_dupa_tp1()
            # un esec se incearca mai departe, dar il anunt o singura data
            noi = [(p, e) for p, e in rez if e is None or esuate.get(p.ticket) != e]
            esuate.update({p.ticket: e for p, e in rez if e})
            if noi:
                await alarma(text_be(noi, "TP1 atins"))
        except Exception as e:
            log.warning("BE: %s", e)
        await asyncio.sleep(3)


_BE = re.compile(r"\bBE\b|\bb/e\b|(?i:break\s*-?\s*even|risk\s*-?\s*free|\b(?:la|pe)\s+be\b|"
                 r"\b(?:sl|stop(?:ul|\s*loss)?)(?:-?ul)?\b[^.\n]{0,25}\b(?:la|pe|in|\u00een)\s+(?:intrare|entry|zero|0)\b)")
_TP1 = re.compile(r"\b(tp\s*1|primul\s+(target|tp)|target(ul)?\s*1|first\s+target)\b", re.I)
_ATINS = re.compile(r"\b(atins|lovit|luat|hit|done)\b|✅", re.I)
_NU_ACUM = re.compile(r"\b(nu|c[a\u00e2]nd|dac[a\u0103]|p[a\u00e2]n[a\u0103]|dup[a\u0103]\s+ce\s+(va|ajunge|atinge))\b", re.I)


def simbolul(text):
    sym = next((x for x in re.findall(r"[A-Z0-9]+", text.upper().replace("/", "")) if x in SIMBOLURI), None)
    return {"GOLD": "XAUUSD", "AUR": "XAUUSD", "XAU": "XAUUSD"}.get(sym, sym)


async def be_cerut_de_el(text):
    """"SL la BE" sau "TP1 atins". Intoarce True daca mesajul era doar despre asta."""
    cere, atins = bool(_BE.search(text)), bool(_TP1.search(text) and _ATINS.search(text))
    if not cere and not atins:
        return False
    # doar propozitia cu BE conteaza la "nu / cand / daca"
    linii = [x for x in re.split(r"[.\n!]", text) if _BE.search(x) or _TP1.search(x)]
    if all(_NU_ACUM.search(x) for x in linii):
        return False
    sym = simbolul(text)
    poz = executor.deschise(sym)
    if not poz:
        return False
    if sym is None and len({p.symbol for p in poz}) > 1:
        await alarma(f"⚠️ El vorbeste de BE, dar nu zice pe ce pereche si ai mai multe deschise. Uita-te tu: {text[:200]}")
        return cere
    rez = executor.pune_be(poz)
    if rez:
        await alarma(text_be(rez, "a zis el" if cere else "el zice ca TP1 e atins"))
    return cere and not re.search(r"\b(buy|sell|cump[a\u0103]r|v[a\u00e2]nd)", text, re.I)


_INCHIDE = re.compile(r"(\u00eenchi[dsz]|inchi[dsz]|\bclos(e|ed|ing)\b|\bie[sș](im|iti|i[tț]i|it|ire)?\b|\bpar[tț]ial|\bjum[aă]tate|"
                      r"\banul(a|ă|am|ăm|at|ati|a[tț]i|ez)|\bcancel|\bexit\b|\bprofit)", re.I)


async def inchidere_ceruta(text):
    """"Inchidem", "am inchis", "luam jumatate". True daca mesajul a fost tratat aici."""
    if not _INCHIDE.search(text):
        return False
    poz, ast = executor.deschise(), executor.in_asteptare()
    if not poz and not ast:
        return False
    nume = sorted({x.symbol.upper() for x in poz + ast})
    r = await asyncio.to_thread(ai_parser.citeste_inchidere, text, nume)
    if r is None:
        return False
    act, pct, sym = r
    if act == "difera":
        await alarma(f"⚠️ Poate cere sa inchideti ceva, dar nu e clar, deci NU am inchis. Uita-te tu: {text[:300]}")
        return False
    if sym is None:
        if len(nume) > 1:
            await alarma(f"⚠️ El inchide ceva, dar nu zice perechea si ai mai multe ({', '.join(nume)}). Uita-te tu: {text[:300]}")
            return True
        sym = nume[0]
    L = []
    if act in ("close", "cancel"):
        n, rau = executor.anuleaza_asteptari(sym)
        if n:
            L.append(f"   {n} ordine in asteptare sterse")
        if rau:
            L.append(f"   ⚠️ {rau} ordine in asteptare NU s-au putut sterge")
        if planuri.anuleaza(sym, "el a inchis / anulat"):
            L.append("   planul urmarit a fost anulat")
    if act in ("close", "part"):
        for p, vol, err in executor.inchide(executor.deschise(sym), 100 if act == "close" else (pct or 50)):
            L.append(f"   {p.symbol.upper()} {vol:g} din {p.volume:g} loturi inchise" if err is None
                     else f"   ⚠️ {p.symbol.upper()} {p.volume:g}: NU am inchis, {err}")
    if L:
        await alarma(f"🏁 {sym}, dupa mesajul lui:\n" + "\n".join(L))
    return True


async def jurnalul_meu():
    """Trade-urile tale inchise (bot sau de mana), pe loc; duminica seara, tu fata de el."""
    while True:
        await asyncio.sleep(60)
        try:
            for t in stil.ale_mele_noi(executor.inchise(stil.d["start"])):
                pct = f" ({t['pct']:+.1f}% din cont)" if t["pct"] is not None else ""
                await anunta(f"{'🟢' if t['profit'] > 0 else '🔴'} S-a inchis {t['side']} {t['symbol']} "
                             f"{t['lots']:g} loturi: {t['profit']:+.2f}{pct}")
            azi = time.localtime()
            zi = time.strftime("%Y-%m-%d", azi)
            if azi.tm_wday == 6 and azi.tm_hour >= 18 and stil.d["raport_la"] != zi:
                stil.d["raport_la"] = zi
                stil.salveaza()
                await anunta(stil.raport_meu() + "\n\n" + stil.raport(CFG["RISK_MAX"])
                             + "\n\n" + stil.text_risc(executor.sold()))
                if stil.jurnal():
                    await anunta(stil.jurnal()[:4000])
        except Exception as e:
            log.warning("jurnalul: %s", e)


async def dupa_pauza(intrare, msg, text, imgs):
    """Las timp sa vina textul de dupa poza (cu SL-ul LUI). Daca a venit altceva, se ocupa acela."""
    await asyncio.sleep(ASTEAPTA_SEC)
    async with _rand:
        if _context and _context[-1] is intrare:
            await analizeaza_poza(msg, text, imgs)


async def analizeaza_poza(msg, text, imgs):
    try:
        r = await asyncio.to_thread(video_plan.analizeaza_poze, text, imgs)
    except Exception as e:
        await anunta(f"⚠️ Nu am putut analiza poza: {e}")
        return
    if r["planuri"] or r["idei"]:
        await raporteaza("🖼 Analiza din poza", r, planuri.adauga(r["planuri"], msg.id, msg.date.timestamp()), msg)


async def previzualizare(n=3):   # fiecare mesaj costa doua intrebari la AI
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
    client.loop.create_task(paza_creditului())
    client.loop.create_task(puls())
    client.loop.create_task(paza_mt5())
    client.loop.create_task(paza_be())
    client.loop.run_until_complete(previzualizare())
    client.loop.create_task(jurnalul_meu())
    client.run_until_disconnected()


if __name__ == "__main__":
    main()
