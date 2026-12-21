# Copiatorul de semnale (Telegram -> MT5 RoboForex)

Asculta un canal de semnale de pe Telegram cu contul tau, intelege mesajul
(pereche, BUY/SELL, intrare acum/la pret, TP-uri, SL) si pune ordinele in
MetaTrader 5. La inceput merge pe **DEMO** si pe **DRY_RUN** (doar scrie ce ar
pune, nu pune nimic).

## Ce face fiecare fisier
- `parser.py` - citeste si intelege mesajul. Probat pe 36 de cazuri, trece tot.
- `executor_mt5.py` - pune ordinele in MT5 (sau le arata doar, in DRY_RUN).
- `main.py` - asculta Telegram non-stop si leaga totul.
- `.env.example` - setarile (le copiezi in `.env` si le completezi).

## Pasi (pe VPS Windows)
1. Instaleaza Python 3.12 si MetaTrader 5 (RoboForex), logat pe contul DEMO.
2. `pip install -r requirements.txt`
3. Copiaza `.env.example` in `.env` si completeaza:
   - TG_API_ID, TG_API_HASH (de pe my.telegram.org)
   - TG_CHANNELS (canalul de semnale)
   - MT5_LOGIN / MT5_PASSWORD / MT5_SERVER (contul demo RoboForex)
   - lasa `DRY_RUN=true` la inceput
4. `python main.py` - prima data cere codul de logare Telegram (de pe telefon),
   o singura data.
5. Te uiti cateva zile in `semnale.log` ca sa vezi ca citeste corect. Cand esti
   sigur, pui `DRY_RUN=false` ca sa puna ordine reale (tot pe demo).

## Siguranta
- Fara SL, semnalul NU se executa (il respinge singur).
- Mesajele care nu-s semnale (update-uri "TP1 HIT", "ready for signals") sunt
  ignorate.
- Cheile si parolele stau DOAR in `.env` (nu in cod, nu pe GitHub - vezi .gitignore).
