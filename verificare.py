"""
Verificare cap-coada PE VPS, cu datele adevarate (dublu-click pe verificare.bat; botul sa fie INCHIS):
 1. pretul vine live din MT5      2. merg AI-ul si transcrierea
 3. citeste ultimele video-uri si poze REALE din grup      4. plan -> pretul e in zona -> intra pe demo -> inchid
Rezultatul ramane in verificare.txt
"""
import os
import sys
import time
import base64
import asyncio
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from dotenv import load_dotenv
load_dotenv(os.path.join(HERE, ".env"), override=True)
import MetaTrader5 as mt5
from telethon import TelegramClient
import video_plan
import ai_parser
from parser import is_tradeable
from executor_mt5 import Executor
from planuri import Planuri

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
F = open(os.path.join(HERE, "verificare.txt"), "w", encoding="utf-8")
REZ = []


def scrie(t=""):
    print(t, flush=True)
    F.write(t + "\n")
    F.flush()


def nota(ok, t):
    REZ.append(ok)
    scrie(("  [OK]   " if ok else "  [PICA] ") + t)


def pret_live():
    scrie("\n1. PRETUL IN TIMP REAL (15 secunde)")
    for s in ("XAUUSD", "NZDJPY", "EURUSD"):
        mt5.symbol_select(s, True)
    vazut = {s: set() for s in ("XAUUSD", "NZDJPY", "EURUSD")}
    for _ in range(30):
        for s in vazut:
            t = mt5.symbol_info_tick(s)
            if t and t.bid:
                vazut[s].add((t.bid, t.ask))
        time.sleep(0.5)
    for s, v in vazut.items():
        nota(len(v) > 1, f"{s}: {len(v)} preturi diferite, ultimul {mt5.symbol_info_tick(s).bid}")


def plan_real(ex):
    scrie("\n4. PLAN -> PRETUL AJUNGE IN ZONA -> INTRA (demo, EURUSD, risc 1%)")
    if mt5.account_info().trade_mode != mt5.ACCOUNT_TRADE_MODE_DEMO:
        return nota(False, "contul NU e demo, sar peste proba asta")
    if mt5.positions_get(symbol="EURUSD"):
        return nota(False, "ai deja pozitie pe EURUSD, sar peste proba asta")
    t = mt5.symbol_info_tick("EURUSD")
    p = {"symbol": "EURUSD", "side": "BUY", "lo": t.ask - 0.0005, "hi": t.ask + 0.0005, "sl": round(t.ask - 0.003, 5),
         "tps": [round(t.ask + 0.003, 5), round(t.ask + 0.005, 5)], "auto": True, "motiv": None, "citat": "proba"}
    P = Planuri(ex, risc=1.0, fisier=os.path.join(tempfile.mkdtemp(), "p.json"))
    P.adauga([p], 0, time.time())
    vechi = P._atins_intre(dict(p, lo=t.ask - 1, hi=t.ask + 1), "EURUSD", time.time() - 7200)
    nota(vechi is True, "stie daca pretul a trecut deja prin zona (istoric MT5)")
    t0 = time.time()
    m = P.verifica()
    scrie("     " + " ".join(m))
    poz = mt5.positions_get(symbol="EURUSD") or []
    nota(bool(poz), f"{len(poz)} pozitii deschise in {time.time() - t0:.1f}s")
    if poz:
        pierdere = -sum(mt5.order_calc_profit(mt5.ORDER_TYPE_BUY, "EURUSD", x.volume, x.price_open, x.sl) for x in poz)
        nota(all(x.sl and x.tp for x in poz), "toate au SL si TP puse")
        pct = 100 * pierdere / mt5.account_info().balance
        nota(pct <= 1.1, f"risc real {pct:.2f}% (cerut 1%)")
    for x in poz:
        for fill in (mt5.ORDER_FILLING_IOC, mt5.ORDER_FILLING_FOK, mt5.ORDER_FILLING_RETURN):
            r = mt5.order_send({"action": mt5.TRADE_ACTION_DEAL, "symbol": "EURUSD", "volume": x.volume,
                                "type": mt5.ORDER_TYPE_SELL, "position": x.ticket, "deviation": 30, "magic": 777001,
                                "price": mt5.symbol_info_tick("EURUSD").bid, "type_filling": fill})
            if r and r.retcode == mt5.TRADE_RETCODE_DONE:
                break
    time.sleep(1)
    nota(not mt5.positions_get(symbol="EURUSD"), "pozitiile de proba sunt inchise")


def progres():
    ultim = [-10]

    def f(gata, total):
        pct = int(100 * gata / total) if total else 0
        if pct >= ultim[0] + 10:
            ultim[0] = pct
            print(f"     descarc: {pct}% din {total / 1e6:.0f} MB", flush=True)
        if pct == 100:
            print("     il ascult si ma uit la grafic (cam 1 minut)...", flush=True)
    return f


def sl_calculat(i):
    if i["sl"] is not None:
        return "SL-ul lui"
    ex = Executor(dict(os.environ, DRY_RUN=False))
    sl, d = ex.sl_din_swing(ex._broker_symbol(i["symbol"]), i["side"], i["tf"], i["swing"])
    return f"daca ar intra acum, SL {sl} ({d})" if sl else f"SL: {d}"


async def grup():
    canal = os.environ["TG_CHANNELS"].split(",")[0].strip()
    canal = int(canal) if canal.lstrip("-").isdigit() else canal
    c = TelegramClient(os.path.join(HERE, "sesiune_telegram"), int(os.environ["TG_API_ID"]), os.environ["TG_API_HASH"])
    await c.start()
    video, poze = [], []
    async for m in c.iter_messages(canal, limit=80):
        if (m.video or m.video_note) and len(video) < 1:
            video.append(m)
        elif m.photo and len(poze) < 8:
            poze.append(m)
    try:
        import cryptg  # noqa: F401
        nota(True, "descarcare rapida instalata")
    except Exception as e:
        nota(False, f"descarcare rapida LIPSA ({e}) - video-urile vor merge foarte incet")
    scrie("\n2+3. VIDEO-URI REALE DIN GRUP (dureaza 1-3 minute fiecare)")
    if not video:
        scrie("     niciun video in ultimele 80 de mesaje")
    for m in video:
        scrie(f"\n  --- VIDEO {m.date:%d %b %H:%M} UTC: {m.message or ''}")
        try:
            t0 = time.time()
            with tempfile.TemporaryDirectory() as d:
                cale = await c.download_media(m, os.path.join(d, "v.mp4"), progress_callback=progres())
                r = await asyncio.to_thread(video_plan.analizeaza, cale, m.message or "")
            nota(True, f"citit in {time.time() - t0:.0f}s")
            scrie("  REZUMAT: " + r["rezumat"])
            for i in r["idei"]:
                scrie("  IDEE: " + video_plan.text_idee(i) + "\n        -> "
                      + ("INTRA; " + sl_calculat(i) if i["auto"] else "doar anunt: " + i["motiv"]))
            for p in r["planuri"]:
                scrie(f"  PLAN: {p['side']} {p['symbol']} zona {p['lo']:g}-{p['hi']:g} SL {p['sl']} TP {p['tps']} -> "
                      + ("intra singur" if p["auto"] else f"doar alerta: {p['motiv']}"))
            scrie("  CE A ZIS:\n" + r["transcriere"])
        except Exception as e:
            nota(False, f"video necitit: {e}")
    scrie("\n3. ULTIMELE POZE REALE")
    for m in poze:
        scrie(f"\n  --- POZA {m.date:%d %b %H:%M} UTC: {(m.message or '(fara text)')[:150]}")
        b = base64.b64encode(await c.download_media(m, bytes)).decode()
        s = await asyncio.to_thread(ai_parser.read_best, m.message or "", image_b64=[b])
        if s is None:
            nota(False, "AI-ul nu a raspuns")
        elif is_tradeable(s) and s["is_signal"] and not s["is_management"]:
            scrie(f"  SEMNAL: {s['side']} {s['symbol']} {s['order_type']} intrare {s['entry']} SL {s['sl']} TP {s['tps']}"
                  + ("  (modelele NU-s de acord: nu intra)" if s.get("needs_review") else "  (modelele de acord)"))
        elif s["is_management"]:
            scrie("  rezultat / gestionare: nu deschide nimic")
        else:
            try:
                r = await asyncio.to_thread(video_plan.analizeaza_poze, m.message or "", [b])
            except Exception as e:
                nota(False, f"poza necitita: {e}")
                continue
            scrie("  ANALIZA: " + r["rezumat"])
            for i in r["idei"]:
                scrie("  IDEE: " + video_plan.text_idee(i) + "\n        -> "
                      + ("INTRA; " + sl_calculat(i) if i["auto"] else "doar anunt: " + i["motiv"]))
            for p in r["planuri"]:
                scrie(f"  PLAN: {p['side']} {p['symbol']} zona {p['lo']:g}-{p['hi']:g} SL {p['sl']} TP {p['tps']} -> "
                      + ("intra singur" if p["auto"] else f"doar alerta: {p['motiv']}"))
    await c.disconnect()


if __name__ == "__main__":
    ex = Executor(dict(os.environ, DRY_RUN=False))
    ex.connect()
    scrie(f"Cont {mt5.account_info().login}, sold {mt5.account_info().balance}, "
          f"Algo Trading {'PORNIT' if mt5.terminal_info().trade_allowed else 'OPRIT!'}")
    pret_live()
    asyncio.run(grup())
    plan_real(ex)
    scrie(f"\n=== {sum(REZ)} din {len(REZ)} verificari trecute. Totul e si in verificare.txt ===")
    mt5.shutdown()
