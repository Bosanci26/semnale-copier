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
import caiet as caietul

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
    "RISK_ALT": os.environ.get("RISK_ALT") or "2",     # trade-uri straine (forward / alti admini)
    "MAX_ALT": os.environ.get("MAX_ALT") or "3",
    "STOP_SL": os.environ.get("STOP_SL") or "2",
    "BE_ALT": os.environ.get("BE_ALT") or "0.5",       # straine: BE dupa atata din distanta pana la SL
    "RISK_PRUDENT": os.environ.get("RISK_PRUDENT") or "5",   # cand Dani zice ca e riscant
    "RISK_ADD": os.environ.get("RISK_ADD") or "95",    # "mai adaugam pozitii": cat pune in joc, ca Dani (doar demo)
    "BE_ADD": os.environ.get("BE_ADD") or "1.0",       # pozitiile adaugate: BE dupa atata din distanta pana la SL
    "ADAUGA_REAL": os.environ.get("ADAUGA_REAL") or "nu",   # se hotaraste pe 31 ianuarie
    "RISC_DEMO": os.environ.get("RISC_DEMO") or "urma",   # demo: riscul trade-ului dinainte al lui Dani; fix = RISK_MIN/MAX
    "RISC_CA_EL": os.environ.get("RISC_CA_EL") or "live",
    "FIXED_LOT": os.environ.get("FIXED_LOT") or None,
    "MAX_LOT": os.environ.get("MAX_LOT") or "50",
    "MAGIC": os.environ.get("MAGIC", "777001"),
}

executor = Executor(CFG)
# planurile din analizele video: "daca pretul ajunge acolo, intram"
planuri = Planuri(executor,
                  risc=float(os.environ.get("RISK_VIDEO") or CFG["RISK_MAX"]),
                  zile=float(os.environ.get("VIDEO_ZILE") or 3),
                  permite_real=os.environ.get("VIDEO_REAL", "true").lower() == "true")
stil = stil_mentor.Stil(os.path.join(HERE, "stil.json"))   # cum risca el, din pozele cu contul lui
caiet = caietul.Caiet(os.path.join(HERE, "caiet.json"))    # tot ce posteaza Dani, ca sa-i invatam gandirea
executor.risc_mentor = stil.risc_ca_el
executor.risc_urma = stil.risc_urma
executor.prudent = stil.prudent
executor.la_semnal = stil.semnal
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


_anunturi = [0]


async def anunta(text):
    """Mesaj la tine, in Saved Messages."""
    _anunturi[0] += 1
    log.info("ANUNT: %s", text)
    try:
        await client.send_message("me", text)
    except Exception as e:
        log.warning("nu am putut trimite anuntul: %s", e)


async def alarma(text):
    """Ca anunta(), dar ca memento programat peste un minut: la mementouri Telegram suna."""
    log.warning("ALARMA: %s", text)
    _anunturi[0] += 1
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
    if getattr(msg, "video", None) or getattr(msg, "video_note", None):
        return True
    # inregistrarea de ecran trimisa ca fisier (.mov) nu are eticheta de video
    f = getattr(msg, "file", None)
    return (getattr(f, "mime_type", None) or "").startswith("video/") or (getattr(f, "name", None) or "").lower().endswith((".mov", ".mp4", ".mkv"))


_video_in_lucru = set()
VIDEO_INCERCARI = 3


async def vezi_daca_e_riscant(text):
    """Inaintea oricarui trade: daca Dani avertizeaza, 12 ore intram mic pe perechile alea."""
    s = await asyncio.to_thread(ai_parser.zice_riscant, text)
    if s:
        stil.avertizare(s)
        pe = "pe toate perechile" if "*" in s else "pe " + ", ".join(s)
        await anunta(f"⚠️ Dani zice ca e riscant {pe}: 12 ore intram doar cu {CFG['RISK_PRUDENT']}%, si la adaugari.")


async def proceseaza_video(msg):
    """Descarca video-ul, scoate planurile si le pune sub urmarire. Nu tace niciodata: spune cand incepe si cum s-a terminat."""
    if msg.id in planuri.date["video"] or msg.id in _video_in_lucru:
        return
    incercari = stil.d.setdefault("video_incercari", {})
    k = str(msg.id)
    if incercari.get(k, 0) >= VIDEO_INCERCARI:
        if k not in stil.d.setdefault("video_abandonat", []):
            stil.d["video_abandonat"].append(k)
            stil.salveaza()
            await alarma(f"⚠️ Video-ul „{(msg.message or '')[:60]}” nu a putut fi citit din {VIDEO_INCERCARI} incercari. Uita-te tu la el.")
        return
    _video_in_lucru.add(msg.id)
    try:
        incercari[k] = incercari.get(k, 0) + 1
        stil.salveaza()
        cui, nume = await al_cui(msg)
        f = getattr(msg, "file", None)
        mb, sec = (getattr(f, "size", None) or 0) / 1e6, getattr(f, "duration", None) or 0
        await anunta(f"🎥 Am primit un video de la {'Dani' if cui == 'dani' else nume}: „{(msg.message or 'fara titlu')[:80]}”"
                     + (f" ({sec / 60:.0f} min, {mb:.0f} MB)" if sec else "") + ". Il citesc, dureaza cateva minute.")
        with tempfile.TemporaryDirectory() as d:
            cale = await asyncio.wait_for(client.download_media(msg, os.path.join(d, "video.mp4")), 900)
            if not cale:
                raise RuntimeError("Telegram nu mi-a dat fisierul")
            r = await asyncio.wait_for(asyncio.to_thread(video_plan.analizeaza, cale, msg.message or ""), 1200)
        stil.d.setdefault("transcrieri", {})[k] = r["transcriere"][:20000]
        for x in sorted(stil.d["transcrieri"], key=int)[:-6]:
            del stil.d["transcrieri"][x]
        if cui == "dani":
            await vezi_daca_e_riscant(r["transcriere"])
        noi = planuri.adauga(r["planuri"], msg.id, msg.date.timestamp(), cui)
    except Exception as e:
        log.exception("video neanalizat")
        mai = VIDEO_INCERCARI - incercari[k]
        if mai <= 0:
            stil.d.setdefault("video_abandonat", []).append(k)
            stil.salveaza()
        await alarma(f"⚠️ Nu am putut citi video-ul „{(msg.message or '')[:60]}”: {str(e) or type(e).__name__}. "
                     + (f"Mai incerc de {mai} ori." if mai > 0 else "Nu mai incerc, uita-te tu la el."))
        return
    finally:
        _video_in_lucru.discard(msg.id)
    log.info("TRANSCRIERE:\n%s", r["transcriere"])
    _sarcini.append(asyncio.create_task(in_caiet(msg, f"{r['transcriere'][:12000]}\n(rezumat: {r['rezumat']})")))
    await raporteaza(f"🎥 Analiza video: {msg.message or ''}", r, noi, msg)
    if cui == "dani" and len(r["transcriere"]) < 200:
        # inregistrare de ecran fara explicatii: de obicei contul lui. Loturile se vad la inceput, soldul la final
        c = r.get("cadre") or []
        for i in sorted({0, len(c) // 2, len(c) - 1}) if c else []:
            await invata_stil(c[i], msg.chat_id)
    elif cui == "dani":
        await directia_zilei(ziua=msg.date.timestamp())


async def citeste_ziua():
    """La pornire: intai video-urile necitite, apoi rezumatul a tot ce s-a postat azi."""
    try:
        await video_recente()
    except Exception as e:
        log.warning("video la pornire: %s", e)
    await directia_zilei(la_pornire=True)


async def paza_video():
    """Video-urile din ultima zi care n-au iesit (sau nu au ajuns): le iau din nou."""
    while True:
        await asyncio.sleep(300)
        try:
            await video_recente(24)
        except Exception as e:
            log.warning("paza video: %s", e)


_directie = asyncio.Lock()


async def vocea_din_video(m):
    """Video de azi citit deja (sau de o versiune mai veche), fara transcrierea pastrata: scot doar vocea, fara trade-uri."""
    T = stil.d.setdefault("transcrieri", {})
    k = str(m.id)
    if k in T or m.id in _video_in_lucru:
        return T.get(k)
    log.info("Video de azi (mesaj %s) fara transcriere pastrata: scot vocea.", k)
    try:
        with tempfile.TemporaryDirectory() as d:
            cale = await asyncio.wait_for(client.download_media(m, os.path.join(d, "video.mp4")), 900)
            T[k] = (await asyncio.to_thread(video_plan.transcrie, cale, d))[:20000]
        stil.salveaza()
        return T[k]
    except Exception as e:
        log.exception("vocea din video")
        await alarma(f"⚠️ Nu am putut scoate vocea din video-ul „{(m.message or '')[:60]}”: {str(e) or type(e).__name__}. Rezumatul e fara el.")
        return None


def _media_ciudata(m):
    """Dani a pus ceva ce nu stiu sa citesc (nici poza, nici video): spun ce e, ca sa se poata repara."""
    if not getattr(m, "media", None) or getattr(m, "photo", None) or _e_video(m) or getattr(m, "web_preview", None):
        return None
    f = getattr(m, "file", None)
    return f"{type(m.media).__name__} {getattr(f, 'mime_type', '') or ''} {getattr(f, 'name', '') or ''}".strip()


async def _directia_iar(ziua, incercare):
    await asyncio.sleep(180)
    await directia_zilei(ziua=ziua, incercare=incercare)


async def directia_zilei(la_pornire=False, ziua=None, incercare=1):
    """Tot ce a postat Dani azi (text, poze, vocea din video) -> ce directie are pe fiecare pereche. Lunea e directia saptamanii."""
    async with _directie:
        try:
            ziua = ziua or time.time()
            azi = time.strftime("%Y-%m-%d", time.gmtime(ziua + 2 * 3600))      # ziua Romaniei
            bucati, poze, ultimul = [], [], 0
            for ch in CANALE:
                async for m in client.iter_messages(ch, limit=80):
                    a_lui = time.strftime("%Y-%m-%d", time.gmtime(m.date.timestamp() + 2 * 3600))
                    if a_lui > azi:
                        continue
                    if a_lui < azi:
                        break
                    if (await al_cui(m))[0] != "dani":
                        continue
                    ora = time.strftime("%H:%M", time.gmtime(m.date.timestamp() + 2 * 3600))
                    ultimul = max(ultimul, m.id)
                    voce = await vocea_din_video(m) if _e_video(m) else None
                    if (ce := _media_ciudata(m)) and str(m.id) not in stil.d.setdefault("media_necunoscuta", []):
                        stil.d["media_necunoscuta"].append(str(m.id))
                        stil.salveaza()
                        await alarma(f"⚠️ Dani a pus la {ora} ceva ce nu stiu sa citesc: {ce}. „{(m.message or '')[:80]}” Trimite-i lui Claude mesajul asta.")
                    if m.message or voce:
                        bucati.append(f"[{ora}] {m.message or ''}" + (f"\nVIDEO, ce spune:\n{voce}" if voce else ""))
                    if len(poze) < 6 and (i := await _imagine(m)):
                        poze.append((len(poze), i))
            if not bucati or (la_pornire and stil.d.get("directie_ver") == 2 and stil.d.get("directie_la") == [azi, ultimul]):
                return
            luni = time.gmtime(ziua + 2 * 3600).tm_wday == 0
            r = await asyncio.to_thread(video_plan.directia, "\n\n".join(reversed(bucati)), poze[::-1], luni)
            if r:
                stil.d["directie_ver"] = 2
                caiet.directie(r)
                stil.d["directie_la"], stil.d["directie"] = [azi, ultimul], r
                stil.salveaza()
                await anunta(video_plan.text_directie(r, luni))
            elif incercare < 3:
                _sarcini.append(asyncio.create_task(_directia_iar(ziua, incercare + 1)))
            else:
                await anunta("⚠️ Nu am putut face rezumatul zilei: AI-ul nu a raspuns de 3 ori.")
        except Exception as e:
            log.exception("directia")
            await anunta(f"⚠️ Nu am putut face rezumatul zilei: {e}")


async def raporteaza(titlu, r, noi, msg):
    cui, nume = await al_cui(msg)
    linii = [titlu + ("" if cui == "dani" else f" (de la {nume}, strain)"), r["rezumat"], ""]
    risc = executor.risc_dani() if cui == "dani" else float(CFG["RISK_ALT"])
    for p in noi:
        ce = (p["stare"] if p["stare"] != "asteapta" else
              f"intru singur, risc {risc:g}%" if p["auto"] else f"doar alerta ({p['motiv']})")
        linii.append(f"• {p['side']} {p['symbol']} zona {p['lo']:g}-{p['hi']:g} | SL {p['sl'] or 'dupa ultimul swing'} | "
                     f"TP {', '.join(f'{t:g}' for t in p['tps']) or '?'}\n   -> {ce}")
    for i in r["idei"]:
        if i["auto"] and i["symbol"] not in {p["symbol"] for p in noi}:
            ok, ce = planuri.intra_acum(dict(i, sursa=cui), msg.date.timestamp())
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
    """Video-urile din ultimele ore pe care nu le-am citit inca, de la vechi la nou."""
    for ch in CANALE:
        L = []
        async for m in client.iter_messages(ch, limit=100):
            if time.time() - m.date.timestamp() > ore * 3600:
                break
            if _e_video(m):
                L.append(m)
        for m in reversed(L):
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
    await primeste(event.message)


def _tine(msg):
    """Tin minte ce am primit (si peste repornire), ca sa vad ce a lipsit."""
    M = stil.d.setdefault("mesaje", {})
    M[str(msg.id)] = msg.message or ""
    for k in sorted(M, key=int)[:-80]:
        del M[k]
    stil.salveaza()


_ultimul_text = [0.0]
_poza_anuntata = [0.0]


def _avem_trade():
    return bool(executor.deschise() or executor.in_asteptare())


async def spune_ce_am_facut(msg, inainte):
    """Cat avem trade-uri, orice mesaj al lui Dani primeste un raspuns: ori ce am facut, ori ca n-am facut nimic."""
    text = (msg.message or "").strip()
    if text:
        _ultimul_text[0] = time.time()
    if not _avem_trade() or (await al_cui(msg))[0] != "dani":
        return
    if text:
        if _anunturi[0] == inainte:
            await anunta(f"👁 Dani: „{text[:300]}”\n   -> NU am schimbat nimic la trade-uri. Daca cerea ceva, fa tu si spune-mi.")
    elif getattr(msg, "photo", None):
        _sarcini.append(asyncio.create_task(poza_fara_text(time.time())))


async def poza_fara_text(cand):
    """Poze fara niciun cuvant: astept un minut textul, apoi iti spun (o data pe grup de poze)."""
    await asyncio.sleep(60)
    if _ultimul_text[0] < cand - 60 and _poza_anuntata[0] < cand - 60:
        _poza_anuntata[0] = time.time()
        await alarma("👁 Dani a pus poze, dar la mine NU a ajuns niciun text. Uita-te pe grup daca cere ceva la trade-uri.")


async def in_caiet(msg, voce=None):
    """Nota in caiet: textul, poza descrisa, vocea si piata din clipa aia. In spate, sa nu intarzie trade-urile."""
    try:
        if (await al_cui(msg))[0] != "dani":
            return
        text, t = msg.message or "", msg.date.timestamp()
        img = None if caiet.d["postari"].get(str(msg.id), {}).get("poza") else await _imagine(msg)
        poza = await asyncio.to_thread(caietul.descrie_poza, img) if img else None
        piata = {}
        if time.time() - t < 1800:      # la postari vechi piata de acum nu mai spune nimic
            for s in caietul.perechi(f"{text} {voce or ''} {poza or ''}")[:4]:
                if (p := await asyncio.to_thread(executor.piata, s)):
                    piata[s] = p
        if text or voce or poza:
            caiet.post(msg.id, t, text, voce, poza, piata)
    except Exception as e:
        log.warning("caiet: %s", e)


async def umple_caietul():
    """La pornire: ce a postat Dani de la inceputul challenge-ului 2 (23 dec 2026) si nu e inca in caiet."""
    try:
        L = []
        for ch in CANALE:
            async for m in client.iter_messages(ch, limit=1000):
                if m.date.timestamp() < 1797984000:
                    break
                if not caiet.are(m.id):
                    L.append(m)
        for m in reversed(L):
            await in_caiet(m, await vocea_din_video(m) if _e_video(m) and (await al_cui(m))[0] == "dani" else None)
        if L:
            log.info("Caiet: %d postari vechi trecute, %d in total.", len(L), len(caiet.d["postari"]))
        if caiet.d["reguli"] is None and caiet.d["postari"]:
            await lectii_noi()
            if (t := await asyncio.to_thread(caiet.gandeste)):
                await anunta(t)
    except Exception as e:
        log.warning("umplu caietul: %s", e)


_lectii = asyncio.Lock()


async def lectii_noi():
    async with _lectii:         # pornirea si bucla de fundal nu scriu aceeasi lectie de doua ori
        await _lectii_noi()


async def _lectii_noi():
    for x in caiet.fara_lectie(stil.d.get("trades_dani", []))[:3]:
        l = await asyncio.to_thread(caiet.lectie, x)
        if l:
            await anunta(caiet.text_lectie(l))


async def primeste(msg, doar_gestiune=False):
    _tine(msg)
    if not _e_video(msg):
        _sarcini.append(asyncio.create_task(in_caiet(msg)))
    if _e_video(msg):
        if not doar_gestiune or time.time() - msg.date.timestamp() < 86400:
            _sarcini.append(asyncio.create_task(proceseaza_video(msg)))     # dureaza minute, nu tine pe loc mesajele
        if not msg.message:
            return
        doar_gestiune = True      # textul de sub video poate cere BE sau inchidere, imediat
    async with _rand:
        inainte = _anunturi[0]
        try:
            # un mesaj blocat nu are voie sa le tina pe loc pe urmatoarele
            await asyncio.wait_for(proceseaza_mesaj(msg, doar_gestiune), 240)
        except asyncio.TimeoutError:
            await alarma(f"⚠️ M-am blocat la un mesaj de pe grup si am trecut mai departe. Uita-te tu: {(msg.message or '(poza)')[:200]}")
        except Exception as e:
            log.exception("mesaj neprelucrat")
            await alarma(f"⚠️ Eroare la un mesaj de pe grup: {e}. Uita-te tu: {(msg.message or '(poza)')[:200]}")
        try:
            await spune_ce_am_facut(msg, inainte)
        except Exception as e:
            log.warning("raspuns la mesaj: %s", e)


async def prinde_ratate(la_sec=15, prima=None):
    """Telegram mai scapa mesaje, iar textul se poate adauga dupa poze. Recitesc des ultimele mesaje si iau ce lipseste."""
    if prima is None:
        prima = not stil.d.get("mesaje")
    while True:
        try:
            for ch in CANALE:
                L = [m async for m in client.iter_messages(ch, limit=15)]
                for m in reversed(L):
                    varsta = time.time() - m.date.timestamp()
                    stiut = stil.d.get("mesaje", {}).get(str(m.id))
                    text = m.message or ""
                    if prima:
                        if stiut is None:
                            _tine(m)
                    elif varsta < 10 or varsta > 86400 or stiut == text:
                        continue
                    elif stiut is None:
                        log.info("Mesaj RATAT de Telegram, il iau acum (de acum %d min).", varsta / 60)
                        await primeste(m, doar_gestiune=varsta > 900)     # semnal vechi: nu mai intru, dar BE / inchidere da
                    elif text:
                        log.info("Text adaugat sau schimbat dupa postare.")
                        await primeste(m, doar_gestiune=bool(stiut) or varsta > 900)
            prima = False
        except Exception as e:
            log.warning("mesaje ratate: %s", e)
        await asyncio.sleep(la_sec)


_V = "USD EUR GBP JPY CHF CAD AUD NZD".split()
SIMBOLURI = {a + b for a in _V for b in _V if a != b} | {
    "XAUUSD", "XAGUSD", "GOLD", "AUR", "XAU", "US30", "NAS100", "US100", "US500", "UK100", "GER40", "BTCUSD"}


_A_INTRAT = re.compile(r"\bam\s+(deschis|intrat|activat|b[aă]gat)\b|\b(intru|intr[aă]m)\s+[sș]i\s+(eu|noi)\b", re.I)
_N_A_INTRAT = re.compile(r"\b(nu|n-am|dac[aă]|c[aâ]nd)\b[^.\n]{0,15}\b(am|intru|intr[aă]m)\b", re.I)
DANI = (os.environ.get("DANI_NUME") or "dani").lower()
_roluri = {}      # id expeditor -> e proprietarul grupului?
_simbol_msg = {}  # id mesaj -> perechea semnalului, pentru raspunsurile lui de mai tarziu


def _nume(x):
    return " ".join(str(v) for v in (getattr(x, k, None) for k in ("first_name", "last_name", "title", "username")) if v)


def _e_dani(nume):
    return re.search(rf"\b{re.escape(DANI)}", nume or "", re.I) is not None


async def al_cui(msg):
    """("dani", nume) daca e scris de el; ("alt", nume) la forward de la altcineva sau alt admin. Nesigur = strain."""
    try:
        f = getattr(msg, "fwd_from", None)
        if f:
            fw = msg.forward
            sursa = getattr(fw, "sender", None) or getattr(fw, "chat", None) if fw else None
            nume = _nume(sursa) or getattr(f, "from_name", None) or "necunoscut"
            al_lui = getattr(fw, "sender_id", None) is not None and fw.sender_id == msg.sender_id
            return ("dani" if al_lui or _e_dani(nume) else "alt"), nume
        cine = await msg.get_sender()
        nume = " ".join(x for x in (_nume(cine), getattr(msg, "post_author", None)) if x) or "necunoscut"
        if _e_dani(nume):
            if msg.sender_id and stil.d.get("dani_id") != msg.sender_id:
                stil.d["dani_id"] = msg.sender_id      # il recunosc si cand Telegram nu-mi mai da numele
                stil.salveaza()
            return "dani", nume
        if msg.sender_id and msg.sender_id == stil.d.get("dani_id"):
            return "dani", "Dani"
        if msg.sender_id not in _roluri:
            try:
                _roluri[msg.sender_id] = bool((await client.get_permissions(msg.chat_id, msg.sender_id)).is_creator)
            except Exception:       # in grup doar adminii pot intreba rolul altora
                _roluri[msg.sender_id] = False
        return ("dani" if _roluri[msg.sender_id] else "alt"), nume
    except Exception as e:
        log.warning("nu stiu al cui e mesajul: %s", e)
        return "alt", "necunoscut"


async def simbol_din_raspuns(msg):
    """Raspunde la un mesaj de-al lui ("BE aici"): perechea e cea din mesajul acela."""
    if not getattr(msg, "reply_to", None):
        return None
    rid = getattr(msg.reply_to, "reply_to_msg_id", None)
    if rid in _simbol_msg:
        return _simbol_msg[rid]
    try:
        m = await msg.get_reply_message()
        return simbolul(m.message or "") if m else None
    except Exception:
        return None


async def proceseaza_mesaj(msg, doar_gestiune=False):
    text = (msg.message or "").strip()
    img = await _imagine(msg)
    if not text and not img:
        return
    now = time.time()
    cui, nume = await al_cui(msg)
    # un forward si vorbele lui Dani de dupa nu sunt acelasi semnal
    _context[:] = [c for c in _context if now - c["t"] <= LEGA_MIN * 60 and c.get("cui", cui) == cui][-3:]
    inainte = list(_context)
    _context.append({"t": now, "text": text, "img": img, "cui": cui})
    log.info("MESAJ NOU de la %s [%s]%s: %s", nume, "Dani" if cui == "dani" else "strain", " (cu poza)" if img else "",
             text if len(text) <= 1500 else f"{text[:1500]} [... inca {len(text) - 1500} litere; AI-ul primeste tot mesajul]")
    despre = text      # textul cu perechea din mesajul la care raspunde
    if text and simbolul(text) is None and (sr := await simbol_din_raspuns(msg)):
        despre = f"{text} [{sr}]"
    if text and cui == "dani" and time.time() - msg.date.timestamp() < 12 * 3600:
        await vezi_daca_e_riscant(despre)
    if img and cui == "dani":
        _sarcini.append(asyncio.create_task(invata_stil(img, msg.chat_id)))

    try:
        if text and await be_cerut_de_el(despre, cui):
            _context.clear()
            return
    except Exception as e:
        log.exception("BE")
        await alarma(f"⚠️ El a cerut BE, dar nu am putut muta SL-ul: {e}. Muta-l tu.")

    try:
        if text and await inchidere_ceruta(despre, cui, msg):
            _context.clear()
            return
    except Exception as e:
        log.exception("inchidere")
        await alarma(f"⚠️ El a scris de inchidere, dar a aparut o eroare: {e}. Uita-te tu.")

    # "am deschis si eu setup-ul de pe NZDJPY": ordinul care astepta intra acum la piata
    if doar_gestiune:
        _context[:] = inainte      # un mesaj vechi nu se leaga de semnalul urmator
        return
    if (cui == "dani" and _A_INTRAT.search(text) and not _N_A_INTRAT.search(text) and not re.search(r"\bSL\b", text, re.I)):
        sym = simbolul(despre)
        r = executor.confirmat_de_el(sym)
        if r is not None:
            bune = [o for o in r.get("orders") or [] if o.get("ok")]
            await anunta(f"✅ A intrat si Dani: am trecut {r['symbol'].upper()} de pe asteptare pe intrare la piata ({len(bune)} ordine)."
                         if bune else f"⚠️ A intrat si Dani pe {r['symbol'].upper()}, dar intrarea noastra NU a mers: "
                                      f"{r.get('error') or r.get('orders')}")
            _context.clear()
            return
        r = executor.trece_la_dani(sym)
        if r is not None:
            bune = [o for o in r.get("orders") or [] if o.get("ok")]
            await anunta(f"✅ A intrat si Dani pe {r['symbol'].upper()}: "
                         + (f"am completat riscul pana la {executor.risc_dani():g}% ({sum(o['lot'] for o in bune):g} loturi in plus)." if bune
                            else f"nu am marit pozitia: {r.get('error') or r.get('orders')}."))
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
        if sig.get("symbol"):
            stil.semnal(dict(sig, sursa=cui, sl=None), False, "citit diferit de cele doua modele")
        await anunta(f"🔎 Semnal citit DIFERIT de cele doua modele, nu intru: {descrie(sig)}. Uita-te tu pe grup.")
        return
    sig["sursa"] = cui
    _simbol_msg[msg.id] = sig["symbol"]
    vechi = executor.acelasi_trade(sig) or stil.trade_terminat(sig)
    if vechi:
        log.info("Poza / mesajul arata un trade pe care il stim deja (%s %s, %s), nu intru din nou.", sig["side"], sig["symbol"], vechi)
        await anunta(f"ℹ️ {sig['side']} {sig['symbol']}: e acelasi trade ({vechi}), nu intru inca o data.")
        _context.clear()
        return
    if e_duplicat(sig):
        r = executor.trece_la_dani(sig["symbol"], sig["side"]) if cui == "dani" else None
        if r is not None:
            n = sum(1 for o in r["orders"] if o.get("ok"))
            await anunta(f"✅ {sig['symbol']}: il aveam deja de la altcineva, acum l-a dat si Dani. "
                         + (f"Am completat riscul ({n} ordine)." if n else f"Nu am marit: {r.get('error')}."))
        else:
            log.info("DUPLICAT - nu intru din nou.")
        _context.clear()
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
        _vazute[:] = [v for v in _vazute if v[1] is not sig]   # n-am intrat: daca il da si Dani, nu e dublura
        motiv = r.get("error") or "; ".join(str(o.get("mesaj")) for o in ordine)
        await anunta(f"⚠️ NU am intrat: {descrie(sig)}\nMotiv: {motiv}")
    else:
        await anunta(f"✅ {'(simulare) ' if r.get('dry_run') else ''}{descrie(sig)}\n"
                     + f"   de la: {'Dani' if cui == 'dani' else nume + ' (strain)'}\n"
                     + "\n".join(f"   {o['lot']} lot -> TP {o['tp']:g}" for o in bune)
                     + (f"\n   risc {executor.ultimul_risc:g}%" + (f" ({executor.risc_motiv})" if executor.risc_motiv else "")
                        if executor.ultimul_risc else "")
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
            bucati.append(stil_mentor.text_deschise(desch, f"{executor.risc_dani():g}", executor.sold()))
            for t in desch:
                de_ce = await asyncio.to_thread(stil_mentor.rationament, t, mesaje, poze)
                stil.pune_rationament(t, de_ce)
                if de_ce:
                    bucati.append(f"🧠 {t['symbol']}:\n" + stil_mentor.text_rationament(de_ce))
            for sym, side in {(t["symbol"], t["side"]) for t in desch}:
                lui = [t for t in r["deschise"] if (t["symbol"], t["side"]) == (sym, side)]
                risc = next((x for t in lui if (x := stil.riscul_trade(t))), None)
                if risc is None:
                    if any((stil.d["deschise"].get(stil_mentor._cheie(dict(t, exit=None))) or {}).get("risc") for t in lui):
                        bucati.append(f"⚠️ {sym}: riscul lui iese peste 40% sau sub 0,5%, pare citit gresit. Nu schimb nimic, uita-te tu la poza.")
                    continue
                ce = await asyncio.to_thread(executor.ca_dani, sym, side, risc, lui[0]["entry"])
                if ce is None:
                    stil.semnal({"symbol": sym, "side": side, "sursa": "dani", "entry": lui[0]["entry"], "tps": [lui[0]["tp"]] if lui[0].get("tp") else [],
                                 "sl": lui[0].get("sl") or (stil.d["deschise"].get(stil_mentor._cheie(dict(lui[0], exit=None))) or {}).get("sl")}, False, "vazut doar in poza cu contul lui")
                    ce = "NU avem trade-ul asta."
                bucati.append(f"⚖️ {sym}: {ce}")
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


async def paza_stop():
    """2 SL la rand: sterge ordinele care asteapta (altfel ar intra singure) si te anunta. Maine porneste la loc."""
    anuntat = False
    while True:
        try:
            oprit = executor.oprit_azi()
            if oprit:
                n, rau = executor.anuleaza_asteptari()
                if not anuntat:
                    await alarma(f"🛑 {CFG['STOP_SL']} SL la rand. Nu mai intru in nimic azi, incep iar maine."
                                 + (f" Am sters {n} ordine in asteptare." if n else "")
                                 + (f" ⚠️ {rau} ordine NU s-au putut sterge, sterge-le tu." if rau else "")
                                 + " Trade-urile deschise raman cu SL si TP.")
            anuntat = oprit
        except Exception as e:
            log.warning("paza stop: %s", e)
        await asyncio.sleep(5)


async def paza_be():
    """TP1 luat -> restul semnalului pe BE."""
    esuate = {}
    while True:
        try:
            for t in executor.curata_limite():
                await anunta(t)
            rez = executor.be_dupa_tp1()
            strain = [x for x in executor.be_straine() if x[1] is None or esuate.get(x[0].ticket) != x[1]]
            if strain:
                esuate.update({p.ticket: e for p, e in strain if e})
                await alarma(text_be(strain, "a mers destul in directia noastra"))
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


async def be_cerut_de_el(text, cui="dani"):
    """"SL la BE" sau "TP1 atins". Intoarce True daca mesajul era doar despre asta."""
    cere, atins = bool(_BE.search(text)), bool(_TP1.search(text) and _ATINS.search(text))
    if not cere and not atins:
        return False
    # doar propozitia cu BE conteaza la "nu / cand / daca"
    linii = [x for x in re.split(r"[.\n!]", text) if _BE.search(x) or _TP1.search(x)]
    if all(_NU_ACUM.search(x) for x in linii):
        return False
    sym = simbolul(text)
    poz = [p for p in executor.deschise(sym) if cui == "dani" or executor.e_strain(p)]
    if not poz:
        return False
    if sym is None and len({p.symbol for p in poz}) > 1:
        await alarma(f"⚠️ El vorbeste de BE, dar nu zice pe ce pereche si ai mai multe deschise. Uita-te tu: {text[:200]}")
        return cere
    rez = executor.pune_be(poz)
    if rez:
        await alarma(text_be(rez, "a zis el" if cere else "el zice ca TP1 e atins"))
    elif cere:
        await anunta("🛡 Dani cere BE, iar SL-ul e deja la intrare sau mai bine.")
    return cere and not _ADAUGA.search(text) and not re.search(r"\b(buy|sell|cump[a\u0103]r|v[a\u00e2]nd)", text, re.I)


_MUTA = re.compile(r"\b(mut|modific|schimb|trag|ridic|cobor|urc|str[aâ]ng|move)\w*", re.I)
_INCHIDE = re.compile(r"(\u00eenchi[dsz]|inchi[dsz]|\bclos(e|ed|ing)\b|\bie[sș](im|iti|i[tț]i|it|ire)?\b|\bpar[tț]ial|\bjum[aă]tate|"
                      r"\banul(a|ă|am|ăm|at|ati|a[tț]i|ez)|\bcancel|\bexit\b|\bprofit)", re.I)


_ADAUGA = re.compile(r"\b(mai|putem|puteti|pute[tț]i)\b[^.\n]{0,25}\b(ad[aă]ug|intr[aă]m|intra|lu[aă]m|deschid)", re.I)


async def adauga_pozitii(sym, msg):
    """"Mai putem adauga pozitii cu SL si TP identice": porneste de la pozitia pe care o avem, niciodata in alt sens."""
    mid = str(getattr(msg, "id", ""))
    facute = stil.d.setdefault("adaugate", [])
    if mid and mid in facute:
        return      # mesajul a fost doar corectat
    if msg is not None and time.time() - msg.date.timestamp() > 900:
        await alarma(f"⚠️ Dani a zis sa mai adaugam pe {sym}, dar mesajul e vechi de peste 15 minute. NU am intrat, hotaraste tu.")
        return
    if executor.e_real() and CFG["ADAUGA_REAL"].lower() != "da":
        await alarma(f"⚠️ Dani zice sa mai adaugam pe {sym}. Pe contul REAL nu adaug singur, hotaraste tu.")
        return
    poz = [p for p in executor.deschise(sym) if not executor.e_strain(p)]
    if not poz or len({p.type for p in poz}) != 1:
        await alarma(f"⚠️ Dani zice sa mai adaugam pe {sym}, dar " + ("nu avem pozitia lui" if not poz else "avem pozitii in ambele sensuri")
                     + ". NU am intrat, uita-te tu.")
        return
    side = executor.sensul(poz[0])
    s, acum = (1 if side == "BUY" else -1), executor._pret({"symbol": sym, "side": side})
    lui = stil.trade_lui(sym, side, poz[0].price_open)
    # "SL identic" = cel de acum al pozitiei (la el era deja peste intrare), apoi cel din semnal
    bun = [x for x in (poz[0].sl, executor.info(executor.id_trade(poz[0])).get("sl"), lui and lui["R"] is None and lui["sl"])
           if x and acum and s * (acum - x) > 0]
    # ca Dani: intai risca putin, apoi adauga doar cand piata e deja in avantajul lui (pe plus)
    medie = sum(p.price_open * p.volume for p in poz) / sum(p.volume for p in poz)
    if acum and s * (acum - medie) <= 0:
        await alarma(f"⚠️ Dani zice sa mai adaugam pe {sym}, dar noi suntem pe minus acolo ({medie:g} -> {acum:g}). NU am adaugat, hotaraste tu.")
        return
    tps = sorted({p.tp for p in poz if p.tp and acum and s * (p.tp - acum) > 0})
    if not bun or not tps:
        await alarma(f"⚠️ Dani zice sa mai adaugam pe {sym}, dar nu stiu sigur " + ("SL-ul" if not bun else "TP-ul") + " lui. NU am intrat.")
        return
    # cei care au adaugat tarziu pe NZDJPY (87.38-87.52 fata de 87.20 la Dani) au pierdut pe adaugari
    atunci = executor.pret_la(sym, msg.date.timestamp()) if msg is not None else None
    # atunci pun limita la pretul lui: daca se intoarce, intram ca el; daca nu, nu alergam dupa pret
    fugit = bool(atunci) and s * (acum - atunci) > 0.25 * abs(atunci - bun[0]) and s * (atunci - bun[0]) > 0
    if mid:
        facute.append(mid)       # inainte de ordin: la o cadere nu adauga de doua ori
        del facute[:-50]
        stil.salveaza()
    r = await asyncio.to_thread(executor.execute, {"symbol": sym, "side": side, "order_type": "LIMIT" if fugit else "MARKET",
                                                     "entry": atunci if fugit else None, "asteapta": fugit, "sl": bun[0],
                                                     "sl_pips": None, "tps": tps, "risk": None, "sursa": "dani", "adaugare": True,
                                                     "parinte": executor.id_trade(poz[0])})
    bune = [o for o in r.get("orders") or [] if o.get("ok")]
    await alarma(f"➕ Dani zice sa mai adaugam pe {sym}: " + (
        (f"pretul a fugit de la {atunci:g} la {acum:g}, asa ca am pus LIMITA {side} la {atunci:g}, SL {bun[0]:g}\n" if fugit else
         f"am mai intrat {side}, SL {bun[0]:g}\n") + "\n".join(f"   {o['lot']} lot -> TP {o['tp']:g}" for o in bune)
        + f"\n   in joc pana la {executor.ultimul_risc:g}% din cont" + (f" ({executor.risc_motiv})" if executor.risc_motiv else "") if bune else f"NU am intrat: {r.get('error') or 'ordin respins'}"))


async def inchidere_ceruta(text, cui="dani", msg=None):
    """"Inchidem", "am inchis", "luam jumatate". True daca mesajul a fost tratat aici."""
    # la Dani citeste AI-ul orice mesaj cat avem trade-uri; formulele fixe rateaza ("asigurati... cu stop loss-ul peste intrari")
    muta = any(_MUTA.search(l) and re.search(r"\d", l) for l in text.splitlines())
    if cui != "dani" and not muta and not _INCHIDE.search(text):
        return False
    # mesajele straine nu ating trade-urile lui Dani si nici pe cele puse de mana
    poz, ast = ([x for x in l if cui == "dani" or executor.e_strain(x)] for l in (executor.deschise(), executor.in_asteptare()))
    if not poz and not ast:
        # inchide un trade pe care nu l-am prins: macar notam cum s-a terminat
        nestiute = {x["symbol"] for x in stil.d.get("trades_dani", []) if x["R"] is None and not x.get("tid")}
        if cui == "dani" and nestiute and _INCHIDE.search(text):
            r = await asyncio.to_thread(ai_parser.citeste_inchidere, text, sorted(nestiute))
            if r and r[0] == "close" and r[2] in nestiute:
                stil.inchis_de_el(r[2], executor._pret({"symbol": r[2], "side": "SELL"}))
        if cui == "dani" and _ADAUGA.search(text) and re.search(r"identic|la fel|acela[sș]i|pozi[tț]i", text, re.I):
            await alarma(f"⚠️ Dani zice sa mai adaugam, dar nu avem trade-ul lui. NU am intrat. „{text[:200]}”")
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
    ale_lui = [p for p in executor.deschise(sym) if cui == "dani" or executor.e_strain(p)]
    if act == "add":
        if cui != "dani":
            return False
        await adauga_pozitii(sym, msg)
        return True
    if act == "be":
        for p, err in executor.pune_be(ale_lui):
            L.append(f"   {p.symbol.upper()} {p.volume:g}: " + (f"SL mutat la intrare, {p.price_open:g}" if err is None
                                                                  else f"⚠️ NU am mutat SL-ul, {err}"))
        if not L:
            await anunta(f"🛡 {sym}: Dani cere BE, iar SL-ul e deja la intrare sau mai bine.")
    if act in ("sl", "tp"):
        for p, err in executor.muta(ale_lui, **{act: pct}):
            L.append(f"   {p.symbol.upper()} {p.volume:g}: {act.upper()} mutat la {pct:g}" if err is None
                     else f"   ⚠️ {p.symbol.upper()} {p.volume:g}: NU am mutat {act.upper()} la {pct:g}, {err}")
    if act in ("close", "cancel"):
        n, rau = executor.anuleaza_asteptari(sym, doar_straine=cui != "dani")
        if n:
            L.append(f"   {n} ordine in asteptare sterse")
        if rau:
            L.append(f"   ⚠️ {rau} ordine in asteptare NU s-au putut sterge")
        if cui == "dani" and planuri.anuleaza(sym, "el a inchis / anulat"):
            L.append("   planul urmarit a fost anulat")
    if act == "close" and cui == "dani":
        stil.inchis_de_el(sym, executor._pret({"symbol": sym, "side": "SELL"}))
    if act in ("close", "part"):
        for p, vol, err in executor.inchide(ale_lui, 100 if act == "close" else (pct or 50)):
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
            info = executor.cont()
            stil.cont(info.login if info else None)
            prag = stil.prag_nou(info.balance if info else None)
            if prag:
                await alarma(f"🏆 Contul a trecut de {prag} $ (acum {info.balance:.0f})."
                             + (" E momentul sa scoti cei 500 $ ai tai." if prag == 1000 else ""))
            for t in stil.ale_mele_noi(executor.inchise(stil.d["start"])):
                pct = f" ({t['pct']:+.1f}% din cont)" if t["pct"] is not None else ""
                await anunta(f"{'🟢' if t['profit'] > 0 else '🔴'} S-a inchis {t['side']} {t['symbol']} "
                             f"{t['lots']:g} loturi: {t['profit']:+.2f}{pct}")
            desch = {executor.id_trade(p) for p in executor.deschise()}
            for x in stil.d.get("trades_dani", []):
                if x.get("tid") and x["R"] is None:
                    x["risc_nostru"] = executor.info(x["tid"]).get("risc")
            stil.rezultate(desch, executor.din_grafic)
            await lectii_noi()
            aflat = stil.invata()
            if aflat:
                await anunta(stil.text_dedus(aflat) + "\n\n" + stil.ce_am_invatat())
            azi = time.localtime()
            zi = time.strftime("%Y-%m-%d", azi)
            if azi.tm_wday == 6 and azi.tm_hour >= 18 and stil.d["raport_la"] != zi:
                stil.d["raport_la"] = zi
                stil.salveaza()
                # raportul de duminica: scos la cererea lui (29 dec). Se calculeaza in tacere, ramane in jurnal si in caiet
                log.info("RAPORT:\n%s\n\n%s\n%s", stil.raport_challenge(executor.info, {executor.id_trade(p) for p in executor.deschise()}, executor.sold()),
                         stil.raport_meu(), stil.ce_am_invatat())
                await asyncio.to_thread(caiet.gandeste)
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
        await raporteaza("🖼 Analiza din poza", r, planuri.adauga(r["planuri"], msg.id, msg.date.timestamp(), (await al_cui(msg))[0]), msg)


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
    prima = not stil.d.get("mesaje")      # inainte sa inceapa sa asculte, altfel mesajele vechi par ratate
    log.info("Pornit. DRY_RUN=%s. Ascult canalele: %s",
             CFG["DRY_RUN"], CANALE or "(toate)")
    log.info("Prima data va cere codul de logare Telegram (de pe telefonul tau).")
    client.start()
    client.loop.create_task(urmareste_planurile())
    client.loop.create_task(citeste_ziua())
    client.loop.create_task(paza_creditului())
    client.loop.create_task(puls())
    client.loop.create_task(paza_mt5())
    client.loop.create_task(paza_be())
    client.loop.create_task(paza_stop())
    client.loop.run_until_complete(previzualizare())
    client.loop.create_task(jurnalul_meu())
    client.loop.create_task(prinde_ratate(prima=prima))
    client.loop.create_task(paza_video())
    client.loop.create_task(umple_caietul())
    client.run_until_disconnected()


if __name__ == "__main__":
    main()
