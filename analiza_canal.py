"""
Analiza canalului: trece prin ultimele postari si numara
cate sunt VIDEO, cate POZE, cate TEXT, si cate par SEMNALE adevarate.
Ne spune daca merita auto-copiat canalul.

Ruleaza:  python analiza_canal.py
(foloseste aceeasi logare Telegram ca main.py; daca nu esti logat, cere o data codul)
"""

import os
import sys
import asyncio

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from dotenv import load_dotenv
from telethon import TelegramClient

from parser import parse_signal, is_tradeable

load_dotenv(os.path.join(HERE, ".env"))
API_ID = int(os.environ["TG_API_ID"])
API_HASH = os.environ["TG_API_HASH"]
_c = os.environ.get("TG_CHANNELS", "").split(",")[0].strip()
CHAN = int(_c) if _c.lstrip("-").isdigit() else _c
LIMIT = int(os.environ.get("ANALIZA_LIMIT", "300"))

client = TelegramClient(os.path.join(HERE, "sesiune_telegram"), API_ID, API_HASH)


async def main():
    await client.start()
    n = video = photo = text = altele = 0
    semnale_text = 0
    exemple = []

    async for m in client.iter_messages(CHAN, limit=LIMIT):
        n += 1
        is_vid = bool(getattr(m, "video", None) or getattr(m, "video_note", None))
        is_pho = bool(getattr(m, "photo", None))
        txt = m.message or ""
        if is_vid:
            video += 1
        elif is_pho:
            photo += 1
            # poza poate avea si caption cu semnalul
            if txt:
                r = parse_signal(txt)
                if is_tradeable(r):
                    semnale_text += 1
        elif txt.strip():
            text += 1
            r = parse_signal(txt)
            if is_tradeable(r):
                semnale_text += 1
                if len(exemple) < 5:
                    exemple.append(txt.strip()[:80])
        else:
            altele += 1

    print("\n==== ANALIZA CANAL:", CHAN, "====")
    print(f"Postari analizate: {n}")
    print(f"  VIDEO:  {video}  ({round(100*video/n)}%)")
    print(f"  POZE:   {photo}  ({round(100*photo/n)}%)")
    print(f"  TEXT:   {text}  ({round(100*text/n)}%)")
    print(f"  altele: {altele}")
    print(f"\nSEMNALE adevarate gasite in TEXT/poza-caption: {semnale_text}")
    print("(astea sunt cele pe care botul le-ar prinde automat si rapid)")
    if exemple:
        print("\nExemple de semnale scrise prinse:")
        for e in exemple:
            print("  -", e)
    print("\nCONCLUZIE: daca VIDEO e mult si SEMNALE scrise putine,")
    print("canalul nu e bun de auto-copiat (prea mult e spus pe video).")


if __name__ == "__main__":
    with client:
        client.loop.run_until_complete(main())
