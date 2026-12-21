"""Probe pentru analizor. Ruleaza: python3 test_parser.py"""
from parser import parse_signal, is_tradeable

EXEMPLE = [
    # (nume, text, asteptari minime)
    ("PIPS MASTER - XAUUSD pe linii", """
XAUUSD SELL  NOW 3680-84

TP 3676
TP 3672
TP 3668
TP 3664
TP 3655

SL 3691

HOLD ON FIR LAST TARGET
""", dict(symbol="XAUUSD", side="SELL", order_type="MARKET",
          sl=3691.0, tps=[3676,3672,3668,3664,3655])),

    ("PIPS MASTER - inline",
     "XAUUSD SELL NOW 3680-84 TP 3676 TP 3672 TP 3668 TP 3664 TP 3655 SL 3691",
     dict(symbol="XAUUSD", side="SELL", order_type="MARKET", sl=3691.0)),

    ("Forex BUY la pret cu @",
     "BUY GBPUSD @ 1.2750  SL 1.2700  TP1 1.2800 TP2 1.2850",
     dict(symbol="GBPUSD", side="BUY", sl=1.27, tps=[1.28,1.285])),

    ("Buy Limit zecimale scurtate",
     "EURUSD BUY LIMIT 1.0800 SL 1.0750 TP1 1.0850 TP2 1.0900",
     dict(symbol="EURUSD", side="BUY", order_type="LIMIT", entry=1.08, sl=1.075)),

    ("GOLD porecla + SELL",
     "GOLD SELL NOW @ 3680  SL: 3691  TP1: 3676  TP2: 3672",
     dict(symbol="XAUUSD", side="SELL", order_type="MARKET", sl=3691.0)),

    ("LONG/SHORT in loc de BUY/SELL",
     "GBPCAD LONG 1.8400 SL 1.8350 TP 1.8500",
     dict(symbol="GBPCAD", side="BUY", sl=1.835, tps=[1.85])),

    ("Interval cu zecimale",
     "EURUSD SELL 1.0850-1.0860 SL 1.0900 TP 1.0800 TP 1.0750",
     dict(symbol="EURUSD", side="SELL", sl=1.09, tps=[1.08,1.075])),

    ("Fara SL (trebuie avertisment)",
     "XAUUSD BUY NOW 3650 TP 3660 TP 3670",
     dict(symbol="XAUUSD", side="BUY", sl=None)),

    ("Mesaj care NU e semnal",
     "READY GUYS FOR SIGNALS? Stay tuned and keep your risk management in place.",
     dict(symbol=None, side=None)),

    ("Update, nu semnal nou",
     "TP1 HIT 40+ PIPS RUNNING IN PROFIT",
     dict(side=None)),

    ("SL dat in pipi",
     "EURUSD BUY NOW 1.0800 SL 20 pips TP 1.0850",
     dict(symbol="EURUSD", side="BUY", sl=None, sl_pips=20.0, _tradeable=True)),

    ("TP open - se sare",
     "XAUUSD SELL NOW 3680 SL 3691 TP 3676 TP open",
     dict(symbol="XAUUSD", side="SELL", tps=[3676], _tradeable=True)),

    ("Pereche JPY cu 2 zecimale",
     "USDJPY BUY NOW 150.20 SL 149.80 TP 150.80",
     dict(symbol="USDJPY", side="BUY", sl=149.80, tps=[150.80], _tradeable=True)),

    ("Semnal pe DOS - trebuie respins",
     "EURUSD BUY 1.0800 SL 1.0850 TP 1.0750",
     dict(symbol="EURUSD", side="BUY", _tradeable=False)),
]


def ap(val, exp):
    return "OK " if val == exp else f"!! ({val})"


def main():
    print("=" * 70)
    passed = total = 0
    for nume, text, exp in EXEMPLE:
        r = parse_signal(text)
        print(f"\n### {nume}")
        print(f"    symbol={r['symbol']}  side={r['side']}  tip={r['order_type']}")
        print(f"    entry={r['entry']}  zona={r['entry_zone']}  SL={r['sl']}  TP={r['tps']}")
        print(f"    executabil={is_tradeable(r)}")
        if r["warnings"]:
            print(f"    avertismente: {'; '.join(r['warnings'])}")
        for k, v in exp.items():
            total += 1
            if k == "_tradeable":
                ok = is_tradeable(r) == v
                if not ok:
                    print(f"      ESEC _tradeable: astept {v}, am primit {is_tradeable(r)}")
                passed += 1 if ok else 0
                continue
            got = r.get(k)
            # tps/comparatie flexibila la float
            if k == "tps" and isinstance(v, list):
                got_r = [round(x, 5) for x in (got or [])]
                v_r = [round(float(x), 5) for x in v]
                ok = got_r == v_r
            else:
                ok = (got == v) or (isinstance(v, float) and got is not None and abs(got - v) < 1e-9)
            if ok:
                passed += 1
            else:
                print(f"      ESEC {k}: astept {v}, am primit {got}")
    print("\n" + "=" * 70)
    print(f"REZULTAT: {passed}/{total} verificari trecute")


if __name__ == "__main__":
    main()
