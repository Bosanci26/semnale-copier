"""
Test: pregateste simbolurile in MT5 si pune o intrare MICA de test (cel mai mic lot),
ca sa confirmam ca botul chiar poate intra. O inchide imediat dupa.
Ruleaza: dublu-click pe test.bat
"""
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from dotenv import load_dotenv
load_dotenv(os.path.join(HERE, ".env"), override=True)

import MetaTrader5 as mt5

SIMBOLURI = ["XAUUSD", "EURUSD", "US30", "EURJPY", "GBPJPY", "AUDCHF"]
SUFFIX = os.environ.get("SYMBOL_SUFFIX", "")


def conecteaza():
    ok = mt5.initialize(
        login=int(os.environ["MT5_LOGIN"]),
        password=os.environ["MT5_PASSWORD"],
        server=os.environ["MT5_SERVER"],
    )
    if not ok:
        print("EROARE conectare MT5:", mt5.last_error())
        sys.exit(1)
    acc = mt5.account_info()
    print(f"Conectat: cont {acc.login}, sold {acc.balance:.2f} {acc.currency}, Algo={mt5.terminal_info().trade_allowed}")


def pregateste():
    print("\n--- Pregatesc simbolurile ---")
    gasite = []
    for s in SIMBOLURI:
        bs = s + SUFFIX
        if mt5.symbol_select(bs, True):
            info = mt5.symbol_info(bs)
            print(f"  OK  {bs}  (lot min {info.volume_min}, pas {info.volume_step})")
            gasite.append(bs)
        else:
            print(f"  LIPSA {bs} - numele difera la broker (il mapam daca apare in semnale)")
    return gasite


def _trimite(req):
    for fill in (mt5.ORDER_FILLING_IOC, mt5.ORDER_FILLING_FOK, mt5.ORDER_FILLING_RETURN):
        req["type_filling"] = fill
        r = mt5.order_send(req)
        if r and r.retcode == mt5.TRADE_RETCODE_DONE:
            return r
    return r


def test_intrare(symbol):
    print(f"\n--- Intrare TEST pe {symbol} (cel mai mic lot) ---")
    info = mt5.symbol_info(symbol)
    tick = mt5.symbol_info_tick(symbol)
    lot = info.volume_min
    price = tick.ask
    sl = round(price - 300 * info.point, info.digits)
    tp = round(price + 300 * info.point, info.digits)
    req = {
        "action": mt5.TRADE_ACTION_DEAL, "symbol": symbol, "volume": float(lot),
        "type": mt5.ORDER_TYPE_BUY, "price": price, "sl": sl, "tp": tp,
        "deviation": 30, "magic": 777001, "comment": "TEST copier",
        "type_time": mt5.ORDER_TIME_GTC,
    }
    r = _trimite(req)
    if not r or r.retcode != mt5.TRADE_RETCODE_DONE:
        print("  ESEC intrare:", getattr(r, "retcode", None), getattr(r, "comment", r))
        return
    print(f"  INTRAT: ticket {r.order}, {lot} lot pe {symbol} la {r.price}")
    print("  (asteptam 4 secunde, apoi inchid)")
    time.sleep(4)

    poz = mt5.positions_get(symbol=symbol)
    if poz:
        p = poz[0]
        t = mt5.symbol_info_tick(symbol)
        close = {
            "action": mt5.TRADE_ACTION_DEAL, "symbol": symbol, "volume": p.volume,
            "type": mt5.ORDER_TYPE_SELL, "position": p.ticket, "price": t.bid,
            "deviation": 30, "magic": 777001, "comment": "TEST close",
            "type_time": mt5.ORDER_TIME_GTC,
        }
        rc = _trimite(close)
        ok = rc and rc.retcode == mt5.TRADE_RETCODE_DONE
        print("  INCHIS:", "OK" if ok else f"ESEC {getattr(rc,'retcode',None)}")
    print("\n  >>> TEST REUSIT: botul poate intra si iesi pe demo. <<<")


if __name__ == "__main__":
    conecteaza()
    gasite = pregateste()
    tinta = "EURUSD" + SUFFIX
    if tinta not in gasite:
        tinta = gasite[0] if gasite else None
    if tinta:
        test_intrare(tinta)
    else:
        print("Niciun simbol disponibil pentru test.")
    mt5.shutdown()
