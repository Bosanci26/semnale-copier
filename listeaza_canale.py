"""
Listeaza canalele/grupurile tale de Telegram + ID-ul lor,
ca sa stii exact ce sa pui la TG_CHANNELS in .env.
Prima rulare cere o data numarul de telefon + codul din Telegram.
"""
import os
from dotenv import load_dotenv
from telethon import TelegramClient

HERE = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(HERE, ".env"))
API_ID = int(os.environ["TG_API_ID"])
API_HASH = os.environ["TG_API_HASH"]
client = TelegramClient(os.path.join(HERE, "sesiune_telegram"), API_ID, API_HASH)


async def main():
    await client.start()
    print("\n==== CANALELE / GRUPURILE TALE ====\n")
    async for d in client.iter_dialogs():
        e = d.entity
        if getattr(e, "broadcast", False) or getattr(e, "megagroup", False):
            u = getattr(e, "username", None)
            cheie = ("@" + u) if u else str(d.id)
            print(f"  {d.name}")
            print(f"      -> pune la TG_CHANNELS:  {cheie}\n")
    print("Gaseste WAR ZONE in lista si pune valoarea de dupa '->' in .env.")


if __name__ == "__main__":
    with client:
        client.loop.run_until_complete(main())
